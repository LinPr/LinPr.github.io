---
title: 'csi 01 CSI 规范长什么样：三个 service 与 sidecar 模式'
date: 2026-11-29T00:10:00+08:00
draft: false
tags: ["kubernetes", "csi", "存储", "sidecar", "CSIDriver", "capability"]
categories: ["存储"]
series: ["csi"]
author: "LinPr"
description: "CSI 规范只定义三个 gRPC service，不规定谁来调用它们；把 RPC 接到 Kubernetes 上的是 external-provisioner、attacher、resizer、snapshotter、node-driver-registrar 这些 sidecar。本篇列清每个 RPC 的调用方，说明 plugin、controller、node 三层 capability 分别被哪个组件读取、改变了什么行为，再用 CSIDriver 对象的字段解释 hostpath 与 nfs 的部署形态为什么不同。"
---

> 先看全局：CSI 驱动的 RPC 由谁调用、跑在哪个进程里，下图把 sidecar 和三个 service 放在一起对照。本篇解释这张图为什么长成这样。

{{< figure src="/images/posts/csi/01-rpc-callers.svg" link="/images/posts/csi/01-rpc-callers.svg" caption="CSI 三个 service 的 RPC 与调用方：行是调用方，列是 service（点击查看大图）" >}}

[上一篇](/posts/csi-00-overview/)把 `pg-0` 的一生拆成十四步，并指出只有建卷、attach、节点挂载三处会碰到驱动。本篇回答一个更前置的问题：驱动对外暴露的接口长什么样，谁在什么条件下去调它。

`pg-0` 的时间线成立的前提是驱动已经部署好、kubelet 知道它能做什么。这两个「知道」都来自驱动自己的声明：

```text {linenos=inline}
$ kubectl get csidriver
NAME                  ATTACHREQUIRED   PODINFOONMOUNT   STORAGECAPACITY   TOKENREQUESTS   REQUIRESREPUBLISH   MODES                  AGE
hostpath.csi.k8s.io   true             true             false             <unset>         false               Persistent,Ephemeral   3d
nfs.csi.k8s.io        false            false            false             <unset>         false               Persistent             3d
```

第一行的 `true` 不是谁写死的，而是 hostpath 的 CSIDriver 清单没有写 `attachRequired`，apiserver 按默认值补成 `true`。第二行的 `false` 是 nfs 清单里显式写的。这一行差异让 `pg-0` 在 hostpath 上多出两次 API 对象往返，在 nfs 上完全没有 attach 这一段。

表头六列依次对应 CSIDriver 的 `attachRequired`、`podInfoOnMount`、`storageCapacity`、`tokenRequests`、`requiresRepublish` 与 `volumeLifecycleModes`，除第一列外都在 5.1 节逐个说明。

本文基于 Kubernetes master 提交 `ce9710e5`（1.38 开发周期），sidecar 取 external-provisioner `7edeeae7`、external-attacher `fa0c6899`、external-resizer、external-snapshotter、node-driver-registrar `8288101a` 的 master，驱动取 csi-driver-host-path 与 csi-driver-nfs 的 master。

## 一、规范的形状：三个 service

上一节的两行 CSIDriver 记录说明 Kubernetes 对驱动的认识全部来自驱动自己的声明。本节先看驱动实际暴露了什么接口，再看这些接口被谁消费。

### 1.1 只有 RPC，没有控制面

CSI 规范是一份 gRPC 接口定义。它规定驱动必须实现哪些方法、这些方法收到什么参数、返回哪些错误码，但不规定方法由谁调用、什么时候调用。

规范里按职责分成几组 service，Kubernetes 用到的三组是 Identity、Controller、Node：

1. Identity：3 个方法（`GetPluginInfo`、`GetPluginCapabilities`、`Probe`），必选，controller 端和 node 端各实现一份。
2. Controller：17 个方法，可选，只有支持动态建卷、attach、快照、扩缩容的驱动才实现。
3. Node：10 个方法，必选，每个节点上的驱动实例实现一份。

本例的两个驱动都实现了 Identity、Controller、Node 三组。规范里另外两组是 GroupController（volume group snapshot）和 SnapshotMetadata（块设备元数据），hostpath 声明了前者并实现了 `groupcontrollerserver.go`，nfs 两组都不实现。

hostpath 的 controller 端和 node 端跑在同一个进程里，共用 `/csi/csi.sock`；nfs 分成 Deployment 和 DaemonSet 两个工作负载，各自一个 socket，Identity 也各实现一份。

三组方法的分界线在数据面：

1. Controller 的方法作用在存储系统里的卷本身（`CreateVolume`、`ControllerPublishVolume`、`CreateSnapshot`），与节点无关，同一块卷只会被调一次。
2. Node 的方法作用在「本节点上的这块卷」（`NodeStageVolume`、`NodePublishVolume`），必须在每个有该驱动的节点上各跑一份。
3. Identity 的三个方法回答「你是谁、你能做什么、你还活着吗」，与卷和节点都无关，所以两端都要实现 —— 每个 sidecar 都可能只连到其中一端。

截至本文，规范最新发布的 Go 定义是 v1.14.0，Kubernetes 主仓库 `go.mod` 引用的就是它；sidecar 与 hostpath 引用的是 v1.13.0，nfs 引用 v1.11.0。**三者不需要版本一致，因为 gRPC 服务定义只增不改。** v1.14 相对 v1.13 的差别在 `Controller` 上多了一个 `ControllerGetNodeInfo`，老驱动不实现，老 sidecar 也不会调。

### 1.2 每个 RPC 的调用方

1.1 节说明规范不规定调用方。Kubernetes 生态里的调用方是固定的几个程序，下表把 `pg-0` 会碰到的 RPC 逐一对应到程序：

