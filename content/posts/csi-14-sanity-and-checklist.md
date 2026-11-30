---
title: 'csi 14 用 csi-sanity 验收驱动，以及写一个驱动要守住的约定'
date: 2026-11-29T02:20:00+08:00
draft: false
tags: ["kubernetes", "csi", "存储", "csi-sanity", "驱动开发", "幂等", "volume ID"]
categories: ["存储"]
series: ["csi"]
author: "LinPr"
description: "把 csi-sanity 指向 hostpath 驱动跑一遍，看它到底断言了什么；再对照 hostpath 与 nfs 两份实现，把写一个 CSI 驱动要守住的约定逐条落到源码上：幂等、错误码与 sidecar 重试语义、能力声明、拓扑、volume ID 设计、并发锁与重启恢复。最后收束整个系列，把一块卷从创建到删除经过的组件与对象列成一张表。"
---

[csi 13](/posts/csi-13-troubleshooting/) 的方法是倒推：看到现象，沿着对象往回找到产生消息的那一行。这一篇反过来，从「实现方」出发，把这一路上所有约定正面列出来——它们决定了前面十三篇里每个组件能不能正常往前走。

先看一个最小的验证场景。把 hostpath 驱动跑起来，然后让 csi-sanity 连上它的 socket：

```text {linenos=inline}
$ go build -o csi-sanity ./cmd/csi-sanity
$ ./csi-sanity \
    --csi.endpoint=/tmp/csi.sock \
    --csi.stagingdir=/tmp/csi-staging \
    --csi.mountdir=/tmp/csi-mount \
    --csi.testvolumeparameters=test/sanity/params.yaml
Running Suite: CSI Driver Test Suite
====================================
Identity Service
  should return appropriate capabilities
  should return appropriate information
Controller Service [Controller Server]
  should create volume with a volume attribute class
  should fail when requesting to create a volume with already existing name and different capacity
  ...
SUCCESS! -- <汇总行由 ginkgo 打印>
```

这份测试里的每一条断言，都对应一个 sidecar 或 kubelet 会依赖的行为。跑通它不是终点：**csi-sanity 验证的是 RPC 的语义，而不是驱动程序在集群里跑起来的样子**，所以还需要把它和前面十几篇里组件的调用方式对照着看。

## 一、csi-sanity：把规范变成可执行的断言

### 1.1 构建与参数

csi-sanity 的入口在 csi-test 仓库的 `cmd/csi-sanity`，`Makefile` 里的目标就是 `go build -o csi-sanity`，直接 `go build ./cmd/csi-sanity` 也可以。所有参数都带 `csi.` 前缀，来源是 `main.go` 里的一组 `stringVar`/`boolVar`：

```go {linenos=inline}
// cmd/csi-sanity/main.go
	stringVar(&config.Address, "endpoint", "CSI endpoint")
	stringVar(&config.ControllerAddress, "controllerendpoint", "CSI controller endpoint")
	stringVar(&config.TargetPath, "mountdir", "Mount point for NodePublish")
	stringVar(&config.StagingPath, "stagingdir", "Mount point for NodeStage if staging is supported")
	stringVar(&config.CreateTargetPathCmd, "createmountpathcmd", "Command to run for target path creation")
	stringVar(&config.CreateStagingPathCmd, "createstagingpathcmd", "Command to run for staging path creation")
	// ...
	stringVar(&config.TestVolumeAccessType, "testvolumeaccesstype", "Volume capability access type, valid values are mount or block")
	int64Var(&config.TestVolumeSize, "testvolumesize", "Base volume size used for provisioned volumes")
	int64Var(&config.TestVolumeExpandSize, "testvolumeexpandsize", "Target size for expanded volumes")
	stringVar(&config.TestVolumeParametersFile, "testvolumeparameters", "YAML file of volume parameters for provisioned volumes")
	// ...
```

常用的几个参数及其默认值（`pkg/sanity/sanity.go` 的 `NewTestConfig`）：

| 参数 | 默认值 | 作用 |
| --- | --- | --- |
| `--csi.endpoint` | 空，必填 | 驱动 socket，可以是 `unix:///tmp/csi.sock` 或 `dns:///host:port` |
| `--csi.mountdir` | `$TMPDIR/csi-mount` | `NodePublishVolume` 的 target 路径 |
| `--csi.stagingdir` | `$TMPDIR/csi-staging` | `NodeStageVolume` 的 staging 路径 |
| `--csi.testvolumesize` | `10GiB` | 创建卷时请求的容量 |
| `--csi.testvolumeparameters` | 空 | StorageClass 里那组 `parameters`，用 YAML 文件给 |
| `--csi.testvolumeaccesstype` | `mount` | 只接受 `mount` 或 `block`，其他值直接退出 |

