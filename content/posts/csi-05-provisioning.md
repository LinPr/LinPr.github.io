---
title: 'csi 05 external-provisioner：从 selected-node 到 CreateVolume'
date: 2026-11-29T00:50:00+08:00
draft: false
tags: ["kubernetes", "csi", "存储", "external-provisioner", "CreateVolume", "幂等", "拓扑"]
categories: ["存储"]
series: ["csi"]
author: "LinPr"
description: "PVC 上出现 selected-node 之后，由 external-provisioner 把这些字段翻译成 CreateVolumeRequest，再拿驱动的返回值构造 PV。本篇按源码讲清它怎么挑 PVC、请求里的每一项从哪来、hostpath 与 nfs 的 CreateVolume 差在哪、返回的错误码会触发哪种重试。"
---

[csi 04](/posts/csi-04-scheduler/) 结束时，调度器已经给 `data-pg-0` 写好 `volume.kubernetes.io/selected-node: node-1`，正停在 PreBind 里等 PVC 变成 `Bound`。把这份等待结束的是一块 PV，造出它的是 external-provisioner。先看它在 `demo` 命名空间里留下的两条事件：

```text
$ kubectl -n demo describe pvc data-pg-0 | sed -n '/Events:/,$p'
Events:
  Type    Reason                 Age   From                                             Message
  ----    ------                 ----  ----                                             -------
  Normal  WaitForFirstConsumer  30s   persistentvolume-controller                      waiting for first consumer to be created before binding
  Normal  ExternalProvisioning  20s   persistentvolume-controller                      Waiting for a volume to be created either by the external provisioner 'hostpath.csi.k8s.io' or manually by the system administrator. ...
  Normal  Provisioning          15s   hostpath.csi.k8s.io_csi-hostpathplugin-0_<id>    External provisioner is provisioning volume for claim "demo/data-pg-0"
  Normal  ProvisioningSucceeded 15s   hostpath.csi.k8s.io_csi-hostpathplugin-0_<id>    Successfully provisioned volume pvc-7c1e2b3a-5d4f-4e8a-9b6c-2f1d0e9a8b7c
```

第三、四条的 `From` 是 provisioner 的身份，由驱动名、Pod 名和实例 id 拼成，和 PV 控制器那一行明显不同。同一段时间里，集群里多了一个对象：

```text
$ kubectl get pv pvc-7c1e2b3a-5d4f-4e8a-9b6c-2f1d0e9a8b7c -o yaml | sed -n '/^spec:/,$p'
spec:
  accessModes:
  - ReadWriteOnce
  capacity:
    storage: 5Gi
  claimRef:
    name: data-pg-0
    namespace: demo
    uid: 7c1e2b3a-5d4f-4e8a-9b6c-2f1d0e9a8b7c
  csi:
    driver: hostpath.csi.k8s.io
    volumeAttributes:
      storage.kubernetes.io/csiProvisionerIdentity: 1764300000-1234-hostpath.csi.k8s.io
    volumeHandle: 2b8f6f4e-9d3c-11f0-9a1e-3a7c5d2e1b40
  nodeAffinity:
    required:
      nodeSelectorTerms:
      - matchExpressions:
        - key: topology.hostpath.csi/node
          operator: In
          values: [node-1]
  persistentVolumeReclaimPolicy: Delete
  storageClassName: csi-hostpath-sc
  volumeMode: Filesystem
```

这块 PV 的名字就是 `pvc-<PVC UID>`，`claimRef` 已经指向 `data-pg-0`，`volumeHandle` 是驱动自己编的字符串，`nodeAffinity` 只允许 node-1。本篇回答四个问题：

1. provisioner 从哪个 PVC 上开始干活，为什么要看两个注解；
2. `CreateVolumeRequest` 的每一项分别来自哪个对象，`accessibility_requirements` 的 requisite 与 preferred 怎么算；
3. 驱动返回的 `volume_id`、`capacity_bytes`、`accessible_topology` 变成 PV 的哪些字段；
4. 驱动返回不同 gRPC 错误码时，provisioner 分别怎么处理。

PV 出现之后的绑定与 VolumeAttachment 属于 [csi 06](/posts/csi-06-binding-and-attach/)，节点上的两级挂载属于 [csi 07](/posts/csi-07-kubelet-volume-manager/) 与 [csi 08](/posts/csi-08-stage-and-publish/)。

## 一、一个 sidecar 的五步

### 1.1 启动参数决定它读哪些对象

`external-provisioner` 是部署在驱动 Pod 里的 sidecar，通过 Unix socket 与驱动通信，通过 apiserver 读写 PVC、PV、StorageClass、CSINode、CSIStorageCapacity。它的行为由启动参数决定，hostpath 的两套清单各是一个极端：

```yaml {linenos=inline}
# csi-driver-host-path/deploy/kubernetes-distributed/hostpath/csi-hostpath-plugin.yaml（节选 csi-provisioner 容器）
        - name: csi-provisioner
          image: registry.k8s.io/sig-storage/csi-provisioner:v6.4.0
          args:
            - -v=5
            - --csi-address=/csi/csi.sock
            - --feature-gates=Topology=true
            - --enable-capacity
            - --capacity-ownerref-level=0 # pod is owner
            - --node-deployment=true
            - --strict-topology=true
            - --immediate-topology=false
            - --worker-threads=5
          env:
          - name: NODE_NAME
            valueFrom:
              fieldRef:
                apiVersion: v1
                fieldPath: spec.nodeName
          - name: NAMESPACE
            valueFrom:
              fieldRef:
                apiVersion: v1
                fieldPath: metadata.namespace
          - name: POD_NAME
            valueFrom:
              fieldRef:
                apiVersion: v1
                fieldPath: metadata.name
```

这些参数各自改变一件事：

1. 第 7 行 `--feature-gates=Topology=true` 打开 `Topology` gate（`pkg/features/features.go` 里默认值已是 `true`、阶段 `GA`），与驱动是否声明 `VOLUME_ACCESSIBILITY_CONSTRAINTS` 一起决定要不要拼拓扑。
2. 第 8–9 行 `--enable-capacity` 与 `--capacity-ownerref-level=0` 让它调 `GetCapacity` 并生成 `CSIStorageCapacity`，owner 是 Pod 自己。这是 [csi 04](/posts/csi-04-scheduler/) 3.3 节那些 `csisc-` 对象的来源。
3. 第 10 行 `--node-deployment=true` 让每个节点上的实例只处理 `selected-node` 等于自己节点的 PVC，`NODE_NAME` 环境变量是它的依据。
4. 第 11–12 行 `--strict-topology=true` 与 `--immediate-topology=false` 改变拓扑的两种模式，见 3.1 节。
5. 第 13 行 `--worker-threads=5` 决定并发处理的 PVC 数。