| RPC | 调用方 | 触发条件 |
| --- | --- | --- |
| `GetPluginInfo` | 所有 sidecar、livenessprobe（每份驱动清单里的健康检查容器） | 进程启动 |
| `GetPluginCapabilities` | external-provisioner、external-attacher、external-resizer、external-snapshotter | 进程启动 |
| `Probe` | livenessprobe | HTTP 探针每次请求 |
| `CreateVolume` / `DeleteVolume` | external-provisioner | PVC 带自己的 provisioner 注解；PV 被删除 |
| `ControllerPublishVolume` / `ControllerUnpublishVolume` | external-attacher | VolumeAttachment 创建 / 删除 |
| `ListVolumes` | external-attacher | 驱动同时声明 `LIST_VOLUMES` 与 `LIST_VOLUMES_PUBLISHED_NODES` 时，核对已发布的节点 |
| `ControllerExpandVolume` | external-resizer | PVC 请求变大 |
| `ControllerModifyVolume` | external-resizer | PVC 的 `volumeAttributesClassName` 变更 |
| `CreateSnapshot` / `DeleteSnapshot` / `ListSnapshots` | external-snapshotter | VolumeSnapshotContent 创建 / 删除；查询快照状态 |
| `NodeGetInfo` | kubelet、external-provisioner | 驱动注册；provisioner 以 `--node-deployment` 运行 |
| `NodeStageVolume` / `NodeUnstageVolume` | kubelet | Pod 挂载 / 卸载，且驱动声明 Stage 能力 |
| `NodePublishVolume` / `NodeUnpublishVolume` | kubelet | Pod 挂载 / 卸载 |
| `NodeExpandVolume` | kubelet | PV 扩容后文件系统需要放大 |
| `NodeGetVolumeStats` | kubelet | 周期性采集卷用量 |
| `NodeGetVolumeHealth` / `NodeGetStorageHealth` | kubelet | 卷健康监控开启时 |

表里有一批 RPC 没有出现，这是有意的：

1. `ValidateVolumeCapabilities`、`ControllerGetVolume`、`GetSnapshot`、`ControllerGetNodeInfo` 在本系列涉及的组件（四个 controller 端 sidecar、node-driver-registrar、livenessprobe、kubelet）里都没有调用方。
2. `ControllerListVolumeHealth`、`ControllerGetVolumeHealth` 同样没有调用方，卷健康的调用只在 node 端。
3. `GroupControllerGetCapabilities` 与三个 volume group snapshot 方法由 external-snapshotter 的 `group_snapshotter` 包调用，只有用了 VolumeGroupSnapshot 才会走到。

前两组只能靠驱动自己的测试或 csi-sanity 覆盖（14 篇）。**「驱动实现了但 Kubernetes 不调用」是符合规范的**，规范只要求驱动如实报告能力。

### 1.3 四种把目录挂进 Pod 的做法：哪些在 CSI 之外

1.2 节的调用方表有一个前提：存储由 CSI 驱动提供。同一个集群里往往还有另外三类目录，它们在 `kubectl get pvc` 和 `describe pod` 里的样子和 CSI 卷很像，走的却是完全不同的路径，分不清就会找错组件。四种做法对照如下：

| 做法 | 谁创建 PV | 谁在节点上挂载 | attach / 快照 / 扩容 | 典型用途 |
| --- | --- | --- | --- | --- |
| Pod 里的 `volumes.hostPath` | 没有 PV，也不需要 PVC | kubelet 的 hostPath 插件直接 bind | 都没有 | 把节点的 socket、日志目录塞进容器 |
| in-tree `local` PV | 管理员手写，只有静态供给 | kubelet 的 local 插件 | 都没有 | 本地 SSD 上的数据库目录 |
| local-path-provisioner | 它自己动态创建 `local` 或 `hostPath` 类型的 PV | 同上 | 都没有 | k3s、Rancher 的默认 StorageClass |
| CSI 驱动（本系列的 hostpath、nfs） | external-provisioner 调 `CreateVolume` | kubelet 调 `NodeStageVolume` / `NodePublishVolume`，由驱动执行 | 取决于能力声明 | 云盘、网络存储、需要快照与扩容 |

判别一个方案是不是 CSI，用三条判据就够，三项都不满足的一定不是：

1. `kubectl get csidriver` 里有没有对应名字。有 `CSIDriver` 对象，说明 kubelet 和调度器会按它调整行为。
2. StorageClass 的 `provisioner` 是不是 `<驱动名>.csi.k8s.io` 这种形态。`rancher.io/local-path` 是 provisioner 的名字，后面没有 gRPC 服务。
3. 节点上有没有这个驱动的 `csi.sock` 和 registrar。

前两种最容易被误认。`volumes.hostPath` 不经过 PV 和 PVC，Pod 里直接写节点路径，kubelet 的 hostPath 插件 bind 一次就算挂好，调度器完全不知道这件事，所以同一份清单换到别的节点上读到的可能是另一份数据。in-tree `local` PV 要正规得多，它是真正的 PV，只是由 kubelet 的 local 插件挂载，校验时强制要求节点亲和：

```go {linenos=inline}
// pkg/apis/core/validation/validation.go
	if pvSpec.Local != nil {
		if numVolumes > 0 {
			allErrs = append(allErrs, field.Forbidden(fldPath.Child("local"), "may not specify more than 1 volume type"))
		} else {
			numVolumes++
			allErrs = append(allErrs, validateLocalVolumeSource(pvSpec.Local, fldPath.Child("local"))...)
			// NodeAffinity is required
			if !nodeAffinitySpecified {
				allErrs = append(allErrs, field.Required(fldPath.Child("nodeAffinity"), "Local volume requires node affinity"))
			}
		}
	}
```

这段校验先保证一个 PV 只声明一种卷类型（第 3–4 行），再校验 local 卷本身（第 7 行），第 9–11 行在没写 `nodeAffinity` 时直接拒绝创建。

插件侧的入口也只有 PV 这一条（`pkg/volume/local/local.go` 的 `CanSupport` 判断 `spec.PersistentVolume.Spec.Local != nil`），没有 PVC 就直接返回 false。也就是说 **local PV 只能由管理员手工创建**，PVC 再多也变不出新 PV，这正是 local-path-provisioner 存在的理由。

local-path-provisioner 不是 CSI 驱动，它补的是「动态供给」这一环。它用 `sig-storage-lib-external-provisioner` 实现了一个 external provisioner，provisioner 名默认是 `rancher.io/local-path`（`main.go` 的 `DefaultProvisionerName`），收到 PVC 后按节点上配置的目录规则算出路径，创建一块 `local` 或 `hostPath` 类型的 PV，节点亲和取 `kubernetes.io/hostname` 标签（`provisioner.go` 的 `createPersistentVolumeSource` 与 `nodeAffinity` 段），目录本身交给一个 helper Pod 跑脚本创建。它的 StorageClass 只需要一个参数：