扩容相关的用例由两个参数驱动：`--csi.testvolumesize` 给初始容量，`--csi.testvolumeexpandsize` 给目标容量；后者不设时取前者加 1GiB（`pkg/sanity/controller.go` 的 `TestVolumeExpandSize`），所以两个都用默认值时是建一块 10GiB 的卷再扩到 11GiB。`ExpandVolume` 组先用前者建卷、再用后者调 `ControllerExpandVolume`，并校验返回的 `capacity_bytes` 等于目标值。驱动必须真的支持扩容，否则这一组会失败而不是跳过。

没有参数控制的只有一项：幂等用例重复的次数 `IdempotentCount`，默认 10，只能通过代码里的 `TestConfig` 改。

endpoint 有两种写法，含义不同：`unix:///tmp/csi.sock` 连本机 socket，`dns:///host:port` 走 gRPC 的 DNS 解析连远程端口。后者用于集群里把 socket 转成 TCP 服务的场景，hostpath 的 CI 就是这么做的——它先用一个 Service 把 `csi.sock` 暴露成 NodePort，再把地址传给 `--csi.endpoint`。

target 与 staging 路径有一处容易踩的坑：这两个路径必须存在于**驱动进程**的文件系统里。本地跑没问题，在集群里跑时驱动跑在 Pod 内，路径在容器里，所以 hostpath 的 CI 传的是 `--csi.createmountpathcmd`，指向一个 `kubectl exec` 进驱动 Pod 执行 `mkdir` 的脚本。这对应真实场景：kubelet 调 `NodePublishVolume` 时也不会替驱动建 target 路径。

### 1.2 三个服务、三道门槛

测试用例按服务分成几个 `DescribeSanity` 块：`Identity Service`、`Controller Service [Controller Server]`、`Node Service`，以及快照、扩容、改造相关的若干 Controller 组。每个组在 `BeforeEach` 里先查能力，查不到就 `Skip`：

```go {linenos=inline}
// pkg/sanity/controller.go
		BeforeEach(func() {
			if !isControllerCapabilitySupported(r, csi.ControllerServiceCapability_RPC_CREATE_DELETE_SNAPSHOT) {
				Skip("Snapshot not supported")
			}
		})
```

这个模式决定了「跑 csi-sanity 有多少用例」不是一个固定数字：**驱动声明得越少，被跳过的用例越多**。最极端的情况是只实现 Identity 服务，Controller 和 Node 的整组用例都会被跳过，测试仍然「通过」。

三道门槛的判定方式各不相同：

1. `Identity Service` 总是跑。它遍历 `GetPluginCapabilities` 返回的每一项，校验取值合法，再检查 `GetPluginInfo` 的 `name` 非空、`Probe` 返回 ready，不要求必须包含哪项能力；
2. `Controller Service` 组按 `ControllerGetCapabilities` 的细项逐段开门，比如没有 `CREATE_DELETE_VOLUME` 就跳过 Create/Delete，没有 `PUBLISH_UNPUBLISH_VOLUME` 就跳过整个 volume lifecycle；
3. `Node Service` 先读 `GetPluginCapabilities` 判断有没有 controller 服务，再按 `NodeGetCapabilities` 与 `ControllerGetCapabilities` 分别决定 `nodeStageSupported`、`controllerPublishSupported` 等开关；没有 `STAGE_UNSTAGE_VOLUME` 就不会调用 `NodeStageVolume`。

这套门槛和真实集群里组件的判断完全同源：kubelet 查 `NodeGetCapabilities`，attacher 查 `ControllerGetCapabilities`，sanity 只是用同样的依据提前把不适用的用例标成 skip。跳过不等于通过，读结果时要看 `Pending` 和 `Skipped` 的条数与原因。ginkgo 的汇总行只给通过数，跳过的原因要加 `--ginkgo.v` 才能在输出里逐条看到，每一条都对应一个 `Skip("... not supported")`。

## 二、一次运行里发生了什么

### 2.1 runControllerTest 走的五步

`Node Service` 组里有两个用例，`should work` 和 `should be idempotent`，共用同一个函数 `runControllerTest`。它走的是最完整的一条路径：

```go {linenos=inline}
// pkg/sanity/node.go
	// Create Volume First
	By("creating a single node writer volume")
	req := MakeCreateVolumeReq(sc, name)
	req.AccessibilityRequirements = accReqs
	vol := r.MustCreateVolume(context.Background(), req)

	var conpubvol *csi.ControllerPublishVolumeResponse
	if controllerPublishSupported {
		By("controller publishing volume")
		conpubvol, err = r.ControllerPublishVolume(
			context.Background(),
			&csi.ControllerPublishVolumeRequest{
				VolumeId:         vol.GetVolume().GetVolumeId(),
				NodeId:           ni.GetNodeId(),
				VolumeCapability: TestVolumeCapabilityWithAccessType(sc, csi.VolumeCapability_AccessMode_SINGLE_NODE_WRITER),
				// ...
			},
		)
	}
	// NodeStageVolume
	if nodeStageSupported {
		for i := 0; i < count; i++ {
			By("node staging volume")
			// ...
		}
	}
```

