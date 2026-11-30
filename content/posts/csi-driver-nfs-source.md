---
title: 'csi 16 通读 csi-driver-nfs：无状态驱动怎么用卷 ID 记住一切'
date: 2026-11-29T02:40:00+08:00
draft: false
tags: ["kubernetes", "csi", "存储", "NFS", "volume ID", "快照"]
categories: ["存储"]
series: ["csi"]
author: "LinPr"
description: "csi-driver-nfs 没有状态文件，卷的一切都编码在一个由服务端地址、共享路径、子目录、卷名和删除策略拼成的卷 ID 里，用的时候再连 NFS 服务端读一次。本篇按卷 ID 的编解码、进程入口与驱动结构、创建卷、节点侧挂载的参数与超时、快照的 tar 归档、删除与扩容的顺序通读这个驱动，最后逐项对照有状态的 hostpath 实现，说明无状态在真实运维里的代价。"
---

[csi 15 通读 csi-driver-host-path](/posts/csi-driver-hostpath-source/) 读的那份驱动，把一切都记在 `--statedir` 下的 `state.json` 里：卷 ID 是随机 UUID，创建、stage、publish 各往文件里加一条记录，进程重启后先读它才能回答任何问题。csi-driver-nfs 走的是另一条路——启动时不读任何文件，卷的全部信息都编码在 `VolumeId` 这个字符串里。

这不是风格偏好带来的差别。没有持久状态，`CreateVolume` 拼出 ID 就不必回头查表，`DeleteVolume` 收到 ID 就能还原出服务端、共享和子目录，驱动换节点、重启、被删掉重建，已有的卷都不受影响。代价同样直接：每一次要读卷，都得先去问 NFS 服务端。

本篇按「卷 ID → 入口 → CreateVolume → NodePublish → 快照 → 删除与扩容」的顺序通读这个驱动。PVC 怎么变成 PV、kubelet 什么时候调哪个 RPC，[05](/posts/csi-05-provisioning/) 与 [08](/posts/csi-08-stage-and-publish/) 已经讲过，这里只看驱动内部怎么组织。

## 一、卷 ID 是整套设计的地基

### 1.1 一个七字段的结构体，五个字段进卷 ID

上面说 nfs 没有状态文件，那它内部用什么表示一块卷？答案是一个七字段的结构体 `nfsVolume`，它的每个值都可以从 `VolumeId` 或 StorageClass 参数重新算出来：

```go {linenos=inline}
// pkg/nfs/controllerserver.go
// nfsVolume is an internal representation of a volume
// created by the provisioner.
type nfsVolume struct {
	// Volume id
	id string
	// Address of the NFS server.
	// Matches paramServer.
	server string
	// Base directory of the NFS server to create volumes under
	// Matches paramShare.
	baseDir string
	// Subdirectory of the NFS server to create volumes under
	subDir string
	// size of volume
	size int64
	// pv name when subDir is not empty
	uuid string
	// on delete action
	onDelete string
}
```

这个结构体里有两类字段：

1. `id`（第 6 行）是返回给 CSI 的字符串，也是唯一会被持久保存的东西——它最终写进 PV 的 `spec.csi.volumeHandle`；
2. `server`、`baseDir`、`subDir`、`uuid`、`onDelete`（第 9、12、14、18、20 行）是卷的全部事实，没有一条需要额外存储。

`size`（第 16 行）是例外：它在 `CreateVolume` 里被赋值，之后全仓库再没有读过。NFS 共享的子目录没有容量概念，**这个字段只是把请求量接住，不参与任何计算**。

卷 ID 用哪种格式，由 `controllerserver.go` 里一组 `iota` 常量固定：`idServer`、`idBaseDir`、`idSubDir`、`idUUID`、`idOnDelete`，最后一个是 `totalIDElements`。注释要求新字段只能加在 `totalIDElements` 之前，这样按位置取值的老代码不会因为追加而错位。五个位置的含义如下：

| 下标常量 | 段序号 | 取值来源 | 可以为空 |
| --- | --- | --- | --- |
| `idServer` | 0 | StorageClass 参数 `server` | 否 |
| `idBaseDir` | 1 | 参数 `share`，去掉首尾 `/` | 是（`share: /` 时为空串） |
| `idSubDir` | 2 | 参数 `subdir`（模板替换后），缺省为 PV 名 | 否 |
| `idUUID` | 3 | 给了 `subdir` 参数时等于 PV 名 | 是 |
| `idOnDelete` | 4 | 参数 `ondelete`，仅 `retain`/`archive` 写入 | 是 |

**位置固定、长度可变，是这个格式唯一的硬约束**：老 ID 只有三段，新 ID 最多五段，解析端靠段数判断。

### 1.2 拼：五段里有两段常常是空的

上表说明了每个位置放什么，接下来看写入函数怎么处理空值：

```go {linenos=inline}
// pkg/nfs/controllerserver.go
// Given a nfsVolume, return a CSI volume id
func getVolumeIDFromNfsVol(vol *nfsVolume) string {
	idElements := make([]string, totalIDElements)
	idElements[idServer] = strings.Trim(vol.server, "/")
	idElements[idBaseDir] = strings.Trim(vol.baseDir, "/")
	idElements[idSubDir] = strings.Trim(vol.subDir, "/")
	idElements[idUUID] = vol.uuid
	if strings.EqualFold(vol.onDelete, retain) || strings.EqualFold(vol.onDelete, archive) {
		idElements[idOnDelete] = vol.onDelete
	}

	return strings.Join(idElements, separator)
}
```

三段代码分别负责一件事：

1. 第 5–8 行把 `server`、`baseDir`、`subDir` 首尾的 `/` 去掉。ID 用 `#` 分段，同一块共享如果有时带前导 `/`、有时不带，会得到两个不同的 ID；trim 之后两者归一；
2. 第 9–11 行只在策略是 `retain` 或 `archive` 时才写 `onDelete`，`delete` 和空值都留空；
3. 第 13 行用 `#` 拼起来，空元素照样占位。

占位这一点，用系列里的 `nfs-csi` 走一遍最清楚。它的参数是这样：

```yaml {linenos=inline}
# deploy/example/storageclass-nfs.yaml
apiVersion: storage.k8s.io/v1
kind: StorageClass
metadata:
  name: nfs-csi
provisioner: nfs.csi.k8s.io
parameters:
  server: nfs-server.default.svc.cluster.local
  share: /
  # mountPermissions: "0770"
  # uid: "243"
  # gid: "243"
  # csi.storage.k8s.io/provisioner-secret is only needed for providing mountOptions in DeleteVolume
  # csi.storage.k8s.io/provisioner-secret-name: "mount-options"
  # csi.storage.k8s.io/provisioner-secret-namespace: "default"
reclaimPolicy: Delete
volumeBindingMode: Immediate
allowVolumeExpansion: true
mountOptions:
  - nfsvers=4.1
```

`share: /` 在第 9 行，`mountOptions` 在第 19–20 行。创建 `data-pg-0` 对应的卷（PVC UID `7c1e2b3a-…`），过程分四步：

1. `external-provisioner` 传来的 `name` 是 `pvc-7c1e2b3a-5d4f-4e8a-9b6c-2f1d0e9a8b7c`，`newNFSVolume` 在没给 `subdir` 时把它当作 `subDir`，`uuid` 留空（3.2 节展开）；
2. `baseDir` 记为 `/`，写入时被 `strings.Trim` 变成空串，位置 1 因此是空的；
3. `onDelete` 取 SC 里的值，这里没写，第 9–11 行的条件不成立，位置 4 也留空；
4. 五个元素拼起来，得到 `nfs-server.default.svc.cluster.local##pvc-7c1e2b3a-5d4f-4e8a-9b6c-2f1d0e9a8b7c##`。