```yaml {linenos=inline}
apiVersion: storage.k8s.io/v1
kind: StorageClass
metadata:
  name: local-path
provisioner: rancher.io/local-path
reclaimPolicy: Delete
volumeBindingMode: WaitForFirstConsumer
```

第 5 行的 provisioner 名不带 `.csi.k8s.io`，集群里也就没有对应的 `CSIDriver`，kubelet 走的是 local 插件而不是 CSI 插件。第 7 行的 `WaitForFirstConsumer` 和 CSI 的延迟绑定是同一个原因：生成的 PV 带节点亲和，只有先选出节点才知道目录该建在哪台机器上。它的能力边界很窄——没有 attach、没有快照、没有扩容，Pod 也只能落在数据所在的节点。

把这四种放在一起，能分开两件经常被混为一谈的事：**动态供给是 external provisioner 这个模式的能力，不是 CSI 的特性**；CSI 规定的是节点侧与控制器侧的 gRPC 协议，谁实现它谁就能被 kubelet 和 sidecar 调用。本系列后面只用两个 CSI 驱动，因为它们才涉及 gRPC、capability 和 sidecar 的协作；选存储或写驱动时，用上面三条判据先分清在 CSI 之内还是之外，再决定去看哪一部分源码。

### 1.4 CSI 之内也分好几类：数据形态 × 数据位置

1.3 节分清了 CSI 之内和之外。CSI 之内的驱动也远不止一种，常听到的「网络存储」「块存储」「本地盘」其实是两个独立维度上的说法，混在一起就会得出「块存储不能多节点读写」「网络存储都能随便换节点」这类不准确的结论。

第一个维度是节点上拿到的是什么：

| 数据形态 | 节点上看到的 | 访问模式 | 典型驱动 |
| --- | --- | --- | --- |
| 文件 | 一个可直接 mount 的文件系统，不用格式化 | 通常支持多节点同时读写（`ReadWriteMany`） | csi-driver-nfs、CephFS、各家云的 NAS |
| 块 | 一块裸设备 `/dev/xxx`，要先格式化再挂载，也可以用 `volumeMode: Block` 直接给 Pod | 通常同一时间只挂一个节点（`ReadWriteOnce`） | 云盘（aws-ebs-csi-driver 等）、Ceph RBD、TopoLVM 这类本地 LVM |
| 对象 | 本身是 HTTP 接口的 bucket，不是文件系统 | 不适用 | 不是 CSI 的模型，见下文 |

第二个维度是数据存在哪里：

| 数据位置 | 数据在哪 | 用这个卷的 Pod 能否换节点 | 在 CSI 里的体现 |
| --- | --- | --- | --- |
| 远端 | 独立的存储系统 | 能，卷跟着在新节点重新挂载（块存储要先从旧节点 detach） | 不报节点级拓扑；云盘报可用区级拓扑 |
| 本地 | 节点自己的磁盘或目录 | 不能，卷绑死在建它的节点 | `NodeGetInfo` 报节点级拓扑，PV 带 `nodeAffinity` |

两个维度组合起来，本系列用到的三个驱动各占一格：

| | 文件 | 块 |
| --- | --- | --- |
| 远端 | csi-driver-nfs（16 篇） | aws-ebs-csi-driver（17 篇），远端但受可用区约束 |
| 本地 | csi-driver-host-path（15 篇），本地目录，也能用 loop 设备模拟块卷 | hostpath 的 Block 模式只是模拟；生产里是 TopoLVM、OpenEBS LVM LocalPV 一类 |

另外两类不在这张表里：

1. 对象存储。CSI 的模型是「把一个卷挂成目录或块设备」，bucket 不符合这个模型。Kubernetes 为对象存储另起了 COSI（Container Object Storage Interface），管理的是 BucketClaim、Bucket 这一组对象，不是 PVC、PV。市面上把 S3 挂成目录的 CSI 驱动（基于 FUSE），在 CSI 眼里就是一个文件存储驱动，而且 POSIX 语义不完整。
2. 临时卷。`CSIDriver.spec.volumeLifecycleModes` 里写了 `Ephemeral` 的驱动可以被 Pod 直接内联使用，卷跟着 Pod 生灭，不经过 PVC、PV（5.1 节）。把密钥挂成文件的 Secrets Store CSI Driver 就属于这类，它和「存数据」无关，但走的是同一套 `NodePublishVolume`。

**决定 Kubernetes 走哪几步的不是驱动属于哪一类，而是它声明了哪些能力**：要不要 attach 看 `CSIDriver.attachRequired` 与 `PUBLISH_UNPUBLISH_VOLUME`，要不要 NodeStage 看 `STAGE_UNSTAGE_VOLUME`，能不能换节点看 `NodeGetInfo` 报的拓扑。分类只是帮读者猜「这类驱动通常会声明哪些能力」，第二章讲这些声明怎么生效。

### 1.5 对照：三个驱动实现了哪些

1.2 节的表是调用方视角。反过来看，三个驱动实际实现的方法子集不同，下表列出差别（没列出的方法三者都实现了）：

| 能力 | hostpath | nfs | ebs | 后果 |
| --- | --- | --- | --- | --- |
| `ControllerPublishVolume` | 只在 `--enable-attach` 时声明 | 从不声明 | 声明，真正调 EC2 的 AttachVolume | hostpath 默认走 trivialHandler——00 篇 4.2 节那个不调驱动、直接把 VolumeAttachment 标成 attached 的处理器；nfs 的 CSIDriver 干脆关掉 attach；只有 ebs 能看到真实的 attach |
| `NodeStageVolume` | 声明 `STAGE_UNSTAGE_VOLUME`，但只记账 | 不声明 | 声明，找设备、格式化、挂到全局目录 | hostpath 与 ebs 都是两级挂载，但 hostpath 的第一级不挂任何东西；nfs 一级挂载 |
| 拓扑 | 节点级 `topology.hostpath.csi/node` | 不报 | 可用区级 `topology.kubernetes.io/zone` | 决定 PV 的 `nodeAffinity` 是钉住一台机器、一个可用区，还是不限 |
| `GetCapacity` | 声明并实现 | 不声明 | 不声明 | 只有 hostpath 有实现；示例清单既没写 `storageCapacity: true` 也没带 `--enable-capacity`，所以默认都不上报 |
| `ControllerModifyVolume` | 只在 `--enable-controller-modify-volume` 时声明 | 不声明 | 声明 `MODIFY_VOLUME` | 只有 ebs 默认支持 VolumeAttributesClass，能在线改 IOPS 而不重建卷 |
| `NodeGetVolumeHealth` | 声明 `GET_VOLUME_HEALTH` | 不声明 | 不声明（只在 controller 侧声明健康能力） | 只有 hostpath 能在节点侧上报单卷健康 |
| `NodeGetStorageHealth` | 声明 `GET_STORAGE_HEALTH` | 不声明 | 不声明 | 只有 hostpath 能上报后端存储健康 |

