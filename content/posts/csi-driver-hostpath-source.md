---
title: 'csi 15 通读 csi-driver-host-path：一个参考驱动怎么把 CSI 接口写完'
date: 2026-11-29T02:30:00+08:00
draft: false
tags: ["kubernetes", "csi", "存储", "hostpath", "源码解读", "驱动开发"]
categories: ["存储"]
series: ["csi"]
author: "LinPr"
description: "前十四篇都停在调用方一侧，这一篇跨到被调用方，把 csi-driver-host-path 这个参考实现从 main 函数读到最后一个 RPC：main.go 的开关怎么决定能力、hostPath 结构体与 gRPC 服务注册、state.json 的整份落盘与重启恢复、Identity 的三个方法、Controller 的建卷删卷附着快照扩容、Node 的记账与 bind mount、fsGroup 为什么由 kubelet 来做。最后把文件按必须改、可以照抄、应该删掉分成三类，指出写自己的驱动时先动哪三处。"
---

前十四篇的视角都在调用方：external-provisioner 拼 `CreateVolumeRequest`，external-attacher 建 `VolumeAttachment`，kubelet 把两级挂载落到磁盘上。每一次都停在驱动 socket 的前面。这一篇跨过去，站到被调用的一侧，把 `csi-driver-host-path` 从 `main` 函数读到最后一个 RPC。

选它有两个理由。**它是 SIG Storage 的参考实现，功能覆盖面比任何真实驱动都全**：三个 service 之外还有 group snapshot、snapshot metadata、容量模拟和卷健康；而实现刻意做得笨——卷是状态目录下的一个子目录，块卷是 `fallocate` 出来的文件加一个 loop 设备，快照是 `tar czf`，全部元数据存在一份 `state.json` 里。功能全、实现笨，正好当模板读：不用理解任何厂商的存储语义，就能看清每个 RPC 的职责边界。

读的顺序是进程启动、驱动对象、状态、三个 service，最后把文件按「必须改 / 可以照抄 / 应该删掉」列成一张表。前面几篇已经贴过 hostpath 的一些代码片段，本篇尽量挑没出现过的段落，重复的部分用链接指回去。

## 一、进程入口：开关决定这个驱动能做什么

[csi 01](/posts/csi-01-spec-and-shape/) 把 CSI 的能力分成 plugin、controller、node 三层，说清了每一层被哪个组件读取。本节顺着这个划分往下走一层：hostpath 的三层能力全部来自命令行开关，而这些开关在 `main` 里就直接绑到了配置字段上。

### 1.1 flag 绑到 Config 字段

`main` 的第一件事是构造 `hostpath.Config`，随后每个开关用 `flag.XxxVar` 绑到它的字段：

```go {linenos=inline}
// cmd/hostpathplugin/main.go
	flag.StringVar(&cfg.Endpoint, "endpoint", "unix:///tmp/csi.sock", "CSI endpoint")
	flag.StringVar(&cfg.DriverName, "drivername", "hostpath.csi.k8s.io", "name of the driver")
	flag.StringVar(&cfg.StateDir, "statedir", "/csi-data-dir", "directory for storing state information across driver restarts, volumes and snapshots")
	flag.StringVar(&cfg.NodeID, "nodeid", "", "node id")
	flag.BoolVar(&cfg.Ephemeral, "ephemeral", false, "publish volumes in ephemeral mode even if kubelet did not ask for it (only needed for Kubernetes 1.15)")
	flag.Int64Var(&cfg.MaxVolumesPerNode, "maxvolumespernode", 0, "limit of volumes per node")
	flag.Var(&cfg.Capacity, "capacity", "Simulate storage capacity. The parameter is <kind>=<quantity> where <kind> is the value of a 'kind' storage class parameter and <quantity> is the total amount of bytes for that kind. The flag may be used multiple times to configure different kinds.")
	flag.BoolVar(&cfg.EnableAttach, "enable-attach", false, "Enables RPC_PUBLISH_UNPUBLISH_VOLUME capability.")
	flag.BoolVar(&cfg.CheckVolumeLifecycle, "check-volume-lifecycle", false, "Can be used to turn some violations of the volume lifecycle into warnings instead of failing the incorrect gRPC call. Disabled by default because of https://github.com/kubernetes/kubernetes/issues/101911.")
	flag.Int64Var(&cfg.MaxVolumeSize, "max-volume-size", 1024*1024*1024*1024, "maximum size of volumes in bytes (inclusive)")
	flag.BoolVar(&cfg.EnableTopology, "enable-topology", true, "Enables PluginCapability_Service_VOLUME_ACCESSIBILITY_CONSTRAINTS capability.")
	// ...
	flag.BoolVar(&cfg.DisableNodeExpansion, "disable-node-expansion", false, "Disables Node volume expansion capability.")
	flag.Int64Var(&cfg.MaxVolumeExpansionSizeNode, "max-volume-size-node", 0, "Maximum allowed size of volume when expanded on the node. Defaults to same size as max-volume-size.")
	// ...
	if cfg.MaxVolumeExpansionSizeNode == 0 {
		cfg.MaxVolumeExpansionSizeNode = cfg.MaxVolumeSize
	}
	// ...
	driver, err := hostpath.NewHostPathDriver(cfg)
	if err != nil {
		fmt.Printf("Failed to initialize driver: %s", err.Error())
		os.Exit(1)
	}
```

1. 第 2–5 行是四项基础配置：socket 路径、驱动名、状态目录、节点名。`--nodeid` 默认空串，必须显式给，否则构造失败（2.2 节）。
2. 第 8 行用 `flag.Var` 而不是 `flag.StringVar`，说明 `--capacity` 是一个自定义 `flag.Value`，允许重复出现（1.2 节）。
3. 第 9–12 行是四个开关，默认值分别是 false、false、1TiB、true，其中只有 `--max-volume-size` 是数值型。
4. 第 14–15 行两个扩容开关方向相反：`--disable-node-expansion` 默认 false（允许节点扩容），`--max-volume-size-node` 默认 0 表示「没配」。
5. 第 17–19 行把「没配」翻译成具体值：节点侧上限直接继承 `MaxVolumeSize`。
6. 第 21–25 行构造驱动，失败打印一行后 `os.Exit(1)`；成功则交给后面的 `Run` 去等信号。

`--v` 不在这段里，它由 `klog.InitFlags(nil)` 注册；部署清单给的是 `--v=5`，所以默认就能看到每次 RPC 的参数（2.3 节）。版本号也不是开关，`release-tools/build.make` 用 `-ldflags '-X main.version=$(REV)'` 写进包级变量，再塞进 `Config.VendorVersion`——`--version` 打印的和 `GetPluginInfo` 返回的是同一个值。

### 1.2 只有容量需要自定义解析