五步的顺序和集群里完全一致：

1. `NodeGetInfo` 先拿到 `nodeID` 与 `AccessibleTopology`，拼成 `accReqs`（这两步在代码块之前，`runControllerTest` 的开头），第 4–5 行只是把 `accReqs` 赋给 `CreateVolumeRequest`；
2. `CreateVolume`，名字是 `sanity-node-full-<count>`（第 6 行）；
3. 驱动声明了 `PUBLISH_UNPUBLISH_VOLUME` 才调 `ControllerPublishVolume`（第 9–20 行）；
4. 驱动声明了 `STAGE_UNSTAGE_VOLUME` 才调 `NodeStageVolume`，重复 `count` 次（第 22–27 行）；
5. `NodePublishVolume` 也重复 `count` 次，最后 `NodeGetVolumeStats` 校验 `usage` 非空。

两个 `count` 的差别就是两个用例的差别：`should work` 传 1，`should be idempotent` 传 `sc.Config.IdempotentCount`（默认 10）。第 4、5 步的循环是关键——**同一个请求发十遍，驱动每一遍都必须返回成功，而不是 `AlreadyExists` 或 `Aborted`**。

这条要求对两份驱动作答的方式完全不同。hostpath 在 `state.json` 里记 `Staged`、`Published` 两个路径集合，重复调用时先查集合；nfs 直接对一个已经挂载的 target 再执行一次 `CleanupMountPoint` 风格的幂等卸载。两者都不靠「记住调用次数」，靠的是「让状态可重复判定」。这一点在集群里更要紧：kubelet 的 `nestedpendingoperations` 对同一个卷只允许一个操作在跑，重复请求会被合并或拒绝，但驱动重启、kubelet 重启之后，同一个请求会以全新的身份到达。

同样的套路也适用于 Controller 侧。`volume lifecycle` 组的两个用例调 `VolumeLifecycle`，它对同一块卷连续调 `count` 次 `ControllerPublishVolume`，另外 `DeleteVolume` 有一个单独的用例验证「无效 ID 必须返回成功」：

```go {linenos=inline}
// pkg/sanity/controller.go
		It("should succeed when an invalid volume id is used", func() {
			_, err := r.DeleteVolume(
				context.Background(),
				&csi.DeleteVolumeRequest{
					VolumeId: sc.Config.IDGen.GenerateInvalidVolumeID(),
					Secrets:  sc.Secrets.DeleteVolumeSecret,
				},
			)
			Expect(err).NotTo(HaveOccurred())
		})
```

这条断言对应 CSI 规范的一句话：`DeleteVolume` 对不存在的卷必须返回成功。第 12 篇里 hostpath 的 `GetVolumeByID` 查不到就 `return &csi.DeleteVolumeResponse{}, nil`，nfs 的 `getNfsVolFromID` 解析失败也返回成功，都是为满足这条语义写的。

### 2.2 结果差异：hostpath 与 nfs

两份驱动都跑过 csi-sanity，但 nfs 的脚本里带了一长串 `--ginkgo.skip`。**跳过项本身就是驱动差异的说明书**：

| 被跳过的用例 | 原因 |
| --- | --- |
| `should not fail when requesting to create a volume with already existing name and same capacity` | nfs 的 `CreateVolume` 不比较同名卷的容量 |
| `should fail when requesting to create a volume with already existing name and different capacity` | 同上，`AlreadyExists` 这条分支不存在 |
| `should fail when the requested volume does not exist` | 该用例属于 `ControllerPublishVolume` 组，nfs 没有实现这个方法 |
| `should work` | 与 Node 服务的本地路径假设有关，脚本未注释原因 |
| `should return appropriate capabilities` | 同上 |

前两条的根源在 `newNFSVolume`：卷 ID 完全由参数拼出来（server、share、subdir、uuid），同名请求算出来的 ID 相同，`os.MkdirAll` 又是幂等的，所以重复创建一定成功，永远不会返回 `AlreadyExists`。hostpath 则需要维护「名字 → 卷」的映射，所以它必须显式处理重名：