表格第三行的 `GetCapacity` 有一个容易看漏的调用方。它不由 provisioner 主流程调用，而是 external-provisioner 的容量控制器在用，`pkg/controller/controller.go:1743` 和 `pkg/capacity/capacity.go:607` 各有一处调用。容量控制器再把结果写进 `CSIStorageCapacity` 对象，调度器的 VolumeBinding 插件读它做容量检查。nfs 不声明这个能力，即使开了 `--enable-capacity` 也无法上报。

## 二、能力协商：声明决定行为

上一节说规范只要求驱动如实报告能力。本节看「如实报告」在代码里长什么样，以及哪一层能力被谁读取、改变了什么。

### 2.1 三层能力

驱动的能力分三层，查询用的 RPC 和读取方都不一样：

1. Plugin 层：`Identity.GetPluginCapabilities`，报告有没有 Controller service、是否受拓扑约束、是否支持 group snapshot。读取方是四个 controller 端 sidecar。
2. Controller 层：`Controller.ControllerGetCapabilities`，报告支持哪些卷操作。读取方是 external-provisioner、attacher、resizer、snapshotter。
3. Node 层：`Node.NodeGetCapabilities`，报告支持哪些节点操作。读取方是 kubelet。

三层是嵌套关系：Plugin 层回答「有没有 Controller 这一半」，Controller 和 Node 层回答「这一半里支持哪些方法」。所以任何 sidecar 启动时都先查 Plugin 层，只有报告了 Controller service 才继续查 Controller 层。

external-provisioner、external-attacher、external-resizer 三个 controller 端 sidecar 的启动检查都能在 `main.go` 里找到同构的写法，external-attacher 的最完整：

```go {linenos=inline}
// external-attacher/cmd/csi-attacher/main.go
	supportsService, err := supportsPluginControllerService(cancelationCtx, csiConn)
	if err != nil {
		logger.Error(err, "Failed to check if the CSI Driver supports the CONTROLLER_SERVICE")
		klog.FlushAndExit(klog.ExitFlushTimeout, 1)
	}

	var (
		supportsAttach                    bool
		supportsReadOnly                  bool
		supportsListVolumesPublishedNodes bool
		supportsSingleNodeMultiWriter     bool
	)
	if !supportsService {
		handler = controller.NewTrivialHandler(clientset)
		logger.V(2).Info("CSI driver does not support Plugin Controller Service, using trivial handler")
	} else {
		supportsAttach, supportsReadOnly, supportsListVolumesPublishedNodes, supportsSingleNodeMultiWriter, err = supportsControllerCapabilities(cancelationCtx, csiConn)
		if err != nil {
			logger.Error(err, "Failed to controller capability check")
			klog.FlushAndExit(klog.ExitFlushTimeout, 1)
		}

		if supportsAttach {
			pvLister := factory.Core().V1().PersistentVolumes().Lister()
			vaLister := factory.Storage().V1().VolumeAttachments().Lister()
			csiNodeLister := factory.Storage().V1().CSINodes().Lister()
			volAttacher := attacher.NewAttacher(csiConn)
			CSIVolumeLister := attacher.NewVolumeLister(csiConn, *maxEntries)
			handler = controller.NewCSIHandler(
				// ...
			)
			logger.V(2).Info("CSI driver supports ControllerPublishUnpublish, using real CSI handler")
		} else {
			handler = controller.NewTrivialHandler(clientset)
			logger.V(2).Info("CSI driver does not support ControllerPublishUnpublish, using trivial handler")
		}
	}
```

这段代码决定了 attacher 用哪个 handler 处理 VolumeAttachment：

1. 第 2 行查 Plugin 层。查询失败直接退出，不退化成 trivialHandler —— 连不上驱动时不能假装 attach 成功。
2. 第 14–17 行：没有 Controller service 就从头用 trivialHandler，连 Controller 层都不用查。
3. 第 18 行查 Controller 层，一次拿到四个布尔值，取值来自同文件的 `supportsControllerCapabilities`（第 327 行）：`PUBLISH_UNPUBLISH_VOLUME`、`PUBLISH_READONLY`、`LIST_VOLUMES` 加 `LIST_VOLUMES_PUBLISHED_NODES`、`SINGLE_NODE_MULTI_WRITER`。
4. 第 24 行：只有声明了 `PUBLISH_UNPUBLISH_VOLUME` 才用真正的 `csiHandler`，否则用 trivialHandler。

hostpath 的清单没有传 `--enable-attach`，驱动因此不声明 `PUBLISH_UNPUBLISH_VOLUME`，走到第 34 行的 else 分支。nfs 根本不实现 controller 端 attach，同样落到 trivialHandler，只是路径不同：它在第 14 行就因为缺 `CONTROLLER_SERVICE` 跳过去了。

另外两个 sidecar 的取舍方式不同：

1. external-provisioner 的 `checkDriverCapabilities`（`pkg/controller/controller.go:452`）在缺 `CONTROLLER_SERVICE` 或 `CREATE_DELETE_VOLUME` 时返回错误，provisioner 拒绝启动相关功能，而不是降级。
2. external-resizer 的 `NewResizerFromClient`（`pkg/resizer/csi_resizer.go:44`）在缺 `CONTROLLER_SERVICE` 时返回 `controllerServiceNotSupportErr`；缺 `EXPAND_VOLUME` 但 node 端声明了 `EXPAND_VOLUME` 时，改用 `trivialResizer`，它只把请求大小当成新大小、要求文件系统 resize，不调驱动。