`deploy/kubernetes-latest` 的集中部署除 `-v=5` 与 `--csi-address` 外只带第 7 行这一个功能参数，没有 `--enable-capacity`，也没有 `--node-deployment`。`nfs` 的控制器 Deployment 用的是另一组：`--extra-create-metadata=true`、`--timeout=1200s`、`--retry-interval-max=30m`、`--leader-election`，不开拓扑。

### 1.2 五步流程与它们读写的对象

上一节列出的参数决定了图里每一步的输入。这张图把 sidecar 内部的顺序与每一步碰到的 API 对象并排放：

{{< figure src="/images/posts/csi/05-provisioner-flow.svg" link="/images/posts/csi/05-provisioner-flow.svg" caption="external-provisioner 的五步：左侧是内部调用顺序，右侧是每一步对应的请求与对象，虚线是只读的对象或下游接手（点击查看大图）" >}}

图里最值得注意的是第三行：**sidecar 只把 `selected-node` 变成 `accessibility_requirements`，具体建在哪个目录、用什么 ID，全由驱动决定。** 这个字段里有两组 topology term，一个 term 就是一组 label（本例是 `topology.hostpath.csi/node: node-1`）：`requisite` 是硬约束，驱动只能在其中某个 term 描述的位置建卷，做不到就得返回 `ResourceExhausted`；`preferred` 只表达倾向，驱动可以忽略。provisioner 拿到 `volume_id` 后原样写进 PV 的 `volumeHandle`，不再解释它的含义。

五步之间没有跨组件调用，全部在 sidecar 进程内完成；唯一的跨进程通信是第三步的 gRPC。下面按顺序从第一步开始。

## 二、第一步：shouldProvision 挑出属于自己的 PVC

### 2.1 两个注解与一个 StorageClass

sidecar 启动后先做一次领导选举：多个副本用同一个 Lease 抢锁，只有 leader 进入主循环，其余待命。leader 选定之后，`ProvisionController` 才从 workqueue 里取 PVC，先过一道 `shouldProvision`。它决定这个 PVC 要不要处理，也决定 `data-pg-0` 为什么在调度器写注解之前一直没人管。

```go {linenos=inline}
// vendor/sigs.k8s.io/sig-storage-lib-external-provisioner/v13/controller/controller.go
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

// shouldDelete returns whether a volume should have its backing volume
// deleted, i.e. whether a Delete is "desired"
func (ctrl *ProvisionController) shouldDelete(ctx context.Context, volume *v1.PersistentVolume) bool {
	logger := klog.FromContext(ctx)
	// ...
```

这段代码有四个判断点：

1. 第 3–5 行，PVC 已经有 `spec.volumeName` 就不处理。`data-pg-0` 的 `spec.volumeName` 还是空的。
2. 第 7–11 行调 `csiProvisioner.ShouldProvision`，比对 PVC 的 `storage-provisioner` 注解与自己的驱动名。
3. 第 13–15 行取注解，先读 `volume.kubernetes.io/storage-provisioner`，没有再退回 `volume.beta.kubernetes.io/storage-provisioner`。
4. 第 25–35 行判断绑定模式：`WaitForFirstConsumer` 要求 PVC 上还有非空的 `selected-node`，否则返回 `false`。

第 26–30 行的注释解释了第四条为什么存在：调度器写注解之后 provisioner 才可能看到 PVC，但 provisioner 自己也会删掉 `selected-node` 要求重排，所以两个条件都要在每一轮重新检查。**在 `selected-node` 出现之前，`data-pg-0` 在这里就被过滤掉，不会有任何事件。**

### 2.2 csiProvisioner 再查一遍驱动名与节点

上一节的第 7 行进入了 CSI 自己的实现，这一节看它在多实例部署时怎么保证只有一个实例干活：

```go {linenos=inline}
// pkg/controller/controller.go
func (p *csiProvisioner) ShouldProvision(ctx context.Context, claim *v1.PersistentVolumeClaim) bool {
	provisioner, ok := claim.Annotations[annStorageProvisioner]
	if !ok {
		provisioner = claim.Annotations[annBetaStorageProvisioner]
	}
	migratedTo := claim.Annotations[annMigratedTo]
	if provisioner != p.driverName && migratedTo != p.driverName {
		// Non-migrated in-tree volume is requested.
		return false
	}
	// Either CSI volume is requested or in-tree volume is migrated to CSI in PV controller
	// and therefore PVC has CSI annotation.
	//
	// But before we start provisioning, check that we are (or can
	// become) the owner if there are multiple provisioner instances.
	// That we do this here is crucial because if we return false here,
	// the claim will be ignored without logging an event for it.
	// We don't want each provisioner instance to log events for the same
	// claim unless they really need to do some work for it.
	owned, err := p.checkNode(ctx, claim, nil, "should provision")
	if err == nil {
		if !owned {
			return false
		}
	} else {
		// This is unexpected. Here we can only log it and let
		// a provisioning attempt start. If that still fails,
		// a proper event will be created.
		klog.V(2).Infof("trying to become an owner of PVC %s/%s in advance failed, will try again during provisioning: %s",
			claim.Namespace, claim.Name, err)
	}

	// Start provisioning.
	return true
}
```

两段判断：

1. 第 3–11 行取两个注解与 `pv.kubernetes.io/migrated-to`。三者都不等于自己的驱动名时返回 `false`，这个 PVC 与它无关。
2. 第 21–32 行调 `checkNode`。分布式部署下它按 `selected-node` 分派：等于本节点返回 `true`，是别的节点返回 `false`，为空则尝试 `becomeOwner` 抢下来。

`data-pg-0` 的 `selected-node` 是 node-1，所以只有 node-1 上那个 instance 会返回 `true`。其余节点的实例静默跳过，不产生日志噪声，也不产生事件。

### 2.3 名字与容量：请求的前两项

上一节确定了「谁来建」，这一节开始拼请求。`prepareProvision` 先算出卷名与容量：