**两个连续的 `#` 不是 bug**，它是空段占位的必然结果：读回来时 `baseDir` 是空串，而 `internalMount` 里 `filepath.Join("/" + "")` 仍然是 `/`，写和读对同一个共享得到同一个路径。

如果 SC 里再加两行 `subdir: ${pvc.metadata.namespace}/${pvc.metadata.name}` 与 `ondelete: retain`，同一个卷的 ID 会变成 `nfs-server.default.svc.cluster.local##demo/data-pg-0#pvc-7c1e2b3a-5d4f-4e8a-9b6c-2f1d0e9a8b7c#retain`：`subDir` 里带了一个 `/`（仍然是一段），`uuid` 与 `onDelete` 都填上了。

### 1.3 拆：两套格式，一处兼容

拼出来只是写的一侧，读的一侧还要面对历史格式：

```go {linenos=inline}
// pkg/nfs/controllerserver.go
// Given a CSI volume id, return a nfsVolume
// sample volume Id:
//
//	  new volumeID:
//		    nfs-server.default.svc.cluster.local#share#pvc-4bcbf944-b6f7-4bd0-b50f-3c3dd00efc64
//		    nfs-server.default.svc.cluster.local#share#subdir#pvc-4bcbf944-b6f7-4bd0-b50f-3c3dd00efc64#retain
//	  old volumeID: nfs-server.default.svc.cluster.local/share/pvc-4bcbf944-b6f7-4bd0-b50f-3c3dd00efc64
func getNfsVolFromID(id string) (*nfsVolume, error) {
	var server, baseDir, subDir, uuid, onDelete string
	segments := strings.Split(id, separator)
	if len(segments) < 3 {
		klog.V(2).Infof("could not split %s into server, baseDir and subDir with separator(%s)", id, separator)
		// try with separator "/"
		volRegex := regexp.MustCompile("^([^/]+)/(.*)/([^/]+)$")
		tokens := volRegex.FindStringSubmatch(id)
		if len(tokens) < 4 {
			return nil, fmt.Errorf("could not split %s into server, baseDir and subDir with separator(%s)", id, "/")
		}
		server = tokens[1]
		baseDir = tokens[2]
		subDir = tokens[3]
	} else {
		server = segments[0]
		baseDir = segments[1]
		subDir = segments[2]
		if len(segments) >= 4 {
			uuid = segments[3]
		}
		if len(segments) >= 5 {
			onDelete = segments[4]
		}
	}

	if err := validatePath(subDir); err != nil {
		return nil, fmt.Errorf("invalid subDir %q: %v", subDir, err)
	}
	if err := validatePath(baseDir); err != nil {
		return nil, fmt.Errorf("invalid baseDir %q: %v", baseDir, err)
	}
	if err := validatePath(uuid); err != nil {
		return nil, fmt.Errorf("invalid uuid %q: %v", uuid, err)
	}

	return &nfsVolume{
		id:       id,
		server:   server,
		baseDir:  baseDir,
		subDir:   subDir,
		uuid:     uuid,
		onDelete: onDelete,
	}, nil
}
```

函数分三段：

1. 第 11–12 行先按 `#` 切。段数少于 3 说明是旧格式 `server/share/subdir`，第 15 行用一个正则按 `/` 再切一次，第 20–22 行取出三段；
2. 第 27–32 行按段数取 `uuid` 与 `onDelete`，用的是 `>= 4`、`>= 5`，所以三段的老 ID、四段的中间格式都能解析成结构体；
3. 第 34–42 行对 `subDir`、`baseDir`、`uuid` 逐个跑 `validatePath`。

注释里列出的第一种「new volumeID」只有三段，那是 `uuid`、`onDelete` 两段加入之前的样子。现在的 `getVolumeIDFromNfsVol` 无论有没有值都会写满五个元素，实际输出总带着结尾的 `#`；第 27–32 行的 `>= 4`、`>= 5` 判断因此同时接受注释里的旧样子和现在的结果。

旧格式的正则 `^([^/]+)/(.*)/([^/]+)$` 只在段数不足时使用，它要求 `baseDir` 里不能有 `/`——这与参数注释里那句「base directory 必须是根目录的直接子目录」是同一个限制。新格式放宽了一格：`subDir` 里可以带 `/`，`baseDir` 的限制保留。

第 34–42 行的校验针对的不是格式，是路径安全。`validatePath` 只拒绝由 `..` 组成的段，先把 `\` 归一成 `/` 再判断；注释里说明了它为什么不用 `filepath.Clean`——`Clean("a/b/..")` 会折叠成 `a`，正好把穿越序列抹掉。**ID 是外部输入**：PV 的 `volumeHandle` 可以被手工修改，而这三个字段最后都会进入挂载路径与 `os.RemoveAll` 的实参。

到这里，卷 ID 的写与读都闭环了：任何一次 RPC 只拿到 `VolumeId`，都能还原出 `nfsVolume`。下一节看进程入口怎么把这个结构体装配起来。

## 二、入口：一个二进制，两种角色

### 2.1 main.go：十三个 flag 定下行为

上一节的 `nfsVolume` 由 `newNFSVolume` 填出来：`server`、`share`、`subdir` 来自 StorageClass 参数，`onDelete` 的兜底值来自 `DriverOptions`；而 `DriverOptions` 的每个字段都来自一个命令行 flag。入口文件的全部内容就是声明它们并原样传递：

```go {linenos=inline}
// cmd/nfsplugin/main.go
var (
	endpoint                     = flag.String("endpoint", "unix://tmp/csi.sock", "CSI endpoint")
	nodeID                       = flag.String("nodeid", "", "node id")
	mountPermissions             = flag.Uint64("mount-permissions", 0, "mounted folder permissions")
	driverName                   = flag.String("drivername", nfs.DefaultDriverName, "name of the driver")
	workingMountDir              = flag.String("working-mount-dir", "/tmp", "working directory for provisioner to mount nfs shares temporarily")
	defaultOnDeletePolicy        = flag.String("default-ondelete-policy", "", "default policy for deleting subdirectory when deleting a volume")
	volStatsCacheExpireInMinutes = flag.Int("vol-stats-cache-expire-in-minutes", 10, "The cache expire time in minutes for volume stats cache")
	removeArchivedVolumePath     = flag.Bool("remove-archived-volume-path", false, "remove archived volume path in DeleteVolume")
	useTarCommandInSnapshot      = flag.Bool("use-tar-command-in-snapshot", false, "use tar command to pack and unpack snapshot data")
	enableSnapshotCompression    = flag.Bool("enable-snapshot-compression", true, "enable compression when creating volume snapshots")
	maxSnapshotArchiveSize       = flag.Int64("max-snapshot-archive-size", 0, "maximum snapshot archive file size in bytes (0 = unlimited)")
	maxSnapshotFileSize          = flag.Int64("max-snapshot-file-size", 0, "maximum uncompressed size in bytes of any file in a snapshot archive (0 = unlimited)")
	maxSnapshotFiles             = flag.Int64("max-snapshot-files", 0, "maximum number of entries in a snapshot archive (0 = unlimited)")
)

