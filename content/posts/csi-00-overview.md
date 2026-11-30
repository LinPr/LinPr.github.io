---
title: 'csi 00 一块卷的一生：从 kubectl apply 到容器里的第一个字节'
date: 2026-11-29T00:00:00+08:00
draft: false
tags: ["kubernetes", "csi", "存储", "PV", "PVC", "sidecar", "kubelet"]
categories: ["存储"]
series: ["csi"]
author: "LinPr"
description: "一个 StatefulSet 的 PVC 从 Pending 到被 postgres 写入第一个字节，要经过 PV 控制器、调度器、external-provisioner、AD 控制器、external-attacher、kubelet 和 CSI 驱动七方接力。本篇用 pg-0 这一个例子走完整条时间线，画出组件地图，并按源码说明这些组件为什么只通过 API 对象交接、每一次交接落在哪个字段或注解上。"
---

> 先看全景：下图是本系列涉及的全部组件。上半部分的控制器互不调用，只读写 kube-apiserver 上的对象；CSI 驱动的 gRPC 只被 sidecar 和 kubelet 调用。sidecar 指和驱动容器装在同一个 Pod 里的那几个外部控制器（external-provisioner、external-attacher 这类），3.1 节会把它们逐个摆开，它们为什么必须是独立容器，[前传 4.3 节](/posts/csi-in-tree-to-csi/)讲过。后面每一篇都只放大其中一块。

{{< figure src="/images/posts/csi/00-component-map.svg" link="/images/posts/csi/00-component-map.svg" caption="组件地图：控制平面组件、sidecar、kubelet 和驱动各自读写哪些 API 对象，驱动的 gRPC 由谁调用（点击查看大图）" >}}

这套机制为什么长成这样——卷插件怎样从核心里被搬出去、FlexVolume 与 CSI 各解决了什么——是[前传](/posts/csi-in-tree-to-csi/)的内容；本篇从驱动已经存在的那一刻开始。

在 `demo` 命名空间提交一个单副本的 postgres StatefulSet，`volumeClaimTemplates` 里请求 5Gi 的 `csi-hostpath-sc`。十几秒后 `pg-0` 变成 `Running`，postgres 往 `/var/lib/postgresql/data` 写下第一个文件。用户看到的只有下面几行：

```text {linenos=inline}
$ kubectl -n demo get pvc,pod
NAME                              STATUS   VOLUME                                     CAPACITY   ACCESS MODES   STORAGECLASS
persistentvolumeclaim/data-pg-0   Bound    pvc-7c1e2b3a-5d4f-4e8a-9b6c-2f1d0e9a8b7c   5Gi        RWO            csi-hostpath-sc

NAME       READY   STATUS    RESTARTS   AGE
pod/pg-0   1/1     Running   0          14s
```

这十几秒里，至少七个组件依次接手：PV 控制器、kube-scheduler、external-provisioner、attach/detach 控制器（下文简称 AD 控制器）、external-attacher、kubelet，最后是 CSI 驱动本身。它们分布在三类进程里，彼此几乎从不直接通信。

本系列按这条时间线逐段拆开源码。本文基于 Kubernetes master 提交 `ce9710e5`（1.38 开发周期），sidecar 和驱动分别取 node-driver-registrar `8288101a`、external-provisioner `7edeeae7`（v6.4.0 之后）、external-attacher `fa0c6899`（v4.13.0 之后），以及 csi-driver-host-path、csi-driver-nfs 的 master。

全景篇不深入单个函数，只回答三个问题：

1. 这块卷从无到有经过哪些步骤，每一步由谁触发。
2. 每个组件读哪些对象、写哪些字段，驱动的 RPC 由谁调用。
3. 组件之间为什么只靠 API 对象交接，交接点具体落在哪个字段或注解上。

## 一、贯穿全系列的例子

后面十七篇都用同一套对象名，读者在任何一篇看到 `data-pg-0` 都指同一个 PVC。本节先把这些对象和它们的初始状态列清楚。

### 1.1 提交的对象

例子由一个 StorageClass 和一个 StatefulSet 组成。StorageClass 决定由哪个驱动建卷、什么时候建；StatefulSet 的 `volumeClaimTemplates` 决定 PVC 的名字和规格。

```yaml {linenos=inline}
apiVersion: storage.k8s.io/v1
kind: StorageClass
metadata:
  name: csi-hostpath-sc
provisioner: hostpath.csi.k8s.io
volumeBindingMode: WaitForFirstConsumer
allowVolumeExpansion: true
---
apiVersion: apps/v1
kind: StatefulSet
metadata:
  name: pg
  namespace: demo
spec:
  replicas: 1
  serviceName: pg
  selector:
    matchLabels: {app: pg}
  template:
    metadata:
      labels: {app: pg}
    spec:
      containers:
      - name: postgres
        image: postgres
        volumeMounts:
        - name: data
          mountPath: /var/lib/postgresql/data
  volumeClaimTemplates:
  - metadata:
      name: data
    spec:
      accessModes: ["ReadWriteOnce"]
      volumeMode: Filesystem
      storageClassName: csi-hostpath-sc
      resources:
        requests:
          storage: 5Gi
```

这份清单里有四处会在后文反复出现：

1. 第 5 行 `provisioner` 是驱动名。external-provisioner 启动时调用驱动的 `GetPluginInfo` 拿到同一个名字，只处理 provisioner 与之相等的 PVC。
2. 第 6 行 `WaitForFirstConsumer` 让建卷推迟到 Pod 选定节点之后。没有这一行，PV 控制器会在 PVC 创建时立即触发建卷。
3. 第 7 行 `allowVolumeExpansion` 是扩容篇的前提，PVC 的 `requests.storage` 只有在它为 `true` 时才允许调大。
4. 第 30–31 行与第 27 行的 `data` 对应。StatefulSet 控制器用「模板名-Pod 名」拼出 PVC 名，所以 PVC 叫 `data-pg-0`。

### 1.2 驱动具体是哪几个进程、跑在哪台机器上