[csi 05](/posts/csi-05-provisioning/) 讲过 `CreateVolumeRequest` 里的参数怎么从 StorageClass 传下来。驱动要消费其中的 `kind`，就得有能力按 kind 记账，`Capacity` 这个类型就是为此存在：

```go {linenos=inline}
// pkg/hostpath/flag.go
// Set is an implementation of flag.Value.Set.
func (c *Capacity) Set(arg string) error {
	parts := strings.SplitN(arg, "=", 2)
	if len(parts) != 2 {
		return errors.New("must be of format <type>=<size>")
	}
	quantity, err := resource.ParseQuantity(parts[1])
	if err != nil {
		return err
	}

	// We overwrite any previous value.
	if *c == nil {
		*c = Capacity{}
	}
	(*c)[parts[0]] = quantity
	return nil
}
```

1. 第 4–7 行按第一个 `=` 把参数切成两半，缺一半直接报错；
2. 第 8–11 行交给 `resource.ParseQuantity`，`10Gi`、`1T`、`500M` 都合法，与 PV 上的容量用同一套解析；
3. 第 13–17 行把自己当 map 写一条 `<kind> → 数量`，同一个 kind 写两次是覆盖而不是累加。

`flag` 允许同一个开关出现多次，每次调用一次 `Set`，`Capacity` 因此长成一张表。后面 `createVolume` 里的 `sumVolumeSizes(kind)` 是这张表的用量侧，`GetCapacity` 算出的余量也来自它。

### 1.3 七个开关各自改变什么

开关数量比想象的多，但**每一个最终只影响三类地方：能力表的返回值、RPC 开头的判断，以及少数直接读 `Config` 的地方与监听地址的初始化**——`--max-volume-size`、`--capacity` 在 `createVolume` 里读，`--nodeid` 在 `NodeGetInfo` 里读，`--endpoint` 决定监听地址。表 1 列出常被问到的那几个：

| 开关 | 默认 | 改变的行为 | 读它的位置 |
| --- | --- | --- | --- |
| `--enable-attach` | `false` | 控制器能力表追加 `PUBLISH_UNPUBLISH_VOLUME`；`ControllerPublishVolume`/`ControllerUnpublishVolume` 不再返回 `Unimplemented`；`NodeStageVolume` 开始要求先附着 | `controllerserver.go`、`nodeserver.go` |
| `--check-volume-lifecycle` | `false` | 删除、反附着时发现卷仍被使用，从打 Warning 改成返回 `Internal` | `controllerserver.go` |
| `--disable-node-expansion` | `false` | 节点能力表去掉 `EXPAND_VOLUME`；`ControllerExpandVolume` 返回 `NodeExpansionRequired: false` | `nodeserver.go`、`controllerserver.go` |
| `--max-volume-size` | `1TiB` | `createVolume` 与 `ControllerExpandVolume` 的上限，超出返回 `OutOfRange`；`GetCapacity` 的默认可用量 | `hostpath.go`、`controllerserver.go` |
| `--capacity` | 空 | 打开按 kind 的容量模拟，`parameters["kind"]` 才有意义 | `hostpath.go`、`flag.go` |
| `--nodeid` | 必填 | `NodeGetInfo` 的 `NodeId`、拓扑段的取值、`ControllerPublishVolume` 比对的目标节点 | `nodeserver.go`、`controllerserver.go` |
| `--endpoint` | `unix:///tmp/csi.sock` | gRPC 监听地址；部署清单里被覆盖成 `unix:///csi/csi.sock` | `server.go` |

第 1 行的组合值得留意：`--enable-attach` 默认关闭，但两个 RPC 依然有实现，只是开头就返回 `Unimplemented`。**能力表说不支持、方法却存在**，原因是默认部署里 attacher 走的是 trivial handler（[csi 06](/posts/csi-06-binding-and-attach/)），驱动这一侧根本不会被调到；只有打开开关，这两个方法才会去改 `state.json` 里的 `Attached`。

开关全部集中在 `main` 的二十几行里，读到这里，这个实例「能做什么」已经确定。接下来看这些值装进什么对象，对象又怎样变成五个 gRPC service。

## 二、驱动对象与 gRPC 注册

### 2.1 一个结构体嵌入五个默认实现

[csi 01](/posts/csi-01-spec-and-shape/) 说过 Identity 要在 controller 端和 node 端各实现一份。hostpath 的做法更省事：两端跑在同一个进程里，一套代码同时实现五个 service。这个选择的痕迹就是一个结构体：

```go {linenos=inline}
// pkg/hostpath/hostpath.go
type hostPath struct {
	csi.UnimplementedIdentityServer
	csi.UnimplementedControllerServer
	csi.UnimplementedNodeServer
	csi.UnimplementedGroupControllerServer
	csi.UnimplementedSnapshotMetadataServer
	config Config

	// gRPC calls involving any of the fields below must be serialized
	// by locking this mutex before starting. Internal helper
	// functions assume that the mutex has been locked.
	mutex sync.Mutex
	state state.State
}
```

1. 第 3–7 行嵌入五个 `csi.Unimplemented*Server`，它们是 protoc 生成的空实现，每个方法返回 `codes.Unimplemented`。嵌入之后 `hostPath` 自动满足五个接口，只需覆盖真正实现的方法。
2. 第 8 行 `config` 是从 `main` 拷进来的那份值。
3. 第 10–13 行是全文件最重要的约定：**凡是读写 `state` 的 RPC 都要先拿这把 `mutex`，helper 函数假定锁已经在手**。
4. 第 14 行 `state` 声明成接口 `state.State`，持久化实现可以替换。

嵌入默认实现的代价是「漏实现不会被编译器发现」：升级 CSI spec 后新增的方法不写也能编译通过，运行时由嵌入的版本返回 `Unimplemented`。**对驱动作者，这意味着 spec 升级不会在编译期提醒你补方法，只会让新的调用方拿到一个错误码**。

### 2.2 NewHostPathDriver：三处校验、一次恢复

结构体的构造只有三十行，却决定了驱动启动时的全部失败模式：

```go {linenos=inline}
// pkg/hostpath/hostpath.go
func NewHostPathDriver(cfg Config) (*hostPath, error) {
	if cfg.DriverName == "" {
		return nil, errors.New("no driver name provided")
	}

	if cfg.NodeID == "" {
		return nil, errors.New("no node id provided")
	}

	if cfg.Endpoint == "" {
		return nil, errors.New("no driver endpoint provided")
	}

	if err := os.MkdirAll(cfg.StateDir, 0750); err != nil {
		return nil, fmt.Errorf("failed to create dataRoot: %v", err)
	}

	klog.Infof("Driver: %v ", cfg.DriverName)
	klog.Infof("Version: %s", cfg.VendorVersion)

	s, err := state.New(path.Join(cfg.StateDir, "state.json"))
	if err != nil {
		return nil, err
	}
	hp := &hostPath{
		config: cfg,
		state:  s,
	}
	return hp, nil
}
```