func main() {
	klog.InitFlags(nil)
	_ = flag.Set("logtostderr", "true")
	// Opt into the new klog behavior where -stderrthreshold is honored even
	// when -logtostderr=true (see kubernetes/klog#212, kubernetes/klog#432).
	_ = flag.Set("legacy_stderr_threshold_behavior", "false")
	_ = flag.Set("stderrthreshold", "INFO")
	flag.Parse()
	if *nodeID == "" {
		klog.Warning("nodeid is empty")
	}

	handle()
	os.Exit(0)
}
```

十三个 flag 分三类，默认值本身就是设计说明：

1. 身份与路径（第 3、4、6、7 行）：`--endpoint` 默认 `unix://tmp/csi.sock`，路径不带前导 `/`，`server.go` 在 `ParseEndpoint` 之后会 `addr = "/" + addr` 补上；`--nodeid` 由 DaemonSet 从 `spec.nodeName` 注入；`--drivername` 默认 `nfs.csi.k8s.io`；`--working-mount-dir` 默认 `/tmp`，说明控制面的挂载点只是临时目录；
2. 行为开关（第 5、8、9、10 行）：`--mount-permissions` 决定挂载后是否 `chmod`，`--default-ondelete-policy` 是删除策略的兜底值，`--vol-stats-cache-expire-in-minutes` 默认 10，`--remove-archived-volume-path` 决定归档前是否先清掉旧目录；
3. 快照与归档（第 11–15 行）：`--use-tar-command-in-snapshot` 默认 false，`--enable-snapshot-compression` 默认 true——**默认快照是 `.tar.gz`**；三个 `max-snapshot-*` 上限默认 0，表示不限制。

`main` 只做三件事：初始化 klog、`flag.Parse`、调 `handle()`（第 18–32 行），`nodeid` 为空时打一条 warning（第 26–28 行）。`handle` 把这些值逐一抄进 `DriverOptions` 再调 `NewDriver`，中间没有任何校验。真正决定驱动形态的是 `Driver` 结构体。

### 2.2 Driver：配置、锁与两份缓存

`NewDriver` 把 `DriverOptions` 抄进 `Driver`，顺手建好锁和两份缓存。这个结构体也是「运行期有哪些状态」的清单：

```go {linenos=inline}
// pkg/nfs/nfs.go
type Driver struct {
	name                      string
	nodeID                    string
	version                   string
	endpoint                  string
	mountPermissions          uint64
	workingMountDir           string
	defaultOnDeletePolicy     string
	removeArchivedVolumePath  bool
	useTarCommandInSnapshot   bool
	enableSnapshotCompression bool
	maxSnapshotArchiveSize    int64
	maxSnapshotFileSize       int64
	maxSnapshotFiles          int64

	//ids *identityServer
	ns          *NodeServer
	cscap       []*csi.ControllerServiceCapability
	nscap       []*csi.NodeServiceCapability
	volumeLocks *VolumeLocks

	// a timed cache storing volume stats <volumeID, volumeStats>
	volStatsCache                Resource
	volStatsCacheExpireInMinutes int
	// a timed cache storing volume deletion records <volumeID, "">
	volDeletionCache Resource
}
```

字段分两组：

1. 第 3–15 行是从 flag 抄来的配置，创建后只读；
2. 第 18–27 行是运行期结构：`ns` 是 `NodeServer`，`cscap`、`nscap` 是能力列表，`volumeLocks` 是并发锁，最后两份是带 TTL 的缓存。

这个驱动唯一的「记忆」就是这两份缓存，**而且都设计成可丢的**：`volStatsCache` 存 `NodeGetVolumeStats` 的结果，过期后重新 `StatFS`；`volDeletionCache` 记录「这个卷刚被删过」，TTL 在 `NewDriver` 里写死为 `time.Minute`。两者都不参与卷的正确性判断，进程重启后清空也不影响任何已存在的卷。

能力列表也在 `NewDriver` 里声明：controller 侧是 `CREATE_DELETE_VOLUME`、`SINGLE_NODE_MULTI_WRITER`、`CLONE_VOLUME`、`CREATE_DELETE_SNAPSHOT`、`EXPAND_VOLUME`，node 侧是 `GET_VOLUME_STATS`、`SINGLE_NODE_MULTI_WRITER` 与 `UNKNOWN`。这些能力被哪些组件读取、改变什么行为，[01](/posts/csi-01-spec-and-shape/) 有完整的对照表。

### 2.3 server.go：三个 service 挂在同一个 socket 上

结构体就位后，`Driver.Run` 建 gRPC server 并注册三个 service：

```go {linenos=inline}
// pkg/nfs/server.go
	opts := []grpc.ServerOption{
		grpc.UnaryInterceptor(logGRPC),
	}
	server := grpc.NewServer(opts...)
	s.server = server

	if ids != nil {
		csi.RegisterIdentityServer(server, ids)
	}
	if cs != nil {
		csi.RegisterControllerServer(server, cs)
	}
	if ns != nil {
		csi.RegisterNodeServer(server, ns)
	}
```

这段注册逻辑有三点：

1. 第 2–6 行只用了一个拦截器 `logGRPC`。它在 `utils.go` 里，用 `protosanitizer.StripSecrets` 去掉请求里的 secret 再打日志，`Probe`、`NodeGetCapabilities`、`NodeGetVolumeStats` 降到 V(8)，避免刷屏；
2. 第 8–16 行按非 nil 注册三个 service，nfs 三个都实现了：`IdentityServer`、`ControllerServer`、`NodeServer`；
3. 三个 service 共用一个 socket，意味着**同一个二进制既是 controller 也是 node**。

角色差别不在代码里，在部署里：Deployment 起的那份，socket 由 external-provisioner、external-resizer、external-snapshotter 连——nfs 不声明 attach，清单里没有 csi-attacher；DaemonSet 起的那份，socket 经 node-driver-registrar 暴露给 kubelet。两类负载的清单在 [01](/posts/csi-01-spec-and-shape/) 里对比过。

入口看完了，下面进入第一个 RPC。

## 三、CreateVolume：从参数表到一块目录

### 3.1 先做参数白名单

`CreateVolume` 的输入基本就是 1.2 那份 StorageClass 展开成的字符串表，它先判断哪些键合法，再把值落到 `nfsVolume`：

```go {linenos=inline}
// pkg/nfs/controllerserver.go
func (cs *ControllerServer) CreateVolume(ctx context.Context, req *csi.CreateVolumeRequest) (*csi.CreateVolumeResponse, error) {
	name := req.GetName()
	if len(name) == 0 {
		return nil, status.Error(codes.InvalidArgument, "CreateVolume name must be provided")
	}

	if err := isValidVolumeCapabilities(req.GetVolumeCapabilities()); err != nil {
		return nil, status.Error(codes.InvalidArgument, err.Error())
	}

	mountPermissions := cs.Driver.mountPermissions
	uid, gid := unsetOwner, unsetOwner
	reqCapacity := req.GetCapacityRange().GetRequiredBytes()
	parameters := req.GetParameters()
	if parameters == nil {
		parameters = make(map[string]string)
	}
	// validate parameters (case-insensitive)
	for k, v := range parameters {
		switch strings.ToLower(k) {
		case paramServer:
		case paramShare:
		case paramSubDir:
		case paramOnDelete:
		case pvcNamespaceKey:
		case pvcNameKey:
		case pvNameKey:
			// no op
		case mountPermissionsField:
			if v != "" {
				var err error
				if mountPermissions, err = strconv.ParseUint(v, 8, 32); err != nil {
					return nil, status.Errorf(codes.InvalidArgument, "invalid mountPermissions %s in storage class", v)
				}
			}
		case paramUID:
			{
				var err error
				if uid, err = parseOwnerID(paramUID, v); err != nil {
					return nil, status.Error(codes.InvalidArgument, err.Error())
				}
			}
		case paramGID:
			{
				var err error
				if gid, err = parseOwnerID(paramGID, v); err != nil {
					return nil, status.Error(codes.InvalidArgument, err.Error())
				}
			}
		default:
			return nil, status.Errorf(codes.InvalidArgument, "invalid parameter %q in storage class", k)
		}
	}

	if acquired := cs.Driver.volumeLocks.TryAcquire(name); !acquired {
		return nil, status.Errorf(codes.Aborted, volumeOperationAlreadyExistsFmt, name)
	}
	defer cs.Driver.volumeLocks.Release(name)

	nfsVol, err := newNFSVolume(name, reqCapacity, parameters, cs.Driver.defaultOnDeletePolicy)
	if err != nil {
		return nil, status.Error(codes.InvalidArgument, err.Error())
	}
```