集群有 `node-1`、`node-2` 两个节点。上面的 StorageClass 只写了一个名字 `hostpath.csi.k8s.io`。这个名字背后不是一个抽象的「驱动」，而是集群里一个实实在在的 Pod。csi-driver-host-path 仓库的部署脚本（`deploy/kubernetes-latest`）会创建一个单副本的 StatefulSet `csi-hostpathplugin`，于是集群里只有一个 Pod `csi-hostpathplugin-0`：

```text {linenos=inline}
$ kubectl get pod -o wide | grep hostpath
csi-hostpathplugin-0   7/7   Running   0   3d   10.244.1.5   node-1

$ kubectl get pod csi-hostpathplugin-0 -o jsonpath='{.spec.containers[*].name}'
hostpath node-driver-registrar liveness-probe csi-attacher csi-provisioner csi-resizer csi-snapshotter
```

第 2 行说明这个 Pod 被调度到了 `node-1`；第 5 行列出它的七个容器，按职责分三类：

1. `hostpath`：驱动本体，一个叫 `hostpathplugin` 的 Go 程序。它在容器里监听 unix socket `/csi/csi.sock`，对外提供 CSI 规定的 gRPC 接口（建卷、挂载等），卷的数据就放在 `node-1` 本机的目录里。后文说「驱动」，指的就是这个容器里的进程。
2. `node-driver-registrar`：把上面那个 socket 的路径报告给**本节点**的 kubelet（02 篇整篇讲它）。
3. 其余五个：`liveness-probe` 做健康检查，`csi-attacher`、`csi-provisioner`、`csi-resizer`、`csi-snapshotter` 四个是 sidecar，替 Kubernetes 去调驱动的 gRPC（01 篇讲它们）。

`node-2` 上没有这个 Pod 的任何容器：既没有 `hostpathplugin` 进程，也没有 socket 文件，也没有 registrar 去找 `node-2` 的 kubelet 报到。

原因只有一个：这套清单用的是 `replicas: 1` 的 StatefulSet，全集群只造一个 Pod。清单里没有写节点亲和，它落在 `node-1` 只是这一次调度的结果。仓库在清单里写明了这个限制——「Host path driver only works when everything runs on a single node」——它是为本地调试和跑 csi-sanity 准备的，**不是生产驱动的部署方式**。

生产驱动把同样的七类角色拆成两份负载，csi-driver-nfs 就是这样部署的：

| 负载 | 跑在哪 | 里面的容器 | 为什么这样拆 |
| --- | --- | --- | --- |
| Deployment `csi-nfs-controller` | 全集群一份，任意节点 | 驱动、`liveness-probe`、`csi-provisioner`、`csi-resizer`、`csi-snapshotter` | 建卷、扩容、快照只需要调存储后端，和 Pod 在哪个节点无关 |
| DaemonSet `csi-nfs-node` | 每个节点一份 | 驱动、`node-driver-registrar`、`liveness-probe` | 挂载必须在 Pod 所在节点本地执行，每台机器都得有驱动进程 |

{{< figure src="/images/posts/csi/00-deploy-forms.svg" link="/images/posts/csi/00-deploy-forms.svg" caption="同样七类容器的两种摆法：上面是 hostpath 的演示部署，所有角色挤在 node-1 的一个 Pod 里；下面是 nfs 的生产部署，controller 一份、node 插件每台机器一份（点击查看大图）" >}}

两份负载里的「驱动」是同一个镜像、同一个二进制，只是 controller 那份只对外提供 Controller service 的调用，node 那份只被本机的 kubelet 调用。本系列用 hostpath 的单 Pod 形态，是因为它把所有角色放在一处，读源码时不用来回切换；遇到部署形态会改变行为的地方，会单独对照 nfs 或 hostpath 的 `deploy/kubernetes-distributed`（每节点一个 DaemonSet）。

### 1.3 CSINode：每个节点都有，但内容不一样

`CSINode` 是集群级的 API 对象，名字和节点同名，**每个节点一个**。它不是驱动创建的，而是每个节点上的 kubelet 启动时自己创建的（`pkg/volume/csi/nodeinfomanager/nodeinfomanager.go` 的 `CreateCSINode`），刚创建时 `spec.drivers` 是空列表。之后只有当本节点的 registrar 来报到、kubelet 连上驱动 socket 问清楚驱动信息，kubelet 才往这个列表里追加一项。

所以两个节点的 CSINode 都存在，但内容不同：

```yaml {linenos=inline}
apiVersion: storage.k8s.io/v1
kind: CSINode
metadata:
  name: node-1
spec:
  drivers:
  - name: hostpath.csi.k8s.io
    nodeID: node-1
    topologyKeys:
    - topology.hostpath.csi/node
---
apiVersion: storage.k8s.io/v1
kind: CSINode
metadata:
  name: node-2
spec:
  drivers: []
```

两份对象的差别对应前一节的部署：

1. 第 1–10 行是 `node-1` 的 CSINode。`node-1` 上有 registrar 来报到，kubelet 连上 `hostpathplugin` 的 socket，调 `NodeGetInfo` 拿到 `nodeID` 和拓扑键，写进第 7–10 行。
2. 第 12–17 行是 `node-2` 的 CSINode。kubelet 启动时同样创建了它，但 `node-2` 上没有任何驱动容器来报到，第 17 行的列表一直是空的。

provisioner 用 PVC 的 UID 生成 PV 名，`data-pg-0` 的 UID 是 `7c1e2b3a-5d4f-4e8a-9b6c-2f1d0e9a8b7c`，PV 因此叫 `pvc-7c1e2b3a-5d4f-4e8a-9b6c-2f1d0e9a8b7c`。

### 1.4 pg-0 为什么落在 node-1：靠运气，不是靠 CSINode

一个容易想当然的结论是：调度器看到只有 `node-1` 的 CSINode 里有这个驱动，所以把 `pg-0` 放到 `node-1`。源码不支持这个结论。`WaitForFirstConsumer` 下卷还没建，调度器的 VolumeBinding 插件对「待供给的 PVC」只做两项检查：

