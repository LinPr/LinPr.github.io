---
title: 'csi 17 通读 aws-ebs-csi-driver：云盘驱动的 attach、NodeStage 与可用区拓扑'
date: 2026-11-29T02:50:00+08:00
draft: false
tags: ["kubernetes", "csi", "存储", "EBS", "attach", "拓扑"]
categories: ["存储"]
series: ["csi"]
author: "LinPr"
description: "hostpath 的 attach 走 trivialHandler、NodeStage 只记一条路径，nfs 干脆没有这两步。本篇用 aws-ebs-csi-driver 把它们补上：节点身份从实例元数据服务来，可用区拓扑决定卷建在哪，ControllerPublishVolume 真正调 EC2 AttachVolume 并等待 attached，NodeStageVolume 按卷 ID 找到 NVMe 设备、格式化后挂到全局目录，最后对照三份驱动的能力差别。"
---

[15](/posts/csi-driver-hostpath-source/) 与 [16](/posts/csi-driver-nfs-source/) 读过的两份驱动，有三步只是走过场：

1. hostpath 默认不声明 `PUBLISH_UNPUBLISH_VOLUME`，VolumeAttachment 由 external-attacher 的 trivialHandler 直接标成 attached，驱动一行代码都没执行（[06 篇 3.2 节](/posts/csi-06-binding-and-attach/)）；
2. hostpath 的 `NodeStageVolume` 只往 `state.json` 记一条 staging 路径，不挂载任何东西（[08 篇 2.3 节](/posts/csi-08-stage-and-publish/)）；
3. nfs 的 CSIDriver 写了 `attachRequired: false`，也不声明 `STAGE_UNSTAGE_VOLUME`，attach 与 NodeStage 两步都不存在。

所以读完前十六篇，源码里始终没有出现「把一块盘接到机器上、找到它在内核里的设备名、格式化、挂到全局目录」这条路径。本篇用 aws-ebs-csi-driver（commit `91b6fdb`）补上它。

## 一、同一个 pg-0，换到 EKS 上

EBS（Elastic Block Store）是 AWS 的网络块存储：一块 EBS 卷在 EC2 虚拟机（实例）看来就是一块磁盘，但数据存在网络另一端。

它有一条硬约束：卷属于某个可用区，只能挂到同一可用区的实例上。可用区（Availability Zone）是一个区域里相互隔离的机房，名字形如 `us-east-1a`。

### 1.1 集群与 StorageClass

贯穿全系列的 `pg-0` 不变，只把集群换成 EKS（AWS 托管的 Kubernetes），节点安排如下：

1. `node-1` 在 `us-east-1a`，EC2 实例 ID 是 `i-0123456789abcdef0`，实例类型 `m5.large`；
2. `node-2` 在 `us-east-1b`，实例 ID 是 `i-0fedcba9876543210`，实例类型 `m7i.large`。

StatefulSet 与 [00 篇 1.1 节](/posts/csi-00-overview/)相同，只把 `storageClassName` 换成仓库示例里的 `ebs-sc`：

```yaml {linenos=inline}
# examples/kubernetes/modify-volume/manifests/pod-with-volume.yaml
apiVersion: storage.k8s.io/v1
kind: StorageClass
metadata:
  name: ebs-sc
provisioner: ebs.csi.aws.com
volumeBindingMode: WaitForFirstConsumer
parameters:
  type: gp3
```

这份 StorageClass 有三处会在后文用到：

1. 第 6 行驱动名是 `ebs.csi.aws.com`，它同时是 CSIDriver 对象的名字；
2. 第 7 行 `WaitForFirstConsumer` 让建卷等到 Pod 选定节点之后，第三章说明为什么云盘驱动离不开它；
3. 第 9 行 `type: gp3` 原样进入 `CreateVolume` 请求的 `parameters`，驱动用它决定 EBS 卷类型。

驱动的 CSIDriver 对象写的是 `attachRequired: true`、`podInfoOnMount: false`、`fsGroupPolicy: File`。第一项让 AD 控制器为每次挂载创建 VolumeAttachment，这一次 external-attacher 会真的去调驱动。

### 1.2 全程时序

把后文各章的内容串起来，`pg-0` 从 PVC 到容器可写，一共经过八个参与者、十六步：

{{< figure src="/images/posts/csi/17-ebs-attach-stage.svg" link="/images/posts/csi/17-ebs-attach-stage.svg" caption="pg-0 在 EKS 上的完整时序：建卷时按选中节点的可用区建盘，附着时调 EC2 AttachVolume 并轮询到 attached，节点上按卷 ID 找设备、格式化后挂到 globalmount（点击查看大图）" >}}

图里分三段，每段都能和 hostpath 的做法对照：

1. 建卷（1–5 步）：hostpath 在本机建目录，ebs 调 EC2 `CreateVolume`，并且要先决定建在哪个可用区；
2. 附着（6–12 步）：hostpath 由 trivialHandler 一步标记，ebs 要调 `AttachVolume` 并等 EC2 报告 `attached`；
3. 节点挂载（13–16 步）：hostpath 的 NodeStage 只记录路径，ebs 要找设备、格式化、挂载。

时序里的参与者分属两份负载，下一章先看驱动怎么部署、节点身份从哪来。

## 二、部署形态与节点身份

上一章的时序里，`ebs-plugin` 出现了两次：一次在 controller 侧，一次在节点侧。它们是同一个二进制的两种运行模式，部署在两份负载里。

### 2.1 一个 Deployment，一个 DaemonSet

[00 篇 1.2 节](/posts/csi-00-overview/)里 hostpath 是单副本 StatefulSet，七个容器挤在一个 Pod。ebs 拆成两份，controller 侧的 Deployment 如下：

```yaml {linenos=inline}
# deploy/kubernetes/base/controller.yaml
kind: Deployment
apiVersion: apps/v1
metadata:
  name: ebs-csi-controller
  # ...
spec:
  replicas: 2
  # ...
      serviceAccountName: "ebs-csi-controller-sa"
      # ...
      containers:
        - name: ebs-plugin
          # ...
          args:
            - controller
            - --endpoint=$(CSI_ENDPOINT)
        # ...
        - name: csi-provisioner
          # ...
            - --feature-gates=Topology=true
        # ...
        - name: csi-attacher
          # ...
          args:
            - --timeout=6m
            # ...
            - --feature-gates=MutableCSINodeAllocatableCount=true
        # ...
        - name: csi-snapshotter
        # ...
        - name: csi-resizer
        # ...
        - name: liveness-probe
```

这份 Deployment 定下了 controller 侧的四件事：

1. 第 8 行两副本，sidecar 都带 `--leader-election=true`，同一时刻只有一个副本在干活；
2. 第 16 行的位置参数 `controller` 让二进制只注册 Controller service（`pkg/driver/driver.go` 的 `Run` 按 `d.options.Mode` 分支）；
3. 第 21 行打开 provisioner 的 `Topology`，`CreateVolume` 请求才会带上拓扑要求；
4. 第 26 行把 `ControllerPublishVolume` 的超时设为 6 分钟，第 28 行打开的 gate 让 attacher 把错误码写进 VolumeAttachment，第七章用到这两项。

节点侧是 DaemonSet，每个节点一份：

```yaml {linenos=inline}
# deploy/kubernetes/base/node.yaml
kind: DaemonSet
apiVersion: apps/v1
metadata:
  name: "ebs-csi-node"
# ...
      containers:
        - name: ebs-plugin
          # ...
          args:
            - node
            - --endpoint=$(CSI_ENDPOINT)
          # ...
          volumeMounts:
            - name: kubelet-dir
              mountPath: "/var/lib/kubelet"
              mountPropagation: "Bidirectional"
            - name: plugin-dir
              mountPath: /csi
            - name: device-dir
              mountPath: /dev
          # ...
          securityContext:
            privileged: true
            readOnlyRootFilesystem: true
        # ...
        - name: node-driver-registrar
        # ...
        - name: liveness-probe
```