```go {linenos=inline}
// pkg/hostpath/controllerserver.go
	// Need to check for already existing volume name, and if found
	// check for the requested capacity and already allocated capacity
	if exVol, err := hp.state.GetVolumeByName(req.GetName()); err == nil {
		// Since err is nil, it means the volume with the same name already exists
		// need to check if the size of existing volume is the same as in new
		// request
		if exVol.VolSize < capacity || (limit > 0 && exVol.VolSize > limit) {
			return nil, status.Errorf(codes.AlreadyExists, "Volume with the same name: %s but with different size already exist", req.GetName())
		}
		// ...
		return &csi.CreateVolumeResponse{
			Volume: &csi.Volume{
				VolumeId:           exVol.VolID,
				CapacityBytes:      int64(exVol.VolSize),
				VolumeContext:      req.GetParameters(),
				ContentSource:      req.GetVolumeContentSource(),
				AccessibleTopology: topologies,
			},
		}, nil
	}
```

这段的处理分三支，顺序不能变：

1. 同名卷存在且容量满足要求，返回已有的 `VolID`（第 12–20 行），这才是 CSI 规范要的幂等；
2. 同名卷存在但容量不够，返回 `AlreadyExists`（第 8–10 行）。规范明确 `AlreadyExists` 用于「同名但参数不同」；
3. 名字不存在，创建新卷并生成新的 UUID 作为 `VolumeId`（这段在后面）。

nfs 返回的 `CapacityBytes` 是 0，注释写的是「让 provisioner 用 PVC 请求的容量」。这是规范允许的：`CreateVolumeResponse` 的容量为 0 表示「未知」，`csiProvisioner` 在 `respCap == 0` 时会用请求值兜底。

每个 `DescribeSanity` 组后面都挂着 `AfterEach` 里的 `r.Cleanup()`，它按 LIFO 顺序把测试期间建出来的资源清掉：

1. `NodeUnpublishVolume`，target 是 `<mountdir>/target`；
2. 驱动声明了 `STAGE_UNSTAGE_VOLUME` 时再 `NodeUnstageVolume`；
3. 驱动声明了 `PUBLISH_UNPUBLISH_VOLUME` 时 `ControllerUnpublishVolume`；
4. 最后 `DeleteVolume`。

这个顺序和集群里 kubelet 与 attacher 的顺序一致，所以 cleanup 失败往往不是测试写错了，而是驱动的拆除路径有问题——比如 `NodeUnstageVolume` 在还有 published 路径时返回错误。**跑完一轮 sanity，cleanup 阶段报的错和用例本身一样值得读**。

### 2.3 sanity 不管的三件事

跑完 csi-sanity 之后容易产生一种错觉：测试全绿，驱动就没问题了。有三件事它不覆盖，而这三件事恰好是集群里最容易出问题的：

1. 与 apiserver 的交互：`CreateVolume` 返回的 `VolumeContext` 和 `AccessibleTopology` 怎么变成 PV 的字段，sanity 只看 RPC 返回值，不看 PV；
2. 与 sidecar 的时序：attacher 什么时候标 `attached`、provisioner 什么时候删 `selected-node`，sanity 全程不涉及；
3. 幂等的边界：sanity 只用同一个请求重复 10 次，真实集群里的重复来自超时重发，参数可能已经被 sidecar 改过（比如加了 secret 或 topology）。

所以第三节的七条约定按「集群里会出什么问题」组织，而不是按 RPC 列表组织。

## 三、写一个驱动要守住的七条约定

到这里，csi-sanity 能查的和不能查的都清楚了：RPC 语义它能查，集群里的协作它查不到。下面七条是集群里真正会出问题的地方，每条都能在本地源码里找到依据。

### 3.1 幂等：同一个请求重复到达是常态

**幂等不是「优雅」的要求，而是重试语义的必然结果**。每一个调用方都可能在超时后重发同一个请求：`csiProvisioner` 在 `ProvisioningInBackground` 状态下会再调一次 `CreateVolume`，kubelet 的 `nestedpendingoperations` 退避后会重跑同一个挂载操作，attacher 的 rate limited 队列也会重放。

幂等在四个地方最容易出错：

1. `CreateVolume`：同名同参数必须返回同一个 `VolumeId`，同名不同参数必须返回 `AlreadyExists`；
2. `DeleteVolume`：卷不存在必须返回成功，不能返回 `NotFound`；
3. `NodePublishVolume`：同一个 target 重复挂载必须成功，而不是 `AlreadyExists` 或 `Aborted`；
4. `NodeUnpublishVolume`：target 不存在时返回成功，hostpath 的做法是先查 `Published` 集合，不在就 `return &csi.NodeUnpublishVolumeResponse{}, nil`。

第 1 条的实现有两种写法，hostpath 用「记录 + 比较」，nfs 用「参数决定 ID」。两种都能通过 sanity，但含义不同：前者的 ID 是随机 UUID，必须靠 `state.json` 才能把名字映射回去；后者的 ID 本身就是参数的编码，同名请求天然算出同一个 ID。