### 2.2 Node 层的能力被 kubelet 怎么用

2.1 节的读取方都在 Pod 里。Node 层不同：读取方是 kubelet 自己，它查到的结果直接改变 VolumeManager 的调用序列。kubelet 侧的查询全部经过同一个辅助函数：

```go {linenos=inline}
// pkg/volume/csi/csi_client.go
func (c *csiDriverClient) nodeSupportsCapability(ctx context.Context, capabilityType csipbv1.NodeServiceCapability_RPC_Type) (bool, error) {
	klog.V(4).Info(log("calling NodeGetCapabilities rpc to determine if the node service has %s capability", capabilityType))
	capabilities, err := c.nodeGetCapabilities(ctx)
	if err != nil {
		return false, err
	}

	for _, capability := range capabilities {
		if capability == nil || capability.GetRpc() == nil {
			continue
		}
		if capability.GetRpc().GetType() == capabilityType {
			return true, nil
		}
	}
	return false, nil
}
```

函数本身很简单，行为上有三点要注意：

1. 第 3 行每次调用都发一次 `NodeGetCapabilities`，kubelet 不缓存结果。挂载频率不高，这个开销可以接受，好处是驱动换版本后不用重启 kubelet。
2. 第 9–12 行跳过空条目和没有 `rpc` 字段的条目，只按类型匹配。
3. 返回 `false, nil` 和返回错误的含义不同：前者是「驱动不支持，换条路走」，后者是「查询本身失败，本次挂载失败」。

kubelet 用七种能力调用它（`STAGE_UNSTAGE_VOLUME` 有三个调用点），每一种改变的行为如下：

| 能力 | 调用点 | 声明了 | 没声明 |
| --- | --- | --- | --- |
| `STAGE_UNSTAGE_VOLUME` | `csi_attacher.go:294`、`csi_attacher.go:562`、`csi_mounter.go:184` | 先 `NodeStageVolume` 到 globalmount，再 `NodePublishVolume` 到 Pod 目录 | 直接 `NodePublishVolume` |
| `GET_VOLUME_STATS` | `csi_metrics.go:69` | 周期调 `NodeGetVolumeStats` | 跳过，卷用量为空 |
| `EXPAND_VOLUME` | `expander.go:69` | 扩容后调 `NodeExpandVolume` | 只做 controller 端扩容 |
| `VOLUME_MOUNT_GROUP` | `csi_attacher.go:368` | 由驱动负责把卷的 gid 改成 Pod 的 fsGroup | kubelet 自己递归 chown |
| `SINGLE_NODE_MULTI_WRITER` | `csi_client.go:536` | `ReadWriteOncePod` 映射成 `SINGLE_NODE_MULTI_WRITER` | 映射成 `SINGLE_NODE_WRITER` |
| `GET_VOLUME_HEALTH` | `health_client.go:80` | 调 `NodeGetVolumeHealth` | 不上报单卷健康 |
| `GET_STORAGE_HEALTH` | `health_client.go:90` | 调 `NodeGetStorageHealth` | 不上报后端存储健康 |

第四行需要展开。设不设 fsGroup 的 ownership 由两个开关共同决定：CSIDriver 的 `fsGroupPolicy` 为 `File` 时 `supportsFSGroup` 直接返回 `true`（`csi_mounter.go:474`），`None` 则不处理；具体由谁来做，看驱动是否声明 `VOLUME_MOUNT_GROUP` —— `csi_mounter.go:338` 的递归 chown 条件是 `!driverSupportsCSIVolumeMountGroup`。

换句话说，`fsGroupPolicy` 决定要不要做，`VOLUME_MOUNT_GROUP` 决定谁来做。两个例子的驱动都没有声明这个能力，所以在它们上面 `fsGroupPolicy: File` 的结果仍是 kubelet 递归 chown。

第五行解释了 `SINGLE_NODE_MULTI_WRITER` 为什么挂在 Node 层而不是 Controller 层：访问模式最终由节点上的挂载决定。两个驱动都声明了它，所以 `ReadWriteOncePod` 的卷在它们上面能正确映射成同一个模式。

**能力声明的作用不是开关功能，而是让调用方选择一条路径。** 声明了错误的能力不会报错，只会让调用方走错路 —— 比如声明了 `STAGE_UNSTAGE_VOLUME` 却不实现 `NodeStageVolume`，kubelet 会调用失败，而不是回退到一级挂载。

## 三、为什么是 sidecar

前面两节讲了规范定义什么、能力被谁读。本节回答一个架构问题：为什么 Kubernetes 不自己调驱动，而要每个驱动带一堆 sidecar。

### 3.1 调用驱动的三个前置条件

00 篇说过，控制平面组件通常不在业务节点上，看不到驱动的 socket。除这一点，调用驱动还需要三个能力，这三个能力都不属于 Kubernetes 核心：

1. 知道 RPC 语义。`CreateVolume` 返回 `ResourceExhausted` 时应该重试还是放弃、`DeleteVolume` 返回 `NotFound` 算不算成功、`ControllerPublishVolume` 的 `publish_context` 要不要传给 kubelet —— 这些细节数量大、变更频繁，写进 kube-controller-manager 就要跟着发版。
2. 有 watch API 的权限并持续运行。provisioner 要在 PVC 变化时立刻反应，attacher 要在 VolumeAttachment 变化时立刻反应，这些 watch 都需要 RBAC 授权和 leader election。
3. 能连上驱动。只有和驱动跑在同一个 Pod、或者跑在同一节点上的进程才连得上 socket。

把这三件事做成独立进程，就得到 sidecar 模式：Kubernetes 只提供 API 对象这个交接面，每个驱动按需带上对应的 sidecar 容器。

### 3.2 sidecar 的代价

sidecar 模式不是免费的。`pg-0` 的例子能看出三处代价：