与 controller 侧相比，节点侧多了三样东西，都是为了在宿主机上操作设备：

1. 第 15–17 行把 `/var/lib/kubelet` 以 `Bidirectional` 传播挂进来，驱动在容器里做的挂载才能被宿主机和 kubelet 看到；
2. 第 20–21 行挂入宿主机的 `/dev`，attach 之后新出现的块设备才在容器里可见；
3. 第 24 行 `privileged: true`，`mkfs` 与 `mount` 需要这个权限。

两种形态的差别汇总如下：

| 项目 | hostpath（00 篇 1.2 节） | ebs |
| --- | --- | --- |
| 负载 | 一个 StatefulSet，一个 Pod | Deployment `ebs-csi-controller` + DaemonSet `ebs-csi-node` |
| controller 侧容器 | 与 node 侧同在一个 Pod | `ebs-plugin`、provisioner、attacher、snapshotter、resizer、liveness-probe |
| node 侧容器 | 同上 | `ebs-plugin`、node-driver-registrar、liveness-probe |
| 驱动进程数 | 全集群 1 个 | 2 个 controller 副本 + 每节点 1 个 |
| 后端在哪 | 驱动所在节点的本地目录 | EC2 API 与 EBS 服务，任何节点都能调 |

### 2.2 nodeID 是 EC2 实例 ID，来自实例元数据服务

部署解决了「每个节点都有驱动」，下一个问题是驱动怎么知道自己在哪台机器上。答案是实例元数据服务 IMDS（Instance Metadata Service）：每台 EC2 实例都能通过链路本地地址 `169.254.169.254` 上的 HTTP 接口查询自身信息，不需要任何 AWS 凭据。

```go {linenos=inline}
// pkg/cloud/metadata/imds.go
func IMDSInstanceInfo(svc IMDS) (*Metadata, error) {
	docOutput, err := svc.GetInstanceIdentityDocument(context.Background(), &imds.GetInstanceIdentityDocumentInput{})
	if err != nil {
		return nil, fmt.Errorf("could not get IMDS metadata: %w", err)
	}
	doc := docOutput.InstanceIdentityDocument

	if len(doc.InstanceID) == 0 {
		return nil, errors.New("could not get valid EC2 instance ID")
	}
	// ...
	attachedENIs, err := getAttachedENIs(svc)
	if err != nil {
		return nil, err
	}

	mappingsOutput, mappingsOutputErr := svc.GetMetadata(context.Background(), &imds.GetMetadataInput{Path: BlockDevicesEndpoint})
	// ...
	blockDevMappings := strings.Count(string(mappings), "ebs")

	instanceInfo := Metadata{
		InstanceID:             doc.InstanceID,
		InstanceType:           doc.InstanceType,
		Region:                 doc.Region,
		AvailabilityZone:       doc.AvailabilityZone,
		NumAttachedENIs:        attachedENIs,
		NumBlockDeviceMappings: blockDevMappings,
		IMDSClient:             svc,
	}
	// ...
```

`IMDSInstanceInfo` 在进程启动时调用一次（节点侧必调，controller 侧只在没设 `AWS_REGION` 时借它取区域），分三步：

1. 读实例身份文档，拿到实例 ID、实例类型、区域、可用区，任一为空就返回错误（第 3–11 行）；
2. 再查两个元数据路径：`network/interfaces/macs` 数出挂了几块弹性网卡 ENI（第 13 行），`block-device-mapping` 里数出 `ebs` 出现的次数（第 18–20 行）；
3. 六个值存进 `Metadata`（第 22–30 行），后面的 `NodeGetInfo` 只读这个结构。

**实例 ID 会原样成为 CSI 的 nodeID**，也就是 CSINode 里的 `nodeID`、`ControllerPublishVolume` 请求里的 `node_id`。controller 侧拿到它就能直接调 EC2 API，不需要任何「节点名到机器」的映射表。

IMDS 不可达时（例如关了 IMDS，或容器网络到不了链路本地地址），`pkg/cloud/metadata/metadata.go` 的 `NewMetadataService` 按 `--metadata-sources` 的顺序退到 `kubernetes` 来源。

这个来源读本节点 Node 对象的 `spec.providerID` 解析实例 ID，可用区取 `topology.kubernetes.io/zone` 标签。

节点身份确定之后，驱动就能回答「我在哪个可用区」。下一章看这个答案怎样一路传到 `CreateVolume`。

## 三、可用区拓扑：卷建在哪

上一章 `Metadata` 里存下了 `AvailabilityZone`。本章回答两个问题：它怎样变成节点拓扑，`CreateVolume` 又怎样据此选可用区。

### 3.1 NodeGetInfo 报三个键

kubelet 在驱动注册时调 `NodeGetInfo`（[02 篇](/posts/csi-02-registration/)），ebs 的实现如下：

```go {linenos=inline}
// pkg/driver/node.go
func (d *NodeService) NodeGetInfo(ctx context.Context, req *csi.NodeGetInfoRequest) (*csi.NodeGetInfoResponse, error) {
	klog.V(4).InfoS("NodeGetInfo: called", "args", req)

	if err := d.metadata.UpdateMetadata(); err != nil {
		klog.ErrorS(err, "Failed to update metadata, using cached values")
	}

	zone := d.metadata.GetAvailabilityZone()
	osType := runtime.GOOS

	segments := map[string]string{
		ZoneTopologyKey:          zone,
		WellKnownZoneTopologyKey: zone,
		OSTopologyKey:            osType,
	}
	// ...
	topology := &csi.Topology{Segments: segments}
	maxVolumesPerNode := d.getVolumesLimit()
	klog.V(4).InfoS("NodeGetInfo:", "maxVolumesPerNode", maxVolumesPerNode)
	return &csi.NodeGetInfoResponse{
		NodeId:             d.metadata.GetInstanceID(),
		MaxVolumesPerNode:  maxVolumesPerNode,
		AccessibleTopology: topology,
	}, nil
}
```

返回值有三部分：

1. 第 5–7 行先刷新元数据（IMDS 来源下只刷新 ENI 数量），失败就用缓存值，第七章解释为什么每次都要刷；
2. 第 12–16 行组装拓扑，可用区写两遍（旧键与通用键），再加一个操作系统键；
3. 第 22–24 行返回实例 ID、单节点挂载上限和拓扑。

三个拓扑键与 `CreateVolume` 返回的键不完全相同：

| 键 | 常量 | NodeGetInfo 报告 | CreateVolume 返回 | CreateVolume 读取 |
| --- | --- | --- | --- | --- |
| `topology.kubernetes.io/zone` | `WellKnownZoneTopologyKey` | 是 | 是 | 优先读 |
| `topology.ebs.csi.aws.com/zone` | `ZoneTopologyKey`（已弃用） | 是 | 否 | 通用键缺失时才读 |
| `topology.k8s.aws/zone-id` | `ZoneIDTopologyKey` | 否 | 否 | 读，可与 zone 同时给 |
| `kubernetes.io/os` | `OSTopologyKey` | 是 | 否 | 不读 |

`zone-id` 一行要单独看：`pkg/driver/driver.go` 的注释写明它「只用于按可用区 ID 建卷，不进节点拓扑」，所以它只可能来自请求方（例如 StorageClass 的 `allowedTopologies`），节点永远不会报告它。

`node-1` 注册完成后，kubelet 把三个键写进 CSINode 的 `topologyKeys`，并给 Node 打上同名 label，值是 `us-east-1a` 与 `linux`。

### 3.2 pickVolumeTopology：preferred 的第一项就是选中节点