1. 第 3–13 行三个必填项，任何一个为空都返回普通 `error` 而不是 gRPC 错误——这时服务还没起来，没有调用方在等回复。
2. 第 15–17 行按 0750 建状态目录，已存在不报错；报错文案里的 `dataRoot` 是旧名字，按这句话搜日志仍然能命中。
3. 第 22–25 行把 `state.json` 的完整路径交给 `state.New`，它内部立刻读回旧状态（第三节）。
4. 第 26–30 行组装结构体。

`NodeID` 必填的原因在表 1 里：它既是 `NodeGetInfo` 的返回值，也是拓扑段的取值，还是 `ControllerPublishVolume` 比对的目标。部署清单从 `fieldRef: spec.nodeName` 取它，所以驱动 Pod 换到另一个节点之后，`state.json` 里旧记录的 `NodeID` 仍停在旧值上。

### 2.3 一个 grpc.Server，五个注册点

对象建好之后，`Run` 把它交给 gRPC。这里没有用任何框架，`nonBlockingGRPCServer` 只是给 `grpc.Server` 包了一层：

```go {linenos=inline}
// pkg/hostpath/server.go
func (s *nonBlockingGRPCServer) serve(ep string, ids csi.IdentityServer, cs csi.ControllerServer, ns csi.NodeServer, gcs csi.GroupControllerServer, sms csi.SnapshotMetadataServer) {
	listener, cleanup, err := endpoint.Listen(ep)
	if err != nil {
		klog.Fatalf("Failed to listen: %v", err)
	}

	opts := []grpc.ServerOption{
		grpc.UnaryInterceptor(logGRPC),
	}
	server := grpc.NewServer(opts...)
	s.server = server
	s.cleanup = cleanup

	if ids != nil {
		csi.RegisterIdentityServer(server, ids)
	}
	if cs != nil {
		csi.RegisterControllerServer(server, cs)
	}
	// ...
	if gcs != nil {
		csi.RegisterGroupControllerServer(server, gcs)
	}
	if sms != nil {
		csi.RegisterSnapshotMetadataServer(server, sms)
	}

	klog.Infof("Listening for connections on address: %#v", listener.Addr())

	server.Serve(listener)
}
```

1. 第 3–6 行 `endpoint.Listen` 解析 endpoint，unix socket 会先删掉上次留下的文件再 `net.Listen`，并返回一个 `cleanup` 负责退出时删除；
2. 第 8–10 行只装一个 unary 拦截器 `logGRPC`，所有 RPC 走同一条日志路径；
3. 第 15–27 行按参数是否为 `nil` 决定注册哪些 service，`Run` 里 `EnableSnapshotMetadata` 为假时传进去的就是 `nil`；
4. 第 31 行 `Serve` 阻塞，`Start` 用 goroutine 包一层，所以 `Run` 能继续等信号。

`Stop` 先 `GracefulStop` 再调 `cleanup`。**驱动退出时只删 socket，不动状态目录**：卷目录、快照文件和 `state.json` 都留在盘上，下次启动原样读回。这条规则是后面所有幂等行为的前提。

日志拦截器有两个取值决定排障时能看到什么：`/csi.v1.Identity/Probe` 降到 `V(5)`，因为 livenessprobe 每两秒调一次；其余方法在 `V(3)`。请求与响应在 `V(5)` 下经 `protosanitizer.StripSecrets` 打印，secret 字段被替换成占位符，错误则无条件记录。

五个 service 注册在同一个 socket 上，共享同一份 `state`。下一节看这份状态为什么能用一把锁保护、又怎样在重启后恢复。

## 三、状态：一份 JSON 打天下

### 3.1 Volume 与 Snapshot

`Controller` 与 `Node` 两个 service 的每个 RPC 都绕不开 `hp.state`。这个接口背后的类型是 `state.Volume`，它同时承担三类信息：卷的身份、卷的容量、卷在集群里的位置。

```go {linenos=inline}
// pkg/state/state.go
type Volume struct {
	VolName        string
	VolID          string
	VolSize        int64
	VolPath        string
	VolAccessType  AccessType
	ParentVolID    string
	ParentSnapID   string
	Ephemeral      bool
	NodeID         string
	Kind           string
	ReadOnlyAttach bool
	Attached       bool
	// Staged contains the staging target path at which the volume
	// was staged. A set of paths is used for consistency
	// with Published.
	Staged Strings
	// Published contains the target paths where the volume
	// was published.
	Published Strings
}
```

1. 第 3–4 行两个索引：`VolID` 是 UUID，`VolName` 是请求里的 `name`，所以既能按 ID 查也能按名字查重；
2. 第 5 行 `VolSize` 是扩容唯一会改的字段；
3. 第 8–9 行 `ParentVolID`、`ParentSnapID` 记录克隆与恢复的来源，`CreateVolume` 重放时用来比对内容来源；
4. 第 13–14 行是控制器侧的附着记录，只在 `--enable-attach` 打开时有意义；
5. 第 18、21 行 `Staged`、`Published` 的类型是 `state.Strings`——一个有序字符串集合（`pkg/state/strings.go`），只有 `Add`、`Has`、`Remove`、`Empty` 四个方法。用集合而不是单值，是因为同一块卷可以在一个节点上 publish 到多个 target。

字段的写入者分布得很均匀，表 2 按「谁写、什么时候清」列了一遍：

| 字段 | 谁写 | 什么时候清 |
| --- | --- | --- |
| `VolName`、`VolID`、`VolPath`、`Kind` | `createVolume` | `deleteVolume` 删整条记录 |
| `VolSize` | `createVolume`、`ControllerExpandVolume` | 不单独清 |
| `ParentVolID`、`ParentSnapID` | `CreateVolume` 的克隆与恢复分支 | 随卷删 |
| `Attached`、`ReadOnlyAttach` | `ControllerPublishVolume`、`ControllerUnpublishVolume` | 随卷删 |
| `Staged` | `NodeStageVolume` 加，`NodeUnstageVolume` 删 | 随卷删 |
| `Published` | `NodePublishVolume` 加，`NodeUnpublishVolume` 删 | 随卷删 |

`Snapshot` 是同一套思路的缩减版：`Id` 是 UUID，`Path` 是 `.snap` 文件，`SizeBytes` 取源卷的 `VolSize`，`ReadyToUse` 固定为 true（[csi 11](/posts/csi-11-snapshot-and-clone/)）。两者都没有「逻辑删除」标记，删就是真的删。

### 3.2 整份落盘与那把全局锁

字段清楚之后，下一个问题是它们存在哪里。`state` 包对外只有 `State` 接口：读方法返回副本，写方法内部落盘。