```go {linenos=inline}
// pkg/scheduler/framework/plugins/volumebinding/binder.go
		// Check if the node can satisfy the topology requirement in the class
		if !v1helper.MatchTopologySelectorTerms(class.AllowedTopologies, labels.Set(node.Labels)) {
			logger.V(5).Info("Node cannot satisfy provisioning topology requirements of claim", "node", klog.KObj(node), "PVC", klog.KObj(claim))
			return false, true, nil, nil
		}

		// Check storage capacity.
		sufficient, capacity, err := b.hasEnoughCapacity(logger, provisioner, claim, class, node)
		// ...
```

这两项检查都不看 CSINode：

1. 第 3–6 行比较 StorageClass 的 `allowedTopologies` 与节点 label。`csi-hostpath-sc` 没写 `allowedTopologies`，任何节点都通过。
2. 第 9 行查 `CSIStorageCapacity`。这套部署没开容量上报，`hasEnoughCapacity` 直接返回「够」（04 篇 3.3 节）。

所以 `node-1`、`node-2` 都能通过 Filter，调度器选谁取决于打分。选中 `node-1` 是顺利的那条路，后文的时间线走的就是它。如果选中 `node-2`，会走进一个死胡同：

1. 调度器给 PVC 写上 `volume.kubernetes.io/selected-node: node-2`，PreBind 开始等卷。
2. external-provisioner 在 `GenerateAccessibilityRequirements`（`pkg/controller/topology.go`）里读 `node-2` 的 CSINode 取拓扑键，列表为空，返回 `no topology key found for node node-2`，PVC 上出现 `ProvisioningFailed` 事件。
3. 这个错误映射成 `ProvisioningNoChange` 而不是 `ProvisioningReschedule`（`pkg/controller/controller.go` 的 `prepareProvision`），所以 provisioner 不会删 `selected-node`，只是按退避重试。
4. 调度器的 PreBind 等满 600 秒失败，`pg-0` 回队列；下一轮 Filter 看到 PVC 上已有 `selected-node: node-2`，只放行 `node-2`（04 篇 3.1 节）。`pg-0` 就此一直 Pending，直到有人手工删掉这个注解。

**CSINode 不参与选节点，它只在建卷时被 provisioner 读。** 真正把 `pg-0` 钉在 `node-1` 上的，是建卷之后的事：hostpath 在自己所在节点建目录，返回的 `accessible_topology` 只有 `topology.hostpath.csi/node: node-1`，provisioner 把它写成 PV 的 `nodeAffinity`。从此以后，无论 `pg-0` 重建多少次，调度器都只会把它放回 `node-1`（05 篇第五章讲这一步的源码）。

这个死胡同正说明了生产驱动为什么用 DaemonSet：每个节点都有驱动、都注册了拓扑键，调度器选中哪台，provisioner 都能在那台上建卷。单 Pod 的 hostpath 只在单节点集群里没有这个问题。

### 1.5 对照用的第二个驱动

1.1 节的 StorageClass 只指向 hostpath 一个驱动。驱动实现之间的差异会改变后面的走法，比如要不要 attach、有没有 NodeStage，所以系列里再放一个 csi-driver-nfs 做对照：

```yaml {linenos=inline}
apiVersion: storage.k8s.io/v1
kind: StorageClass
metadata:
  name: nfs-csi
provisioner: nfs.csi.k8s.io
parameters:
  server: nfs-server.default.svc.cluster.local
  share: /
reclaimPolicy: Delete
volumeBindingMode: Immediate
```

第 5 行换成了 `nfs.csi.k8s.io`，第 7–8 行是传给驱动 `CreateVolume` 的参数，原样出现在请求的 `parameters` 里。第 10 行用 `Immediate`，因为 NFS 服务器对所有节点都可达，卷建在哪里与 Pod 去哪个节点无关。

两个驱动在 Kubernetes 看来有三处差异，后文讲到对应环节时会展开：

1. hostpath 的 CSIDriver 没写 `attachRequired`，默认值是 `true`，所以每次挂载都会生成 VolumeAttachment。CSIDriver 是驱动向集群声明的配置对象，VolumeAttachment 则是「某块 PV 已经附着到某台节点」的记录，由 AD 控制器创建、external-attacher 回填状态。nfs 的 CSIDriver 写了 `attachRequired: false`，整条 attach 链路被跳过，部署里也没有 external-attacher。
2. hostpath 的 Node service 声明 `STAGE_UNSTAGE_VOLUME`，kubelet 先 NodeStage 再 NodePublish。nfs 不声明这个能力，kubelet 直接 NodePublish。
3. hostpath 的卷是节点本地目录，`NodeGetInfo` 报告 `topology.hostpath.csi/node` 拓扑，卷只能在建它的节点上用。nfs 不报告拓扑，卷在任何节点都能挂。

这三处差异都不是 Kubernetes 猜出来的，而是驱动通过 CSIDriver 对象和 capability 声明出来的。它们正是 01 篇的主题。

两份驱动合起来仍有一块空白：真实块存储的 attach 与 NodeStage。hostpath 的 attach 走空处理器、NodeStage 只记账，nfs 干脆两步都没有，读者在它们的源码里看不到「把一块盘接到机器上、找到设备、格式化」。所以系列在结尾再加一份驱动：aws-ebs-csi-driver（17 篇），它声明 `attachRequired: true`，`ControllerPublishVolume` 真正调云 API，`NodeStageVolume` 真正格式化挂载，拓扑按可用区划分。三份驱动在「文件 / 块 × 本地 / 远端」里各占一格，01 篇 1.4 节给出这张分类表。

同一个集群里常见的另外两类目录——Pod 里的 `volumes.hostPath`、in-tree `local` PV 与给它做动态供给的 local-path-provisioner——都不经过 CSI，01 篇 1.3 节用三条判据把它们分开，避免把「动态供给」和「CSI」当成一回事。三个例子定下之后，下一节按时间顺序看 `pg-0` 的卷到底经历了什么。

## 二、时间线：pg-0 的十几秒

上一节给出了提交的对象。这一节先从用户能观察到的事件入手，再把事件背后每一步由谁完成排成一张表，作为全系列的目录。

### 2.1 事件里能看到什么