有了节点拓扑，下一步是建卷时用它。[00 篇 1.4 节](/posts/csi-00-overview/)讲过，调度器的 VolumeBinding 插件对待供给的 PVC 不看 CSINode。

ebs 也一样：调度器先按资源、亲和等条件选出 `node-1`，给 PVC 写上 `selected-node` 注解；external-provisioner 再读 `node-1` 的 CSINode 取拓扑键、读 Node label 取值，组装成 `accessibility_requirements`。

驱动这一侧的选择逻辑在 `pickVolumeTopology`：

```go {linenos=inline}
// pkg/driver/controller.go
func pickVolumeTopology(requirement *csi.TopologyRequirement, sourceTopology *volumeTopology) (volumeTopology, error) {
	var fallback volumeTopology
	// For clones, instead of falling back to random selection we use the source volume's topology verbatim.
	if sourceTopology != nil {
		fallback = *sourceTopology
	}

	// No topology requirement was passed in at all, let cloud pick a random AZ.
	if requirement == nil {
		return fallback, nil
	}
	// ...
	for _, topology := range slices.Concat(requirement.GetPreferred(), requirement.GetRequisite()) {
		if selected, ok := parseVolumeTopology(topology); ok {
			// ...
			return selected, nil
		}
	}
	// ...
	if len(requirement.GetRequisite()) > 0 {
		return volumeTopology{}, status.Error(codes.ResourceExhausted, "Cannot provision volume with the specified topology constraints")
	}
	// ...
	return fallback, nil
}
```

选择顺序有四档：

1. 克隆卷以源卷的可用区为兜底（第 5–7 行）；
2. 请求里完全没有拓扑要求，返回兜底值，`CreateDisk` 随后随机挑一个可用区（第 10–12 行）；
3. 先遍历 preferred、再遍历 requisite，第一个含 zone 或 zone-id 的条目胜出（第 14–19 行）；
4. 给了 requisite 却一个都用不上，返回 `ResourceExhausted`（第 21–23 行）。

**WaitForFirstConsumer 下，preferred 的第一项就是选中节点的拓扑**。external-provisioner 的 `GenerateAccessibilityRequirements`（`pkg/controller/topology.go`）在延迟绑定时，把 requisite 轮转到与选中节点拓扑匹配的那一项打头，作为 preferred。

`pg-0` 的请求因此以 `topology.kubernetes.io/zone: us-east-1a` 开头，`parseVolumeTopology` 取通用键得到 `us-east-1a`。

驱动把这个值填进 `cloud.DiskOptions.AvailabilityZone`，`CreateDisk` 调 EC2 `CreateVolume`，请求里的 `ClientToken` 是卷名的 sha256，`waitForVolume` 等卷变成 `available`。

返回时 `newCreateVolumeResponse` 只放一个拓扑段 `topology.kubernetes.io/zone: us-east-1a`，provisioner 把它写成 PV 的 `nodeAffinity`（[05 篇](/posts/csi-05-provisioning/)）。

### 3.3 为什么必须 WaitForFirstConsumer

把 1.1 节 StorageClass 的第 7 行改成 `Immediate`，建卷就发生在调度之前。provisioner 没有选中节点，`GenerateAccessibilityRequirements` 走另一条分支：

1. requisite 是所有装了驱动的节点拓扑的并集，这里是 `us-east-1a` 与 `us-east-1b` 两项；
2. preferred 按 PVC 名的哈希和序号后缀把 requisite 轮转一下（`getPVCNameHashAndIndexOffset`），目的是让 StatefulSet 各副本的卷分散到不同可用区；
3. 驱动按 preferred 第一项建盘，可用区在这一刻定死，与 Pod 将来的约束无关。

假设卷落在 `us-east-1b`，PV 带上 `us-east-1b` 的 `nodeAffinity`。调度器不会把 `pg-0` 放到 `node-1` 上去挂一块挂不上的盘，VolumeBinding 插件的 Filter 会把 `us-east-1a` 的节点全部排除。

问题出在反方向：如果 `pg-0` 的 nodeSelector、资源请求或反亲和只有 `us-east-1a` 能满足，Pod 就永远 Pending，事件里是 `volume node affinity conflict`。

**卷的可用区一旦定下就不能改**，EBS 不能跨可用区挂载，也没有原地迁移。WaitForFirstConsumer 把顺序反过来：先让调度器综合所有约束选节点，再在那个节点的可用区建盘，冲突就不会出现。

与 hostpath 对照，拓扑粒度从「一台机器」放宽到「一个可用区」。PV 的 `nodeAffinity` 同样会钉住后续调度：`node-1` 下线后，`pg-0` 只能去 `us-east-1a` 的其他节点，`node-2` 永远不在候选里。

卷建好、PV 绑定、`pg-0` 落到 `node-1`，接下来轮到 hostpath 走过场的第一步：attach。

## 四、ControllerPublishVolume：真的调 AttachVolume

上一章结束时，`us-east-1a` 里有一块 `available` 状态的卷 `vol-0a1b2c3d4e5f67890`，但它还没有接到任何实例上。AD 控制器为 `pg-0` 创建 VolumeAttachment 后，external-attacher 发现驱动声明了 `PUBLISH_UNPUBLISH_VOLUME`，于是走 csiHandler 而不是 trivialHandler（[06 篇 3.1 节](/posts/csi-06-binding-and-attach/)）。

### 4.1 RPC 层：并发去重与错误码映射

```go {linenos=inline}
// pkg/driver/controller.go
func (d *ControllerService) ControllerPublishVolume(ctx context.Context, req *csi.ControllerPublishVolumeRequest) (*csi.ControllerPublishVolumeResponse, error) {
	klog.V(4).InfoS("ControllerPublishVolume: called", "args", util.SanitizeRequest(req))

	volumeID := req.GetVolumeId()
	nodeID := req.GetNodeId()
	// ...
	if !d.inFlight.Insert(volumeID + nodeID) {
		return nil, status.Error(codes.Aborted, fmt.Sprintf(internal.VolumeOperationAlreadyExistsErrorMsg, volumeID))
	}
	defer d.inFlight.Delete(volumeID + nodeID)

	klog.V(2).InfoS("ControllerPublishVolume: attaching", "volumeID", volumeID, "nodeID", nodeID)
	devicePath, err := d.cloud.AttachDisk(ctx, volumeID, nodeID)
	if err != nil {
		if errors.Is(err, cloud.ErrNotFound) {
			return nil, status.Errorf(codes.NotFound, "Volume %q not found", volumeID)
		}
		if errors.Is(err, cloud.ErrLimitExceeded) {
			return nil, status.Errorf(codes.ResourceExhausted, "Attachment limit exceeded for volume %q on node %q: %v", volumeID, nodeID, err)
		}
		return nil, status.Errorf(codes.Internal, "Could not attach volume %q to node %q: %v", volumeID, nodeID, err)
	}
	klog.InfoS("ControllerPublishVolume: attached", "volumeID", volumeID, "nodeID", nodeID, "devicePath", devicePath)
	// ...
	pvInfo := map[string]string{DevicePathKey: devicePath}
	return &csi.ControllerPublishVolumeResponse{PublishContext: pvInfo}, nil
}
```

RPC 层本身很薄，做三件事：

1. 以 `volumeID + nodeID` 为键登记 `inFlight`，同一卷同一节点的第二个请求直接得到 `Aborted`（第 8–11 行），`inFlight` 是 `pkg/driver/internal/inflight.go` 里一把互斥锁保护的 map；
2. 调 `d.cloud.AttachDisk` 干真正的活，把云侧错误映射成 gRPC 码（第 14–23 行）；
3. 成功时把 `devicePath` 放进 `PublishContext`，键是常量 `DevicePathKey`，值为 `"devicePath"`（第 26–27 行）。