1. `GetVolumeByID` 与 `GetVolumeByName` 遍历切片，返回值类型 `Volume`，不是指针；
2. `GetVolumes` 用 `make` 加 `copy` 返回一份拷贝，调用方改它不影响内部状态；
3. `UpdateVolume` 按 `VolID` 找，命中就替换、没命中就追加，两条路都以 `dump()` 结尾；
4. `dump()` 把整个 `resources` 编码成 JSON 后 `os.WriteFile` 写回同一个路径，权限 0600。

于是所有 RPC 都长成同一个形状：读出卷 → 改字段 → `UpdateVolume` 写回。**落盘的永远是一份完整快照，没有增量、没有 WAL**，一次 RPC 要么写成功要么整个失败，不会留下半条记录。代价是每次改动重写整个文件——hostpath 只有几十块卷，这个代价可以忽略，真实驱动不会这么做。

这也解释了锁为什么在 `hostPath` 而不在 `state`：`state` 不持锁，它假设调用方已经串行化。一把 `sync.Mutex`、单进程、单节点，是最省事的做法，代码注释里也写明「生产级驱动会用更细的锁」。粒度带来的后果是所有 RPC 串行执行，`NodeGetVolumeStats` 这种只读调用也会被 `CreateSnapshot` 挡住——对参考实现无所谓，对真实驱动就是延迟问题。

### 3.3 重启之后从文件恢复

把上面的机制放进一个具体对象里看。demo 里的 `data-pg-0` 在 [csi 10](/posts/csi-10-expansion/) 扩容之后是 10Gi，处在挂载状态，`/csi-data-dir/state.json` 的内容是这样（为了可读做了缩进，实际文件是一行）：

```text {linenos=inline}
# /csi-data-dir/state.json
{"Volumes":[{"VolName":"data-pg-0","VolID":"2b8f6f4e-9d3c-11f0-9a1e-3a7c5d2e1b40",
"VolSize":10737418240,"VolPath":"/csi-data-dir/2b8f6f4e-9d3c-11f0-9a1e-3a7c5d2e1b40",
"VolAccessType":0,"ParentVolID":"","ParentSnapID":"","Ephemeral":false,"NodeID":"node-1",
"Kind":"","ReadOnlyAttach":false,"Attached":false,
"Staged":["/var/lib/kubelet/plugins/kubernetes.io/csi/hostpath.csi.k8s.io/e24ff496.../globalmount"],
"Published":["/var/lib/kubelet/pods/a3f6d2c8-1b4e-4f7a-9c05-6d8e2b1f4a77/volumes/kubernetes.io~csi/pvc-7c1e2b3a-5d4f-4e8a-9b6c-2f1d0e9a8b7c/mount"]}],
"Snapshots":[],"GroupSnapshots":null}
```

1. 键名就是 Go 字段名，`json.Marshal(&s.resources)` 没有 tag，大小写与结构体完全一致；
2. `VolAccessType` 是 `int`，`MountAccess` 为 0、`BlockAccess` 为 1；
3. `Staged`、`Published` 是数组，`Attached` 为 false 是因为默认部署没有开 `--enable-attach`。

驱动重启之后，四件事决定状态与磁盘是否还对得上：

1. `state.New` 调 `restore()` 读回文件，`Volumes` 里恢复出这条记录，`Snapshots` 为空；
2. kubelet 重启后重放 `NodeStageVolume`，`vol.Staged.Has(path)` 命中，直接返回成功，不会再加一条；
3. `NodePublishVolume` 进入 mount 分支，`mount.IsNotMountPoint` 发现 target 已经挂着，提前返回，`Published` 保持不变；
4. 之后任何一次 `DeleteVolume` 都能按 ID 找到卷、删目录、删记录。

第 2、3 条说明幂等有两个层次：**驱动状态的幂等靠 `Staged`、`Published` 两个集合，挂载的幂等靠内核的 mount 表**。两者互相独立，所以驱动重启与 kubelet 重启可以分开处理（[csi 08](/posts/csi-08-stage-and-publish/)）。

反过来，如果只删了 `state.json` 而没删卷目录，驱动就认不出那块卷：`DeleteVolume` 返回成功，数据留在 `/csi-data-dir/<volID>` 下变成孤儿。这是「状态放本地文件」的驱动共同的坑——状态目录与数据目录必须一起备份、一起迁移。

`state` 由 Controller、Node 与 GroupController 三个 service 读写；接下来的三节先看完全不碰它的 Identity，再看 Controller 和 Node。

## 四、Identity：两个常量方法，一张能力表

[csi 02](/posts/csi-02-registration/) 从 registrar 和 livenessprobe 一侧讲过注册与探活。本节只看驱动这一侧返回什么，以及那些返回值意味着什么。

### 4.1 GetPluginInfo 与 Probe

三个方法里，`GetPluginInfo` 和 `Probe` 合起来二十行：

```go {linenos=inline}
// pkg/hostpath/identityserver.go
func (hp *hostPath) GetPluginInfo(ctx context.Context, req *csi.GetPluginInfoRequest) (*csi.GetPluginInfoResponse, error) {
	klog.V(5).Infof("Using default GetPluginInfo")

	if hp.config.DriverName == "" {
		return nil, status.Error(codes.Unavailable, "Driver name not configured")
	}

	if hp.config.VendorVersion == "" {
		return nil, status.Error(codes.Unavailable, "Driver is missing version")
	}

	return &csi.GetPluginInfoResponse{
		Name:          hp.config.DriverName,
		VendorVersion: hp.config.VendorVersion,
	}, nil
}

func (hp *hostPath) Probe(ctx context.Context, req *csi.ProbeRequest) (*csi.ProbeResponse, error) {
	return &csi.ProbeResponse{}, nil
}
```

1. 第 5–11 行两个必填项，缺了返回 `codes.Unavailable` 而不是 `InvalidArgument`——这是「本实例没配好」，不是「你请求写错了」；
2. 第 13–17 行返回名字与版本，两个字段都直接来自 `Config`；
3. 第 19–21 行 `Probe` 无条件返回空响应。

**`Probe` 不检查任何东西，所以它只能发现「进程不响应」**。02 篇讲过 9898 端口那条链路：`/healthz` 由同 Pod 的 livenessprobe 容器提供，每次 HTTP 请求触发一次 `Probe`，驱动容器自己的 `livenessProbe` 打的也是 9898，靠 Pod 内共享网络命名空间接到同一个服务。后端目录变得只读、磁盘满了，`Probe` 一样返回成功，kubelet 不会重启容器。

### 4.2 GetPluginCapabilities 把开关翻译成能力