前六行是三个前置条件：

1. 第 4–6 行要求 `name` 非空，它同时是卷名、默认子目录名和锁的 key；
2. 第 8–10 行调 `isValidVolumeCapabilities`，其中只要有一个 capability 是 block，就整体返回 `InvalidArgument`——nfs 只支持文件系统模式；
3. 第 12–18 行准备好容量、参数表与默认的 `mountPermissions`、`uid`、`gid`。

第 21–54 行的 switch 是白名单，只认四类键：`server`/`share`/`subdir`/`ondelete`，三个 `csi.storage.k8s.io/*` 元数据键，`mountpermissions`（八进制解析）与 `uid`/`gid`（交给 `parseOwnerID`）；其余键在第 51–53 行一律 `InvalidArgument`。**拼错的参数名不会被静默忽略**：把 `share` 写成 `shares` 会让 PVC 直接报错，而不是建到错误的路径上。

第 57–60 行按 `name` 拿锁，第 61 行调 `newNFSVolume` 生成结构体。锁的粒度在 3.5 节展开。

### 3.2 newNFSVolume：subDir 与 uuid 的取舍

参数表进了 `newNFSVolume`，这里决定两个最容易混淆的字段——卷实际落在共享的哪个子目录（`subDir`），以及内部挂载点用哪个名字（`uuid`）：

```go {linenos=inline}
// pkg/nfs/controllerserver.go
func newNFSVolume(name string, size int64, params map[string]string, defaultOnDeletePolicy string) (*nfsVolume, error) {
	var server, baseDir, subDir, onDelete string
	subDirReplaceMap := map[string]string{}

	// validate parameters (case-insensitive)
	for k, v := range params {
		switch strings.ToLower(k) {
		case paramServer:
			server = v
		case paramShare:
			baseDir = v
		case paramSubDir:
			subDir = v
		case paramOnDelete:
			onDelete = v
		case pvcNamespaceKey:
			subDirReplaceMap[pvcNamespaceMetadata] = v
		case pvcNameKey:
			subDirReplaceMap[pvcNameMetadata] = v
		case pvNameKey:
			subDirReplaceMap[pvNameMetadata] = v
		}
	}
// ...
	vol := &nfsVolume{
		server:  server,
		baseDir: baseDir,
		size:    size,
	}
	if subDir == "" {
		// use pv name by default if not specified
		vol.subDir = name
	} else {
		// replace pv/pvc name namespace metadata in subDir
		vol.subDir = replaceWithMap(subDir, subDirReplaceMap)
		// make volume id unique if subDir is provided
		vol.uuid = name
	}
// ...
	vol.onDelete = defaultOnDeletePolicy
	if onDelete != "" {
		vol.onDelete = onDelete
	}

	vol.id = getVolumeIDFromNfsVol(vol)
	return vol, nil
}
```

三段代码对应三件事：

1. 第 2–24 行收集参数，顺带把三个 `csi.storage.k8s.io/*` 元数据值存进 `subDirReplaceMap`，键是 `pvcNameMetadata` 这类模板字符串；
2. 第 26–39 行决定 `subDir`：没给 `subdir` 时直接用 `name`，给了就先 `replaceWithMap` 做模板替换，并把 `name` 记进 `uuid`（第 38 行）；
3. 第 41–44 行确定 `onDelete` 的优先级：StorageClass 参数优先，为空才用 `--default-ondelete-policy`，两者都空就留空。

`uuid` 存在的唯一目的是让内部挂载点不撞车。没给 `subdir` 时 `volId` 与 `subDir` 相同，`getInternalMountPath` 与 `getInternalVolumePath` 会拼出 `workingMountDir/subDir/subDir` 这种「同名套一层」的路径；给了 `subdir` 后，挂载点改用 `uuid`，数据目录保持 `subDir`，两个并发创建的卷即使落在同一个共享上也不会互相覆盖——`getInternalVolumePath` 的注释写的就是这个理由。

另外，`getVolumeIDFromNfsVol` 只把 `retain` 与 `archive` 写进卷 ID 的第 5 段（1.2 节代码第 9–11 行），`delete` 和空值留空。因此 `DeleteVolume` 读到空值时必须再解释一次，把 `--default-ondelete-policy` 读出来；改了那个 flag，已经存在、ID 里没有策略的卷会按新值删除。

### 3.3 internalMount：控制面借自己的 NodeServer 挂载

结构体备好后，`CreateVolume` 要做的第一件实际动作是挂载共享根目录：

```go {linenos=inline}
// pkg/nfs/controllerserver.go
// Mount nfs server at base-dir
func (cs *ControllerServer) internalMount(ctx context.Context, vol *nfsVolume, volumeContext map[string]string, volCap *csi.VolumeCapability) error {
	if volCap == nil {
		volCap = &csi.VolumeCapability{
			AccessType: &csi.VolumeCapability_Mount{
				Mount: &csi.VolumeCapability_MountVolume{},
			},
		}
	}

	sharePath := filepath.Join(string(filepath.Separator) + vol.baseDir)
	targetPath, err := getInternalMountPath(cs.Driver.workingMountDir, vol)
	if err != nil {
		return err
	}

	volContext := map[string]string{
		paramServer: vol.server,
		paramShare:  sharePath,
	}
	for k, v := range volumeContext {
		// don't set subDir, server, or share fields: only nfs-server:/share
		// should be mounted via the volume's own values across all internal
		// mount callers (CreateVolume, DeleteVolume, CreateSnapshot, etc.).
		// uid/gid must also be omitted: NodePublishVolume still chowns
		// static PVs and would otherwise chown the NFS share root.
		switch strings.ToLower(k) {
		case paramSubDir, paramServer, paramShare, paramUID, paramGID:
			continue
		default:
			volContext[k] = v
		}
	}

	klog.V(2).Infof("internally mounting %s:%s at %s", vol.server, sharePath, targetPath)
	_, err = cs.Driver.ns.NodePublishVolume(ctx, &csi.NodePublishVolumeRequest{
		TargetPath:       targetPath,
		VolumeContext:    volContext,
		VolumeCapability: volCap,
		VolumeId:         vol.id,
	})
	return err
}
```

第 4–10 行在没有传 capability 时补一个 mount 类型的默认值，因为 `DeleteVolume`、`DeleteSnapshot` 这类调用方没有 volumeContext 可用。接着：

1. 第 12–13 行把共享拼成绝对路径 `/` + `baseDir`，并算出内部挂载点；
2. 第 18–34 行构造 `volContext`：先放入 `server` 与 `share`，再把调用方传进来的键逐个拷贝，遇到 `subdir`、`server`、`share`、`uid`、`gid` 就跳过——注释说明原因，内部挂载的对象是共享根目录而不是某一块卷，带上这些键会把挂载点变成卷本身；
3. 第 37 行直接调 `cs.Driver.ns.NodePublishVolume`。

第三点是这个驱动在结构上最特别的地方：**控制面的挂载走的是同一个进程里的 `NodeServer`**。这也解释了部署清单里为什么 controller 容器要 `privileged: true`、`hostNetwork: true`——建目录、删目录、打 tar 都要先把共享挂进来，`deploy/csi-nfs-controller.yaml` 里那行注释写的是「controller also needs to mount nfs to create dir」。

### 3.4 目录、属主与返回值

挂载完成后，`CreateVolume` 做三件文件系统操作，顺序有讲究：

1. `getInternalVolumePath` 拼出 `workingMountDir/<uuid 或 subDir>/<subDir>`，`os.MkdirAll(0777)` 建出来；`mountPermissions > 0` 时再 `chmodIfPermissionMismatch`，只在权限不一致时才 chmod；
2. 请求带了 `VolumeContentSource` 就调 `copyVolume`：快照走 `TarUnpack`，卷克隆走 `cp -a`（`copyFromVolume` 里用 `srcPath = srcVolPath + "/."`，注释说明不能用 `filepath.Join`，它会把 `/.` 清洗掉）；
3. 最后才 `chownIfOwnerMismatch`。注释写明了原因：`cp -a` 与 tar 还原会把源目录的属主带过来，先 chown 会被随后覆盖。