1. 每个驱动都要重复部署 provisioner 与 attacher，容器数和镜像数随驱动数量线性增长。hostpath 的 `csi-hostpathplugin` 一个 Pod 里塞了七个容器（驱动、registrar、livenessprobe、attacher、provisioner、resizer、snapshotter）。
2. 新增一种卷操作要同时升级 sidecar 和驱动，版本组合变多。1.1 节提到的 spec 版本不必一致，缓解了这个问题，但 sidecar 与 Kubernetes 的 API 版本仍要匹配。
3. 故障点变多。sidecar 挂掉时对象停在中间状态，现象和驱动挂掉很像，13 篇要用日志区分。

作为回报，Kubernetes 核心代码里没有一行驱动相关的 RPC 调用 —— 除了 kubelet。kubelet 是个例外：它必须自己调 Node service，因为它就在节点上，而且挂载发生在每个 Pod 启动的关键路径上，绕不开。

### 3.3 一次建卷的时序

3.1 和 3.2 节讲的是静态结构。用一个具体时序看交接怎么进行，按顺序是 `data-pg-0` 建卷过程中各角色做的事：

1. PVC 出现 `storage-provisioner` 注解，provisioner 的 watch 事件到达，`shouldProvision` 返回 `true`（00 篇 4.1 节：注解值等于自己的驱动名，延迟绑定下还要求 `selected-node` 非空）。
2. provisioner 读 CSINode 拿拓扑键、读 StorageClass 参数，拼出 `CreateVolumeRequest`。
3. 请求发出，name 是 `pvc-7c1e2b3a-…`，`capacity_range` 取 5Gi。
4. hostpath 在本地建目录，返回 `Volume{volume_id: <uuid>}`。
5. provisioner 用响应构造 PV，`claimRef` 指向 PVC。
6. PV 创建完成，provisioner 在 PVC 上发 `ProvisioningSucceeded` 事件。

第 4 步 hostpath 返回的 `volume_id` 是 `uuid.NewUUID().String()`（`pkg/hostpath/controllerserver.go:159`），与 PV 名无关。nfs 的 `volume_id` 则把 server、baseDir、subDir、uuid 用 `#` 拼起来，`onDelete` 为 `retain` 或 `archive` 时再加一段（`pkg/nfs/controllerserver.go:914`），可以从 ID 反解出挂载参数。

05 篇会完整拆解第 2–6 步。这里只需要看到一点：整个过程中，provisioner 和驱动是在同一个 Pod 里通过 gRPC 通信，与 kube-apiserver 的交互只有读 PVC、写 PV 两次。

## 四、两种部署形态

上一节说明了 sidecar 要靠在驱动旁边。本节看两个例子的实际部署，它们代表两种典型形态。

### 4.1 hostpath：一个 StatefulSet 装下所有角色

hostpath 的清单 `deploy/kubernetes-latest/hostpath/csi-hostpath-plugin.yaml` 只有一种负载，一个单副本 StatefulSet：

```yaml {linenos=inline}
# csi-driver-host-path/deploy/kubernetes-latest/hostpath/csi-hostpath-plugin.yaml
kind: StatefulSet
apiVersion: apps/v1
metadata:
  name: csi-hostpathplugin
  namespace: default
# ...
spec:
  serviceName: "csi-hostpathplugin"
  # One replica only:
  # Host path driver only works when everything runs
  # on a single node.
  replicas: 1
# ...
      containers:
        - name: hostpath
          image: registry.k8s.io/sig-storage/hostpathplugin:v1.18.0
          args:
            - "--drivername=hostpath.csi.k8s.io"
            - "--endpoint=$(CSI_ENDPOINT)"
            - "--nodeid=$(KUBE_NODE_NAME)"
          env:
            - name: CSI_ENDPOINT
              value: unix:///csi/csi.sock
            - name: KUBE_NODE_NAME
              valueFrom:
                fieldRef:
                  fieldPath: spec.nodeName
          securityContext:
            privileged: true
        - name: node-driver-registrar
          image: registry.k8s.io/sig-storage/csi-node-driver-registrar:v2.18.0
          args:
            - --csi-address=/csi/csi.sock
            - --kubelet-registration-path=/var/lib/kubelet/plugins/csi-hostpath/csi.sock
            - --http-endpoint=:9809
        - name: liveness-probe
          image: registry.k8s.io/sig-storage/livenessprobe:v2.20.0
          args:
          - --csi-address=/csi/csi.sock
          - --health-port=9898
        - name: csi-attacher
          image: registry.k8s.io/sig-storage/csi-attacher:v4.13.0
        - name: csi-provisioner
          image: registry.k8s.io/sig-storage/csi-provisioner:v6.4.0
        - name: csi-resizer
          image: registry.k8s.io/sig-storage/csi-resizer:v2.3.0
        - name: csi-snapshotter
          image: registry.k8s.io/sig-storage/csi-snapshotter:v8.7.0
```

这份清单有几处只有 demo 驱动才会这么写：

1. 第 10–12 行的注释直接说明原因：host path 驱动只在单节点部署时有意义，因为卷就是一个本地目录。副本数因此是 1，所有角色挤在一个 Pod 里。
2. 第 21 行与第 25–28 行把 `spec.nodeName` 通过 Downward API 传成 `--nodeid`，驱动用这个值回答 `NodeGetInfo`。
3. 清单另外挂载了宿主机的 `/var/lib/kubelet/pods` 与 `/var/lib/kubelet/plugins`（代码块中省略），传播方式是 `Bidirectional`。前者让驱动能在 Pod 目录里创建 target 路径，后者让 registrar 的 socket 能出现在宿主机上。
4. 第 35 行 `--kubelet-registration-path` 指向宿主机路径 `/var/lib/kubelet/plugins/csi-hostpath/csi.sock`，这是 kubelet 后来要连的地方。

七个容器共享同一个 `/csi` 卷，所以 sidecar 调驱动用的都是 `/csi/csi.sock`。这种形态简单，但只适用于单节点。

同一仓库还有 `deploy/kubernetes-distributed`，把驱动改成每节点一个 DaemonSet：只有 provisioner、registrar、驱动、livenessprobe 四个容器，没有 attacher、resizer、snapshotter；CSIDriver 写 `attachRequired: false` 与 `storageCapacity: true`，provisioner 带 `--enable-capacity`、`--node-deployment=true`、`--strict-topology=true`。本系列的 `pg-0` 走 `kubernetes-latest` 这一套，分布式的差别只在需要说明容量与拓扑时提及。