第三个方法没有贴代码，因为它只是把表 1 的开关拼成一张表：`CONTROLLER_SERVICE` 与 `GROUP_CONTROLLER_SERVICE` 固定返回，`EnableTopology` 为真时追加 `VOLUME_ACCESSIBILITY_CONSTRAINTS`，`EnableSnapshotMetadata` 为真时追加 `SNAPSHOT_METADATA_SERVICE`。

**这张表是驱动与集群之间唯一的协商渠道**：sidecar 启动时读它，决定要不要建控制器、要不要处理拓扑，没列出来的项就等于不存在。所以改能力表比在任何 RPC 里加判断都管用——前者决定请求会不会来，后者只能决定来了之后怎么回。

Identity 到此为止，两个方法是常量，一个是开关的投影。真正的逻辑在 Controller 与 Node 里。

## 五、Controller：五个 RPC 与两种记录

### 5.1 CreateVolume 的结构

[csi 05](/posts/csi-05-provisioning/) 贴过完整的 `CreateVolume` 并逐行解释。这里只看它在驱动结构里留下的三个记号：

1. 拿 `hp.mutex` 之后整个方法持锁，包括 `createVolume` 与从快照恢复数据这两段最耗时的部分；
2. 按名字查重，命中后比对大小与内容来源，一致就返回已有卷——幂等靠 `VolName` 索引，不靠 UUID；
3. 建卷交给 `createVolume`，`kind` 从 `req.GetParameters()["kind"]` 取。

### 5.2 createVolume：容量模拟与假块设备

`createVolume` 是驱动里唯一真正创建资源的地方，`CreateVolume` 与 `NodePublishVolume` 的 ephemeral 分支都调它。前半段是容量：

```go {linenos=inline}
// pkg/hostpath/hostpath.go（createVolume 前半段）
	// Check for maximum available capacity
	if cap > hp.config.MaxVolumeSize {
		return nil, status.Errorf(codes.OutOfRange, "Requested capacity %d exceeds maximum allowed %d", cap, hp.config.MaxVolumeSize)
	}
	if hp.config.Capacity.Enabled() {
		if kind == "" {
			// Pick some kind with sufficient remaining capacity.
			for k, c := range hp.config.Capacity {
				if hp.sumVolumeSizes(k)+cap <= c.Value() {
					kind = k
					break
				}
			}
		}
		if kind == "" {
			// Still nothing?!
			return nil, status.Errorf(codes.ResourceExhausted, "requested capacity %d of arbitrary storage exceeds all remaining capacity", cap)
		}
		used := hp.sumVolumeSizes(kind)
		available := hp.config.Capacity[kind]
		if used+cap > available.Value() {
			return nil, status.Errorf(codes.ResourceExhausted, "requested capacity %d exceeds remaining capacity for %q, %s out of %s already used",
				cap, kind, resource.NewQuantity(used, resource.BinarySI).String(), available.String())
		}
	} else if kind != "" {
		return nil, status.Error(codes.InvalidArgument, fmt.Sprintf("capacity tracking disabled, specifying kind %q is invalid", kind))
	}
```

1. 第 2–5 行先卡 `MaxVolumeSize`，超出返回 `OutOfRange`；
2. 第 6–19 行只在 `--capacity` 打开时生效：没指定 kind 就遍历所有 kind 找一个余量够的，一个都不够返回 `ResourceExhausted`；
3. 第 20–25 行对指定 kind 再核一次，报错文案里带上已用量与总量；
4. 第 26–28 行是反向检查：没开容量模拟却指定了 kind，返回 `InvalidArgument`。

第 9 行的 `for k, c := range` 遍历的是 map，**Go 的 map 遍历顺序是随机的，同一个请求在不同时刻可能落到不同的 kind**。参考实现里两个 kind 只是计数桶，落到哪个都无所谓；真实驱动如果按 kind 选介质，就不能这样写。

把开关和清单对起来，容量模拟是这样用的：启动参数加 `--capacity fast=10Gi`，StorageClass 里写一个同名参数：

```yaml {linenos=inline}
# StorageClass，配合 --capacity fast=10Gi 使用
apiVersion: storage.k8s.io/v1
kind: StorageClass
metadata:
  name: csi-hostpath-fast
provisioner: hostpath.csi.k8s.io
parameters:
  kind: fast
# ...
```

第 8 行的 `kind: fast` 会原样进入 `CreateVolumeRequest.parameters`，驱动拿它去查 `Capacity["fast"]`。同一个驱动配两份 StorageClass，就能演示两个容量池，这也是不接真实后端时验证 `CSIStorageCapacity` 那条链路最省事的办法。没有 `--capacity` 时第 8 行会让请求直接失败，这正是表 1 里「打开才有意义」那行的含义。

容量核完，后半段按访问类型分岔：

```go {linenos=inline}
// pkg/hostpath/hostpath.go（createVolume 后半段）
	path := hp.getVolumePath(volID)

	switch volAccessType {
	case state.MountAccess:
		err := os.MkdirAll(path, 0777)
		if err != nil {
			return nil, err
		}
	case state.BlockAccess:
		executor := utilexec.New()
		size := fmt.Sprintf("%dM", cap/mib)
		// Create a block file.
		_, err := os.Stat(path)
		if err != nil {
			if os.IsNotExist(err) {
				out, err := executor.Command("fallocate", "-l", size, path).CombinedOutput()
				if err != nil {
					return nil, fmt.Errorf("failed to create block device: %v, %v", err, string(out))
				}
			} else {
				return nil, fmt.Errorf("failed to stat block device: %v, %v", path, err)
			}
		}

		// Associate block file with the loop device.
		volPathHandler := volumepathhandler.VolumePathHandler{}
		_, err = volPathHandler.AttachFileDevice(path)
		if err != nil {
			// Remove the block file because it'll no longer be used again.
			if err2 := os.Remove(path); err2 != nil {
				klog.Errorf("failed to cleanup block file %s: %v", path, err2)
			}
			return nil, fmt.Errorf("failed to attach device %v: %v", path, err)
		}
	default:
		return nil, fmt.Errorf("unsupported access type %v", volAccessType)
	}
```

1. 第 2 行 `getVolumePath` 把卷 ID 拼到 `StateDir` 下，**路径本身就是卷**；
2. 第 5–9 行 mount 卷 `MkdirAll` 0777，权限留给 kubelet 的 fsGroup（6.2 节）；
3. 第 10–24 行 block 卷先用 `fallocate -l <N>M` 造一个文件，长度由 `cap/mib` 算出；
4. 第 26–35 行 `volumepathhandler.VolumePathHandler.AttachFileDevice` 把文件挂到 loop 设备上，失败时删掉文件，不留无人引用的残骸。

`AttachFileDevice` 来自 Kubernetes 主仓库的 `pkg/volume/util/volumepathhandler`，内部用 `losetup`——镜像里 `apk add util-linux` 加的就是它。loop 设备是 Linux 特有的，这是 hostpath 驱动只能在 Linux 节点上跑的直接原因。`NodePublishVolume` 里再用 `GetLoopDevice` 把 `/dev/loopN` 取回来 bind 到 target。