返回的 `Volume` 里有两个字段决定了后面的行为：`CapacityBytes` 是 0，注释说明这让 external-provisioner 改用 PVC 的请求量当 PV 大小；`VolumeContext` 是原始参数表，但 `subdir` 被 `setKeyValueInMap` 改写成了替换后的具体值。**这一步是无状态能成立的关键**：节点侧拿到的不是 `${pvc.metadata.namespace}`，而是已经展开的 `demo/data-pg-0`。

同一块卷因此有三个路径，分别属于三个阶段：

1. 内部挂载点 `workingMountDir/<uuid 或 subDir>`，比如 `/tmp/pvc-7c1e2b3a-…`，共享根目录挂在这里；
2. 数据目录 `workingMountDir/<uuid 或 subDir>/<subDir>`，比如 `/tmp/pvc-7c1e2b3a-…/pvc-7c1e2b3a-…`，它就是共享上那个子目录；
3. 节点上的 target 路径在 `/var/lib/kubelet/pods/<pod uid>/volumes/kubernetes.io~csi/<pv>/mount`，由 kubelet 算出来（[08](/posts/csi-08-stage-and-publish/)）。

### 3.5 并发：三个 key 对应三种冲突

`CreateVolume` 里那把锁不是全局的，`VolumeLocks` 按字符串加锁，三个方法各选了不同的 key：

| 方法 | key | 挡住的是什么 |
| --- | --- | --- |
| `CreateVolume` | 请求里的 `name` | 同一个 PVC 的两次创建请求 |
| `DeleteVolume` | `volumeID` | 同一个卷被并发删除 |
| `NodePublishVolume` / `NodeUnpublishVolume` | `volumeID + "-" + targetPath` | 同一路径上的重复挂载 |

实现只有一个 `sets.String` 加一把 `sync.Mutex`，`TryAcquire` 失败直接返回 `codes.Aborted`，不排队。为什么不排队、`Aborted` 对 sidecar 意味着什么，[14](/posts/csi-14-sanity-and-checklist/) 的 3.6 节讲过；这里看的是 key 的选法。

**key 的粒度就是这个驱动对「什么是一件事」的定义**：

1. 创建以名字为单位，因为 provisioner 重试时名字不变、内容可能变；
2. 删除以卷 ID 为单位，这是它唯一拥有的标识；
3. 节点操作以「卷 + 路径」为单位，因为 NFS 支持多个 Pod 同时读同一块卷，同一块卷在不同 target 上是几件独立的事。

到这里，控制面把一个字符串参数表变成了一块 NFS 目录，并把它的一切写进了卷 ID。下一节看节点侧怎么把这个 ID 变回一条 `mount` 命令。

## 四、NodePublish：拼出一条 mount 命令

### 4.1 参数从三个地方来

`CreateVolume` 结束时，PV 的 `volumeAttributes` 里已经有 `server`、`share` 和展开后的 `subdir`。kubelet 调 `NodePublishVolume` 时，除了 PV 的 `volumeAttributes`，还会额外带上两组东西：PV 的 `spec.mountOptions`（由 `csi_mounter.go` 放进 `VolumeCapability.MountFlags`）和请求里的 `readonly`。三路来源汇总如下：

| 挂载参数 | 来源 |
| --- | --- |
| `MountFlags` | PV 的 `spec.mountOptions`，即 StorageClass 的 `mountOptions` |
| `ro` | 请求的 `readonly` 字段 |
| `mountoptions` | StorageClass 参数里的同名键，经 `volumeAttributes` 传来 |
| `mountpermissions`、`uid`、`gid` | 同上，在节点侧解析 |

这三路被合成一个 `mountOptions` 切片，再交给挂载函数：

```go {linenos=inline}
// pkg/nfs/nodeserver.go
	mountOptions := volCap.GetMount().GetMountFlags()
	if req.GetReadonly() {
		mountOptions = append(mountOptions, "ro")
	}
// ...
	if server == "" {
		return nil, status.Error(codes.InvalidArgument, fmt.Sprintf("%v is a required parameter", paramServer))
	}
	if baseDir == "" {
		return nil, status.Error(codes.InvalidArgument, fmt.Sprintf("%v is a required parameter", paramShare))
	}
	server = getServerFromSource(server)
	source := fmt.Sprintf("%s:%s", server, baseDir)
	if subDir != "" {
		// replace pv/pvc name namespace metadata in subDir
		subDir = replaceWithMap(subDir, subDirReplaceMap)

		source = strings.TrimRight(source, "/")
		source = fmt.Sprintf("%s/%s", source, subDir)
	}

	if err := validatePath(source); err != nil {
		return nil, status.Errorf(codes.InvalidArgument, "invalid volume source %q: %v", source, err)
	}

	notMnt, err := ns.mounter.IsLikelyNotMountPoint(targetPath)
	if err != nil {
		if os.IsNotExist(err) {
			if err := os.MkdirAll(targetPath, os.FileMode(mountPermissions)); err != nil {
				return nil, status.Error(codes.Internal, err.Error())
			}
			notMnt = true
		} else {
			return nil, status.Error(codes.Internal, err.Error())
		}
	}
	if !notMnt {
		// check if the existing mount is stale (e.g. after NFS server restart)
		if _, err := lstatFunc(targetPath); err != nil && os.IsPermission(err) {
			return &csi.NodePublishVolumeResponse{}, nil
		} else if err != nil && isStaleFileHandle(err) {
			klog.Warningf("NodePublishVolume: detected stale mount at %s, attempting remount", targetPath)
			if unmountErr := ns.mounter.Unmount(targetPath); unmountErr != nil {
				return nil, status.Errorf(codes.Internal, "failed to unmount stale mount %s: %v", targetPath, unmountErr)
			}
			// fall through to remount
		} else {
			if err := ns.applyUIDGID(targetPath, uid, gid, req.GetReadonly(), req.GetVolumeContext()); err != nil {
				return nil, status.Error(codes.Internal, err.Error())
			}
			return &csi.NodePublishVolumeResponse{}, nil
		}
	}

	klog.V(2).Infof("NodePublishVolume: volumeID(%v) source(%s) targetPath(%s) mountflags(%v)", volumeID, source, targetPath, mountOptions)
	if err := ns.mountWithTimeout(source, targetPath, mountOptions); err != nil {
		if os.IsPermission(err) {
			return nil, status.Error(codes.PermissionDenied, err.Error())
		}
		if strings.Contains(err.Error(), "invalid argument") {
			return nil, status.Error(codes.InvalidArgument, err.Error())
		}
		return nil, status.Error(codes.Internal, err.Error())
	}

	if mountPermissions > 0 {
		if err := chmodIfPermissionMismatch(targetPath, uint32(mountPermissions)); err != nil {
			return nil, status.Error(codes.Internal, err.Error())
		}
	} else {
		klog.V(2).Infof("skip chmod on targetPath(%s) since mountPermissions is set as 0", targetPath)
	}

	if err := ns.applyUIDGID(targetPath, uid, gid, req.GetReadonly(), req.GetVolumeContext()); err != nil {
		return nil, status.Error(codes.Internal, err.Error())
	}
	klog.V(2).Infof("volume(%s) mount %s on %s succeeded", volumeID, source, targetPath)
	return &csi.NodePublishVolumeResponse{}, nil
}
```

按顺序看：