```go {linenos=inline}
// pkg/controller/controller.go
	if claim.Spec.Selector != nil {
		return nil, controller.ProvisioningFinished, fmt.Errorf("claim Selector is not supported")
	}

	pvName, err := makeVolumeName(p.volumeNamePrefix, string(claim.ObjectMeta.UID), p.volumeNameUUIDLength)
	if err != nil {
		return nil, controller.ProvisioningFinished, err
	}

	fsTypesFound := 0
	fsType := ""
	for k, v := range sc.Parameters {
		if strings.ToLower(k) == "fstype" || k == prefixedFsTypeKey {
			fsType = v
			fsTypesFound++
		}
		if strings.ToLower(k) == "fstype" {
			klog.Warning(deprecationWarning("fstype", prefixedFsTypeKey, ""))
		}
	}
	if fsTypesFound > 1 {
		return nil, controller.ProvisioningFinished, fmt.Errorf("fstype specified in parameters with both \"fstype\" and \"%s\" keys", prefixedFsTypeKey)
	}
	if fsType == "" && p.defaultFSType != "" {
		fsType = p.defaultFSType
	}

	capacity := claim.Spec.Resources.Requests[v1.ResourceName(v1.ResourceStorage)]
	volSizeBytes := capacity.Value()

	volumeCaps, err := p.getVolumeCapabilities(claim, sc, fsType)
	if err != nil {
		return nil, controller.ProvisioningFinished, err
	}

	// Create a CSI CreateVolumeRequest and Response
	req := csi.CreateVolumeRequest{
		Name:               pvName,
		Parameters:         sc.Parameters,
		VolumeCapabilities: volumeCaps,
		CapacityRange: &csi.CapacityRange{
			RequiredBytes: int64(volSizeBytes),
		},
	}
```

三件事：

1. 第 6 行调 `makeVolumeName`，默认前缀 `pvc`、`--volume-name-uuid-length` 为 -1 时不做截断，结果就是 `pvc-<PVC UID>`，即 `pvc-7c1e2b3a-5d4f-4e8a-9b6c-2f1d0e9a8b7c`。这个名字同时是 PV 的名字与 `CreateVolumeRequest.name`。
2. 第 11–27 行处理 `fstype`。`sc.Parameters` 里 `fstype` 与 `csi.storage.k8s.io/fstype` 同时出现会报错，`csi-hostpath-sc` 两个都没有，`fsType` 取 `--default-fstype` 的值，默认是空字符串，所以 PV 的 `spec.csi` 里不会出现 `fstype`。
3. 第 29–30 行把 `requests.storage` 换算成字节，`5Gi` 即 `5368709120`，第 38–45 行把它填进 `CapacityRange.RequiredBytes`。`LimitBytes` 不设，CSI 规范里表示「不设上限」。

`volume_capabilities` 由 `getVolumeCapabilities` 生成：`ReadWriteOnce` 映射为 `SINGLE_NODE_WRITER`，`volumeMode: Filesystem` 映射为 `mount`，并把 `sc.MountOptions` 一并带上。请求的前四项到这里齐了。

## 三、第二步：拓扑与参数

### 3.1 requisite 与 preferred 从哪来

上一节拼出了与卷本身有关的字段，这一节回答「建在哪」这个字段。`data-pg-0` 有 `selected-node`，这一段代码就是必走的：

```go {linenos=inline}
// pkg/controller/controller.go
	if p.supportsTopology() {
		requirements, err := GenerateAccessibilityRequirements(
			p.client,
			p.driverName,
			claim.UID,
			claim.Name,
			sc.AllowedTopologies,
			selectedNodeName,
			p.strictTopology,
			p.immediateTopology,
			p.csiNodeLister,
			p.nodeLister,
			p.pvcNodeStore)
		if apierrors.IsNotFound(err) {
			// The node or CSINode object can't be found, ask the scheduler for a reschedule
			return nil, controller.ProvisioningReschedule, err
		} else if err != nil {
			return nil, controller.ProvisioningNoChange, fmt.Errorf("error generating accessibility requirements: %v", err)
		}
		req.AccessibilityRequirements = requirements
	}
```

第 2 行的 `supportsTopology()` 是前提：驱动要声明 `VOLUME_ACCESSIBILITY_CONSTRAINTS`，且 `--feature-gates=Topology` 为真（`pkg/controller/topology.go` 的 `SupportsTopology`）。三个条件里任一不满足，`req.AccessibilityRequirements` 就是 nil。

`GenerateAccessibilityRequirements` 的返回值按三种情况算：

| 模式 | 触发条件 | requisite | preferred |
| --- | --- | --- | --- |
| 严格拓扑 | `--strict-topology=true` 且有 `selected-node` | 只有选中节点那一个 term | 与 requisite 相同 |
| 默认 | 有 `selected-node`、不严格 | `allowedTopologies` 展开，或全集群聚合 | 把选中节点的 term 排到最前 |
| 立即绑定 | 没有 `selected-node` 且 `--immediate-topology=true` | 全集群聚合 | 按 PVC 名哈希轮转 |

`kubernetes-distributed` 用的是第一行。`kubernetes-latest` 没有 `--strict-topology`，PVC 上也没有 `selected-node`，落在第三行。nfs 连这一步都进不来：驱动不声明 `VOLUME_ACCESSIBILITY_CONSTRAINTS`，`supportsTopology()` 为假，请求里根本没有这个字段。对 `data-pg-0`，strict 模式下请求里只有一个 term：`topology.hostpath.csi/node: node-1`。

选中节点的拓扑怎么取，代码里有一处容易忽略的细节：`topologyKeysLookup` 先查 `pvcNodeStore` 这份进程内缓存，没命中才读 `CSINode.spec.drivers[].topologyKeys`，再按 key 从 Node 的 label 取值。**如果节点上的驱动还没注册完，CSINode 里没有这个驱动，请求会报 `no topology key found for node node-1`。**

### 3.2 参数里的前缀键被剥掉

拓扑之后是 `parameters`。StorageClass 的 `parameters` 会被原样放进请求，但带 `csi.storage.k8s.io/` 前缀的键属于 sidecar 自己的命名空间，不能传给驱动：

```go {linenos=inline}
// pkg/controller/controller.go
func removePrefixedParameters(param map[string]string) (map[string]string, error) {
	newParam := map[string]string{}
	for k, v := range param {
		if strings.HasPrefix(k, csiParameterPrefix) {
			// Check if its well known
			switch k {
			case prefixedFsTypeKey:
			case prefixedProvisionerSecretNameKey:
			case prefixedProvisionerSecretNamespaceKey:
			case prefixedControllerPublishSecretNameKey:
			case prefixedControllerPublishSecretNamespaceKey:
			case prefixedNodeStageSecretNameKey:
			case prefixedNodeStageSecretNamespaceKey:
			case prefixedNodePublishSecretNameKey:
			case prefixedNodePublishSecretNamespaceKey:
			case prefixedControllerExpandSecretNameKey:
			case prefixedControllerExpandSecretNamespaceKey:
			case prefixedDefaultSecretNameKey:
			case prefixedDefaultSecretNamespaceKey:
			case prefixedNodeExpandSecretNameKey:
			case prefixedNodeExpandSecretNamespaceKey:
			case prefixedControllerModifySecretNameKey:
			case prefixedControllerModifySecretNamespaceKey:
			default:
				return map[string]string{}, fmt.Errorf("found unknown parameter key \"%s\" with reserved namespace %s", k, csiParameterPrefix)
			}
		} else {
			// Don't strip, add this key-value to new map
			// Deprecated parameters prefixed with "csi" are not stripped to preserve backwards compatibility
			newParam[k] = v
		}
	}
	return newParam, nil
}

// getVolumeContentSource is a helper function to process provisioning requests that include a DataSource
// currently we provide Snapshot and PVC, the default case allows the provisioner to still create a volume
// so that an external controller can act upon it.   Additional DataSource types can be added here with
// an appropriate implementation function
// ...
```