### 5.3 DeleteVolume、Publish、Unpublish：只改字段

DeleteVolume 在 [csi 12](/posts/csi-12-teardown/) 拆过。从结构上看，它和 `createVolume` 是一对：`deleteVolume` 的顺序是「摘 loop 设备 → `os.RemoveAll` 目录 → 从 state 删记录 → 清健康标记」，任一步失败都会让 RPC 返回错误、留下中间态；重试能收敛，因为 `os.RemoveAll` 对不存在的路径不报错，`DeleteVolume` 对不存在的 ID 也返回 nil。

`ControllerPublishVolume` 的后半段是这类「记账型 RPC」的样板：

```go {linenos=inline}
// pkg/hostpath/controllerserver.go（ControllerPublishVolume 后半段）
	vol, err := hp.state.GetVolumeByID(req.VolumeId)
	if err != nil {
		return nil, status.Error(codes.NotFound, err.Error())
	}

	// Check to see if the volume is already published.
	if vol.Attached {
		// Check if readonly flag is compatible with the publish request.
		if req.GetReadonly() != vol.ReadOnlyAttach {
			return nil, status.Error(codes.AlreadyExists, "Volume published but has incompatible readonly flag")
		}

		return &csi.ControllerPublishVolumeResponse{
			PublishContext: map[string]string{},
		}, nil
	}

	// Check attach limit before publishing.
	if hp.config.AttachLimit > 0 && hp.getAttachCount() >= hp.config.AttachLimit {
		return nil, status.Errorf(codes.ResourceExhausted, "Cannot attach any more volumes to this node ('%s')", hp.config.NodeID)
	}

	vol.Attached = true
	vol.ReadOnlyAttach = req.GetReadonly()
	if err := hp.state.UpdateVolume(vol); err != nil {
		return nil, err
	}

	return &csi.ControllerPublishVolumeResponse{
		PublishContext: map[string]string{},
	}, nil
}
```

1. 第 2–5 行卷不存在返回 `NotFound`，与 `DeleteVolume` 的「不存在也算成功」相反；
2. 第 8–17 行已经附着过就核对只读标志，一致返回空的 `PublishContext`；
3. 第 20–22 行 `--attach-limit` 是整节点上限，`getAttachCount` 数的是所有 `Attached` 为真的卷；
4. 第 24–32 行置 `Attached`、记下 `ReadOnlyAttach` 并落盘。

**这个 RPC 不碰任何设备**，返回的 `PublishContext` 是空 map，表示没有要传给 node 端的信息。真实驱动在这里挂后端 LUN、返回设备路径或会话信息；hostpath 只用它模拟「附着」这一层状态。反方向的 `ControllerUnpublishVolume` 把 `Attached` 置 false，卷不存在时同样返回成功。

### 5.4 快照与扩容

快照的实现在 [csi 11](/posts/csi-11-snapshot-and-clone/) 里讲过：`CreateSnapshot` 同样先拿锁、按名字查重，用 `tar czf` 或 `cp` 生成 `<statedir>/<id>.snap`。从驱动结构看它只多一个细节——快照文件与卷目录平级放，后缀是常量 `snapshotExt`（`.snap`），由 `getSnapshotPath` 拼路径。

扩容更简单：

```go {linenos=inline}
// pkg/hostpath/controllerserver.go
func (hp *hostPath) ControllerExpandVolume(ctx context.Context, req *csi.ControllerExpandVolumeRequest) (*csi.ControllerExpandVolumeResponse, error) {
	if !hp.config.EnableVolumeExpansion {
		return nil, status.Error(codes.Unimplemented, "ControllerExpandVolume is not supported")
	}

	volID := req.GetVolumeId()
	if len(volID) == 0 {
		return nil, status.Error(codes.InvalidArgument, "Volume ID missing in request")
	}

	capRange := req.GetCapacityRange()
	if capRange == nil {
		return nil, status.Error(codes.InvalidArgument, "Capacity range not provided")
	}

	capacity := int64(capRange.GetRequiredBytes())
	if capacity > hp.config.MaxVolumeSize {
		return nil, status.Errorf(codes.OutOfRange, "Requested capacity %d exceeds maximum allowed %d", capacity, hp.config.MaxVolumeSize)
	}

	// ...
	exVol, err := hp.state.GetVolumeByID(volID)
	if err != nil {
		return nil, err
	}

	if exVol.VolSize < capacity {
		exVol.VolSize = capacity
		if err := hp.state.UpdateVolume(exVol); err != nil {
			return nil, err
		}
	}

	return &csi.ControllerExpandVolumeResponse{
		CapacityBytes:         exVol.VolSize,
		NodeExpansionRequired: !hp.config.DisableNodeExpansion,
	}, nil
}
```

1. 第 3–5 行没开扩容就直接 `Unimplemented`；
2. 第 17–20 行只比 `MaxVolumeSize`；
3. 第 23–33 行把 `VolSize` 改大，请求比当前小就不动，所以重复扩容幂等；
4. 第 35–38 行返回新容量，`NodeExpansionRequired` 取 `--disable-node-expansion` 的反面。

**hostpath 的扩容就是改一个数字**：目录没变大，`NodeExpandVolume` 也不动文件系统。这是 [csi 10](/posts/csi-10-expansion/) 里「驱动只扩记录、节点侧再扩」这条分工的出处，也说明 CSI 的两个扩容 RPC 本来就允许一边真扩、一边只记账。

### 5.5 group snapshot 与 snapshot metadata

两个都是规范里较新的 service，hostpath 实现它们是为了给 sidecar 与 e2e 提供对照物。`groupcontrollerserver.go` 把「一组卷一起打快照」实现成一个循环：逐个调 `createSnapshotFromVolume`，再用 `GroupSnapshot` 记住成员，删除时校验「属于某个 group 的快照不能单独删」。`snapshotmetadata.go` 按 `state.BlockSizeBytes`（4096）逐块比较快照文件与当前卷文件，算出变化块，文件头的注释写明「仅供演示与 CI」。

两者都不在本系列的调用链上：group snapshot 的控制器是 `external-snapshotter` 的另一半，snapshot metadata 的消费方还没进 kubelet。读驱动时可以跳过这两块，但要记住它们的存在——**参考实现的功能边界由规范决定，不由 Kubernetes 是否调用决定**。

控制器侧的 RPC 全部只改 `state.json`，真正动内核的是 Node 侧。

## 六、Node：一次 bind mount 与一堆检查

### 6.1 NodeStageVolume 只记一笔