第 4 条常被忽略：`NodeUnpublishVolume` 的幂等不是「记住删过」，而是「判断目标状态是否已经满足」。hostpath 先查 `Published` 集合，不在就返回成功；nfs 直接对 target 做一次卸载并容忍 `IsNotExist`。两种写法都能通过 sanity，但第二种在 target 被别的东西占用时会误删，所以要看清楚卸载函数的语义再选。

### 3.2 错误码决定 sidecar 的重试方式

驱动的返回值不只是给人看的，它会被 sidecar 翻译成重试策略。`csiProvisioner.checkError` 把 gRPC 码分成三类：

1. `ResourceExhausted`：驱动声明了 `VOLUME_ACCESSIBILITY_CONSTRAINTS` 且 PVC 已有 `volume.kubernetes.io/selected-node` 时（`mayReschedule`）返回 `ProvisioningReschedule`，库会删掉该注解，让调度器换节点；不满足时按终态处理。
2. `Canceled`、`DeadlineExceeded`、`Unavailable`、`Aborted`：返回 `ProvisioningInBackground`，库假定上一次调用还在跑，继续等；
3. 其他码：返回 `ProvisioningFinished`，等 PVC 下次变更再试。

这三类对应三种完全不同的运维动作：第一类是容量问题，第二类是「不要动，等它」，第三类才是「驱动明确拒绝了」。**把「暂时不可用」写成 `Internal` 是个常见错误**：sidecar 会把它当成终态，一直重试一个不会成功的请求。

hostpath 的做法值得借鉴：它在每个 RPC 开头校验能力，不支持时返回 `codes.InvalidArgument` 而不是 `Unimplemented`（第 12 行），因为 `Unimplemented` 会让 sanity 与 sidecar 认为是「驱动没实现这个方法」，而实际上只是这个实例没开这项功能：

```go {linenos=inline}
// pkg/hostpath/controllerserver.go
func (hp *hostPath) validateControllerServiceRequest(c csi.ControllerServiceCapability_RPC_Type) error {
	if c == csi.ControllerServiceCapability_RPC_UNKNOWN {
		return nil
	}

	for _, cap := range hp.getControllerServiceCapabilities() {
		if c == cap.GetRpc().GetType() {
			return nil
		}
	}
	return status.Errorf(codes.InvalidArgument, "unsupported capability %s", c)
}
```

### 3.3 能力声明决定谁来调用你

**能力声明不是文档，是分发依据**。图 14-1 把「哪项能力被哪个组件读取、读不到时会怎样」列在了一起：

{{< figure src="/images/posts/csi/14-capability-matrix.svg" link="/images/posts/csi/14-capability-matrix.svg" caption="每行是一项能力，每一列是读它的组件：声明与否改变的是组件的行为，而不只是测试用例的开关（点击查看大图）" >}}

几个容易漏的点：

1. `STAGE_UNSTAGE_VOLUME` 不声明，kubelet 就只做一次 `NodePublishVolume`，没有 globalmount 也没有 `vol_data.json`，`UnmountDevice` 时只删目录；
2. `PUBLISH_UNPUBLISH_VOLUME` 不声明，attacher 用 `trivialHandler`，但 `CSIDriver.spec.attachRequired` 仍然可能是 `true`，于是 `VolumeAttachment` 照建不误；
3. `EXPAND_VOLUME` 不声明，resizer 调 `ControllerExpandVolume` 会拿到 `Unimplemented`，PVC 停在 `ControllerResizeInProgress`；
4. `GET_VOLUME_STATS` 不声明，kubelet 不再采集用量，`kubectl top pod` 与 summary API 里这块卷的容量信息就没了。

还有一项能力容易被当成「可有可无」：`SINGLE_NODE_MULTI_WRITER`。它不影响任何 sidecar，改的是 kubelet 把 Kubernetes 的 access mode 翻译成 CSI access mode 的方式——声明之后，单节点多写者场景映射到 `SINGLE_NODE_MULTI_WRITER`，不声明则退回更严格的映射（`pkg/volume/csi/csi_client.go` 的 `getNodeV1AccessModeMapper`）。声明它之前先确认后端真的允许多个挂载点同时写。

第 2 点是最容易误解的一处，因为决定「有没有 VolumeAttachment」的是 `attachRequired`，决定「谁来处理它」的是 `PUBLISH_UNPUBLISH_VOLUME`，两者分别由 `csiPlugin.CanAttach` 和 `cmd/csi-attacher/main.go` 读取。

还有两个与容量相关的开关不在能力列表里：`CSIDriver.spec.storageCapacity` 与 provisioner 的 `--enable-capacity`。两个都为真时，provisioner 才会创建 `CSIStorageCapacity` 对象，调度器的 `VolumeBinding` 也才会用它判断「这个节点的存储还够不够」。本系列的 hostpath 部署两者都没开，所以 `ErrReasonNotEnoughSpace` 这条消息在这个环境里不会出现。