这段代码的行为可以用三条概括：

1. 第 4–6 行，不带前缀的键直接保留，StorageClass 的 `parameters` 里凡是没带 `csi.storage.k8s.io/` 前缀的键都这样进入请求（本例的 `csi-hostpath-sc` 没写 `parameters`，所以请求里没有这一组）。
2. 第 8–26 行，带前缀的键逐个比对白名单，命中就丢弃，不进入新 map。
3. 第 29–30 行，不在白名单里的前缀键直接报错，消息是 `found unknown parameter key "%s" with reserved namespace csi.storage.k8s.io/`。

`--extra-create-metadata` 打开时，第 796–801 行会再往 `parameters` 里补三个键：`csi.storage.k8s.io/pvc/name`、`csi.storage.k8s.io/pvc/namespace`、`csi.storage.k8s.io/pv/name`。nfs 的部署打开了它，用来在 `subDir` 模板里引用这些值；hostpath 没有开。

### 3.3 secrets 与最终请求

上一节剥掉了前缀键，这一节把剩下的字段补齐。`prepareProvision` 的结尾为六种 secret 生成引用（provisioner、ControllerPublish、NodeStage、NodePublish、ControllerExpand、NodeExpand），并调 `getCredentials` 读出内容放进 `req.Secrets`：

```go {linenos=inline}
// pkg/controller/controller.go
	csiPVSource := &v1.CSIPersistentVolumeSource{
		Driver: p.driverName,
		// VolumeHandle and VolumeAttributes will be added after provisioning.
		ControllerPublishSecretRef: controllerPublishSecretRef,
		NodeStageSecretRef:         nodeStageSecretRef,
		NodePublishSecretRef:       nodePublishSecretRef,
		ControllerExpandSecretRef:  controllerExpandSecretRef,
		NodeExpandSecretRef:        nodeExpandSecretRef,
	}

	req.Parameters, err = removePrefixedParameters(sc.Parameters)
	if err != nil {
		return nil, controller.ProvisioningFinished, fmt.Errorf("failed to strip CSI Parameters of prefixed keys: %v", err)
	}

	if p.extraCreateMetadata {
		// add pvc and pv metadata to request for use by the plugin
		req.Parameters[pvcNameKey] = claim.GetName()
		req.Parameters[pvcNamespaceKey] = claim.GetNamespace()
		req.Parameters[pvNameKey] = pvName
	}
```

1. 第 2–10 行构造 `CSIPersistentVolumeSource`，只填 `driver` 与几种 secret 引用。`volumeHandle` 与 `volumeAttributes` 注释写明要在建卷之后补。
2. 第 12–15 行剥前缀参数，失败时返回 `ProvisioningFinished`，因为这是配置错误，重试没用。
3. 第 17–22 行按需补 metadata 三个键。

`csi-hostpath-sc` 与 `nfs-csi` 都没有配 secret，所以请求里的 `secrets` 为空，PV 里的几个 `secretRef` 也都是 nil。

## 四、第三步：驱动侧的 CreateVolume

### 4.1 hostpath：state.json 保证幂等

请求发出后，sidecar 的角色只剩等回复。这一节看驱动怎么实现这个方法，重点在 CSI 规范要求的幂等——同名同参数的重复调用必须返回同一块卷。

```go {linenos=inline}
// pkg/hostpath/controllerserver.go
func (hp *hostPath) CreateVolume(ctx context.Context, req *csi.CreateVolumeRequest) (resp *csi.CreateVolumeResponse, finalErr error) {
	if err := hp.validateControllerServiceRequest(csi.ControllerServiceCapability_RPC_CREATE_DELETE_VOLUME); err != nil {
		klog.V(3).Infof("invalid create volume req: %v", req)
		return nil, err
	}

	if len(req.GetMutableParameters()) > 0 {
		if err := hp.validateControllerServiceRequest(csi.ControllerServiceCapability_RPC_MODIFY_VOLUME); err != nil {
			klog.V(3).Infof("invalid create volume req: %v", req)
			return nil, err
		}
		// Check if the mutable parameters are in the accepted list
		if err := hp.validateVolumeMutableParameters(req.MutableParameters); err != nil {
			return nil, err
		}
	}

	// Check arguments
	if len(req.GetName()) == 0 {
		return nil, status.Error(codes.InvalidArgument, "Name missing in request")
	}
	caps := req.GetVolumeCapabilities()
	if caps == nil {
		return nil, status.Error(codes.InvalidArgument, "Volume Capabilities missing in request")
	}

	// Keep a record of the requested access types.
	var accessTypeMount, accessTypeBlock bool

	for _, cap := range caps {
		if cap.GetBlock() != nil {
			accessTypeBlock = true
		}
		if cap.GetMount() != nil {
			accessTypeMount = true
		}
	}
	// A real driver would also need to check that the other
	// fields in VolumeCapabilities are sane. The check above is
	// just enough to pass the "[Testpattern: Dynamic PV (block
	// volmode)] volumeMode should fail in binding dynamic
	// provisioned PV to PVC" storage E2E test.

	if accessTypeBlock && accessTypeMount {
		return nil, status.Error(codes.InvalidArgument, "cannot have both block and mount access type")
	}

	var requestedAccessType state.AccessType

	if accessTypeBlock {
		requestedAccessType = state.BlockAccess
	} else {
		// Default to mount.
		requestedAccessType = state.MountAccess
	}

	capacity := int64(req.GetCapacityRange().GetRequiredBytes())
	limit := int64(req.GetCapacityRange().GetLimitBytes())
	if capacity < 0 || limit < 0 {
		return nil, status.Error(codes.InvalidArgument, "cannot have negative capacity")
	}
	if limit > 0 && capacity > limit {
		return nil, status.Error(codes.InvalidArgument, "capacity cannot exceed limit")
	}
	if capacity == 0 && limit > 0 {
		capacity = limit
	}

	// Lock before acting on global state. A production-quality
	// driver might use more fine-grained locking.
	hp.mutex.Lock()
	defer hp.mutex.Unlock()

	topologies := []*csi.Topology{}
	if hp.config.EnableTopology {
		topologies = append(topologies, &csi.Topology{Segments: map[string]string{TopologyKeyNode: hp.config.NodeID}})
	}

	// Need to check for already existing volume name, and if found
	// check for the requested capacity and already allocated capacity
	if exVol, err := hp.state.GetVolumeByName(req.GetName()); err == nil {
		// Since err is nil, it means the volume with the same name already exists
		// need to check if the size of existing volume is the same as in new
		// request
		if exVol.VolSize < capacity || (limit > 0 && exVol.VolSize > limit) {
			return nil, status.Errorf(codes.AlreadyExists, "Volume with the same name: %s but with different size already exist", req.GetName())
		}
		if req.GetVolumeContentSource() != nil {
			volumeSource := req.VolumeContentSource
			switch volumeSource.Type.(type) {
			case *csi.VolumeContentSource_Snapshot:
				if volumeSource.GetSnapshot() != nil && exVol.ParentSnapID != "" && exVol.ParentSnapID != volumeSource.GetSnapshot().GetSnapshotId() {
					return nil, status.Error(codes.AlreadyExists, "existing volume source snapshot id not matching")
				}
			case *csi.VolumeContentSource_Volume:
				if volumeSource.GetVolume() != nil && exVol.ParentVolID != volumeSource.GetVolume().GetVolumeId() {
					return nil, status.Error(codes.AlreadyExists, "existing volume source volume id not matching")
				}
			default:
				return nil, status.Errorf(codes.InvalidArgument, "%v not a proper volume source", volumeSource)
			}
		}
		// TODO (sbezverk) Do I need to make sure that volume still exists?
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

	volumeID := uuid.NewUUID().String()
	kind := req.GetParameters()[storageKind]
	// This code does not check whether hp.createVolume rounds capacity up;
	// a more robust driver would ensure any rounding does not exceed limit.
	vol, err := hp.createVolume(volumeID, req.GetName(), capacity, requestedAccessType, false /* ephemeral */, kind)
	if err != nil {
		return nil, err
	}
	klog.V(4).Infof("created volume %s at path %s", vol.VolID, vol.VolPath)
	// ...

```