`kubectl describe` 把 PVC 和 Pod 上的事件按时间排出来。它是排查卷问题时最先看的东西，也是 1.1 节那十几秒唯一留在 API 里的痕迹：

```text {linenos=inline}
$ kubectl -n demo describe pvc data-pg-0
Events:
  Type    Reason                 From                                                          Message
  ----    ------                 ----                                                          -------
  Normal  WaitForFirstConsumer   persistentvolume-controller                                   waiting for first consumer to be created before binding
  Normal  ExternalProvisioning   persistentvolume-controller                                   Waiting for a volume to be created either by the external provisioner 'hostpath.csi.k8s.io' or manually by the system administrator. If volume creation is delayed, please verify that the provisioner is running and correctly registered.
  Normal  Provisioning           hostpath.csi.k8s.io_csi-hostpathplugin-0_<id>                 External provisioner is provisioning volume for claim "demo/data-pg-0"
  Normal  ProvisioningSucceeded  hostpath.csi.k8s.io_csi-hostpathplugin-0_<id>                 Successfully provisioned volume pvc-7c1e2b3a-5d4f-4e8a-9b6c-2f1d0e9a8b7c

$ kubectl -n demo describe pod pg-0
Events:
  Type    Reason                  From                     Message
  ----    ------                  ----                     -------
  Normal  Scheduled               default-scheduler        Successfully assigned demo/pg-0 to node-1
  Normal  SuccessfulAttachVolume  attachdetach-controller  AttachVolume.Attach succeeded for volume "pvc-7c1e2b3a-5d4f-4e8a-9b6c-2f1d0e9a8b7c"
  Normal  Pulled                  kubelet                  Container image "postgres" already present on machine
  Normal  Started                 kubelet                  Started container postgres
```

这组事件来自五个不同的组件，排列顺序本身就是一条时间线：

1. 第 5 行是 PV 控制器第一次处理 `data-pg-0` 时发的。此时还没有 Pod 用它，WaitForFirstConsumer 模式下 PV 控制器什么都不做。
2. 第 6 行同样来自 PV 控制器，但已经是 `pg-0` 被调度之后。它给 PVC 写上了 `volume.kubernetes.io/storage-provisioner` 注解，然后宣布「等外部 provisioner」。
3. 第 7–8 行的 `From` 是 external-provisioner 的身份（驱动名加 Pod 名），它调完驱动的 `CreateVolume`，创建了 PV。
4. 第 14 行在 PVC 的第 6 行之前发生：调度器先选中 `node-1`，PV 控制器才开始等 provisioner。
5. 第 15 行来自 kube-controller-manager 里的 AD 控制器，表示 VolumeAttachment 已被标记为 attached。
6. 第 16–17 行之前，kubelet 已经完成了 NodeStage 和 NodePublish，否则容器不会启动。

事件里少了很多步骤：调度器写 `selected-node` 注解、PV 和 PVC 互相绑定、external-attacher 改 VolumeAttachment 状态、kubelet 调驱动的两次 RPC，都不发事件。**事件只是一部分组件留下的路标，完整的交接记录在对象字段里。** 下一小节把这些隐藏步骤补全。

### 2.2 完整的十四步

2.1 节的事件只覆盖了一半的步骤。把每个组件写下的字段补进去，`pg-0` 从提交到写入第一个字节是下面这十四步，「改了什么」一列就是下一步的触发条件：

| 步 | 组件 | 看到什么 | 做什么、改了什么 | 详见 |
| --- | --- | --- | --- | --- |
| 0 | node-driver-registrar、kubelet | 驱动 Pod 在 node-1 启动 | node-1 的 CSINode 出现 `hostpath.csi.k8s.io`，该 Node 加注解和拓扑 label | [02](/posts/csi-02-registration/) |
| 1 | StatefulSet 控制器 | StatefulSet `pg` | 先建 PVC `data-pg-0`，再建 Pod `pg-0` | [03](/posts/csi-03-pv-controller/) |
| 2 | PV 控制器 | PVC 无 `selected-node` | 发 `WaitForFirstConsumer` 事件，不建卷 | [03](/posts/csi-03-pv-controller/) |
| 3 | kube-scheduler | Pod `pg-0` 未调度 | 选中 node-1，给 PVC 写 `volume.kubernetes.io/selected-node: node-1`，PreBind 等 PVC 绑定 | [04](/posts/csi-04-scheduler/) |
| 4 | PV 控制器 | PVC 有 `selected-node` | 写 `volume.kubernetes.io/storage-provisioner: hostpath.csi.k8s.io` | [03](/posts/csi-03-pv-controller/) |
| 5 | external-provisioner | 注解是自己的驱动名 | 调 `CreateVolume`，建 PV，`claimRef` 指向 PVC | [05](/posts/csi-05-provisioning/) |
| 6 | PV 控制器 | PV 的 `claimRef` 指向 PVC | PVC 写 `spec.volumeName`，双方 `status.phase` 变成 `Bound` | [06](/posts/csi-06-binding-and-attach/) |
| 7 | kube-scheduler | PVC `Bound` | PreBind 返回成功，写 Pod 的 `spec.nodeName: node-1` | [04](/posts/csi-04-scheduler/) |
| 8 | AD 控制器 | node-1 上有 Pod 用这块卷 | 建 VolumeAttachment `csi-<sha256>` | [06](/posts/csi-06-binding-and-attach/) |
| 9 | external-attacher | 新的 VolumeAttachment | 驱动支持时调 `ControllerPublishVolume`，写 `status.attached: true` | [06](/posts/csi-06-binding-and-attach/) |
| 10 | AD 控制器 | `status.attached` 为 `true` | 写 node-1 的 `status.volumesAttached`，发 `SuccessfulAttachVolume` | [06](/posts/csi-06-binding-and-attach/) |
| 11 | kubelet VolumeManager | Pod 分到本节点 | desiredStateOfWorld 加入这块卷，等 attach 完成 | [07](/posts/csi-07-kubelet-volume-manager/) |
| 12 | kubelet → 驱动 | 卷已 attach | `NodeStageVolume` 把卷挂到节点级的 globalmount 目录，再 `NodePublishVolume` 挂进 Pod 的卷目录 | [08](/posts/csi-08-stage-and-publish/) |
| 13 | kubelet → 容器运行时 | 卷已 mount | 把 Pod 目录 bind mount 进容器的 `/var/lib/postgresql/data` | [08](/posts/csi-08-stage-and-publish/) |