1. 第 2–5 行取 `MountFlags`，只读卷追加 `ro`；
2. 第 7–25 行先要求 `server` 与 `share` 非空，再拼出 source：`getServerFromSource` 给 IPv6 地址加方括号，`subdir` 非空时先 `TrimRight(source, "/")`（避免拼出 `server://subdir`）再拼上子目录，最后对整条 source 跑 `validatePath`；
3. 第 27–54 行处理「已经挂上」的情况：`IsLikelyNotMountPoint` 返回 false 时，`lstat` 拿到 `ESTALE` 就先 `Unmount` 再往下走，其余情况直接返回成功——同一路径重复 publish 是幂等的；
4. 第 57–65 行调 `mountWithTimeout`，把错误分成三种：权限问题回 `PermissionDenied`，mount 自己报 `invalid argument` 回 `InvalidArgument`，其余回 `Internal`。

第 67–75 行是挂载后的收尾：`mountPermissions > 0` 时对 targetPath 做 `chmodIfPermissionMismatch`；`applyUIDGID` 只为静态 PV 服务，判据是 volumeContext 里有没有 `storage.kubernetes.io/csiProvisionerIdentity`。这个键由 external-provisioner 无条件写进 PV 的 volumeAttributes，出现就说明 `CreateVolume` 已经 chown 过——节点侧再 chown 一次，改的是共享根目录的属主。

`volumeContext` 的循环里有一处容易看漏：`mountoptions` 的值是被 append 到 `mountOptions` 上的，**驱动从不解析 `nfsvers`、`sec`、`nconnect` 这类选项**，它只是把字符串原样交给 `mount`。1.2 那份 StorageClass 里写的 `nfsvers=4.1`，在驱动内部就是切片里的一个元素。

### 4.2 110 秒：超时与进程组

挂载本身由一个专门的函数完成，它要解决一个具体问题：NFS 服务端不可达时，`mount` 系统调用可能长时间不返回。

```go {linenos=inline}
// pkg/nfs/mount_timeout_linux.go
func runNFSMountCommandContext(ctx context.Context, source, targetPath string, mountOptions []string) error {
	mountArgs, mountArgsLogStr := mount.MakeMountArgsSensitive(source, targetPath, "nfs", mountOptions, nil)
	klog.V(4).Infof("Mounting cmd (%s) with arguments (%s)", "mount", mountArgsLogStr)

	cmd := execCommand("mount", mountArgs...)
	cmd.SysProcAttr = &syscall.SysProcAttr{Setpgid: true}

	var output bytes.Buffer
	cmd.Stdout = &output
	cmd.Stderr = &output

	if err := cmd.Start(); err != nil {
		klog.Errorf("Mount failed to start: %v\nMounting command: %s\nMounting arguments: %s\n", err, "mount", mountArgsLogStr)
		return fmt.Errorf("mount failed to start: %v\nMounting command: %s\nMounting arguments: %s", err, "mount", mountArgsLogStr)
	}

	waitCh := make(chan error, 1)
	go func() {
		waitCh <- cmd.Wait()
	}()

	select {
	case err := <-waitCh:
		if err != nil {
			if err.Error() == mountWaitNoChildProcesses {
				if cmd.ProcessState != nil && cmd.ProcessState.Success() {
					return nil
				}
				err = &exec.ExitError{ProcessState: cmd.ProcessState}
			}
			klog.Errorf("Mount failed: %v\nMounting command: %s\nMounting arguments: %s\nOutput: %s\n", err, "mount", mountArgsLogStr, output.String())
			return fmt.Errorf("mount failed: %v\nMounting command: %s\nMounting arguments: %s\nOutput: %s", err, "mount", mountArgsLogStr, output.String())
		}
		return nil
	case <-ctx.Done():
		if cmd.Process != nil {
			klog.Warningf("Mount timed out/cancelled, killing process group for pid %d (command: mount %s)", cmd.Process.Pid, mountArgsLogStr)
			if err := syscall.Kill(-cmd.Process.Pid, syscall.SIGKILL); err != nil && !errors.Is(err, os.ErrProcessDone) && !errors.Is(err, syscall.ESRCH) {
				klog.Warningf("Failed to kill mount process group for pid %d: %v", cmd.Process.Pid, err)
			}
		}
		if exited, err := waitForMountProcessExit(waitCh, mountKillGracePeriod); exited {
			if err != nil && err.Error() != mountWaitNoChildProcesses {
				klog.Warningf("Mount process for pid %d exited after timeout with error: %v", cmd.Process.Pid, err)
			}
		} else if cmd.Process != nil {
			klog.Warningf("Mount process group for pid %d did not exit within %v after SIGKILL; returning timeout", cmd.Process.Pid, mountKillGracePeriod)
		}
		return ctx.Err()
	}
}
```

分四步：

1. 第 3 行用 `mount.MakeMountArgsSensitive` 生成参数，第 6–7 行启动 `mount` 并把 `Setpgid` 置真，让它自成一个进程组；
2. 第 13–22 行启动命令，另起一个 goroutine 等 `cmd.Wait`；
3. 第 36–49 行在超时时 `syscall.Kill(-pid, SIGKILL)`。负号表示杀整个进程组，因为 `mount.nfs` 可能已经 fork 出子进程，只杀父进程会留下孤儿；node 的 DaemonSet 里 `shareProcessNamespace: true` 的注释说的也是这件事；
4. 第 43–50 行再等最多 2 秒（`mountKillGracePeriod`），拿不到退出结果也照常返回 `ctx.Err()`。

超时值是 `nodeserver.go` 里的常量 `mountTimeoutInSec = 110`。**驱动自己不重试**：110 秒一到，`NodePublishVolume` 返回错误，重试发生在 kubelet 的 operationexecutor 里（[07](/posts/csi-07-kubelet-volume-manager/)），退避间隔由 kubelet 决定。这个常量的作用只是保证一次调用有明确的上限，让下一次重试有机会开始。

`mountNFSWithTimeout` 还有一条分支：`mounter` 不是标准的 `*mount.Mounter` 时（测试里的 fake mounter 就是这样），改用 `WaitUntilTimeout` 起 goroutine 等待，因为那条路径拿不到子进程句柄。

### 4.3 没有 NodeStage 的三层原因

`NodePublishVolume` 的 `targetPath` 是 kubelet 算出来的 Pod 卷目录，中间没有 staging 这一层。三个事实同时成立才让它可行：

1. `CSIDriver` 里 `attachRequired: false`（`deploy/csi-nfs-driverinfo.yaml`），不会产生 `VolumeAttachment`，`ControllerPublishVolume` 也是 `Unimplemented`；
2. `NodeGetCapabilities` 返回的列表里没有 `STAGE_UNSTAGE_VOLUME`，kubelet 的 `SetUpAt` 就把 `StagingTargetPath` 留空，直接调 `NodePublishVolume`（`csi_client.go` 里 `if stagingTargetPath != ""` 才填）；
3. `NodeStageVolume` 与 `NodeUnstageVolume` 都返回 `Unimplemented`，即使有人误配也不会被调用。

原因在 NFS 的访问模式：卷是共享上的一个目录，**任何节点都能直接挂，没有「设备只能属于一个节点」的问题**。代价是同一块卷在 N 个 Pod 上就是 N 次独立挂载，卸载也只影响当前节点。`fsGroup` 由 kubelet 按 `fsGroupPolicy: File` 处理，[08](/posts/csi-08-stage-and-publish/) 讲过这条链路；`NodeUnpublishVolume` 则用 `CleanupMountWithForce` 加 30 秒超时强制卸载，避免僵死的 NFS 挂载卡住 Pod 的终结。

## 五、快照：两个方向都走 tar

### 5.1 归档文件放在哪

快照在 nfs 里就是一个归档文件。`volumeFromSnapshot` 把快照当成一块 `subDir` 等于快照名的卷，于是归档落在 `workingMountDir/<快照名>/<快照名>/`。文件名由 `archiveName` 决定：压缩时是 `<源卷名>.tar.gz`，否则是 `<源卷名>.tar`；源卷名取的是 PV 名（`pvc-7c1e…`），不是用户起的 VolumeSnapshot 名。