这段代码的顺序值得逐条对：

1. 第 3–6 行先确认驱动声明了 `CREATE_DELETE_VOLUME` 能力。
2. 第 19–26 行校验请求：`name` 不能空，`volume_capabilities` 不能空。
3. 第 28–68 行处理容量。`RequiredBytes` 是下限，`LimitBytes` 是上限，负数与「下限大于上限」都返回 `InvalidArgument`；两者都为 0 时按 0 处理。
4. 第 75–78 行，`EnableTopology` 为真时把 `topology.hostpath.csi/node: <本实例 nodeid>` 作为 `AccessibleTopology`，这也是 [csi 04](/posts/csi-04-scheduler/) 里 PV `nodeAffinity` 的来源。
5. 第 80–114 行是幂等的核心：`GetVolumeByName` 按 `name` 查 `state.json`，命中就比对大小与内容来源，一致时直接返回已有卷的 `VolumeId` 与 `CapacityBytes`。
6. 第 116–123 行才真正创建：`volumeID := uuid.NewUUID().String()`，再按 `parameters["kind"]` 从对应容量池分配。

第 5 条解释了为什么重复请求安全：**hostpath 把名字、大小、ID 记在 `state.json` 里，进程重启后仍能查出「这个名字已经有卷了」。** 名字取的是 PVC UID，所以同一次建卷请求重放多少次都只会得到一块卷。

### 4.2 nfs：ID 编码与 0 容量

上一节的驱动在本地磁盘上建目录，这一节的驱动在一个共享的 NFS server 上建子目录，返回的 ID 是编码过的字符串：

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

	if server == "" {
		return nil, fmt.Errorf("%v is a required parameter", paramServer)
	}
	// Note: server is not run through validatePath; it is an NFS host, not a
	// path component. A caller who controls the server value can only redirect
	// the internal mount to an NFS server they already control, which is
	// inherent to how the server is encoded in the volume ID.

	if err := validatePath(baseDir); err != nil {
		return nil, fmt.Errorf("invalid share %q: %v", baseDir, err)
	}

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

	if err := validatePath(vol.subDir); err != nil {
		return nil, fmt.Errorf("invalid subDir %q: %v", vol.subDir, err)
	}

	if err := validateOnDeleteValue(onDelete); err != nil {
		return nil, err
	}

	vol.onDelete = defaultOnDeletePolicy
	if onDelete != "" {
		vol.onDelete = onDelete
	}

```

`newNFSVolume` 只做三件事：第 7–24 行从 `parameters` 里取 `server`、`share`、`subDir`、`onDelete` 并收集三个 metadata 占位符；第 43–51 行决定 `subDir`，为空时用卷名（即 `pvc-<uid>`）；最后调 `getVolumeIDFromNfsVol` 拼出 ID。拼法是：

```text
volume_id = <server>#<share>#<subDir>#<uuid>#<onDelete>
```

1. `server` 与 `share` 来自 StorageClass 的 `parameters`，`nfs-csi` 是 `nfs-server.default.svc.cluster.local` 与 `/`。
2. `subDir` 缺省是卷名；带 `subDir` 参数时会把其中的 `${pvc.metadata.name}` 之类占位符替换掉，并把 `uuid` 设为卷名以保证唯一。
3. 只有 `onDelete` 为 `retain` 或 `archive` 时才给第五段赋值；默认的 `delete` 留空，但空段仍然占位，所以 ID 末尾会多一个 `#`。

创建动作本身在 `CreateVolume` 里：挂上 `server:share`，`os.MkdirAll` 子目录，`copyVolume` 处理快照或克隆来源，最后返回。返回值里 `CapacityBytes: 0`，注释写明 `by setting it to zero, Provisioner will use PVC requested size as PV size`。sidecar 侧对应第 4.4 节的第一条分支。

### 4.3 两份驱动的对照

前两节的实现差别可以归到一张表里，右边一列是差异的原因：

| 项目 | hostpath | nfs | 为什么不同 |
| --- | --- | --- | --- |
| 卷的身份 | `uuid.NewUUID()` 生成的 UUID | `server#share#subDir#uuid` 编码 | 本地目录可以用任意 ID 定位，远端共享需要把定位信息写进 ID |
| 幂等依据 | `state.json` 里按名字查 | 子目录是否已存在（`MkdirAll` 幂等） | 两者都让重复调用返回同一结果 |
| 返回容量 | `CapacityBytes` 等于请求值 | 固定 0 | 共享目录不预分配空间，报 0 让 sidecar 采用 PVC 请求值 |
| 拓扑 | 返回本节点 `AccessibleTopology` | 不返回 | nfs 不声明 `VOLUME_ACCESSIBILITY_CONSTRAINTS`，任何节点都能挂 |
| 并发保护 | `hp.mutex` 全局锁 | `volumeLocks.TryAcquire(name)`，冲突返回 `Aborted` | nfs 是 Deployment，可能有并发请求；`Aborted` 让 sidecar 后台重试 |