### 3.4 拓扑：在 NodeGetInfo 里说清自己在哪

**拓扑信息只有一个出口：`NodeGetInfo` 的 `AccessibleTopology`**。hostpath 的实现是：

```go {linenos=inline}
// pkg/hostpath/nodeserver.go
func (hp *hostPath) NodeGetInfo(ctx context.Context, req *csi.NodeGetInfoRequest) (*csi.NodeGetInfoResponse, error) {
	resp := &csi.NodeGetInfoResponse{
		NodeId:            hp.config.NodeID,
		MaxVolumesPerNode: hp.config.MaxVolumesPerNode,
	}

	if hp.config.EnableTopology {
		resp.AccessibleTopology = &csi.Topology{
			Segments: map[string]string{TopologyKeyNode: hp.config.NodeID},
		}
	}
	// ...
```

`TopologyKeyNode` 的值是 `topology.hostpath.csi/node`，只在 `EnableTopology` 为真时才填（第 8–12 行）。这段数据的作用链条很长：

1. kubelet 注册驱动时调 `NodeGetInfo`，把 `AccessibleTopology` 写进 `CSINode.spec.drivers[].topologyKeys`，把 `nodeID` 写进节点 label `csi.volume.kubernetes.io/node-id`；
2. external-provisioner 用 `--feature-gates=Topology=true` 时，把 `AccessibleTopology` 作为 `CreateVolumeRequest.accessibility_requirements` 的 `requisite`；
3. 驱动返回的 `Volume.AccessibleTopology` 被 provisioner 写进 PV 的 `spec.nodeAffinity`；
4. 调度器的 `VolumeBinding` 与 kubelet 的 `checkNodeAffinity` 都读这个字段，前者决定能不能调度，后者决定能不能挂。

拓扑声明错了，症状会出现在两个完全不同的地方：

1. 声明得太宽，比如返回一个所有节点都有的 topology key：调度器认为哪都能挂，PV 的 `nodeAffinity` 也就不存在，Pod 被调度到拿不到数据的节点上，容器里表现为空目录或权限错误；
2. 声明得太窄，比如所有节点都返回同一个值：所有 PV 都被钉在同一处，第二个节点上的 Pod 永远是 `Pending`，事件是 `node(s) didn't match PersistentVolume's node affinity`。

漏掉第 4 步的后果很具体：PV 没有 `nodeAffinity`，Pod 可以被调度到任何节点，而 kubelet 在 `MountDevice` 时会报 `MountVolume.NodeAffinity check failed`。nfs 的 `NodeGetInfo` 返回的 `NodeId` 是驱动自己的 `--nodeid`，且没有拓扑段，所以它有 `attachRequired: false` 也不需要节点亲和。

### 3.5 volume ID：要么有状态，要么自描述

CSI 只要求 `VolumeId` 是「驱动能唯一识别的字符串」，怎么设计由驱动决定。两份实现给出了两条不同的路：

hostpath 是 `uuid.NewUUID().String()`，随机且不可推导，因此它必须有状态文件。`state.New(path.Join(cfg.StateDir, "state.json"))` 在启动时读回全部卷与快照（第 13–28 行），`dump()` 在每次变更后写回（第 2–11 行）：

```go {linenos=inline}
// pkg/state/state.go
func (s *state) dump() error {
	data, err := json.Marshal(&s.resources)
	if err != nil {
		return status.Errorf(codes.Internal, "error encoding volumes and snapshots: %v", err)
	}
	if err := os.WriteFile(s.statefilePath, data, 0600); err != nil {
		return status.Errorf(codes.Internal, "error writing state file: %v", err)
	}
	return nil
}

func (s *state) restore() error {
	s.Volumes = nil
	s.Snapshots = nil

	data, err := os.ReadFile(s.statefilePath)
	switch {
	case errors.Is(err, os.ErrNotExist):
		// Nothing to do.
		return nil
	// ...
	}
	if err := json.Unmarshal(data, &s.resources); err != nil {
		return status.Errorf(codes.Internal, "error encoding volumes and snapshots from state file %q: %v", s.statefilePath, err)
	}
	return nil
}
```

nfs 走的是自描述路线。卷 ID 用 `#` 拼接 `server#share#subdir#uuid#onDelete`，解析函数 `getNfsVolFromID` 把每一段还原成字段；`onDelete` 只在 `retain` 或 `archive` 时才写进去，所以老格式的 ID 仍然能解析：