快照 ID 同样自描述，五个位置是 `server`、`share`、快照名、快照名、源卷名。**同一个快照名配不同源卷，会在同一目录里得到不同文件名的归档**——`validateSnapshot` 正是靠这一点判断幂等：目录里已经有一个不叫 `<源卷名>.tar[.gz]` 的文件，就返回 `AlreadyExists`。

### 5.2 CreateSnapshot 的打包段

`CreateSnapshot` 先挂快照目录、再挂源卷目录，然后调用打包：

```go {linenos=inline}
// pkg/nfs/controllerserver.go
	srcPath, err := getInternalVolumePath(cs.Driver.workingMountDir, srcVol)
	if err != nil {
		return nil, status.Errorf(codes.Internal, "%v", err)
	}
	dstPath := filepath.Join(snapInternalVolPath, snapshot.archiveName(cs.Driver.enableSnapshotCompression))

	klog.V(2).Infof("tar %v -> %v", srcPath, dstPath)
	limits := cs.Driver.snapshotTarLimits()
	if cs.useTarCommandForSnapshot(limits) {
		var tarArgs []string
		if cs.Driver.enableSnapshotCompression {
			tarArgs = []string{"-C", srcPath, "-czvf", dstPath, "."}
		} else {
			tarArgs = []string{"-C", srcPath, "-cvf", dstPath, "."}
		}
		if out, err := exec.Command("tar", tarArgs...).CombinedOutput(); err != nil {
			return nil, status.Errorf(codes.Internal, "failed to create archive for snapshot: %v: %v", err, string(out))
		}
	} else {
		if err := TarPack(srcPath, dstPath, cs.Driver.enableSnapshotCompression, limits); err != nil {
			return nil, status.Errorf(codes.Internal, "failed to create archive for snapshot: %v", err)
		}
	}
	// Defense-in-depth: TarPack already enforces MaxArchiveSize on the Go path
	// via its deferred size check + cleanup, and useTarCommandForSnapshot disables
	// the external tar CLI whenever any limit is set. Keep this check so that if
	// either invariant is ever relaxed, limits still gate the CLI path here.
	if err := checkArchiveSize(dstPath, limits); err != nil {
		if rmErr := os.Remove(dstPath); rmErr != nil {
			klog.Warningf("failed to remove oversized snapshot archive %s: %v", dstPath, rmErr)
		}
		return nil, status.Errorf(codes.Internal, "failed to create archive for snapshot: %v", err)
	}
```

这段代码有三条分支：

第 10–24 行按 `useTarCommandForSnapshot(limits)` 二选一：为真时调外部 `tar`，参数是 `-C srcPath -czvf dstPath .`，否则调 `TarPack`。第 29–34 行用 `checkArchiveSize` 再查一次归档大小，超限就删文件并返回 `Internal`——注释说明这是纵深防御，`TarPack` 会在返回前自己检查并清理，外部 tar 那条路径则被大小限制禁用。`size_bytes` 在这之后用 `os.Stat(dstPath)` 取，[csi 11](/posts/csi-11-snapshot-and-clone/) 的 4.2 节贴过那几行。

`useTarCommandForSnapshot` 的判断只有两步：flag 没开就返回 false；开了但任何大小限制非 0 也返回 false。**大小限制与外部 tar 互斥**，因为限制只有 Go 实现会执行。

回复里的 `CreationTime` 是 `timestamppb.Now()`，`ReadyToUse` 恒为 true。因为没有地方记录快照的创建时间，重复调用拿到的 `CreationTime` 每次都不一样——这是无状态设计在快照上的一个可观测后果。

### 5.3 TarPack 与 TarUnpack

打包函数把安全检查与归档格式写在一起：

```go {linenos=inline}
// pkg/nfs/tar.go
func TarPack(srcDirPath string, dstPath string, enableCompression bool, limits TarLimits) (err error) {
	// normalize all paths to be absolute and clean
	dstPath, err = filepath.Abs(dstPath)
	if err != nil {
		return fmt.Errorf("normalizing destination path: %w", err)
	}

	srcDirPath, err = filepath.Abs(srcDirPath)
	if err != nil {
		return fmt.Errorf("normalizing source path: %w", err)
	}

	if strings.HasPrefix(filepath.Dir(dstPath), srcDirPath) {
		return fmt.Errorf("destination file %s cannot be under source directory %s", dstPath, srcDirPath)
	}

	// Reject pre-existing symlinks at the destination path before creating
	// the archive. Without this check os.Create follows the symlink and
	// overwrites its target — an attacker who can write to the snapshot
	// directory could pre-plant a symlink and redirect the archive write to
	// an arbitrary path.
	if fi, lErr := os.Lstat(dstPath); lErr == nil && fi.Mode()&fs.ModeSymlink != 0 {
		return fmt.Errorf("%w: destination %s is a symlink", ErrArchiveInvalidType, dstPath)
	}

	tarFile, err := os.Create(dstPath)
	if err != nil {
		return fmt.Errorf("creating destination file: %w", err)
// ...
	var tarDst io.Writer = tarFile
	if limits.MaxArchiveSize > 0 {
		tarDst = &limitedWriter{w: tarFile, limit: limits.MaxArchiveSize}
	}
	if enableCompression {
		gzipWriter := gzip.NewWriter(tarDst)
		defer func() {
			err = errors.Join(err, closeAndWrapErr(gzipWriter, "closing gzip writer"))
		}()
		tarDst = gzipWriter
	}

	tarWriter := tar.NewWriter(tarDst)
	defer func() {
		err = errors.Join(err, closeAndWrapErr(tarWriter, "closing tar writer"))
	}()

	state := &tarPackState{limits: limits}
	// recursively visit every file and write it
	if err = filepath.Walk(
		srcDirPath,
		func(srcSubPath string, fileInfo fs.FileInfo, walkErr error) error {
			return tarVisitFileToPack(tarWriter, srcDirPath, srcSubPath, fileInfo, walkErr, state)
		},
	); err != nil {
		return fmt.Errorf("walking source directory: %w", err)
	}

	return nil
}
```

分四点：

1. 第 4–12 行把源、目标都转成绝对路径，第 14–16 行拒绝「归档文件落在源目录里」——否则 `filepath.Walk` 会把正在写的 tar 文件自己也打进包里；
2. 第 23–25 行拒绝目标路径上预先存在的符号链接。注释说明原因：`os.Create` 会跟随链接，能写共享的人可以预先放一个链接，把归档写到别处；
3. 第 31–41 行按 `enableSnapshotCompression` 决定是否套一层 gzip，`MaxArchiveSize` 非 0 时再包一层 `limitedWriter`，写到上限就返回 `ErrArchiveTooLarge`；
4. 第 48–57 行逐个文件调 `tarVisitFileToPack`，条目名取相对源目录的路径，根目录因此是 `.`。

`tarVisitFileToPack` 只打包三种条目：目录、符号链接、普通文件，遇到 FIFO 或设备直接报错——**打包端拒绝的东西，解包端不会遇到**。它同时执行 `MaxFiles` 与 `MaxFileSize` 两个上限。

解包函数 `TarUnpack` 更长，其中大半是防护而不是功能：

1. `tar_unix.go` 的 `openArchiveForRead` 用 `O_NOFOLLOW|O_NONBLOCK` 打开归档，符号链接得到 `ELOOP`，FIFO 得到 `ENXIO`，而不是永久阻塞；
2. 每个条目名先过 `filepath.IsLocal` 与 `hasTraversalComponent`，再 `filepath.Join`；
3. 对解析后的父目录做 `EvalSymlinks` 再判断是否还在目标目录内，挡住「先放一个指向外面的链接、再往里写文件」；
4. 目录的 mtime 统一在最后恢复，且按路径深度倒序，否则恢复父目录会被随后的子目录操作改掉。