第五行对应 `utils.go` 里的 `volumeOperationAlreadyExistsFmt`：`An operation with the given Volume ID %s already exists`。

## 五、第四步：把响应变成 PV

### 5.1 容量与卷 ID 的处理

上一章结束时 gRPC 返回了一个 `CreateVolumeResponse`。这一节看 sidecar 怎么读它，尤其是两个容易出问题的地方。

```go {linenos=inline}
// pkg/controller/controller.go
	req := result.req
	volSizeBytes := req.CapacityRange.RequiredBytes
	pvName := req.Name
	provisionerCredentials := req.Secrets

	createCtx := markAsMigrated(ctx, result.migratedVolume)
	createCtx, cancel := context.WithTimeout(createCtx, p.timeout)
	defer cancel()
	rep, err := p.csiClient.CreateVolume(createCtx, req)
	if err != nil {
		// Giving up after an error and telling the pod scheduler to retry with a different node
		// only makes sense if:
		// - The CSI driver supports topology: without that, the next CreateVolume call after
		//   rescheduling will be exactly the same.
		// - We are working on a volume with late binding: only in that case will
		//   provisioning be retried if we give up for now.
		// - The error is one where rescheduling is
		//   a) allowed (i.e. we don't have to keep calling CreateVolume because the operation might be running) and
		//   b) it makes sense (typically local resource exhausted).
		//   isFinalError is going to check this.
		//
		// We do this regardless whether the driver has asked for strict topology because
		// even drivers which did not ask for it explicitly might still only look at the first
		// topology entry and thus succeed after rescheduling.
		mayReschedule := p.supportsTopology() &&
			len(options.SelectedNodeName) > 0
		state := checkError(err, mayReschedule)
		klog.V(5).Infof("CreateVolume failed, supports topology = %v, node selected %v => may reschedule = %v => state = %v: %v",
			p.supportsTopology(),
			options.SelectedNodeName,
			mayReschedule,
			state,
			err)
		// Delete the entry in in memory cache if the error is final
		if p.supportsTopology() && (state == controller.ProvisioningFinished || state == controller.ProvisioningReschedule) {
			p.pvcNodeStore.Delete(claim.UID)
		}
		return nil, state, err
	}

	if rep.Volume != nil {
		klog.V(3).Infof("create volume rep: %+v", rep.Volume)
	}
	volumeAttributes := map[string]string{provisionerIDKey: p.identity}

	maps.Copy(volumeAttributes, rep.Volume.VolumeContext)
	respCap := rep.GetVolume().GetCapacityBytes()

	// According to CSI spec CreateVolume should be able to return capacity = 0, which means it is unknown. for example NFS/FTP
	if respCap == 0 {
		respCap = volSizeBytes
		klog.V(3).Infof("csiClient response volume with size 0, which is not supported by apiServer, will use claim size:%d", respCap)
	} else if respCap < volSizeBytes {
		capErr := fmt.Errorf("created volume capacity %v less than requested capacity %v", respCap, volSizeBytes)
		delReq := &csi.DeleteVolumeRequest{
			VolumeId: rep.GetVolume().GetVolumeId(),
		}
		err = cleanupVolume(ctx, p, delReq, provisionerCredentials)
		if err != nil {
			capErr = fmt.Errorf("%v. Cleanup of volume %s failed, volume is orphaned: %v", capErr, pvName, err)
		}
		// use InBackground to retry the call, hoping the volume is deleted correctly next time.
		return nil, controller.ProvisioningInBackground, capErr
	}

	if options.PVC.Spec.DataSource != nil ||
		(utilfeature.DefaultFeatureGate.Enabled(features.CrossNamespaceVolumeDataSource) &&
			options.PVC.Spec.DataSourceRef != nil && options.PVC.Spec.DataSourceRef.Namespace != nil &&
			len(*options.PVC.Spec.DataSourceRef.Namespace) > 0) {
		contentSource := rep.GetVolume().ContentSource
		if contentSource == nil {
			sourceErr := fmt.Errorf("volume content source missing")
			delReq := &csi.DeleteVolumeRequest{
				VolumeId: rep.GetVolume().GetVolumeId(),
			}
			err = cleanupVolume(ctx, p, delReq, provisionerCredentials)
			if err != nil {
				sourceErr = fmt.Errorf("%v. cleanup of volume %s failed, volume is orphaned: %v", sourceErr, pvName, err)
			}
			return nil, controller.ProvisioningInBackground, sourceErr
		}
	}
	pvReadOnly := false
	volCaps := req.GetVolumeCapabilities()
	// if the request only has one accessmode and if its ROX, set readonly to true
	// TODO: check for the driver capability of MULTI_NODE_READER_ONLY capability from the CSI driver
	if len(volCaps) == 1 && volCaps[0].GetAccessMode().GetMode() == csi.VolumeCapability_AccessMode_MULTI_NODE_READER_ONLY && p.controllerPublishReadOnly {
		pvReadOnly = true
	}

	result.csiPVSource.VolumeHandle = p.volumeIdToHandle(rep.Volume.VolumeId)
	result.csiPVSource.VolumeAttributes = volumeAttributes
	result.csiPVSource.ReadOnly = pvReadOnly
	pv := &v1.PersistentVolume{
		ObjectMeta: metav1.ObjectMeta{
			Name: pvName,
		},
		Spec: v1.PersistentVolumeSpec{
			AccessModes:  options.PVC.Spec.AccessModes,
			MountOptions: options.StorageClass.MountOptions,
			Capacity: v1.ResourceList{
				v1.ResourceName(v1.ResourceStorage): bytesToQuantity(respCap),
			},
			// TODO wait for CSI VolumeSource API
			PersistentVolumeSource: v1.PersistentVolumeSource{
				CSI: result.csiPVSource,
			},
		},
	}
```

按顺序有四段：

1. 第 7–40 行调 `CreateVolume`，失败时进入第六章的错误处理。
2. 第 48–65 行读 `CapacityBytes`。等于 0 时用请求值代替（nfs 走这条），小于请求值时调 `DeleteVolume` 清理并返回 `ProvisioningInBackground`，注释写明「清理失败则卷成为孤儿」。
3. 第 45–47 行给 `volumeAttributes` 加上 `storage.kubernetes.io/csiProvisionerIdentity`，值是 provisioner 的身份（启动时由时间戳、随机数与驱动名拼成）。驱动返回的 `VolumeContext`、以及 StorageClass 里不带前缀的参数，都合并进同一个 map。
4. 第 92–110 行构造 `PersistentVolume`：`Name` 是卷名，`AccessModes` 取自 PVC，`Capacity` 取实际值，`MountOptions` 与 `VolumeMode` 取自 StorageClass 与 PVC。