这张表有两个规律，后文的源码会反复印证：

1. 相邻两步之间没有函数调用。第 3 步的调度器写完注解就返回，第 4 步的 PV 控制器是在自己的 informer 里看到 PVC 更新后才动手的。
2. 只有第 5、9、12 步会碰到驱动，而发起这三次调用的都不是 Kubernetes 核心控制器，而是 sidecar 和 kubelet。

Pod 跑起来之后，卷还要被监控、扩容、做快照，最后随 PVC 删除而回收，这些是 09–12 篇的内容。时间线给出了步骤，下一节把执行这些步骤的组件放到一张地图上。

## 三、组件地图

上一节的表按时间排列。文首的组件地图换了一个角度，按「进程在哪、读写什么、调谁」排列。本节说明这张图的三层结构，以及为什么驱动的调用方只有 sidecar 和 kubelet。

### 3.1 三类进程

地图上半部分、中间、下半部分对应三类进程，它们的部署位置决定了谁能访问驱动的 unix socket：

1. 控制平面组件：StatefulSet 控制器、PV 控制器、AD 控制器都在 kube-controller-manager 里，调度器单独一个进程。它们通常不在业务节点上，也不知道任何驱动的 socket 在哪。
2. 驱动 controller 端 Pod：驱动容器加 external-provisioner、attacher、resizer、snapshotter 四个 sidecar，同一个 Pod 内通过 emptyDir 或 hostPath 共享 `/csi/csi.sock`。
3. 驱动 node 端 Pod：每个节点一个，驱动容器加 node-driver-registrar，socket 放在宿主机的 `/var/lib/kubelet/plugins/<驱动>/csi.sock`，同节点的 kubelet 能直接访问。

hostpath 的部署把第 2、3 类合在一个单副本 StatefulSet `csi-hostpathplugin` 里，清单注释写明「Host path driver only works when everything runs on a single node」，本系列的时间线按这一套讲。仓库里还有一套 `deploy/kubernetes-distributed`，controller 端是 Deployment、node 端是 DaemonSet，行为差别集中在扩容、容量上报和 `--node-deployment` 模式，遇到时单独说明。nfs 则是标准拆法：controller 端是 Deployment `csi-nfs-controller`，node 端是 DaemonSet `csi-nfs-node`。

**驱动的 socket 只在驱动 Pod 和它所在节点上可见，这是控制平面组件无法直接调用驱动的物理原因。** 下一小节看谁在调用驱动。

### 3.2 谁调用驱动

3.1 节说明了 socket 的可见范围。驱动的每个 RPC 都有固定的调用方，下表列出 `pg-0` 一生中被调用的 RPC：

| 调用方 | 在哪 | 调用的 RPC（本例） | 触发它的对象变化 |
| --- | --- | --- | --- |
| external-provisioner | controller 端 Pod | `CreateVolume`、`DeleteVolume` | PVC 的 `storage-provisioner` 注解；PV 删除 |
| external-attacher | controller 端 Pod | `ControllerPublishVolume`、`ControllerUnpublishVolume` | VolumeAttachment 创建、删除 |
| external-resizer | controller 端 Pod | `ControllerExpandVolume` | PVC `spec.resources.requests.storage` 变大 |
| external-snapshotter | controller 端 Pod | `CreateSnapshot`、`DeleteSnapshot` | VolumeSnapshotContent 创建、删除 |
| node-driver-registrar | node 端 Pod | `GetPluginInfo` | 容器启动 |
| kubelet | 节点上 | `NodeGetInfo`、`NodeStageVolume`、`NodePublishVolume`、`NodeGetVolumeStats` 等 | 驱动注册、Pod 分到本节点 |

表里每个 sidecar 都是同一个模式：watch 一种 API 对象，看到变化就调对应的 RPC，再把结果写回对象。01 篇会解释 CSI 规范为什么只定义 RPC、不规定谁来调，以及 Kubernetes 为什么用 sidecar 而不是把调用写进 kube-controller-manager。

地图解释了每个组件在哪、调谁，但还没有回答它们之间怎么协作。下一节回到 API 对象，看交接的规则和具体落点。

## 四、交接规则：只通过 API 对象

组件地图里所有组件都只连着 kube-apiserver。本节用三处交接的源码说明这条规则怎么落地：上游组件只写字段，下游组件只看字段，中间没有回调，也没有 RPC。

### 4.1 调度器到 PV 控制器到 provisioner

时间线第 3–5 步是一次三方接力：调度器选好节点后，provisioner 才能在正确的节点上建卷。调度器在 VolumeBinding 插件的 `AssumePodVolumes` 里给待建卷的 PVC 打上节点注解：

```go {linenos=inline}
// pkg/scheduler/framework/plugins/volumebinding/binder.go
	// Assume PVCs
	newProvisionedPVCs := []*DynamicProvision{}
	for _, dynamicProvision := range podVolumes.DynamicProvisions {
		// The claims from method args can be pointing to watcher cache. We must not
		// modify these, therefore create a copy.
		claimClone := dynamicProvision.PVC.DeepCopy()
		metav1.SetMetaDataAnnotation(&claimClone.ObjectMeta, volume.AnnSelectedNode, nodeName)
		err = b.pvcCache.Assume(claimClone)
		// ...
```

这段代码只改了内存里的副本：

1. 第 4 行遍历需要动态建卷的 PVC，本例只有 `data-pg-0`。
2. 第 7 行先 `DeepCopy`，因为参数里的 PVC 可能直接指向 informer 缓存，改它会污染缓存。
3. 第 8 行写上 `volume.kubernetes.io/selected-node: node-1`。
4. 第 9 行把副本放进调度器自己的 assume 缓存。真正写回 apiserver 发生在 PreBind 阶段，04 篇会讲。