**publish_context 里只有一项：EC2 记录的设备名**（node-local 卷另加 `volumeID`，本篇不涉及）。external-attacher 把它存进 VA 的 `status.attachmentMetadata`，kubelet 再从 VA 读出来，原样作为 `publish_context` 传给 `NodeStageVolume`（[06 篇 4.2 节](/posts/csi-06-binding-and-attach/)）。trivialHandler 那条路上这个 map 是 `nil`。

### 4.2 AttachDisk：设备名从哪来

`AttachDisk` 是 attach 的主体：

```go {linenos=inline}
// pkg/cloud/cloud.go
func (c *cloud) AttachDisk(ctx context.Context, volumeID, nodeID string) (string, error) {
	// ...
	instance, err := c.getInstance(ctx, nodeID)
	if err != nil {
		return "", err
	}
	// ...
	numCards := c.getCardCount(ctx, string(instance.InstanceType))
	device, err := c.dm.NewDevice(instance, volumeID, likelyBadDeviceNames, numCards)
	if err != nil {
		return "", err
	}
	defer device.Release(false)

	if !device.IsAlreadyAssigned {
		request := &ec2.AttachVolumeInput{
			Device:       aws.String(device.Path),
			InstanceId:   aws.String(nodeID),
			VolumeId:     aws.String(volumeID),
			EbsCardIndex: device.CardIndex,
		}

		resp, attachErr := c.ec2.AttachVolume(ctx, request, func(o *ec2.Options) {
			o.Retryer = c.rm.attachVolumeRetryer
		})
		if attachErr != nil {
			if isAWSErrorBlockDeviceInUse(attachErr) {
				// ...
				likelyBadDeviceNames.Store(device.Path, struct{}{})
			}
			if isAWSErrorAttachmentLimitExceeded(attachErr) {
				return "", fmt.Errorf("%w: %w", ErrLimitExceeded, attachErr)
			}
			return "", fmt.Errorf("could not attach volume %q to node %q: %w", volumeID, nodeID, attachErr)
		}
		// ...
	}

	_, err = c.WaitForAttachmentState(ctx, types.VolumeAttachmentStateAttached, volumeID, *instance.InstanceId, device.Path, device.IsAlreadyAssigned, device.CardIndex)

	// This is the only situation where we taint the device
	if err != nil {
		device.Taint()
		return "", err
	}
	// ...
	return device.Path, nil
}
```

`AttachDisk` 按四步走：

1. `getInstance` 调 `DescribeInstances` 取实例，拿到它当前的块设备映射（第 4–7 行）；
2. `c.dm.NewDevice` 分配设备名（第 10–14 行）；
3. 卷还没挂上时才发 `AttachVolume`，设备名作为 `Device` 参数传给 EC2（第 16–38 行）；
4. 不论刚发请求还是早已挂上，都调 `WaitForAttachmentState` 等到 `attached`，失败时 `Taint` 让这个设备名不再被释放复用（第 40–46 行）。

第 2 步的设备名分配在 `pkg/cloud/devicemanager`。`NewDevice` 把实例 `BlockDeviceMappings` 里已占用的名字与本进程正在 attach 的名字（`inFlight`）合并，如果这块卷已经出现在里面，就返回旧名字并标记 `IsAlreadyAssigned`。

否则交给 `nameAllocator.GetNext`，它按 `device_names.go` 里的固定列表顺序取第一个空闲名字，列表从 `/dev/xvdaa`、`/dev/xvdab` 开始。

走查 `pg-0` 的这一步：

1. `node-1` 只有根盘，映射里是 `/dev/xvda`，不在候选列表里；
2. `inFlight` 为空，`GetNext` 返回列表第一项 `/dev/xvdaa`，记入 `inFlight`；
3. `AttachVolume` 带着 `Device=/dev/xvdaa`、`InstanceId=i-0123456789abcdef0` 发出；
4. 等到 `attached` 后返回 `/dev/xvdaa`，`publish_context` 就是 `{devicePath: /dev/xvdaa}`。

第 28–31 行处理一种尴尬情况：EC2 说这个名字「已在使用」，而 `DescribeInstances` 没报告它（例如 AMI 自带的盘）。驱动把名字放进 `likelyBadDeviceNames`，下次分配时排到最后。

### 4.3 WaitForAttachmentState：轮询与卡住

`AttachVolume` 是异步的，返回时卷处于 `attaching`。等待逻辑如下：

```go {linenos=inline}
// pkg/cloud/cloud.go
		if attachment != nil && attachment.Device != nil && expectedState == types.VolumeAttachmentStateAttached && !isHyperPod {
			// ...
			if attachmentState == types.VolumeAttachmentStateAttaching && attachment.AttachTime != nil && time.Since(*attachment.AttachTime) > stuckAttachingTimeout {
				klog.InfoS("WaitForAttachmentState: attachment stuck in attaching state, detaching", "volumeID", volumeID, "instanceID", expectedInstance, "attachTime", aws.ToTime(attachment.AttachTime))
				_, err := c.ec2.DetachVolume(ctx, &ec2.DetachVolumeInput{
					VolumeId:   aws.String(volumeID),
					InstanceId: aws.String(expectedInstance),
				})
				// ...
				return false, fmt.Errorf("%q stuck in attaching state for longer than %v", volumeID, stuckAttachingTimeout)
			}

			device := aws.ToString(attachment.Device)
			if device != expectedDevice {
				klog.InfoS("WaitForAttachmentState: device mismatch", "device", device, "expectedDevice", expectedDevice, "attachment", attachment)
				return false, nil
			}
		}
		// ...
		// Attachment is in requested state, finish waiting
		if attachmentState == expectedState {
			// ...
			return true, nil
		}
		// ...
		return false, nil
	}

	return attachment, wait.ExponentialBackoffWithContext(ctx, c.vwp.attachmentBackoff, verifyVolumeFunc)
}
```

`verifyVolumeFunc` 每轮调一次 `DescribeVolumes`，找到属于本实例的那条 attachment，然后：

1. 状态是 `attaching` 且距 `AttachTime` 超过 `stuckAttachingTimeout`（90 秒），主动 `DetachVolume` 并返回错误，让上层带着干净的状态重试（第 4–12 行）；
2. EC2 记录的设备名与分配的不一致，继续等（第 14–18 行）；
3. 状态等于期望值就结束（第 22–25 行），否则下一轮（第 27 行）。

轮询间隔由第 30 行的 `attachmentBackoff` 决定：从 1 秒开始、每次乘 1.8、最多 13 次，源码注释算出总计约 2601 秒。这比 external-attacher 的 `--timeout=6m` 长得多，实际先到的是 gRPC 超时：ctx 被取消，RPC 返回 `DeadlineExceeded`，attacher 退避后重发。

### 4.4 VolumeAttachment 为什么会卡住

attach 的每种失败都会落到 VA 上。external-attacher 把错误写进 `status.attachError`，AD 控制器那边的 `csi_attacher.Attach` 最多等 `watchTimeout`（`pkg/volume/csi/csi_plugin.go` 里 `csiTimeout` 的 2 分钟），超时后 Pod 事件出现 `FailedAttachVolume`。

| 原因 | 驱动内的处理 | gRPC 码 | 在集群里看到什么 |
| --- | --- | --- | --- |
| 卷已被删除 | `ErrNotFound` | `NotFound` | `attachError` 带 `Volume ... not found` |
| 实例挂载数到顶 | `ErrLimitExceeded` | `ResourceExhausted` | `attachError.errorCode` 为 8，第七章展开 |
| 卡在 `attaching` 超 90 秒 | 主动 `DetachVolume` | `Internal` | `attachError` 带 `stuck in attaching state` |
| 设备名被占用 | 名字记入 `likelyBadDeviceNames` | `Internal` | 下一次重试换名 |
| 6 分钟内没到 `attached` | ctx 取消 | attacher 侧为 `DeadlineExceeded` | VA 长时间 `ATTACHED=false` |
| 同卷同节点的并发请求 | `inFlight` 拒绝 | `Aborted` | 通常看不到，attacher 重试即消失 |