```go {linenos=inline}
// pkg/nfs/controllerserver.go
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

`state.json` 丢失是这个设计最脆的环节：文件被删掉之后，驱动认为所有卷都不存在，`DeleteVolume` 会返回成功但实际上什么都没删，`CreateVolume` 会用同一个名字建出新卷、覆盖旧数据。**有状态驱动的备份策略要和业务数据同等对待**，nfs 那种「ID 即事实」的设计正是为了避开这一类问题。

两条路的取舍很清楚，但底线一样：**ID 一旦返回就不能变**，PV 的 `spec.csi.volumeHandle` 会一直存着它。

1. hostpath 的 ID 短、可随机，但驱动变成有状态的，`state.json` 损坏或被删掉之后所有卷都「不存在」；
2. nfs 的 ID 长、带明文参数，但驱动是无状态的，重启、换实例、多副本都无需同步，代价是 ID 里会暴露 server 与 share。

### 3.6 并发：同一块卷同一时刻只做一件事

CSI 服务器会被多个 goroutine 同时调用：kubelet 可能同时在 publish 两块卷，attacher 可能在 detach 一块的同时 attach 另一块。两份驱动的处理方式不同：

1. hostpath 用一把全局 `hp.mutex`，每个 Controller 与 Node 方法开头都 `Lock()`，注释里写着「a production-quality driver might use more fine-grained locking」；
2. nfs 用 `VolumeLocks`，按 volume ID 加锁，`NodeUnpublishVolume` 用 `volumeID-targetPath` 组合作为 key：

```go {linenos=inline}
// pkg/nfs/utils.go
func (vl *VolumeLocks) TryAcquire(volumeID string) bool {
	vl.mux.Lock()
	defer vl.mux.Unlock()
	if vl.locks.Has(volumeID) {
		return false
	}
	vl.locks.Insert(volumeID)
	return true
}
```

拿不到锁时返回 `codes.Aborted` 与 `An operation with the given Volume ID %s already exists`（第 5–7 行的 `false` 分支）。**这个码在 sidecar 眼里是「操作正在进行」，属于可重试**，这正是它比 `Internal` 更合适的地方。

锁的粒度决定了吞吐，锁的持有时间决定了延迟。两份驱动都在 RPC 入口拿锁、函数返回时释放，中间包含了对后端存储的实际操作：hostpath 是本地文件系统，几毫秒；nfs 是一次网络挂载，可能几百毫秒。同一个 key 上的第二个请求会立刻拿到 `Aborted` 而不是排队，这一点和 `sync.Mutex` 不同——**驱动不做排队，重试由调用方负责**。

细粒度锁的代价是必须想清楚 key 的粒度。nfs 在 `CreateVolume` 里用 name 加锁，在 `DeleteVolume` 里用 volume ID 加锁，在 `NodeUnpublishVolume` 里用「ID + 路径」加锁：三种粒度针对三种冲突，如果用一把全局锁，一个慢速的 NFS 删除会阻塞所有节点上的 publish。

### 3.7 重启：状态从哪来

驱动重启后要能回答三个问题，各自的答案来源不同：

1. 这个卷还存在吗？hostpath 靠 `state.json`，nfs 靠 NFS 服务器上的目录是否存在。**两者都以文件系统为事实，内存里的记录只是缓存**；
2. 它挂在哪？hostpath 靠 `Staged` 与 `Published` 两个集合，nfs 没有持久化状态，靠 `mount` 的实际结果判断；
3. kubelet 还认识我吗？靠 node-driver-registrar 重新走一遍 `RegisterPlugin`，把 socket 放到 `/var/lib/kubelet/plugins_registry/`，kubelet 的 pluginmanager 收到后调用 `NodeGetInfo` 刷新 `CSINode`。

这三件事里最容易被忽略的是第三件。`CSINode` 是 kubelet 写的对象，驱动重启后如果 registrar 没把 socket 放回注册目录，`CSINode.spec.drivers` 里还留着旧记录，看起来一切正常，只有新 Pod 的挂载会失败。**对象的滞后性是这套设计里最容易骗人的地方**：`CSINode` 说驱动在，kubelet 的注册表里却没有。

kubelet 侧还有一个对应的兜底：`csiAttacher.UnmountDevice` 在 `vol_data.json` 不存在时直接返回 `nil`，因为 kubelet 重启后 ASW 是重建的，有些卷只剩目录。这个设计的前提是驱动自己能从「磁盘上的事实」推断出卷的状态——如果 driver 只依赖内存，重启后就会既认不出卷，也无法卸载。

## 四、收束：一块卷经过的每一环

### 4.1 全系列的位置

如果把这条时间线按「谁写对象」切开，会得到三个清晰的阶段：调度之前全是 PV 控制器与 provisioner 在写 PV 和 PVC，调度到挂载之间是调度器、AD 控制器与 attacher 在写注解和 `VolumeAttachment`，挂载之后到删除是 kubelet 与驱动在写节点上的路径和 `state.json`。三个阶段之间的接口就是那几张表里的对象。

前面十四篇是同一个例子的一条时间线，每一篇对应一段，并交出一个对象给下一篇：

| 篇 | 这一段发生了什么 | 交接的对象 |
| --- | --- | --- |
| [00](/posts/csi-00-overview/) | 全景：组件地图与路线 | 全部 |
| [01](/posts/csi-01-spec-and-shape/) | 三个服务、能力协商、CSIDriver 字段 | `CSIDriver` |
| [02](/posts/csi-02-registration/) | registrar 与 kubelet 的插件注册 | `CSINode`、节点 label |
| [03](/posts/csi-03-pv-controller/) | PVC 创建、`WaitForFirstConsumer` | PVC 事件、`storage-provisioner` 注解 |
| [04](/posts/csi-04-scheduler/) | 调度器为卷选节点 | `selected-node` 注解 |
| [05](/posts/csi-05-provisioning/) | external-provisioner 调 `CreateVolume` | PV 对象 |
| [06](/posts/csi-06-binding-and-attach/) | 绑定完成、AD 控制器建 VolumeAttachment | `VolumeAttachment` |
| [07](/posts/csi-07-kubelet-volume-manager/) | kubelet 的 DSW/ASW 与 reconcile 循环 | 期望/实际状态 |
| [08](/posts/csi-08-stage-and-publish/) | 两级挂载落到磁盘 | staging 与 target 路径 |
| [09](/posts/csi-09-runtime/) | 用量统计、健康检查、节点故障 | 指标与事件 |
| [10](/posts/csi-10-expansion/) | 在线扩容的三方接力 | `allocatedResourceStatuses` |
| [11](/posts/csi-11-snapshot-and-clone/) | 快照、恢复、克隆 | VolumeSnapshotContent |
| [12](/posts/csi-12-teardown/) | 删除与回收的顺序 | finalizer |
| [13](/posts/csi-13-troubleshooting/) | 从现象倒推 | 事件与日志 |

**同一批对象反过来看，就是排障时的检查清单**：PVC 的三个事件、PV 的两个 finalizer、`VolumeAttachment` 的 `attached` 与 `detachError`、`CSINode` 的 `drivers`、节点上的 `/var/lib/kubelet/plugins_registry/` 与 `pods/<uid>/volumes/`。任何一次存储故障，都能落到其中一个上面。

### 4.2 给驱动作者的最后一张清单

这份清单按「出错时的代价」排序：幂等和错误码错了会导致重试风暴，能力声明错了会导致组件根本不来找你，拓扑和 ID 错了会导致数据放错地方，并发和重启错了会导致状态永久不一致。越靠前的越容易在测试阶段发现，越靠后的越容易在生产里积累。

如果只记七条，就记这七条：

1. 幂等：`CreateVolume` 同名同参返回同一 ID，`DeleteVolume` 对不存在的卷返回成功；
2. 错误码：暂时性问题用 `Unavailable`/`Aborted`，参数问题用 `InvalidArgument`，容量问题用 `ResourceExhausted`；
3. 能力：声明什么就会被谁调用，没声明就别指望组件等你；
4. 拓扑：`NodeGetInfo` 的 `AccessibleTopology` 必须与真实可访问范围一致；
5. volume ID：要么可解析，要么有可靠的状态存储，二选一，且永不改变；
6. 并发：按 volume ID 加锁，冲突时返回 `Aborted` 让调用方重试；
7. 重启：把文件系统当事实来源，内存状态只作缓存。

## 结语

这七条都能被 csi-sanity 部分验证，也能被集群里的真实调用完整验证。sanity 覆盖的是「接口对不对」，集群覆盖的是「协作顺不顺」，两者缺一不可：只跑 sanity，会把驱动做成一个只会应答的服务器；只看集群，会把驱动做成一个只会讨好当前这份部署的实现。两者的差距就是十三篇里那些消息的来历：sanity 不会告诉你 `MountedByNode` 什么时候变 false，也不会告诉你 `WaitForUnmount` 等 2 分 3 秒之后会怎样。

`pg` 这块卷从 `kubectl apply` 到被删掉，经过的组件有十来个，但每个组件只做两件事：读一个对象、写一个对象。**CSI 在 Kubernetes 里不是一个协议，而是一组以 API 对象为介质的交接约定**——知道每一棒交给谁，就知道该在哪一棒上排查、该在哪一棒上实现。

这七条约定是抽象的。往下的三篇把镜头转回驱动内部，用三份社区实现看它们怎么落地：[15 篇](/posts/csi-driver-hostpath-source/)从 `main` 函数读到每个 RPC，讲参考驱动怎样组织状态、能力和七个容器；[16 篇](/posts/csi-driver-nfs-source/)讲一个没有任何状态文件的驱动，怎样把所有信息编进卷 ID。[17 篇](/posts/csi-driver-ebs-source/)读一个真实云盘驱动，补上前两份驱动走过场的 attach 与 NodeStage。