PVC 更新被 PV 控制器的 informer 收到后，`provisionClaimOperationExternal` 不调 provisioner，只再写一个注解：

```go {linenos=inline}
// pkg/controller/volume/persistentvolume/pv_controller.go
	// Set provisionerName to external provisioner name by setClaimProvisioner
	var err error
	provisionerName := storageClass.Provisioner
	// ...
	// Add provisioner annotation so external provisioners know when to start
	newClaim, err := ctrl.setClaimProvisioner(ctx, claim, provisionerName)
	if err != nil {
		// Save failed, the controller will retry in the next sync
		strerr := fmt.Sprintf("Error saving claim: %v", err)
		// ...
		ctrl.eventRecorder.Event(claim, v1.EventTypeWarning, events.ProvisioningFailed, strerr)
		return provisionerName, err
	}
	claim = newClaim
	msg := fmt.Sprintf("Waiting for a volume to be created either by the external provisioner '%s' "+
		"or manually by the system administrator. If volume creation is delayed, please verify that "+
		"the provisioner is running and correctly registered.", provisionerName)
	// External provisioner has been requested for provisioning the volume
	// Report an event and wait for external provisioner to finish
	ctrl.eventRecorder.Event(claim, v1.EventTypeNormal, events.ExternalProvisioning, msg)
	// ...
```

PV 控制器在这一步的全部工作分三件事：

1. 第 4 行取 StorageClass 的 `provisioner`，本例是 `hostpath.csi.k8s.io`。
2. 第 7 行 `setClaimProvisioner` 把它写进 PVC 的 `volume.kubernetes.io/storage-provisioner` 注解，写失败（第 8–13 行）就等下一轮 sync 重试。
3. 第 16–21 行发出 2.1 节看到的 `ExternalProvisioning` 事件，然后返回。PV 控制器不知道 provisioner 是否存在，也不等它。

注解写上之后，轮到 external-provisioner。它内置的 sig-storage-lib-external-provisioner 用 `shouldProvision` 判断一个 PVC 归不归自己管：

```go {linenos=inline}
// external-provisioner/vendor/sigs.k8s.io/sig-storage-lib-external-provisioner/v13/controller/controller.go
func (ctrl *ProvisionController) shouldProvision(ctx context.Context, claim *v1.PersistentVolumeClaim) (bool, error) {
	if claim.Spec.VolumeName != "" {
		return false, nil
	}

	if qualifier, ok := ctrl.provisioner.(Qualifier); ok {
		if !qualifier.ShouldProvision(ctx, claim) {
			return false, nil
		}
	}

	provisioner, found := claim.Annotations[annStorageProvisioner]
	if !found {
		provisioner, found = claim.Annotations[annBetaStorageProvisioner]
	}

	if found {
		if ctrl.knownProvisioner(provisioner) {
			claimClass := util.GetPersistentVolumeClaimClass(claim)
			class, err := ctrl.getStorageClass(claimClass)
			if err != nil {
				return false, err
			}
			if class.VolumeBindingMode != nil && *class.VolumeBindingMode == storage.VolumeBindingWaitForFirstConsumer {
				// When claim is in delay binding mode, annSelectedNode is
				// required to provision volume.
				// Though PV controller set annStorageProvisioner only when
				// annSelectedNode is set, but provisioner may remove
				// annSelectedNode to notify scheduler to reschedule again.
				if selectedNode, ok := claim.Annotations[annSelectedNode]; ok && selectedNode != "" {
					return true, nil
				}
				return false, nil
			}
			return true, nil
		}
	}

	return false, nil
}
```

判断条件全部来自 PVC 对象本身，按顺序有四道：

1. 第 3–5 行：`spec.volumeName` 已经有值说明 PVC 绑定过了，不再建卷。
2. 第 13–16 行：读 `storage-provisioner` 注解，没有就退回读 beta 版注解。没有注解的 PVC 一律不管，哪怕 StorageClass 指向自己。
3. 第 19 行：`knownProvisioner` 比较注解值和自己启动时从驱动 `GetPluginInfo` 拿到的名字。
4. 第 25–35 行：WaitForFirstConsumer 模式下还要求 `selected-node` 非空。注释说明了原因：建卷结果为 `ProvisioningReschedule` 时，provisioner 会在 `rescheduleProvisioning`（同文件第 1393 行）里删掉 `selected-node`，通知调度器重新选节点，此时即使 `storage-provisioner` 注解还在也不能建。

调度器、PV 控制器、provisioner 三方都没有调用对方，靠的是 PVC 上的两个注解。**任何一方重启后，只要重新 list 一遍 PVC，就能从注解恢复出接力进行到哪一步。**

### 4.2 AD 控制器到 external-attacher

4.1 节的交接落在注解上。attach 这一段的交接对象是专门为此设计的 VolumeAttachment，第 8 步由 AD 控制器通过 CSI in-tree 插件的 `csiAttacher.Attach` 创建它：

```go {linenos=inline}
// pkg/volume/csi/csi_attacher.go
func (c *csiAttacher) Attach(spec *volume.Spec, nodeName types.NodeName) (string, error) {
	// ...
	node := string(nodeName)
	attachID := getAttachmentName(pvSrc.VolumeHandle, pvSrc.Driver, node)

	attachment, err := c.plugin.volumeAttachmentLister.Get(attachID)
	// ...
	if attachment == nil {
		var vaSrc storage.VolumeAttachmentSource
		// ...
			// regular PV scenario - use PV name to populate VA source
			pvName := spec.PersistentVolume.GetName()
			vaSrc = storage.VolumeAttachmentSource{
				PersistentVolumeName: &pvName,
			}
		// ...
		attachment := &storage.VolumeAttachment{
			ObjectMeta: metav1.ObjectMeta{
				Name: attachID,
			},
			Spec: storage.VolumeAttachmentSpec{
				NodeName: node,
				Attacher: pvSrc.Driver,
				Source:   vaSrc,
			},
		}

		_, err = c.k8s.StorageV1().VolumeAttachments().Create(context.TODO(), attachment, metav1.CreateOptions{})
		// ...
	}

	// Attach and detach functionality is exclusive to the CSI plugin that runs in the AttachDetachController,
	// and has access to a VolumeAttachment lister that can be polled for the current status.
	if err := c.waitForVolumeAttachmentWithLister(spec, pvSrc.VolumeHandle, attachID, c.watchTimeout); err != nil {
		return "", err
	}
	// ...
}

// getAttachmentName returns csi-<sha256(volName,csiDriverName,NodeName)>
func getAttachmentName(volName, csiDriverName, nodeName string) string {
	result := sha256.Sum256([]byte(fmt.Sprintf("%s%s%s", volName, csiDriverName, nodeName)))
	return fmt.Sprintf("csi-%x", result)
}
```