对照 [06 篇 3.2 节](/posts/csi-06-binding-and-attach/)的 trivialHandler：它不加 finalizer、不写 `attachError`，删 VA 也不调 `ControllerUnpublishVolume`。ebs 走 csiHandler，PV 上会出现 `external-attacher/ebs-csi-aws-com` finalizer，detach 必须等 `DetachDisk` 里的 `DetachVolume` 与等待 `detached` 完成。

`publish_context` 写进 VA 之后，控制面的工作就结束了。设备名 `/dev/xvdaa` 到了 kubelet 手里，下一章看节点侧怎么用它。

## 五、NodeStageVolume：找设备、格式化、挂 globalmount

上一章 attach 返回的是 EC2 API 层面的设备名。本章要回答：这个名字在节点内核里是否真实存在？如果不存在，驱动怎么找到真正的块设备？

### 5.1 主流程

kubelet 的 `MountDevice` 调 `NodeStageVolume`，staging 路径按 [08 篇 1.1 节](/posts/csi-08-stage-and-publish/)的公式拼出。`vol-0a1b2c3d4e5f67890` 的 sha256 是 `1f53effa…b759`，staging 路径为 `/var/lib/kubelet/plugins/kubernetes.io/csi/ebs.csi.aws.com/1f53effa…b759/globalmount`。

```go {linenos=inline}
// pkg/driver/node.go
	// If the access type is block, do nothing for stage
	if _, isAccessTypeBlock := volCap.GetAccessType().(*csi.VolumeCapability_Block); isAccessTypeBlock {
		return &csi.NodeStageVolumeResponse{}, nil
	}
	// ...
	fsType := mountVolume.GetFsType()
	if len(fsType) == 0 {
		fsType = defaultFsType
	}
	// ...
	if ok = d.inFlight.Insert(volumeID); !ok {
		return nil, status.Errorf(codes.Aborted, VolumeOperationAlreadyExists, volumeID)
	}
	// ...
	devicePath, ok := req.GetPublishContext()[DevicePathKey]
	if !ok {
		return nil, status.Error(codes.InvalidArgument, "Device path not provided")
	}
	// ...
	source, err := d.mounter.FindDevicePath(devicePath, effectiveVolumeID, partition, d.metadata.GetRegion())
	if err != nil {
		return nil, status.Errorf(codes.NotFound, "Failed to find device path %s. %v", devicePath, err)
	}
	// ...
	// Check if a device is mounted in target directory
	device, _, err := d.mounter.GetDeviceNameFromMount(target)
	// ...
	if device == source {
		klog.V(4).InfoS("NodeStageVolume: volume already staged", "volumeID", volumeID)
		return &csi.NodeStageVolumeResponse{}, nil
	}
	// ...
	err = d.mounter.FormatAndMountSensitiveWithFormatOptions(source, target, fsType, mountOptions, nil, formatOptions)
	if err != nil {
		msg := fmt.Sprintf("could not format %q and mount it at %q: %v", source, target, err)
		return nil, status.Error(codes.Internal, msg)
	}

	needResize, err := d.mounter.NeedResize(source, target)
	// ...
	if needResize {
		klog.V(2).InfoS("Volume needs resizing", "source", source)
		if _, err := d.mounter.Resize(source, target); err != nil {
			return nil, status.Errorf(codes.Internal, "Could not resize volume %q (%q):  %v", volumeID, source, err)
		}
	}
	// ...
	return &csi.NodeStageVolumeResponse{}, nil
}
```

`NodeStageVolume` 按七步执行：

1. Block 模式直接返回，什么都不做（第 3–5 行），第六章说明原因；
2. 未指定文件系统时用 `defaultFsType`，即 ext4（第 7–10 行），本例的 ext4 实际来自 provisioner 的 `--default-fstype=ext4`；
3. 以卷 ID 登记 `inFlight`，并发的同卷操作得到 `Aborted`（第 12–14 行）；
4. 从 `publish_context` 取 `devicePath`，没有就是 `InvalidArgument`（第 16–19 行）；
5. `FindDevicePath` 把它解析成真实设备，找不到返回 `NotFound`（第 21–24 行）；
6. staging 路径上已挂着同一个设备，直接成功，这是幂等的保证（第 27–32 行）；
7. 格式化并挂载，再检查文件系统是否小于块设备，小就 `Resize`（第 34–47 行）。

第 7 步的 `FormatAndMountSensitiveWithFormatOptions` 来自 `k8s.io/mount-utils` 的 `SafeFormatAndMount`。它先用 `blkid` 探测设备上有没有文件系统，只有结果为空才执行 `mkfs.ext4 -F -m0`，然后 `mount` 到 staging 路径。

**已有数据的卷不会被重新格式化**，这是 Pod 漂移到同可用区其他节点后数据仍在的前提。

### 5.2 FindDevicePath：/dev/xvdaa 可能根本不存在

第 5 步要单独讲。AWS 的 Nitro 实例（`m5`、`m7i` 等现代实例类型都是）把 EBS 卷以 NVMe 设备的形式交给操作系统，内核按发现顺序命名为 `/dev/nvme1n1`、`/dev/nvme2n1`，和 `AttachVolume` 请求里的 `Device` 参数无关。

```go {linenos=inline}
// pkg/mounter/mount_linux.go
func (m *NodeMounter) FindDevicePath(devicePath, volumeID, partition, region string) (string, error) {
	strippedVolumeName := strings.ReplaceAll(volumeID, "-", "")
	canonicalDevicePath := ""
	// ...
	exists, err := m.PathExists(devicePath)
	if err != nil {
		return "", fmt.Errorf("failed to check if path %q exists: %w", devicePath, err)
	}

	if exists {
		stat, lstatErr := os.Lstat(devicePath)
		// ...
		if stat.Mode()&os.ModeSymlink == os.ModeSymlink {
			canonicalDevicePath, err = filepath.EvalSymlinks(devicePath)
			// ...
		} else {
			canonicalDevicePath = devicePath
		}
		// ...
		if err = verifyVolumeSerialMatch(canonicalDevicePath, strippedVolumeName, execRunner); err != nil {
			return "", err
		}
		return m.appendPartition(canonicalDevicePath, partition), nil
	}
	// ...
	nvmeName := "nvme-Amazon_Elastic_Block_Store_" + strippedVolumeName
	nvmeDevicePath, err := findNvmeVolume(nvmeName)

	if err == nil {
		// ...
		canonicalDevicePath = nvmeDevicePath
		if err = verifyVolumeSerialMatch(canonicalDevicePath, strippedVolumeName, execRunner); err != nil {
			return "", err
		}
		return m.appendPartition(canonicalDevicePath, partition), nil
	}
	// ...
	if canonicalDevicePath == "" {
		return "", fmt.Errorf("no device path for device %q volume %q found", devicePath, volumeID)
	}
	// ...
}
```

查找分两条路，都以卷 ID 为准：

1. 第 3 行先把卷 ID 去掉连字符，`vol-0a1b2c3d4e5f67890` 变成 `vol0a1b2c3d4e5f67890`，这是 EBS 写在 NVMe 序列号里的形式；
2. `devicePath` 存在时（有的系统镜像用 udev 规则建了符号链接），解析到真实设备，再校验序列号（第 11–25 行）；
3. 不存在时，去 `/dev/disk/by-id/` 找 `nvme-Amazon_Elastic_Block_Store_<去掉连字符的卷 ID>` 这个链接，解析出设备后同样校验（第 27–37 行）；
4. 两条路都没找到，返回错误，上层映射成 `NotFound`（第 39–41 行）。