[csi 08](/posts/csi-08-stage-and-publish/) 贴过整个方法。从结构上看它只有三件事：拿锁、`GetVolumeByID`、往 `vol.Staged` 里 `Add` 路径。**它不建目录、不做挂载**，所以 `/var/lib/kubelet/plugins/kubernetes.io/csi/.../globalmount` 永远是空的。打开 `--enable-attach` 之后多一条前置检查：`Attached` 不为真时返回 `Internal`，要求先调 `ControllerPublishVolume`。

`NodeUnstageVolume` 是对称的：`Published` 非空时拒绝，否则 `Remove` 那个路径。两者都不碰磁盘，一致性完全靠 `state.json`。

### 6.2 NodePublishVolume：bind mount 与 fsGroup 的归属

Publish 有两套分支，结构完全对称：

1. mount 卷：`IsNotMountPoint` 判断后 `Mkdir` target，再 `mounter.Mount(path, targetPath, "", []string{"bind"})`，只读时追加 `ro`；
2. block 卷：`GetLoopDevice` 取出 `/dev/loopN`，`makeFile` 建一个空文件当 target，再 `Mount(loopDevice, targetPath, "", []string{"bind"})`；
3. 两条分支都先判断「已经挂着」，命中就提前返回，不做第二次挂载。

两套分支都没有 chown。原因是 fsGroup 由 kubelet 做，判断条件在 kubelet 的 `SetUpAt` 里：

```go {linenos=inline}
// pkg/volume/csi/csi_mounter.go（kubernetes 主仓库）
	if !driverSupportsCSIVolumeMountGroup && c.supportsFSGroup(fsType, mounterArgs.FsGroup, fsGroupPolicy) {
		// Driver doesn't support applying FSGroup. Kubelet must apply it instead.
		var ownershipChanger volume.VolumeOwnershipChanger
		if mounterArgs.VolumeOwnershipApplicator != nil {
			ownershipChanger = mounterArgs.VolumeOwnershipApplicator
		} else {
			ownershipChanger = volume.NewVolumeOwnership(c, dir, mounterArgs.FsGroup, mounterArgs.FSGroupChangePolicy, util.FSGroupCompleteHook(c.plugin, c.spec))
		}
		// fullPluginName helps to distinguish different driver from csi plugin
		ownershipChanger.AddProgressNotifier(c.pod, mounterArgs.Recorder)
		err = ownershipChanger.ChangePermissions()
		if err != nil {
			// At this point mount operation is successful:
			//   1. Since volume can not be used by the pod because of invalid permissions, we must return error
			//   2. Since mount is successful, we must record volume as mounted in uncertain state, so it can be
			//      cleaned up.
			return volumetypes.NewUncertainProgressError(fmt.Sprintf("applyFSGroup failed for vol %s: %v", c.volumeID, err))
		}
		klog.V(4).Info(log("mounter.SetupAt fsGroup [%d] applied successfully to %s", *mounterArgs.FsGroup, c.volumeID))
	}
```

1. 第 2 行两个前提：驱动没有声明 `VOLUME_MOUNT_GROUP` 能力，且文件系统类型与 `fsGroupPolicy` 允许改属主；
2. 第 4–9 行构造一个 ownership changer，把 target 目录、`FsGroup`、`FSGroupChangePolicy` 一起传进去；
3. 第 12 行 `ChangePermissions` 递归改属主，这是真正花时间的一步；
4. 第 13–19 行失败时返回 `UncertainProgressError`，让 kubelet 在删 Pod 时负责清理。

`hostpath` 的 `NodeGetCapabilities` 里没有 `VOLUME_MOUNT_GROUP`，所以只要 Pod 声明了 fsGroup，这段代码就会走；驱动侧因此不需要 `fsGroup` 参数，`createVolume` 把目录建成 0777 就够了。反过来说，声明了这个能力的驱动会收到 `NodePublishVolumeRequest.volume_mount_group`，自己 chown，代价是要处理递归与性能。

第 2 行里的 `fsGroupPolicy` 来自 `CSIDriver` 对象：

```yaml {linenos=inline}
# deploy/kubernetes-1.35/hostpath/csi-hostpath-driverinfo.yaml
apiVersion: storage.k8s.io/v1
kind: CSIDriver
metadata:
  name: hostpath.csi.k8s.io
spec:
  # Supports persistent and ephemeral inline volumes.
  volumeLifecycleModes:
  - Persistent
  - Ephemeral
  # ...
  podInfoOnMount: true
  # Kubernetes may use fsGroup to change permissions and ownership 
  # of the volume to match user requested fsGroup in the pod's SecurityPolicy
  fsGroupPolicy: File
```

第 15 行的 `fsGroupPolicy: File` 意思是「文件系统类型的卷可以按 fsGroup 改属主」；换成 `None`，上面那段 kubelet 代码直接跳过，Pod 里的进程只能靠自己把权限写对。第 8–10 行的 `volumeLifecycleModes` 同时列了 `Persistent` 与 `Ephemeral`，所以同一个驱动既能挂 PVC 也能挂 inline 卷（6.3 节）。

### 6.3 ephemeral 卷：在 publish 里建卷

ephemeral 卷没有 PV，也没有 `CreateVolume` 调用，卷由驱动在第一次 `NodePublishVolume` 时现造：

```go {linenos=inline}
// pkg/hostpath/nodeserver.go
	ephemeralVolume := req.GetVolumeContext()["csi.storage.k8s.io/ephemeral"] == "true" ||
		req.GetVolumeContext()["csi.storage.k8s.io/ephemeral"] == "" && hp.config.Ephemeral // Kubernetes 1.15 doesn't have csi.storage.k8s.io/ephemeral.

	// ...
	// if ephemeral is specified, create volume here to avoid errors
	if ephemeralVolume {
		volID := req.GetVolumeId()
		volName := fmt.Sprintf("ephemeral-%s", volID)
		if _, err := hp.state.GetVolumeByName(volName); err != nil {
			// Volume doesn't exist, create it
			kind := req.GetVolumeContext()[storageKind]
			// Configurable size would be nice. For now we use a small, fixed volume size of 100Mi.
			volSize := int64(100 * 1024 * 1024)
			vol, err := hp.createVolume(req.GetVolumeId(), volName, volSize, state.MountAccess, ephemeralVolume, kind)
			if err != nil && !os.IsExist(err) {
				klog.Error("ephemeral mode failed to create volume: ", err)
				return nil, err
			}
			klog.V(4).Infof("ephemeral mode: created volume: %s", vol.VolPath)
		}
	}
```

1. 第 2–3 行判定：`VolumeContext` 里 `csi.storage.k8s.io/ephemeral` 为 `"true"`；这个键为空且 `--ephemeral` 打开时也算，那是 1.15 的兼容路径；
2. 第 7–22 行按名字 `ephemeral-<volID>` 查一次，不存在才建，大小固定 100Mi，访问类型固定 mount；
3. 第 16 行连 `os.IsExist` 也放过，说明并发重放时允许「目录已经在了」；
4. `NodeUnpublishVolume` 对 `Ephemeral` 为真的卷直接调 `deleteVolume`，卷的生命周期与 Pod 绑定。