这些检查的动机在 `checkArchiveFile` 的注释里写得很直白：归档文件躺在 NFS 共享上，任何能写这块共享的人，都能在 `TarPack` 结束之后、`TarUnpack` 开始之前把它换掉。

## 六、删除与扩容

### 6.1 DeleteVolume 复用同一套路径函数

上一节的 `CreateSnapshot` 挂两次共享，`DeleteVolume` 也挂一次。它的结构和 `CreateVolume` 对称：`getNfsVolFromID` 还原 → `TryAcquire` → 非 `retain` 时 `internalMount` → `getInternalVolumePath` 算目录 → `os.RemoveAll` 或 `os.Rename` 归档 → `volDeletionCache.Set`。三种 `onDelete` 取值、`archive` 的改名规则与幂等依据，[12](/posts/csi-12-teardown/) 已讲过，这里补三处与路径和挂载有关的细节：

1. `DeleteVolume` 没有 `volumeContext`，挂载选项只能来自 provisioner secret 的 `mountOptions` 键（`getVolumeCapabilityFromSecret`）。1.2 那份清单里被注释掉的 `csi.storage.k8s.io/provisioner-secret-*` 就是为这一处准备的——不加它，删除时的内部挂载会落到默认选项，可能挂成另一个 NFS 版本；
2. `archive` 分支的 `os.Rename` 在同一共享内完成，目录多大都是瞬间；但如果 `archived-<subDir>` 已经存在且非空，重命名会失败，只有打开 `--remove-archived-volume-path` 才会先 `os.RemoveAll` 清掉旧归档；
3. 改名之后还有 `waitForPathNotExistWithTimeout(internalVolumePath, time.Minute)`，等旧路径从 NFS 客户端的视图里消失，最多一分钟。

**这三个策略都不搬动文件内容**：删除、归档、保留分别对应 `RemoveAll`、`Rename`、什么都不做。

### 6.2 扩容是一个空实现

删除之后看扩容。`allowVolumeExpansion: true` 让 PVC 可以被改大，`external-resizer` 随即调 `ControllerExpandVolume`：

```go {linenos=inline}
// pkg/nfs/controllerserver.go
func (cs *ControllerServer) ControllerExpandVolume(_ context.Context, req *csi.ControllerExpandVolumeRequest) (*csi.ControllerExpandVolumeResponse, error) {
	if len(req.GetVolumeId()) == 0 {
		return nil, status.Error(codes.InvalidArgument, "Volume ID missing in request")
	}

	if req.GetCapacityRange() == nil {
		return nil, status.Error(codes.InvalidArgument, "Capacity Range missing in request")
	}

	volSizeBytes := int64(req.GetCapacityRange().GetRequiredBytes())
	klog.V(2).Infof("ControllerExpandVolume(%s) successfully, currentQuota: %d bytes", req.VolumeId, volSizeBytes)

	return &csi.ControllerExpandVolumeResponse{CapacityBytes: req.GetCapacityRange().GetRequiredBytes()}, nil
}
```

函数只做三件事：第 3–9 行校验 `volumeId` 与 `capacity_range`，第 11–15 行把请求的字节数原样返回，打一行 "successfully" 的日志。共享上没有任何变化。

`NodeExpansionRequired` 没有设置，默认 false，所以 kubelet 不会调 `NodeExpandVolume`——它本来就返回 `Unimplemented`。[10](/posts/csi-10-expansion/) 讲的三方接力，在这个驱动上只有第一段是真的。

原因还是容量在这个驱动里不存在：**PV 上写的 10Gi 既不限制写入，也不影响可用空间**。`NodeGetVolumeStats` 返回的是整个共享的 `StatFS` 结果（[09](/posts/csi-09-runtime/)），`nfsVolume.size` 从创建起就没被读过。PVC 改大对 nfs 而言只是让 `status.capacity` 与实际对得上，`allowVolumeExpansion: true` 的意义仅此而已。

## 七、与 hostpath 对照

读到这里，两份驱动的差别可以收在一张表里：

| 维度 | hostpath | nfs |
| --- | --- | --- |
| 状态来源 | `--statedir` 下的 `state.json` | 卷 ID，加上 NFS 服务端上的目录 |
| 卷 ID | 随机 UUID | `server#share#subdir#uuid#onDelete` |
| 重启后 | 读回 `state.json`，丢失即失忆 | 重新解析 ID，无需恢复 |
| 锁 | 一把全局 `hp.mutex` | 按 key 的 `VolumeLocks`，冲突返回 `Aborted` |
| NodeStage | 记录 staging 路径 | `Unimplemented` |
| 快照 | 快照 ID 是 UUID，元数据在 `state.json` | 快照 ID 自描述，产物是 tar 归档 |
| 容量 | `VolSize` 记录，扩容改它 | 无记录，扩容只改返回值 |
| 部署 | 一个 StatefulSet，带 hostPath 数据目录 | Deployment 与 DaemonSet 各一份 |
| 统计 | 本地文件系统 | `StatFS` 后缓存 10 分钟 |

每一行都能追溯到同一件事：hostpath 的卷是「一份目录 + 一条记录」，nfs 的卷只是「共享上的一个目录名」。记录带来短 ID 与本地快照，目录名带来任意节点可挂与零状态。

无状态的代价在运维里很具体：

1. 每次操作都要连服务端。`CreateVolume`、`DeleteVolume`、`CreateSnapshot` 都先 `internalMount` 挂一次共享根；服务端不可达时，三个 RPC 都会先卡满 110 秒的挂载超时，再返回 `Internal`；
2. 删除依赖服务端可用。挂不上就删不掉，PV 的 finalizer 摘不掉，PV 卡在 `Terminating`（[12](/posts/csi-12-teardown/) 里的六种情况之一）；
3. 卷 ID 写死了 `server` 与 `share`。迁移 NFS 服务端等于重建所有卷，`volumeHandle` 一旦返回就不能改；
4. 目录就是事实。有人在共享上手工删掉子目录，驱动下次只会看到一个不存在的卷：`DeleteVolume` 返回成功，`NodePublish` 的挂载直接失败，而驱动没有任何办法修复。

**无状态省掉的是「驱动记不记得」，不是「后端存不存在」**：所有代价都来自每一次都要去问后端。

## 结语

两篇驱动读下来，[14](/posts/csi-14-sanity-and-checklist/) 的七条约定在两份实现里各有侧重。nfs 把 3.5 节（volume ID 自描述）用到了极致：每个方法都是「解析 ID → 干活 → 返回」，没有一步依赖上一次调用的记忆，连幂等也是这个结构的副产品——重复调用只是把同样的事再做一遍。hostpath 把 3.7 节（重启恢复）压缩成「读一个文件」，代价是那份文件必须与业务数据同等备份。

两者的错误码也印证了 3.2 节：nfs 在锁冲突时给 `Aborted`、参数不对时给 `InvalidArgument`，sidecar 据此决定重试还是放弃；hostpath 在 stage 顺序颠倒时给 `Internal`，kubelet 因此保留现场等下一轮。约定不会限制设计，它只要求把代价放在明处——有状态就要备份状态，无状态就要接受每次多一次网络往返。

两份驱动还有一个共同的空白：真实块存储的 attach 和 NodeStage。hostpath 的 attach 交给 trivialHandler 空转，NodeStage 只记录路径；nfs 两步都没有。[下一篇](/posts/csi-driver-ebs-source/)换一份云盘驱动 aws-ebs-csi-driver，看 `ControllerPublishVolume` 怎样真正调云 API 把盘接到实例上，`NodeStageVolume` 怎样在节点上找到设备、格式化、挂到全局目录。