`verifyVolumeSerialMatch` 用 `lsblk --output SERIAL` 读设备序列号，里面的卷 ID 与期望不符就拒绝挂载。源码注释提到 by-id 链接偶尔会过期，这一步防的是把别人的卷格式化掉。

走查 `node-1` 上的这一步：

1. `/dev/xvdaa` 不存在，第 11 行的分支不进；
2. `/dev/disk/by-id/nvme-Amazon_Elastic_Block_Store_vol0a1b2c3d4e5f67890` 指向 `../../nvme1n1`，解析得 `/dev/nvme1n1`；
3. `lsblk` 输出的序列号是 `vol0a1b2c3d4e5f67890`，校验通过；
4. `blkid` 结果为空，执行 `mkfs.ext4 -F -m0 /dev/nvme1n1`，挂到 `globalmount`。

**publish_context 里的设备名只是线索，卷 ID 才是依据**。controller 侧选名字、节点侧按卷 ID 找设备，两边不需要对齐内核的命名。

全局目录挂好之后，还差最后一步：把它交给具体的 Pod。

## 六、NodePublishVolume 与 Block 模式

上一章把文件系统挂在了 `globalmount`。一块卷在一个节点上只 stage 一次，可以被多个 Pod 目录引用，引用这一步就是 `NodePublishVolume`。

### 6.1 bind mount 与两条分支

```go {linenos=inline}
// pkg/driver/node.go
	mountOptions := []string{"bind"}
	if req.GetReadonly() {
		mountOptions = append(mountOptions, "ro")
	}

	switch mode := volCap.GetAccessType().(type) {
	case *csi.VolumeCapability_Block:
		if err := d.nodePublishVolumeForBlock(req, mountOptions); err != nil {
			return nil, err
		}
	case *csi.VolumeCapability_Mount:
		if err := d.nodePublishVolumeForFileSystem(req, mountOptions, mode); err != nil {
			return nil, err
		}
	}
// ...
func (d *NodeService) nodePublishVolumeForBlock(req *csi.NodePublishVolumeRequest, mountOptions []string) error {
	target := req.GetTargetPath()
	// ...
	source, err := d.mounter.FindDevicePath(devicePath, effectiveVolumeID, partition, d.metadata.GetRegion())
	// ...
	if err = d.mounter.MakeFile(target); err != nil {
	// ...
		if err := d.mounter.Mount(source, target, "", mountOptions); err != nil {
// ...
func (d *NodeService) nodePublishVolumeForFileSystem(req *csi.NodePublishVolumeRequest, mountOptions []string, mode *csi.VolumeCapability_Mount) error {
	target := req.GetTargetPath()
	source := req.GetStagingTargetPath()
	// ...
		if err := d.mounter.Mount(source, target, fsType, mountOptions); err != nil {
// ...
```

两条分支共用第 2–5 行的挂载选项：总是 `bind`，PVC 只读时再加 `ro`。差别在 `source` 与 `target`：

1. 文件系统模式（第 27–31 行）：`source` 是 staging 路径，`target` 是 `/var/lib/kubelet/pods/<podUID>/volumes/kubernetes.io~csi/<PV 名>/mount`，一次目录到目录的 bind mount；
2. Block 模式（第 18–25 行）：`source` 是 `FindDevicePath` 再算一遍得到的 `/dev/nvme1n1`，`target` 先用 `MakeFile` 建成普通文件，再把设备节点 bind 到这个文件上。

### 6.2 Block 模式为什么跳过 NodeStage

PVC 写 `volumeMode: Block` 时，kubelet 仍会调 `NodeStageVolume`，访问类型是 `VolumeCapability_Block`。5.1 节第 3–5 行直接返回成功，原因是 Block 卷不需要文件系统，也就没有「格式化后挂到全局目录」这一步可做。

找设备推迟到 `NodePublishVolume`，第 21 行调用的是同一个 `FindDevicePath`。容器运行时再把 target 文件对应的设备交给容器，出现在 Pod 的 `volumeDevices[].devicePath` 指定的位置（[08 篇 4.3 节](/posts/csi-08-stage-and-publish/)）。数据库这类自己管理裸设备的软件走这条路，省掉一层文件系统。

两种模式下驱动都不碰数据本身：格式化只在第一次 stage 时发生，publish 只是把同一块设备换个路径露出来。到这里 `pg-0` 的容器已经能写数据，下一章回到调度，看 ebs 怎样告诉调度器一个节点还能再挂几块盘。

## 七、单节点挂载上限

上一章结束时 `node-1` 上挂了一块数据盘。EC2 对一台实例能挂的卷数有硬上限，超过时 `AttachVolume` 直接失败（4.4 节表里的第二行）。本章看 ebs 怎样把这个上限提前告诉调度器。

### 7.1 getVolumesLimit 的算法

```go {linenos=inline}
// pkg/driver/node.go
// getVolumesLimit returns the limit of volumes that the node supports.
func (d *NodeService) getVolumesLimit() int64 {
	if d.options.VolumeAttachLimit >= 0 {
		klog.V(4).InfoS("getVolumesLimit: VolumeAttachLimit manually set to", d.options.VolumeAttachLimit, "overriding the default value")
		return d.options.VolumeAttachLimit
	}

	instanceType := d.metadata.GetInstanceType()
	availableAttachments, limitType := limits.GetVolumeLimits(instanceType)
	klog.V(4).InfoS("getVolumesLimit: Retrieved inputs", "instanceType", instanceType, "attachmentLimit", availableAttachments, "limitType", limitType)

	// Calculate reserved volume attachments (additional EBS volumes)
	reservedVolumeAttachments := d.options.ReservedVolumeAttachments
	if reservedVolumeAttachments == -1 {
		// Auto-detect number of reserved volume attachments - plus 1 to account for the root volume
		reservedVolumeAttachments = d.metadata.GetNumBlockDeviceMappings() + 1
	}
	klog.V(4).InfoS("getVolumesLimit: Removing reserved attachments", "reservedVolumeAttachments", reservedVolumeAttachments)
	availableAttachments -= reservedVolumeAttachments

	// For shared attachment types, subtract ENIs
	if limitType == util.AttachmentShared {
		enis := d.metadata.GetNumAttachedENIs()
		klog.V(4).InfoS("getVolumesLimit: Removing ENIs on shared limit", "enis", enis)
		availableAttachments -= (enis - 1)
	}

	// Safety measure: Never return a limit of below 1, as Kubernetes will treat it as infinite
	if availableAttachments <= 0 {
		availableAttachments = 1
	}

	klog.V(4).InfoS("getVolumesLimit: Returning calculated limit", "availableAttachments", availableAttachments)
	return int64(availableAttachments)
}
```

计算分四步：

1. 命令行给了 `--volume-attach-limit`（默认 -1）就直接用（第 4–7 行）；
2. 按实例类型查表 `limits.GetVolumeLimits`，得到上限与类型 `shared` 或 `dedicated`（第 9–10 行）；
3. 减去保留数，默认是 IMDS 报告的额外 EBS 映射数加 1 个根盘（第 14–20 行）；
4. `shared` 类型再减去多出的 ENI（第 23–27 行），结果不足 1 时取 1（第 30–32 行）。

`shared` 指 EBS 卷与网卡、本地 NVMe 盘共用同一组挂载槽位，较老的 Nitro 实例都是这样；`dedicated` 是新一代实例给 EBS 单独的槽位。第 29 行的注释点出一个细节：上限写 0 会被 Kubernetes 当成「无限」，所以最少也报 1。