第 3 条的注解是排查用的：同一个 PVC 的 PV 上出现了哪个 provisioner 实例建的卷，能从这行读出来。

### 5.2 补齐 PV 的其余字段

上一节构造的 PV 还缺拓扑、回收策略与来源标注。这一节把它们补上：

```go {linenos=inline}
// pkg/controller/controller.go
		}
		maps.Copy(pv.Labels, p.nodeDeployment.VolumeLabels)
	}

	if options.StorageClass.ReclaimPolicy != nil {
		pv.Spec.PersistentVolumeReclaimPolicy = *options.StorageClass.ReclaimPolicy
	}

	if p.supportsTopology() {
		pv.Spec.NodeAffinity = GenerateVolumeNodeAffinity(rep.Volume.AccessibleTopology)
	}

	// Set VolumeMode to PV if it is passed via PVC spec when Block feature is enabled
	if options.PVC.Spec.VolumeMode != nil {
		pv.Spec.VolumeMode = options.PVC.Spec.VolumeMode
	}
	// Set FSType if PV is not Block Volume
	if !util.CheckPersistentVolumeClaimModeBlock(options.PVC) {
		pv.Spec.PersistentVolumeSource.CSI.FSType = result.fsType
	}

	vacName := claim.Spec.VolumeAttributesClassName
	if utilfeature.DefaultFeatureGate.Enabled(features.VolumeAttributesClass) && vacName != nil && *vacName != "" {
		pv.Spec.VolumeAttributesClassName = vacName
	}
```

1. 第 6–8 行 `StorageClass.reclaimPolicy` 非空时写进 `pv.Spec.PersistentVolumeReclaimPolicy`。`csi-hostpath-sc` 写的是 `Delete`，PV 上这一项就是 `Delete`。
2. 第 10–12 行 `supportsTopology()` 为真时，用驱动返回的 `AccessibleTopology` 生成 `nodeAffinity`。`GenerateVolumeNodeAffinity`（`pkg/controller/topology.go`）把每个 topology 的每个 segment 变成一个 `NodeSelectorTerm`，operator 固定为 `In`。这正是 1.1 节 PV 里 `topology.hostpath.csi/node In [node-1]` 的来历。
3. 第 18–21 行，不是块设备时把 `fsType` 写进 `spec.csi.fstype`。
4. 第 23–26 行在 gate 打开且 PVC 指定了 `VolumeAttributesClassName` 时把它带上，本例没有。

PV 到这里只差三样：`claimRef`、`storageClassName`、`provisioned-by` 注解。它们由 lib 在 `provisionClaimOperation` 的末尾补，因为这三样属于「这个 PV 归谁」，不属于驱动：

```go {linenos=inline}
// vendor/sigs.k8s.io/sig-storage-lib-external-provisioner/v13/controller/controller.go
	logger.V(4).Info("Volume is provisioned", "PV", volume.Name)

	// Set ClaimRef and the PV controller will bind and set annBoundByController for us
	volume.Spec.ClaimRef = claimRef

	// Add external provisioner finalizer if it doesn't already have it
	if ctrl.addFinalizer && !ctrl.checkFinalizer(volume, finalizerPV) {
		volume.ObjectMeta.Finalizers = append(volume.ObjectMeta.Finalizers, finalizerPV)
	}

	metav1.SetMetaDataAnnotation(&volume.ObjectMeta, annDynamicallyProvisioned, class.Provisioner)
	volume.Spec.StorageClassName = claimClass

	logger.V(4).Info("Succeeded")

	if err := ctrl.volumeStore.StoreVolume(logger, claim, volume); err != nil {
		return ProvisioningFinished, err
	}
	return ProvisioningFinished, nil
}
```

1. 第 4–5 行把 `claimRef` 写成 PVC 的引用。PV 控制器靠它找到要绑的 PVC。
2. 第 7–10 行加上 `external-provisioner.volume.kubernetes.io/finalizer`，删除时由 provisioner 负责先调 `DeleteVolume`。
3. 第 12 行写 `pv.kubernetes.io/provisioned-by: hostpath.csi.k8s.io`，第 13 行写 `storageClassName`。
4. 第 17–19 行调 `StoreVolume` 把 PV 提交给 apiserver。

**从这一刻起，PV 控制器与调度器都靠 `claimRef` 认出这块 PV。** `StoreVolume` 失败时返回错误，PVC 会重新入队，下一次进来第 2 章的 `shouldProvision` 仍然为真，但 `provisionClaimOperation` 会先在 lister 里发现 PV 已存在而直接结束。

## 六、第五步：错误码决定重试方式

### 6.1 checkError 的映射表

第五章默认 `CreateVolume` 成功。这一节回答失败时怎么办，sidecar 的选择完全由 gRPC 状态码决定：

```go {linenos=inline}
// pkg/controller/controller.go
func checkError(err error, mayReschedule bool) controller.ProvisioningState {
	// Sources:
	// https://github.com/grpc/grpc/blob/master/doc/statuscodes.md
	// https://github.com/container-storage-interface/spec/blob/master/spec.md
	st, ok := status.FromError(err)
	if !ok {
		// This is not gRPC error. The operation must have failed before gRPC
		// method was called, otherwise we would get gRPC error.
		// We don't know if any previous CreateVolume is in progress, be on the safe side.
		return controller.ProvisioningInBackground
	}
	switch st.Code() {
	case codes.ResourceExhausted:
		// CSI: operation not pending, "Unable to provision in `accessible_topology`"
		// However, it also could be from the transport layer for "message size exceeded".
		// Cannot be decided properly here and needs to be resolved in the spec
		// https://github.com/container-storage-interface/spec/issues/419.
		// What we assume here for now is that message size limits are large enough that
		// the error really comes from the CSI driver.
		if mayReschedule {
			// may succeed elsewhere -> give up for now
			return controller.ProvisioningReschedule
		}
		// We still assume that gRPRC message size limits are large enough, see above.
		// The CSI driver has run out of space, provisioning is not in progress.
		return controller.ProvisioningFinished
	case codes.Canceled, // gRPC: Client Application cancelled the request
		codes.DeadlineExceeded, // gRPC: Timeout
		codes.Unavailable,      // gRPC: Server shutting down, TCP connection broken - previous CreateVolume() may be still in progress.
		codes.Aborted:          // CSI: Operation pending for volume
		return controller.ProvisioningInBackground
	}
	// All other errors mean that provisioning either did not
	// even start or failed. It is for sure not in progress.
	return controller.ProvisioningFinished
}

```

映射关系可以整理成四行：