### 4.2 nfs：controller 与 node 分开

nfs 是生产形态的样板，分成两种负载：

```yaml {linenos=inline}
# csi-driver-nfs/deploy/csi-nfs-node.yaml
kind: DaemonSet
apiVersion: apps/v1
metadata:
  name: csi-nfs-node
  namespace: kube-system
spec:
  template:
    spec:
      hostNetwork: true  # original nfs connection would be broken without hostNetwork setting
      # ...
      containers:
        - name: liveness-probe
          image: registry.k8s.io/sig-storage/livenessprobe:v2.20.0
          args:
            - --csi-address=/csi/csi.sock
            - --probe-timeout=3s
            - --http-endpoint=localhost:29653
        - name: node-driver-registrar
          image: registry.k8s.io/sig-storage/csi-node-driver-registrar:v2.18.0
          args:
            - --csi-address=/csi/csi.sock
            - --kubelet-registration-path=$(DRIVER_REG_SOCK_PATH)
            - --http-endpoint=localhost:19809
          env:
            - name: DRIVER_REG_SOCK_PATH
              value: /var/lib/kubelet/plugins/csi-nfsplugin/csi.sock
        - name: nfs
          securityContext:
            privileged: true
            capabilities:
              add: ["SYS_ADMIN"]
          args:
            - "--nodeid=$(NODE_ID)"
            - "--endpoint=$(CSI_ENDPOINT)"
```

DaemonSet 里只有三个容器：驱动、registrar、livenessprobe，没有 provisioner、attacher、resizer、snapshotter。原因是这四件事与节点无关，在 controller 端做一次就够，因此它们出现在另一个 Deployment `csi-nfs-controller` 里，与驱动容器共享 `/csi` 卷。

nfs 的 node 端有三处与 hostpath 不同的细节：

1. 第 10 行 `hostNetwork: true`，注释说明不走宿主机网络时 NFS 连接会断。NFS 服务器地址是 StorageClass 参数里的 `nfs-server.default.svc.cluster.local`，走 Pod 网络就得依赖集群 DNS 和 CNI，宿主机网络更稳。
2. 第 29–32 行是 `privileged: true` 叠加 `SYS_ADMIN`，且 `drop: ALL` 之后再 add。`mount -t nfs` 需要这个能力，`drop` 保证其余特权被清掉。
3. 驱动代码只声明了 `GET_VOLUME_STATS`、`SINGLE_NODE_MULTI_WRITER` 和 `UNKNOWN` 三个 Node 能力，没有 `STAGE_UNSTAGE_VOLUME`，因此 kubelet 只做一级挂载。

两份清单的差异都能回溯到驱动能力：nfs 不声明 attach，所以 controller 端没有 attacher；node 端只做一级挂载，所以只需要驱动、registrar 和探针三个容器。

## 五、CSIDriver：写给 kubelet 和调度器的配置

hostpath 与 nfs 的部署目录里还各有一份 CSIDriver 清单（hostpath 是 `deploy/kubernetes-latest/hostpath/csi-hostpath-driverinfo.yaml`），要单独 apply。本节看这个对象到底承载了什么。

### 5.1 字段与默认值

CSIDriver 是集群级对象，名字必须等于驱动名。它的字段只影响 Kubernetes 侧行为，不影响驱动实现：

```yaml {linenos=inline}
apiVersion: storage.k8s.io/v1
kind: CSIDriver
metadata:
  name: hostpath.csi.k8s.io
spec:
  volumeLifecycleModes:
  - Persistent
  - Ephemeral
  podInfoOnMount: true
  fsGroupPolicy: File
  # attachRequired、storageCapacity、requiresRepublish、seLinuxMount、tokenRequests 未写
```

这份清单就是 hostpath 原样的 `csi-hostpath-driverinfo.yaml`，只删了 label。三行显式字段的含义：

1. `volumeLifecycleModes` 列出驱动支持的卷类型。`Persistent` 指走 PVC/PV 的普通卷，`Ephemeral` 指 Pod 的 `volumes` 里直接声明的 `csi:` 内联卷——它没有 PVC，kubelet 在 Pod 生命周期内创建销毁；kubelet 遇到 `csi:` 卷时读这个列表决定能不能挂。
2. `podInfoOnMount: true` 让 kubelet 在 `NodePublishVolume` 的 `volume_context` 里塞入 Pod 名、命名空间、UID 等字段。hostpath 用它区分 ephemeral 卷和普通卷。
3. `fsGroupPolicy: File` 表示不区分文件系统类型、一律应用 Pod 的 fsGroup；`None` 是完全不应用。由谁执行还要看驱动有没有 `VOLUME_MOUNT_GROUP`（2.2 节）。

其余字段的默认值由 apiserver 的 `SetDefaults_CSIDriver` 补上，下表是六个常被问到的字段：

| 字段 | 默认值 | 谁读 | 读了之后改变什么 |
| --- | --- | --- | --- |
| `attachRequired` | `true` | kubelet `skipAttach`（`csi_plugin.go:988`）、AD 控制器 | `false` 时不建 VolumeAttachment，也不等 attach |
| `podInfoOnMount` | `false` | kubelet `podInfoEnabled`（`csi_plugin.go:1074`） | `true` 时 `volume_context` 多出 `csi.storage.k8s.io/pod.name` 等字段 |
| `storageCapacity` | `false` | external-provisioner 容量控制器 | `true` 时才上报 `CSIStorageCapacity`，调度器据此做容量检查 |
| `fsGroupPolicy` | `ReadWriteOnceWithFSType` | kubelet `csi_mounter.go:509` | `File` 一律应用 fsGroup，`None` 不应用；由谁执行看 `VOLUME_MOUNT_GROUP` |
| `requiresRepublish` | `false` | kubelet `RequiresRemount`（`csi_plugin.go:555`） | `true` 时 kubelet 周期重发 `NodePublishVolume` |
| `seLinuxMount` | `false` | kubelet `SupportsSELinuxContextMount`（`csi_plugin.go:767`）、KCM 的 selinuxwarning 控制器 | `true` 时用 mount 选项传 SELinux label，不再递归 relabel |