AD 控制器这一侧的动作分三步：

1. 第 5 行用 `VolumeHandle`、驱动名和节点名算出确定的对象名，第 42–44 行是算法：三者拼接后取 sha256。同一块卷挂到同一节点，名字永远相同，所以第 7 行查缓存、第 29 行遇到 AlreadyExists 都能安全重入。
2. 第 18–27 行填 `spec`：`attacher` 是驱动名，external-attacher 靠它筛选自己的对象；`source.persistentVolumeName` 指向 PV。
3. 第 35 行只等 `status.attached` 变化，不调驱动。等待的另一端是 external-attacher。

hostpath 默认不声明 `PUBLISH_UNPUBLISH_VOLUME`，external-attacher 启动时据此选用 trivialHandler，它处理 VolumeAttachment 的方式是直接标成已 attach：

```go {linenos=inline}
// external-attacher/pkg/controller/trivial_handler.go
func (h *trivialHandler) SyncNewOrUpdatedVolumeAttachment(ctx context.Context, va *storage.VolumeAttachment) {
	logger := klog.FromContext(ctx)
	ctx = klog.NewContext(ctx, logger)
	logger.V(4).Info("Trivial sync started")
	if !va.Status.Attached {
		// mark as attached
		if _, err := markAsAttached(ctx, h.client, va, nil); err != nil {
			logger.Error(err, "Error saving VolumeAttachment as attached")
			h.vaQueue.AddRateLimited(va.Name)
			return
		}
		logger.V(2).Info("Marked VolumeAttachment as attached")
	}
	h.vaQueue.Forget(va.Name)
}
```

trivialHandler 的逻辑只有一条分支：

1. 第 6 行：`status.attached` 还是 `false` 时调 `markAsAttached` 写回 `true`，不发任何 RPC。
2. 第 8–11 行：写失败就按限速重新入队。
3. 第 15 行：成功后清掉这个对象的重试计数。

这说明 VolumeAttachment 的存在与驱动是否真的需要 attach 是两回事。hostpath 的 `attachRequired` 默认为 `true`，于是对象照样创建、照样等待，只是由 sidecar 空转一次。nfs 把 `attachRequired` 设为 `false`，AD 控制器根本不建这个对象。

### 4.3 交接点总表

4.1 和 4.2 节各看了一处交接。整条生命周期的所有交接点汇总如下，表里的字符串都是源码常量的原值，排查时可以直接 `kubectl get -o yaml` 对照：

| 交接点 | 所在对象 | 写入方 | 读取方 | 定义位置 |
| --- | --- | --- | --- | --- |
| `volume.kubernetes.io/selected-node` | PVC 注解 | kube-scheduler（建卷失败时由 provisioner 删除） | PV 控制器、external-provisioner | `component-helpers/storage/volume/pv_helpers.go` `AnnSelectedNode` |
| `volume.kubernetes.io/storage-provisioner` | PVC 注解 | PV 控制器 | external-provisioner | 同上 `AnnStorageProvisioner` |
| `pv.kubernetes.io/provisioned-by` | PV 注解 | external-provisioner | PV 控制器（删除时判断是否动态创建） | 同上 `AnnDynamicallyProvisioned` |
| `spec.claimRef` / `spec.volumeName` | PV / PVC | provisioner 预绑定，PV 控制器补全 | PV 控制器、调度器 | `core/v1` 类型 |
| `pv.kubernetes.io/bind-completed`、`bound-by-controller` | PVC / PV 注解 | PV 控制器 | PV 控制器自身 | 同上 `AnnBindCompleted`、`AnnBoundByController` |
| `spec.nodeName` | Pod | kube-scheduler | AD 控制器、kubelet | `core/v1` 类型 |
| VolumeAttachment `spec` | VolumeAttachment | AD 控制器 | external-attacher | `pkg/volume/csi/csi_attacher.go` `Attach` |
| VolumeAttachment `status.attached` | VolumeAttachment | external-attacher | AD 控制器 | `external-attacher/pkg/controller` |
| `status.volumesAttached` | Node | AD 控制器 | kubelet VolumeManager | `core/v1` 类型 |
| `csi.volume.kubernetes.io/nodeid` | Node 注解 | kubelet nodeinfomanager | 给用户和排查用；attacher 从 `CSINode.spec.drivers[].nodeID` 取同一个值 | `nodeinfomanager.go` `annotationKeyNodeID` |
| `spec.drivers[]` | CSINode | kubelet nodeinfomanager | kube-scheduler（拓扑与卷数上限）、external-attacher（`nodeID`）、external-provisioner（`topologyKeys`） | `nodeinfomanager.go` `installDriverToCSINode` |
| `external-provisioner.volume.kubernetes.io/finalizer` | PV finalizer | external-provisioner | external-provisioner 自身 | `pv_helpers.go` `PVDeletionProtectionFinalizer` |

表里最容易忽略的是最后三行：它们在 `pg-0` 出现之前就已写好，或者在卷删除时才起作用。CSINode 和 Node 注解是驱动注册的产物（02 篇），finalizer 保证 PV 不会在驱动删卷之前消失（12 篇）。

### 4.4 交接为什么不怕乱序

4.3 节的表说明交接点在哪。本节回答另一个问题：既然组件之间没有同步调用，彼此看到更新的顺序就不确定，系统为什么不乱。下表是 `pg-0` 时间线里最紧凑的一段，两列分别是实际发生的事和各组件当时缓存里看到的 PVC：