两个节点各算一遍：

1. `node-1` 是 `m5.large`，不在 `volume_limits_table.go` 里，`GetVolumeLimits` 返回默认的 27 与 `shared`；保留 0 + 1 = 1；EKS 的 VPC CNI 给它挂了 2 块 ENI，再减 2 − 1 = 1；结果 25；
2. `node-2` 是 `m7i.large`，表里是 32 与 `dedicated`；保留 1；不减 ENI；结果 31。

### 7.2 从 MaxVolumesPerNode 到调度器

`NodeGetInfo` 把这个数作为 `MaxVolumesPerNode` 返回，kubelet 写进 CSINode：

```text {linenos=inline}
$ kubectl get csinode node-1 -o jsonpath='{.spec.drivers[?(@.name=="ebs.csi.aws.com")]}' | jq
{
  "name": "ebs.csi.aws.com",
  "nodeID": "i-0123456789abcdef0",
  "topologyKeys": [
    "kubernetes.io/os",
    "topology.ebs.csi.aws.com/zone",
    "topology.kubernetes.io/zone"
  ],
  "allocatable": {
    "count": 25
  }
}
```

这份输出把前几章的结果收在一处：

1. 第 4 行 `nodeID` 是实例 ID（2.2 节）；
2. 第 5–9 行是 3.1 节的三个拓扑键，kubelet 排过序；
3. 第 10–12 行的 `allocatable.count` 就是 7.1 节算出的 25。

调度器的 NodeVolumeLimits 插件读的正是第 11 行（[04 篇 3.4 节](/posts/csi-04-scheduler/)）：`node-1` 上已挂的 ebs 卷数加上 Pod 新增的卷数超过 25，Filter 返回 `node(s) exceed max volume count`。

**调度器不看 CSINode 的拓扑键，但看它的 allocatable**，hostpath 与 nfs 不报上限，这项检查在它们身上从未触发。

### 7.3 上限会变：周期刷新与 ResourceExhausted

ENI 数量在节点运行期间会变：Pod 变多，VPC CNI 会再挂网卡。`shared` 类型的实例因此可能出现「CSINode 说还能挂，EC2 说挂满了」。ebs 与 Kubernetes 用两条路径收窄这个窗口：

1. 周期刷新：CSIDriver 写了 `nodeAllocatableUpdatePeriodSeconds: 10`，kubelet 的 `csiNodeUpdater`（`pkg/volume/csi/csi_node_updater.go`）每 10 秒调一次 `updateCSIDriver`，重新 `NodeGetInfo`；3.1 节第 5 行的 `UpdateMetadata` 就是为它刷新 ENI 数；
2. 失败反馈：`AttachVolume` 报挂载数超限时，驱动返回 `ResourceExhausted`，attacher 在 2.1 节那个 gate 下把错误码写进 `attachError.errorCode`；
3. kubelet 等挂载时调 `VerifyExhaustedResource`（`pkg/volume/csi/csi_plugin.go`），识别出这个错误码就立即刷新 CSINode，并返回 `VolumeAttachLimitExceededError` 让 Pod 进入终止流程，由控制器重建后重新调度。

挂载上限是三份驱动里只有 ebs 真正用到的约束。下一章看卷建好之后还能怎样在线修改。

## 八、扩容与在线改属性

上一章讲的是节点能挂几块盘，本章讲一块盘本身怎样变大、变快。两件事在 ebs 里走同一个 EC2 API：`ModifyVolume`。

### 8.1 ControllerExpandVolume 与 ControllerModifyVolume 共用一个 coalescer

```go {linenos=inline}
// pkg/driver/controller.go
	newSize := util.RoundUpBytes(capRange.GetRequiredBytes())
	maxVolSize := capRange.GetLimitBytes()
	if maxVolSize > 0 && maxVolSize < newSize {
		return nil, status.Error(codes.InvalidArgument, "After round-up, volume size exceeds the limit specified")
	}

	actualSizeGiB, err := d.modifyVolumeCoalescer.Coalesce(volumeID, modifyVolumeRequest{
		newSize: newSize,
	})
	if err != nil {
		return nil, status.Errorf(codes.Internal, "Could not resize volume %q: %v", volumeID, err)
	}

	nodeExpansionRequired := true
	// if this is a raw block device, no expansion should be necessary on the node
	capability := req.GetVolumeCapability()
	if capability != nil && capability.GetBlock() != nil {
		nodeExpansionRequired = false
	}

	return &csi.ControllerExpandVolumeResponse{
		CapacityBytes:         util.GiBToBytes(actualSizeGiB),
		NodeExpansionRequired: nodeExpansionRequired,
	}, nil
}
// ...
func (d *ControllerService) ControllerModifyVolume(ctx context.Context, req *csi.ControllerModifyVolumeRequest) (*csi.ControllerModifyVolumeResponse, error) {
	// ...
	options, err := parseModifyVolumeParameters(req.GetMutableParameters())
	if err != nil {
		return nil, err
	}

	_, err = d.modifyVolumeCoalescer.Coalesce(volumeID, modifyVolumeRequest{
		modifyDiskOptions: options.modifyDiskOptions,
		modifyTagsOptions: options.modifyTagsOptions,
	})
	// ...
```

两个 RPC 的结构几乎一样：

1. 扩容把请求量向上取整到 GiB，超过 `limit_bytes` 就是 `InvalidArgument`（第 2–6 行）；
2. 扩容只带 `newSize`，改属性只带 `modifyDiskOptions` 与 `modifyTagsOptions`，都交给 `modifyVolumeCoalescer`（第 8–10、35–38 行）；
3. 扩容对文件系统卷返回 `NodeExpansionRequired: true`，Block 卷返回 `false`（第 15–25 行）。

coalescer（`pkg/coalescer`）把同一卷在 `--modify-volume-request-handler-timeout`（默认 2 秒）内到达的请求合并成一次，`mergeModifyVolumeRequest` 发现两个请求要的值互相冲突就拒绝后来者。

合并后的请求由 `ResizeOrModifyDisk` 发出一次 `ModifyVolume`，状态到 `optimizing` 或 `completed` 即视为完成。

合并的理由来自 EBS：同一块卷修改之后有冷却期，冷却期内发起的修改不会推进（仓库 `docs/modify-volume.md`）。PVC 改容量和改 VolumeAttributesClass 如果分两次调用，第二次就要等冷却期结束。

### 8.2 NodeExpandVolume：resize2fs 与 xfs_growfs

`NodeExpansionRequired` 为真时，kubelet 在节点上调 `NodeExpandVolume`（[10 篇 4.2 节](/posts/csi-10-expansion/)）。ebs 的实现按三步走：

1. `GetDeviceNameFromMount` 从挂载点反查设备，再用 `FindDevicePath` 按卷 ID 确认它就是这块卷；
2. `d.mounter.Resize` 调 mount-utils 的 `ResizeFs`，ext4 执行 `resize2fs`，xfs 执行 `xfs_growfs`；
3. `GetBlockSizeBytes` 读出块设备大小作为 `CapacityBytes` 返回。

把 `data-pg-0` 从 5Gi 改到 10Gi，StorageClass 需要像 `examples/kubernetes/resizing/manifests/storageclass.yaml` 那样写上 `allowVolumeExpansion: true`。三方接力分三步：

1. resizer 调 `ControllerExpandVolume`，EC2 把卷改成 10 GiB；
2. kubelet 调 `NodeExpandVolume`，`resize2fs /dev/nvme1n1` 在线扩展文件系统；
3. PVC 的 `status.capacity` 变成 10Gi。

nfs 只有第一段是真的，hostpath 两段都只改记录。

### 8.3 MODIFY_VOLUME 与 VolumeAttributesClass