`attachRequired` 的默认值对本系列影响最大，它由 `SetDefaults_CSIDriver` 在 apiserver 写入对象时补齐：

```go {linenos=inline}
// pkg/apis/storage/v1/defaults.go
func SetDefaults_CSIDriver(obj *storagev1.CSIDriver) {
	if obj.Spec.AttachRequired == nil {
		obj.Spec.AttachRequired = new(bool)
		*(obj.Spec.AttachRequired) = true
	}
	if obj.Spec.PodInfoOnMount == nil {
		obj.Spec.PodInfoOnMount = new(bool)
		*(obj.Spec.PodInfoOnMount) = false
	}
	if obj.Spec.StorageCapacity == nil {
		obj.Spec.StorageCapacity = new(bool)
		*(obj.Spec.StorageCapacity) = false
	}
	if obj.Spec.FSGroupPolicy == nil {
		obj.Spec.FSGroupPolicy = new(storagev1.FSGroupPolicy)
		*obj.Spec.FSGroupPolicy = storagev1.ReadWriteOnceWithFSTypeFSGroupPolicy
	}
	if len(obj.Spec.VolumeLifecycleModes) == 0 {
		obj.Spec.VolumeLifecycleModes = append(obj.Spec.VolumeLifecycleModes, storagev1.VolumeLifecyclePersistent)
	}
	if obj.Spec.RequiresRepublish == nil {
		obj.Spec.RequiresRepublish = new(bool)
		*(obj.Spec.RequiresRepublish) = false
	}
	// ...
}
```

默认值的取舍方向是「保守」：

1. 第 3–6 行 `attachRequired` 默认 `true`。没写这个字段的驱动会得到完整的 attach 流程，代价是多一次 API 往返，好处是不会漏掉真正需要 attach 的场景。
2. 第 11–14 行 `storageCapacity` 默认 `false`。容量上报要驱动实现 `GetCapacity`，默认关闭避免让不支持的老驱动被调度器误判。
3. 第 19–21 行 `volumeLifecycleModes` 为空时补成 `Persistent`。不写这个字段的驱动仍能用于普通 PVC，只是不能用于 inline 卷。
4. 第 7–10 行 `podInfoOnMount` 默认 `false`。`volume_context` 里少传几个字段，驱动必须自己处理缺省。

### 5.2 hostpath 与 nfs 的字段对照

5.1 节说的是默认值。两份清单实际写了什么，正是 00 篇 1.5 节列出的三处行为差异的来源：

| 字段 | hostpath | nfs | 差异造成的现象 |
| --- | --- | --- | --- |
| `attachRequired` | 未写 → `true` | `false` | hostpath 有 VolumeAttachment，nfs 没有 |
| `podInfoOnMount` | `true` | 未写 → `false` | hostpath 的 `volume_context` 多 Pod 信息，nfs 没有 |
| `volumeLifecycleModes` | `Persistent, Ephemeral` | `Persistent` | hostpath 支持 inline 卷，nfs 不支持 |
| `fsGroupPolicy` | `File` | `File` | 两者相同 |
| `storageCapacity` | 未写 → `false` | 未写 → `false` | 两者都不上报容量 |

第一行的组合最容易被误读：hostpath `attachRequired: true`，但驱动默认不声明 `PUBLISH_UNPUBLISH_VOLUME`。00 篇 4.2 节看过结果 —— VolumeAttachment 照样创建，external-attacher 用 trivialHandler 直接标成 attached，驱动一次 RPC 都没收到。

这种「对象存在但 RPC 不发生」的组合在真实环境里很少是有意设计的。驱动作者要么关掉 `attachRequired`（像 nfs），要么打开驱动的 attach 能力并实现 `ControllerPublishVolume`，两者选一。

### 5.3 改字段要付出什么

5.2 节的对照说明字段会改变对象流。修改已部署驱动的 CSIDriver 要小心两处：

1. `attachRequired` 与 `volumeLifecycleModes` 在 apiserver 的更新校验里是不可变的（`pkg/apis/storage/validation/validation.go:484`），要改只能删掉对象重建。`syncNodeInfoFromController` 的注释也提到这一点：`CSIDriver.attachRequired is immutable, so only a new object can change the flow`（`csi_plugin.go:228`）。
2. 两个 SELinux 相关 gate 的当前状态不同：`SELinuxMountReadWriteOncePod` 在 1.36 转为 GA 并锁定默认值，`SELinuxMount` 在 1.37 转为 GA、默认开启。补默认值的那段代码仍然包在前者的 gate 里（`defaults.go:67`）。

其余字段可以原地改。kubelet 和 sidecar 都通过 informer 读 CSIDriver，改动会自动生效，不需要重启它们。

## 六、小结

本篇从接口定义讲到部署形态，结论有六点：

1. CSI 规范只定义 Identity、Controller、Node 三组 gRPC service，不规定调用方与调用时机。
2. 每个 RPC 的调用方是固定的几个程序：controller 端 sidecar、kubelet、livenessprobe。`ValidateVolumeCapabilities`、`ControllerGetVolume`、`GetSnapshot` 等在这个集合里没有调用方。
3. 能力分 Plugin、Controller、Node 三层，前两层由 sidecar 在启动时查询一次，Node 层由 kubelet 在每次操作前查询、不缓存。
4. 能力声明的意义是让调用方选择路径：attacher 据此选 trivialHandler，resizer 据此选 trivialResizer，kubelet 据此决定要不要 NodeStage。
5. sidecar 模式把「懂 RPC 语义、有 watch 权限、能连上 socket」这三件事从 Kubernetes 核心挪到驱动旁边，代价是容器多、版本组合多、故障点分散。
6. hostpath 与 nfs 的部署差异和 CSIDriver 差异都能回溯到能力声明：nfs 不声明 attach 与 stage，因此少了 attacher 和两级挂载。

`pg-0` 的时间线假定 kubelet 已经知道 node-1 上有 `hostpath.csi.k8s.io`，这个「知道」的过程就是注册。[下一篇](/posts/csi-02-registration/)从 node-driver-registrar 放下 `/var/lib/kubelet/plugins_registry/hostpath.csi.k8s.io-reg.sock` 那一刻讲起，到 CSINode 和 Node 注解写好为止。