**Persistent 卷的创建发生在控制器，ephemeral 卷的创建发生在节点，而且只在 publish 时**。两者的记录都写进同一份 `state.json`，区别只在谁先动手；这也是为什么这段代码要先 `GetVolumeByName` 查一次——重复的 publish 不能再建一遍。

### 6.4 stats 与健康

`NodeGetVolumeStats` 在 [csi 09](/posts/csi-09-runtime/) 里贴过，驱动这一侧只有三步：校验卷存在、`os.Stat(volumePath)`、调 `getPVStats`。`getPVStats` 整个函数只有一行 `return fs.Info(volumePath)`，转发给 Kubernetes 主仓库的 `fs.Info`，也就是一次 `statfs`。**报出来的是宿主文件系统的余量，不是 `VolSize`**——所以 demo 里卷声明 10Gi，容器里看到的却是整块磁盘的可用空间。

两个健康 RPC 更薄：`NodeGetVolumeHealth` 按 scope 读 `<volID>.node.health`，找不到退回 `<volID>.health`；`NodeGetStorageHealth` 读 `storage.health`。驱动只读不写，标记文件由仓库里的 `cmd/healthctl` 手工制造，那条命令在 09 篇 2.3 节。

### 6.5 NodeExpandVolume

最后一个 RPC 只做检查：`capacity > MaxVolumeExpansionSizeNode` 返回 `OutOfRange`；`os.Stat(volumePath)` 之后按 `IsDir` 与 `ModeDevice` 比对 `VolAccessType`，不一致返回 `InvalidArgument`。真驱动在这里调 `resize2fs`、`xfs_growfs`，hostpath 什么都不做，因为宿主目录没有「大小」这个概念。

Node 侧真正改内核状态的只有一次 bind mount，其余全是检查与记账。把这一路走过的文件按职责排开，就是一张可以照着改的模板。

## 七、一份驱动骨架

前六节走完了整条路径。把文件按「必须改 / 可以照抄 / 应该删掉」分开，就是写自己驱动时的起点：

| 文件 | 职责 | 写自己的驱动时 |
| --- | --- | --- |
| `cmd/hostpathplugin/main.go` | flag 注册、建驱动、等信号 | 必须改：换驱动名、换成与后端相关的开关 |
| `pkg/hostpath/hostpath.go` | `Config`、构造函数、`createVolume`/`deleteVolume`、从快照/卷拷数据 | 必须改：两个 helper 换成后端 API |
| `pkg/hostpath/server.go` | gRPC 服务与日志拦截器 | 可以照抄 |
| `pkg/state/state.go` | 卷、快照、组快照的持久化 | 应该删掉：真实驱动把状态放在后端，不放本地 JSON |
| `pkg/hostpath/identityserver.go` | 三个 Identity 方法 | 可以照抄，只改能力表 |
| `pkg/hostpath/controllerserver.go` | 控制器侧全部 RPC | 必须改：建卷、删卷、附着；快照与扩容按需删 |
| `pkg/hostpath/nodeserver.go` | 节点侧 RPC 与挂载 | 必须改：stage 的动作、publish 的挂载、expand 的文件系统扩容 |
| `pkg/hostpath/healthcheck.go` | `getPVStats` | 可以照抄 |
| `pkg/hostpath/healthctl.go`、`groupcontrollerserver.go`、`snapshotmetadata.go` | 健康标记、组快照、变更块 | 应该删掉 |
| `internal/proxy` 与 `--proxy-endpoint` | 把连接转给 mock 驱动 | 应该删掉 |

三个地方先改，因为它们决定了其余 RPC 的形状：

1. `createVolume` 与 `deleteVolume`：所有「创建/删除后端资源」的动作都收敛在这两个 helper 里，改完它们，`CreateVolume`、`DeleteVolume`、克隆恢复与 ephemeral 分支就都能用；
2. `NodePublishVolume` 的挂载分支：把 `mounter.Mount(path, targetPath, "", []string{"bind"})` 换成格式化与挂载，块卷把 `GetLoopDevice` 换成你的设备路径；
3. `getControllerServiceCapabilities` 与 `NodeGetCapabilities`：能力表决定 sidecar 与 kubelet 调不调你，漏一项就等于这项功能不存在。

顺序也有讲究。先改能力表，错在启动阶段就暴露，sidecar 日志里是能力不匹配；再改 helper，错在 `CreateVolume` 上，错误码直接回给 provisioner；最后改挂载，这里最难查，现象是 Pod 停在 `ContainerCreating`，要按 [csi 13](/posts/csi-13-troubleshooting/) 的顺序翻 kubelet 日志。

## 八、这套实现的前提

hostpath 的每一个「简单」都建立在同一个假设上：**卷是节点本地的一个目录，驱动是唯一知道它的人**。因为卷在本地，不需要 attach 到远端，也不用考虑多节点争抢；因为驱动是唯一知情者，状态可以放本地 JSON，卷 ID 可以是随机 UUID。两份实现的区别都能回溯到这个假设：

| 维度 | hostpath | nfs |
| --- | --- | --- |
| 卷 ID | 随机 UUID，必须配状态文件 | `server#share#subdir` 拼出来，自描述 |
| 控制端状态 | `state.json` 全量落盘 | 没有状态文件 |
| attach | 可选，默认关闭 | 不支持 |
| stage | 记账，不挂载 | 未声明 `STAGE_UNSTAGE_VOLUME` |
| 快照 | `tar czf` 归档目录，`size_bytes` 取 `VolSize` | 打成 `TarPack` 写到共享，`size_bytes` 取归档大小 |
| 扩容 | 只改 `VolSize` | 只回显请求值，`NodeExpandVolume` 返回 `Unimplemented` |

下一篇换一份实现读同一组接口：[csi 16](/posts/csi-driver-nfs-source/) 的 `csi-driver-nfs` 没有状态文件，重启后靠卷 ID 反解出挂载参数；没有 `ControllerPublishVolume`；`NodeStageVolume` 与 `NodeUnstageVolume` 是直接返回 `Unimplemented` 的空实现；`ControllerExpandVolume` 只校验参数就把请求值原样返回，`NodeExpandVolume` 同样返回 `Unimplemented`，节点侧那一步靠 external-resizer 打的 `volume.kubernetes.io/node-expansion-not-required` 注解跳过。同样一份 gRPC 定义，「无状态」会让它在哪些地方必须多写一层、又在哪些地方可以直接省掉，对照着看比再读一遍 hostpath 更有用。