扩容改的是容量，IOPS 与吞吐另有入口。VolumeAttributesClass 是 `storage.k8s.io` 下的集群级对象，描述一组可以在卷创建后修改的属性：

```yaml {linenos=inline}
# examples/kubernetes/modify-volume/manifests/volumeattributesclass.yaml
apiVersion: storage.k8s.io/v1
kind: VolumeAttributesClass
metadata:
  name: io2-class
driverName: ebs.csi.aws.com
parameters:
  type: io2
  iops: "3000"
  tagSpecification_1: "location=Seattle"
  tagSpecification_2: "cost-center="
```

这份 VolumeAttributesClass 在驱动里对应三类修改：

1. 第 6 行 `driverName` 必须与驱动名一致，external-resizer 只处理自己驱动的 VAC；
2. 第 8–9 行 `type` 与 `iops` 进入 `parseModifyVolumeParameters`，分别落到 `modifyDiskOptions.VolumeType` 与 `IOPS`，最终成为 `ModifyVolume` 的参数；
3. 第 10–11 行以 `tagSpecification` 开头的键变成要添加的卷标签，走 `ModifyTags`。

PVC 的 `spec.volumeAttributesClassName` 改成 `io2-class` 后，external-resizer 调 `ControllerModifyVolume`，卷在原地从 gp3 变成 io2、IOPS 变成 3000，卷 ID、挂载、数据都不变。

**改性能不需要重建卷**，这是三份驱动里只有 ebs 默认声明 `MODIFY_VOLUME` 的意义（[01 篇 1.5 节](/posts/csi-01-spec-and-shape/)）。

扩容与改属性都要调 EC2，下一章简单交代这些调用的凭据从哪来。

## 九、凭据：只有 controller 需要 AWS 权限

前面几章里，调 EC2 API 的只有 controller 侧：`CreateVolume`、`AttachVolume`、`DescribeVolumes`、`ModifyVolume`、快照相关的调用都在 `pkg/cloud`。节点侧的 `NewNodeService` 根本不接收 cloud 客户端（`pkg/driver/driver.go` 的 `NewDriver` 只把 `c` 传给 `NewControllerService`）。

controller 拿凭据有三种常见方式，都由 AWS SDK 的默认凭据链自动识别，驱动代码不区分：

1. EKS Pod Identity：在 EKS 上把 IAM 角色关联到 ServiceAccount `ebs-csi-controller-sa`，Pod 内的 SDK 从节点上的代理换取临时凭据，仓库文档把它列为推荐方式；
2. IRSA（IAM Roles for Service Accounts）：在 ServiceAccount 上加注解 `eks.amazonaws.com/role-arn`，Pod 用投影进来的 ServiceAccount token 向 AWS STS 换临时凭据；
3. 静态密钥：controller 清单里 `AWS_ACCESS_KEY_ID`、`AWS_SECRET_ACCESS_KEY` 两个环境变量引用 Secret `aws-secret`，`optional: true`，不建 Secret 就不生效。

凭据配错时 `Probe` 会暴露出来：controller 侧的 `Probe` 调 `cloud.DryRun`，失败返回 `FailedPrecondition`，提示检查网络与 IAM 凭据，liveness-probe 据此重启容器。

节点侧的 `ebs-csi-node-sa` 只需要 Kubernetes 权限：读 Node 对象（IMDS 不可用时的元数据来源），以及摘掉自己的 `ebs.csi.aws.com/agent-not-ready` 污点（`startNotReadyTaintWatcher` 在 allocatable 写好后移除它）。查询 IMDS 本身不需要凭据。

至此 ebs 的主要路径都已读完。最后把三份驱动放在一起比较。

## 十、三份驱动的能力对照

前九章逐项读了 ebs，15、16 篇读了 hostpath 与 nfs。三者在同一组维度上的差别如下：

| 维度 | hostpath | nfs | ebs |
| --- | --- | --- | --- |
| attach | 默认 trivialHandler，驱动不参与 | `attachRequired: false`，没有 VA | csiHandler，调 EC2 `AttachVolume` 并等 `attached` |
| publish_context | 空 | 无 | `devicePath` |
| NodeStage | 只往 `state.json` 记路径 | 不声明 | 找 NVMe 设备、按需格式化、挂 `globalmount` |
| 拓扑粒度 | 节点 | 不报 | 可用区 |
| 单节点挂载上限 | 默认不报 | 不报 | 按实例类型与 ENI 计算，周期刷新 |
| 快照 | 目录打包，元数据进 `state.json` | tar 归档 | EC2 快照 |
| 克隆 | 复制目录 | 复制目录 | `CopyVolumes` |
| 扩容 | 只改记录 | 只有 controller 一段 | EC2 `ModifyVolume` + `resize2fs`/`xfs_growfs` |
| 改属性 | 开关打开才声明 | 不支持 | 默认声明，VAC 改类型、IOPS、吞吐 |
| RWX | 不校验访问模式，但卷只在一台节点上 | 支持 | 只有 Block 模式的多重挂载 |
| 部署 | 单 Pod StatefulSet | Deployment + DaemonSet | Deployment + DaemonSet |

RWX 一行来自 `isValidCapability`：ebs 只接受 `SINGLE_NODE_WRITER`，以及 Block 模式下的 `MULTI_NODE_MULTI_WRITER`（EBS 多重挂载）。文件系统模式的 ReadWriteMany 会在 `CreateVolume` 校验时被拒绝。

表里有四项只有 ebs 能演示：

1. 真实的 attach 与 detach，包括 VA 上的 `attachError`、PV 上的 attacher finalizer；
2. 非空的 `publish_context`，以及节点侧按它找设备；
3. 第一次 stage 时的格式化与之后的「不重新格式化」；
4. CSINode 的 `allocatable.count` 与调度器的挂载数检查。

## 结语

三份驱动各占一格：hostpath 把所有角色塞进一个 Pod，适合读源码与跑 csi-sanity；nfs 用卷 ID 记住一切，没有 attach 也没有 stage；ebs 把前两者走过场的步骤全部做实。[14](/posts/csi-14-sanity-and-checklist/) 篇的七条约定，在 ebs 里的落点如下：

| 约定（14 篇） | ebs 的做法 |
| --- | --- |
| 3.1 幂等 | `CreateDisk` 用卷名的 sha256 作 `ClientToken`；`NewDevice` 发现卷已挂上就跳过 `AttachVolume`；`NodeStageVolume` 看到同一设备已挂就返回成功 |
| 3.2 错误码 | 挂载数超限给 `ResourceExhausted`，触发 kubelet 刷新 CSINode；找不到设备给 `NotFound`；并发冲突给 `Aborted` |
| 3.3 能力 | 声明 `PUBLISH_UNPUBLISH_VOLUME`，external-attacher 因此选 csiHandler；声明 `MODIFY_VOLUME`，VAC 才会被转发 |
| 3.4 拓扑 | `NodeGetInfo` 报可用区，`pickVolumeTopology` 按 preferred 首项建盘 |
| 3.5 卷 ID | 卷 ID 由 EC2 分配，既不靠本地状态文件，也不自描述，事实存在云端 |
| 3.6 并发 | 三个 `inFlight` 分别以卷名、卷 ID 加节点 ID、卷 ID 为键；设备名分配另有一把 `deviceManager.mux` |
| 3.7 重启 | 进程里只有 `inFlight` 与设备分配的内存状态，重启后从 `DescribeInstances` 的块设备映射与 IMDS 重新得到一切 |

hostpath 的状态在一个 JSON 文件里，nfs 的状态在卷 ID 里，ebs 的状态在云 API 里。**状态放在哪，决定了驱动重启时要做什么、出错时该去哪里查**：ebs 出问题时，`DescribeVolumes` 里那条 attachment 的状态，比任何本地日志都更接近真相。