| 时刻 | 发生的事 | PV 控制器缓存里的 PVC | provisioner 缓存里的 PVC |
| --- | --- | --- | --- |
| t0 | StatefulSet 控制器创建 PVC | 无注解 | 无注解 |
| t1 | 调度器 PreBind 写入 `selected-node` | 尚未收到更新 | 尚未收到更新 |
| t2 | provisioner 先收到更新 | 尚未收到更新 | 有 `selected-node`，无 `storage-provisioner` |
| t3 | provisioner 调 `shouldProvision` | 尚未收到更新 | 4.1 节代码第 13–16 行找不到注解，返回 `false` |
| t4 | PV 控制器收到更新，写 `storage-provisioner` | 两个注解都有 | 尚未收到更新 |
| t5 | provisioner 收到第二次更新 | 两个注解都有 | 两个注解都有，`shouldProvision` 返回 `true`，开始 `CreateVolume` |

这段走查展示了交接规则的三条前提：

1. 每个组件只按自己缓存里对象的当前状态做决定，不依赖「刚才发生过什么」。t3 时 provisioner 看不到注解就不动，并不需要知道调度器已经选完节点。
2. 每次写对象都会产生一次新的 watch 事件，下游迟早会看到最新状态。t5 就是 t4 那次写入带来的。
3. 操作可以重复执行。4.2 节的 VolumeAttachment 名字固定，重复 `Create` 只会得到 AlreadyExists；provisioner 对同一个 PVC 只会建出同一个名字的 PV。

**只要每一步都是「读当前状态、写下一个状态」并且可重入，任意乱序和重启都只会推迟结果，不会改变结果。** 这也是 13 篇排障的基本方法：看对象停在哪个状态，就知道是哪个组件没有接手。

## 五、系列路线图

前四节从例子、时间线、组件地图和交接规则四个角度看了同一个过程。后面的文章按时间线逐段展开，每篇对应 2.2 节表里的一到两步：

| 篇 | 主题 | 回答的问题 |
| --- | --- | --- |
| [01](/posts/csi-01-spec-and-shape/) | CSI 规范与 sidecar 模式 | 三个 service 各有哪些 RPC，谁调用；CSIDriver 字段由谁读取 |
| [02](/posts/csi-02-registration/) | 驱动注册 | kubelet 怎么发现节点上的驱动，CSINode 和 Node 注解怎么写出来 |
| [03](/posts/csi-03-pv-controller/) | PV 控制器与 WaitForFirstConsumer | PVC 为什么一直 Pending，`storage-provisioner` 注解何时写上 |
| [04](/posts/csi-04-scheduler/) | 调度器 | VolumeBinding 怎么按拓扑和容量选节点，PreBind 等什么 |
| [05](/posts/csi-05-provisioning/) | external-provisioner | `CreateVolume` 的请求怎么拼，PV 怎么生成 |
| [06](/posts/csi-06-binding-and-attach/) | 绑定与 attach | PV 和 PVC 怎么互相绑定，AD 控制器和 external-attacher 怎么配合 |
| [07](/posts/csi-07-kubelet-volume-manager/) | kubelet VolumeManager | 记录「该挂哪些卷」「已挂哪些卷」的两份缓存与 reconciler 怎么决定何时挂载 |
| [08](/posts/csi-08-stage-and-publish/) | NodeStage 与 NodePublish | 两次挂载各挂到哪个目录，为什么要分两步 |
| [09](/posts/csi-09-runtime/) | 运行期 | 卷用量统计、健康检查、节点故障时卷怎么处理 |
| [10](/posts/csi-10-expansion/) | 扩容 | 从改 PVC 到文件系统变大，controller 端和 node 端各做什么 |
| [11](/posts/csi-11-snapshot-and-clone/) | 快照与克隆 | `data-pg-0-snap1` 怎么建出来，怎么从快照或 PVC 克隆新卷 |
| [12](/posts/csi-12-teardown/) | 删除与 finalizer | Pod、PVC、PV 删除时各组件按什么顺序收尾 |
| [13](/posts/csi-13-troubleshooting/) | 排障 | 卷卡在某一步时看哪个对象、哪个组件的日志 |
| [14](/posts/csi-14-sanity-and-checklist/) | csi-sanity 与清单 | 怎么用 csi-sanity 验收一个驱动，上线前检查什么 |
| [15](/posts/csi-driver-hostpath-source/) | 通读 hostpath 驱动 | 参考实现从 main 到每个 RPC 怎么组织，照抄要改哪几处 |
| [16](/posts/csi-driver-nfs-source/) | 通读 nfs 驱动 | 无状态驱动怎么把信息编进卷 ID，两份实现差在哪 |
| [17](/posts/csi-driver-ebs-source/) | 通读 aws-ebs 驱动 | 真实云盘的 attach、NodeStage、可用区拓扑与挂载上限，三份驱动的能力对照 |

01、02 篇不在时间线上，它们讲的是 `pg-0` 出现之前就要准备好的东西：驱动实现了什么、在节点上登记了什么。15–17 篇也不在时间线上，它们把镜头转回驱动内部，用两份真实实现收尾。

## 六、小结

本文用 `pg-0` 一个例子把整个系列串起来，结论有四点：

1. 一块卷从 PVC 到容器内可写，经过十四步，涉及七个组件，只有建卷、attach、节点挂载三处会调用驱动。
2. 驱动的调用方只有 sidecar 和 kubelet，因为驱动的 unix socket 只在驱动 Pod 和所在节点可见。
3. 组件之间只通过 API 对象交接，交接点是 4.3 节表里的注解、字段和 VolumeAttachment 对象。
4. 每一步都按缓存里的当前状态决策并且可重入，所以乱序和重启不会破坏结果，排障也可以按「对象停在哪一步」来定位。

时间线的每一步都假设驱动已经部署好，而且 kubelet 和 sidecar 知道它能做什么。[下一篇](/posts/csi-01-spec-and-shape/)从 CSI 规范本身讲起：三个 service 的 RPC 由谁调用，capability 和 CSIDriver 字段怎么改变 Kubernetes 的行为。