| gRPC 码 | 含义 | 返回的状态 | 后果 |
| --- | --- | --- | --- |
| 非 gRPC 错误 | 调用前就失败了 | `ProvisioningInBackground` | 无法判断卷是否在建，按可能进行中处理 |
| `ResourceExhausted` | 容量不足或拓扑不可用 | `mayReschedule` 为真时 `ProvisioningReschedule`，否则 `ProvisioningFinished` | 前者让调度重排，后者结束 |
| `Canceled`、`DeadlineExceeded`、`Unavailable`、`Aborted` | 超时、连接断开、驱动报操作进行中 | `ProvisioningInBackground` | 保持重试 |
| 其余 | 明确失败 | `ProvisioningFinished` | 结束本轮 |

`mayReschedule` 的计算在 `Provision` 里：`p.supportsTopology() && len(options.SelectedNodeName) > 0`。**只有「驱动支持拓扑」且「这次是按调度器选的节点建卷」时，`ResourceExhausted` 才会被翻译成「换个节点再试」。**

### 6.2 ProvisioningReschedule：删掉 selected-node

上一节表格里的 `ProvisioningReschedule` 需要有人执行，执行者是 lib 的 `provisionVolumeErrorHandling`：

```go {linenos=inline}
// vendor/sigs.k8s.io/sig-storage-lib-external-provisioner/v13/controller/controller.go
func (ctrl *ProvisionController) rescheduleProvisioning(ctx context.Context, claim *v1.PersistentVolumeClaim) error {
	if _, ok := claim.Annotations[annSelectedNode]; !ok {
		// Provisioning not triggered by the scheduler, skip
		return nil
	}

	var newClaim *v1.PersistentVolumeClaim
	err := retry.RetryOnConflict(retry.DefaultBackoff, func() error {
		freshClaim, err := ctrl.client.CoreV1().PersistentVolumeClaims(claim.Namespace).Get(ctx, claim.Name, metav1.GetOptions{})
		if err != nil {
			return err
		}
		if _, ok := freshClaim.Annotations[annSelectedNode]; !ok {
			return nil // already removed, nothing to do
		}
		delete(freshClaim.Annotations, annSelectedNode)
		newClaim, err = ctrl.client.CoreV1().PersistentVolumeClaims(freshClaim.Namespace).Update(ctx, freshClaim, metav1.UpdateOptions{})
		return err
	})
	if err != nil {
		return fmt.Errorf("delete annotation 'annSelectedNode' for PersistentVolumeClaim %q: %v", klog.KObj(newClaim), err)
	}

	// Save updated claim into informer cache to avoid operations on old claim.
	if newClaim != nil {
		if err := ctrl.claimInformer.GetStore().Update(newClaim); err != nil {
			// ...
```

1. 第 3–6 行先确认 PVC 上确实有 `selected-node`，没有就直接返回，因为这种情况不是调度器触发的。
2. 第 9–20 行在 `RetryOnConflict` 里重新读 PVC、删注解、Update。重新读是因为从取到 PVC 到这里可能已经过去很久。
3. 第 25–27 行把新对象写回 informer 缓存，避免后续处理拿到旧版本。

注解被删掉之后，[csi 04](/posts/csi-04-scheduler/) 5.2 节描述的链条开始运转：调度器的 `checkBindings` 读到 `selected-node` 与 `pod.Spec.NodeName` 不符，返回 `provisioning failed`，PreBind 失败，Pod 回队列重排。**这是 provisioner 唯一能主动影响调度结果的动作。**

`ProvisioningInBackground` 则不同：PVC 留在 `claimsInProgress` 里，按 `--retry-interval-start`（默认 1s，每次翻倍）到 `--retry-interval-max`（默认 5m）之间重试，期间不产生新事件。这条路径用于「驱动可能还在后台建卷」的情况，重试时必须靠 4.1 节的幂等保证不会建出两块。

### 6.3 走查：node-1 的 fast 池满了

把第五章到本章串起来走一遍。假设 `pg-0` 调度到 node-1 之后，node-1 的 `fast` 池被另一个 PVC 占满，`CreateVolume` 返回 `ResourceExhausted`：

1. `checkError` 看到 `ResourceExhausted` 且 `mayReschedule` 为真，返回 `ProvisioningReschedule`。
2. lib 发出 `ProvisioningFailed` 警告事件，内容为 `requested capacity 5368709120 exceeds remaining capacity for "fast", 98Gi out of 100Gi already used`（文案来自 `pkg/hostpath/hostpath.go` 的 `createVolume`，这里按 node-1 的池已用 98Gi 代入）。
3. `rescheduleProvisioning` 删掉 `data-pg-0` 的 `selected-node`，PVC 上只剩两个 `storage-provisioner` 注解。
4. 调度器 PreBind 失败，`pg-0` 回队列；下一次 Filter 时 node-1 的 `CSIStorageCapacity` 已经变小，Pod 落到 node-2。
5. node-2 上的 provisioner 实例抢到 `selected-node: node-2`，重新拼请求，`requisite` 变成 `node-2` 的拓扑，建卷成功，PV 的 `nodeAffinity` 指向 node-2。

整条链上没有任何组件直接调用另一个组件，交接全部靠 PVC 上的注解与 PV 对象本身。

## 七、小结

从 `selected-node` 到一块 PV，external-provisioner 做的事可以收成五句：

1. `shouldProvision` 只在 PVC 未绑定、注解指向自己、且 `WaitForFirstConsumer` 下 `selected-node` 非空时才继续。
2. `prepareProvision` 用 `pvc-<uid>` 作名字与容量拼出请求，再按 `--strict-topology` 把选中节点写成 `accessibility_requirements.requisite`，并把 `parameters` 里 `csi.storage.k8s.io/` 前缀的键剥掉。
3. 驱动的 `CreateVolume` 必须幂等：hostpath 靠 `state.json` 按名字查，nfs 靠 `MkdirAll` 与编码进 ID 的子目录路径。
4. 返回值里的 `volume_id`、`capacity_bytes`、`accessible_topology` 分别变成 `volumeHandle`、`capacity`、`nodeAffinity`；`claimRef`、`storage-provisioner`、`provisioned-by` 由 sidecar 补齐。
5. 失败时按 gRPC 码分流：`ResourceExhausted` 在可重排时删 `selected-node` 换节点，超时类留在后台重试。

PV 只是一个对象，PVC 还是 `Pending`。把两者连起来的是 PV 控制器的 `bind`——它给 PVC 写 `volumeName` 与 `bind-completed`，调度器的 PreBind 因此返回，Pod 才拿到 `spec.nodeName`。这一步以及紧接着的 VolumeAttachment 由谁创建，是 [csi 06 绑定与附着：PV 控制器收尾，AD 控制器接手](/posts/csi-06-binding-and-attach/) 的内容。
