---
title: 'csi 04 调度器怎么替卷选节点'
date: 2026-11-29T00:40:00+08:00
draft: false
tags: ["kubernetes", "csi", "存储", "调度器", "VolumeBinding", "CSIStorageCapacity", "拓扑"]
categories: ["存储"]
series: ["csi"]
author: "LinPr"
description: "pg-0 从 Pending 到分到 node-1，中间是 kube-scheduler 的四个与存储有关的插件。本篇按源码讲清 PreFilter 为什么不为未绑定的 PVC 挡路、Filter 在 node-1 与 node-2 上各读了哪些对象、selected-node 为什么到 PreBind 才写进 apiserver，以及 PreBind 等待期间 provisioner 失败会怎样让调度重来。"
---

[csi 03](/posts/csi-03-pv-controller/) 结束时，`data-pg-0` 上已经有了 `volume.kubernetes.io/storage-provisioner` 注解，phase 仍是 `Pending`。在这条时间线里，annotations 中的另一个键出现得更早，写它的不是 PV 控制器，而是 kube-scheduler：

```text
$ kubectl -n demo get pod pg-0
NAME   READY   STATUS    RESTARTS   AGE
pg-0   0/1     Pending   0          4s

$ kubectl -n demo get pvc data-pg-0 \
    -o jsonpath='{.metadata.annotations.volume\.kubernetes\.io/selected-node}'
node-1

$ kubectl -n demo get pvc data-pg-0 \
    -o jsonpath='{.metadata.annotations.volume\.kubernetes\.io/storage-provisioner}'
hostpath.csi.k8s.io
```

第一条命令时 `pg-0` 还没有 `spec.nodeName`，第二条命令已经能读到 `selected-node: node-1`。**调度器先把选中的节点写进 PVC，再写进 Pod。** 同一条路径还有另一种结局：容量不够时，Pod 停在 Pending，PVC 上什么都不会多出来：

```text
$ kubectl -n demo describe pod pg-0 | sed -n '/Events:/,$p'
Events:
  Type     Reason            Age   From               Message
  ----     ------            ----  ----               -------
  Warning  FailedScheduling  5s    default-scheduler  0/2 nodes are available: 2 node(s) did not have enough free storage.
```

这两组输出出自同一个插件在不同阶段的结果，本篇沿着它回答三个问题：

1. PreFilter 与 Filter 在 node-1、node-2 上分别读了哪些对象，得出「够」或「不够」；
2. Reserve 已经在内存里给 PVC 副本加过 `selected-node`，为什么直到 PreBind 才写进 apiserver；
3. 注解写下去之后，调度器为什么停下来每秒查一次 PVC，而不是直接写 `spec.nodeName`。

插件的打分函数与 assume cache 的版本号机制在 [调度器系列第 11 篇](/posts/sched-plugin-11-volume-binding/) 里讲过；容量上限的计数细节在 [第 10 篇](/posts/sched-plugin-10-node-volume-limits/)。本篇关心的是它们和存储组件之间的交接。

## 一、四个插件，一次交棒

### 1.1 与存储有关的插件各读什么

`pg-0` 被调度时，kube-scheduler 的默认插件里有四个会碰存储。调度框架把一次调度拆成若干**扩展点**（PreFilter、Filter、Reserve、PreBind 这些阶段），插件启动时声明自己参与哪些，任何一个扩展点返回失败，相应节点或被排除、或整个 Pod 回队列。下面四个插件按扩展点顺序执行，各自读不同的对象：

{{< figure src="/images/posts/csi/04-scheduler-handoff.svg" link="/images/posts/csi/04-scheduler-handoff.svg" caption="调度器为 pg-0 选节点的过程：左列是调度周期与绑定周期的各步骤，右列是收到 PVC Update 的存储组件，橙色与灰色虚线是两条回执路径（点击查看大图）" >}}

图里最上面一排是这几个插件的输入，都来自 informer 缓存，调度器不直接访问 apiserver 查询：

| 插件 | 参与的扩展点 | 读的对象 | 对 `pg-0` 的结果 |
| --- | --- | --- | --- |
| VolumeRestrictions | PreFilter、Filter | Pod 的 `spec.volumes`、`ReadWriteOncePod` 的 PVC | `data-pg-0` 是 `ReadWriteOnce`，PreFilter 直接 Skip |
| VolumeBinding | PreFilter、Filter、Reserve、PreBind、Unreserve | PVC、PV、StorageClass、CSIDriver、CSIStorageCapacity、Node label | 主角，见第三、四章 |
| VolumeZone | PreFilter、Filter | PV `nodeAffinity` 里的 zone label | `data-pg-0` 未绑定、绑定模式延迟，PreFilter 返回 Skip |
| NodeVolumeLimits（`CSILimits`） | PreFilter、Filter | `CSINode.allocatable.count`、CSIDriver、VolumeAttachment、PVC | hostpath 没有写 `allocatable.count`，Filter 直接返回 |

前两行说明一个反直觉的事实：**在 WaitForFirstConsumer 模式下，调度器自己并不知道卷最终建在哪。** 它只判断「把卷建在这个节点上，可行吗」，可行就把节点写进 PVC，剩下的交给 external-provisioner。

表里 `VolumeAttachment` 是存储 API 里的一个对象，记「某块 PV 已经附着到某台节点」，由 AD 控制器创建、由 external-attacher 回填状态，[csi 06](/posts/csi-06-binding-and-attach/) 整篇讲它；本节只把它当作「这个节点上已经挂了哪些卷」的计数来源。

### 1.2 交棒只有一个动作

图里左右两列之间只有一条实线，从 `bindAPIUpdate` 指向 PV 控制器。这是调度器在整个过程中唯一一次改动存储相关的 API 对象：给 PVC 加一个注解。

调度周期（PreFilter、Filter、Reserve）不写任何 API 对象，结果只存在 `CycleState` 里；绑定周期在单独的 goroutine 里跑，PreBind 的 `bindAPIUpdate` 才发出第一次 Update，`Bind` 最后写 Pod 的 `spec.nodeName`。这段分工决定了后面几章的顺序：先看调度周期怎么读，再看绑定周期怎么写、怎么等。

## 二、PreFilter：把未绑定的 PVC 放行

### 2.1 三类 PVC 先分类

上一章把 VolumeBinding 的五个扩展点列了出来。这一节回答它在 PreFilter 里对 `data-pg-0` 做了什么，为什么没有拒绝。

```go {linenos=inline}
// pkg/scheduler/framework/plugins/volumebinding/volume_binding.go
func (pl *VolumeBinding) PreFilter(ctx context.Context, state fwk.CycleState, pod *v1.Pod, nodes []fwk.NodeInfo) (*fwk.PreFilterResult, *fwk.Status) {
	logger := klog.FromContext(ctx)
	// If pod does not reference any PVC, we don't need to do anything.
	if hasPVC, err := pl.podHasPVCs(pod); err != nil {
		return nil, fwk.NewStatus(fwk.UnschedulableAndUnresolvable, err.Error())
	} else if !hasPVC {
		state.Write(stateKey, &stateData{})
		return nil, fwk.NewStatus(fwk.Skip)
	}
	podVolumeClaims, err := pl.Binder.GetPodVolumeClaims(logger, pod)
	if err != nil {
		return nil, fwk.AsStatus(err)
	}
	if len(podVolumeClaims.unboundClaimsImmediate) > 0 {
		// Return UnschedulableAndUnresolvable error if immediate claims are
		// not bound. Pod will be moved to active/backoff queues once these
		// claims are bound by PV controller.
		status := fwk.NewStatus(fwk.UnschedulableAndUnresolvable)
		status.AppendReason("pod has unbound immediate PersistentVolumeClaims")
		return nil, status
	}
	state.Write(stateKey, &stateData{
		podVolumesByNode: make(map[string]*PodVolumes),
		podVolumeClaims: &PodVolumeClaims{
			boundClaims:                podVolumeClaims.boundClaims,
			unboundClaimsDelayBinding:  podVolumeClaims.unboundClaimsDelayBinding,
			unboundVolumesDelayBinding: podVolumeClaims.unboundVolumesDelayBinding,
		},
	})
	return nil, nil
}

```

这段代码按三步处理 Pod 引用的所有 PVC：

1. 第 4–10 行先看 Pod 有没有 PVC。`pg-0` 有 `data-pg-0`，继续往下。
2. 第 11 行调 `GetPodVolumeClaims`，把 PVC 分成三类：已绑定（`boundClaims`）、延迟绑定的未绑定（`unboundClaimsDelayBinding`）、立即绑定的未绑定（`unboundClaimsImmediate`）。
3. 第 15–22 行只对第三类报错，其余情况把前两类与「集群里可用的 PV」写进 `CycleState`，返回 nil。

`data-pg-0` 属于第二类，所以 PreFilter 通过。第 19–20 行的消息 `pod has unbound immediate PersistentVolumeClaims` 只会出现在 Immediate 的 PVC 上，它的含义是「卷还没建，调度没有意义」。

### 2.2 另外两个插件对这一类 PVC 主动 Skip

上一节说 VolumeBinding 放行，这一节说明 VolumeZone 与 VolumeRestrictions 为什么也不会挡住 `pg-0`。原因是它们遇到未绑定的延迟绑定 PVC 时主动退出：

```go {linenos=inline}
// pkg/scheduler/framework/plugins/volumezone/volume_zone.go
		pvName := pvc.Spec.VolumeName
		if pvName == "" {
			scName := storagehelpers.GetPersistentVolumeClaimClass(pvc)
			if len(scName) == 0 {
				return nil, fwk.NewStatus(fwk.UnschedulableAndUnresolvable, "PersistentVolumeClaim had no pv name and storageClass name")
			}

			class, err := pl.scLister.Get(scName)
			if s := getErrorAsStatus(err); !s.IsSuccess() {
				return nil, s
			}
			if class.VolumeBindingMode == nil {
				return nil, fwk.NewStatus(fwk.UnschedulableAndUnresolvable, fmt.Sprintf("VolumeBindingMode not set for StorageClass %q", scName))
			}
			if *class.VolumeBindingMode == storage.VolumeBindingWaitForFirstConsumer {
				// Skip unbound volumes
				continue
			}

			return nil, fwk.NewStatus(fwk.UnschedulableAndUnresolvable, "PersistentVolume had no name")
		}

		pv, err := pl.pvLister.Get(pvName)
		if s := getErrorAsStatus(err); !s.IsSuccess() {
			return nil, s
		}
		podPVTopologies = append(podPVTopologies, pl.getPVTopologies(logger, pv)...)
	}
	return podPVTopologies, nil
}
```

`VolumeZone` 的职责是从 PV 的 `nodeAffinity` 里取出 zone 约束，让 Pod 和卷落在同一个 zone。对每个 PVC 的处理分两种情况：

1. 第 2–3 行取 `pvc.Spec.VolumeName`。非空说明 PVC 已绑定，第 24–28 行取 PV 并提取 topology。
2. 为空则进入第 4–19 行的分支：第 9–15 行查 StorageClass，第 16–19 行看到 `volumeBindingMode` 是 WaitForFirstConsumer，`continue` 跳过这个 PVC。

`data-pg-0` 走第二种。全部 PVC 都被跳过后 `podPVTopologies` 为空，`PreFilter` 返回 `Skip`。VolumeRestrictions 的判断更简单：`ReadWriteOnce` 不在它关心的范围内（它只看 `ReadWriteOncePod` 与 in-tree 的磁盘卷），`needsRestrictionsCheck` 为假且没有冲突引用，同样返回 `Skip`。

三个插件的共同点是：**PreFilter 阶段不判断「卷能不能建」，只判断「现在就判断有没有意义」。** 真正逐个节点计算的，是下一章的 Filter。

## 三、Filter：为每个节点算一次

### 3.1 四种拒绝原因

上一章结束时 `pg-0` 通过了 PreFilter，`CycleState` 里带着 `data-pg-0` 这一条未绑定 PVC。这一节回答 Filter 在 node-1 上做了什么判断。

Filter 对每个可行节点调用 `findMatchingVolumes` 与 `checkVolumeProvisions`，前者找现成 PV，后者判断能否现建。`data-pg-0` 没有可匹配的 PV（集群里一块都没有），于是全部落到「现建」这一路：

```go {linenos=inline}
// pkg/scheduler/framework/plugins/volumebinding/binder.go
	// Initialize to true for pods that don't have volumes. These
	// booleans get translated into reason strings when the function
	// returns without an error.
	unboundVolumesSatisfied := true
	boundVolumesSatisfied := true
	sufficientStorage := true
	boundPVsFound := true
	defer func() {
		if err != nil {
			return
		}
		if !boundVolumesSatisfied {
			reasons = append(reasons, ErrReasonNodeConflict)
		}
		if !unboundVolumesSatisfied {
			reasons = append(reasons, ErrReasonBindConflict)
		}
		if !sufficientStorage {
			reasons = append(reasons, ErrReasonNotEnoughSpace)
		}
		if !boundPVsFound {
			reasons = append(reasons, ErrReasonPVNotExist)
// ...
	// Find matching volumes and node for unbound claims
	if len(podVolumeClaims.unboundClaimsDelayBinding) > 0 {
		var (
			claimsToFindMatching []*v1.PersistentVolumeClaim
			claimsToProvision    []*v1.PersistentVolumeClaim
		)

		// Filter out claims to provision
		for _, claim := range podVolumeClaims.unboundClaimsDelayBinding {
			if selectedNode, ok := claim.Annotations[volume.AnnSelectedNode]; ok {
				if selectedNode != node.Name {
					// Fast path, skip unmatched node.
					unboundVolumesSatisfied = false
					return
				}
				claimsToProvision = append(claimsToProvision, claim)
			} else {
				claimsToFindMatching = append(claimsToFindMatching, claim)
			}
		}

		// Find matching volumes
		if len(claimsToFindMatching) > 0 {
			var unboundClaims []*v1.PersistentVolumeClaim
			unboundVolumesSatisfied, staticBindings, unboundClaims, err = b.findMatchingVolumes(logger, pod, claimsToFindMatching, podVolumeClaims.unboundVolumesDelayBinding, node)
			if err != nil {
				return
			}
			claimsToProvision = append(claimsToProvision, unboundClaims...)
		}

		// Check for claims to provision. This is the first time where we potentially
		// find out that storage is not sufficient for the node.
		if len(claimsToProvision) > 0 {
			unboundVolumesSatisfied, sufficientStorage, dynamicProvisions, err = b.checkVolumeProvisions(logger, pod, claimsToProvision, node)
			if err != nil {
				return
			}
		}
	}

	return
}
```

这段代码在 Filter 里每节点各执行一次，处理方式如下：

1. 第 33–40 行，PVC 上已经有 `selected-node` 时只接受同一个节点，其它节点直接判失败。这条快速路径服务的是「重试」场景：上一轮绑定失败时注解还留在 PVC 上（5.3 节第一种情况），新一轮调度只能回到同一个节点；第一次调度时 PVC 上还没有这个注解，走不到这里。
2. 第 47–54 行，没有 `selected-node` 的 PVC 走 `findMatchingVolumes`，在集群的 Available PV 里找能用的。`data-pg-0` 找不到。
3. 第 56–63 行，找不到 PV 的 PVC 走 `checkVolumeProvisions`，返回值决定 `unboundVolumesSatisfied` 与 `sufficientStorage` 两个布尔量。
4. 这两个布尔量在本块第 9–23 行的 defer 里被翻译成 reason 字符串。

reason 一共四种，都定义在 `binder.go` 顶部，会拼进 `FailedScheduling` 的消息里：

| 常量 | 消息文本 | 触发条件 |
| --- | --- | --- |
| `ErrReasonNodeConflict` | `node(s) didn't match PersistentVolume's node affinity` | 已绑定的 PV 的 `nodeAffinity` 与节点 label 不符 |
| `ErrReasonBindConflict` | `node(s) didn't find available persistent volumes to bind` | 找不到可用 PV，且不能现建 |
| `ErrReasonNotEnoughSpace` | `node(s) did not have enough free storage` | 容量不够 |
| `ErrReasonPVNotExist` | `node(s) unavailable due to one or more pvc(s) bound to non-existent pv(s)` | PVC 指向的 PV 已被删除 |

开头第二条输出的 `2 node(s) did not have enough free storage` 就是第三行，两个节点各记一次，被 `FitError` 汇总成 `0/2 nodes are available: 2 node(s) ...` 的格式。

### 3.2 现建之前的三项检查

上一节把「现建」这一路指向 `checkVolumeProvisions`。这一节看它具体检查什么，为什么 storage class 的 `allowedTopologies` 会在调度器这里生效。

```go {linenos=inline}
// pkg/scheduler/framework/plugins/volumebinding/binder.go
func (b *volumeBinder) checkVolumeProvisions(logger klog.Logger, pod *v1.Pod, claimsToProvision []*v1.PersistentVolumeClaim, node *v1.Node) (provisionSatisfied, sufficientStorage bool, dynamicProvisions []*DynamicProvision, err error) {
	dynamicProvisions = []*DynamicProvision{}

	// We return early with provisionedClaims == nil if a check
	// fails or we encounter an error.
	for _, claim := range claimsToProvision {
		pvcName := getPVCName(claim)
		className := volume.GetPersistentVolumeClaimClass(claim)
		if className == "" {
			return false, false, nil, fmt.Errorf("no class for claim %q", pvcName)
		}

		class, err := b.classLister.Get(className)
		if err != nil {
			return false, false, nil, fmt.Errorf("failed to find storage class %q", className)
		}
		provisioner := class.Provisioner
		if provisioner == "" || provisioner == volume.NotSupportedProvisioner {
			logger.V(5).Info("Storage class of claim does not support dynamic provisioning", "storageClassName", className, "PVC", klog.KObj(claim))
			return false, true, nil, nil
		}

		// Check if the node can satisfy the topology requirement in the class
		if !v1helper.MatchTopologySelectorTerms(class.AllowedTopologies, labels.Set(node.Labels)) {
			logger.V(5).Info("Node cannot satisfy provisioning topology requirements of claim", "node", klog.KObj(node), "PVC", klog.KObj(claim))
			return false, true, nil, nil
		}

		// Check storage capacity.
		sufficient, capacity, err := b.hasEnoughCapacity(logger, provisioner, claim, class, node)
		if err != nil {
			return false, false, nil, err
		}
		if !sufficient {
			// hasEnoughCapacity logs an explanation.
			return true, false, nil, nil
		}

		dynamicProvisions = append(dynamicProvisions, &DynamicProvision{
			PVC:          claim,
			NodeCapacity: capacity,
		})
	}
	logger.V(5).Info("Provisioning for claims of pod that has no matching volumes...", "claimCount", len(claimsToProvision), "pod", klog.KObj(pod), "node", klog.KObj(node))

	return true, true, dynamicProvisions, nil
}
```

对每个待建卷的 PVC，这段代码依次检查三件事：

1. 第 14–22 行查 StorageClass。`provisioner` 为空或等于 `kubernetes.io/no-provisioner` 时返回 `(false, true)`，即「不能建，但不是容量问题」，对应 `ErrReasonBindConflict`。
2. 第 24–28 行用 `MatchTopologySelectorTerms` 检查节点 label 是否满足 `class.AllowedTopologies`。不满足同样返回 `(false, true)`。`csi-hostpath-sc` 没有写 `allowedTopologies`，这一项恒过。
3. 第 30–38 行调 `hasEnoughCapacity`。不够时返回 `(true, false)`，reason 变成 `ErrReasonNotEnoughSpace`。

检查都通过后，第 40–43 行把 PVC 与它命中的 `CSIStorageCapacity` 包成 `DynamicProvision` 返回。这个对象一路传到 Reserve，是 `AssumePodVolumes` 给 PVC 打注解的依据。

### 3.3 容量从哪来：CSIStorageCapacity

上一节的第三项检查依赖一个专门为调度器准备的对象。这一节回答 `CSIStorageCapacity` 是谁写的，以及为什么 hostpath 的集中部署里根本看不到它。

```go {linenos=inline}
// pkg/scheduler/framework/plugins/volumebinding/binder.go
func (b *volumeBinder) hasEnoughCapacity(logger klog.Logger, provisioner string, claim *v1.PersistentVolumeClaim, storageClass *storagev1.StorageClass, node *v1.Node) (bool, *storagev1.CSIStorageCapacity, error) {
	quantity, ok := claim.Spec.Resources.Requests[v1.ResourceStorage]
	if !ok {
		// No capacity to check for.
		return true, nil, nil
	}

	// Only enabled for CSI drivers which opt into it.
	driver, err := b.csiDriverLister.Get(provisioner)
	if err != nil {
		if apierrors.IsNotFound(err) {
			// Either the provisioner is not a CSI driver or the driver does not
			// opt into storage capacity scheduling. Either way, skip
			// capacity checking.
			return true, nil, nil
		}
		return false, nil, err
	}
	if driver.Spec.StorageCapacity == nil || !*driver.Spec.StorageCapacity {
		return true, nil, nil
	}

	// Look for a matching CSIStorageCapacity object(s).
	// TODO (for beta): benchmark this and potentially introduce some kind of lookup structure (https://github.com/kubernetes/enhancements/issues/1698#issuecomment-654356718).
	capacities, err := b.csiStorageCapacityLister.List(labels.Everything())
	if err != nil {
		return false, nil, err
	}

	for _, capacity := range capacities {
		if capacity.StorageClassName == storageClass.Name &&
			capacitySufficient(capacity, quantity) &&
			b.nodeHasAccess(logger, node, capacity) {
			// Enough capacity found.
			return true, capacity, nil
		}
	}

	// TODO (?): this doesn't give any information about which pools where considered and why
	// they had to be rejected. Log that above? But that might be a lot of log output...
	logger.V(5).Info("Node has no accessible CSIStorageCapacity with enough capacity for PVC",
		"node", klog.KObj(node), "PVC", klog.KObj(claim), "size", quantity, "storageClass", klog.KObj(storageClass))
	return false, nil, nil
}

```

`hasEnoughCapacity` 分四步：

1. 第 3–7 行，PVC 没有 `requests.storage` 就不检查。
2. 第 10–22 行，查 CSIDriver。对象不存在或 `spec.storageCapacity` 不为 `true`，直接返回 `true`。**容量检查是驱动主动选择加入的**，不声明就跳过。
3. 第 26–38 行遍历全部 `CSIStorageCapacity`，要求 `storageClassName` 相同、容量够、节点能访问。第 34 行的 `nodeHasAccess` 用 `spec.nodeTopology` 的 label selector 匹配节点 label。
4. 第 42–44 行没找到时打印一行日志并返回 `false`，Filter 据此给出 `ErrReasonNotEnoughSpace`。

`capacitySufficient` 与 `volumeLimit` 在 `binder.go` 里紧跟着，选 `MaximumVolumeSize` 优先、否则退回 `Capacity`。`CSIStorageCapacity` 由 external-provisioner 带 `--enable-capacity` 时生成，对象名以 `csisc-` 开头，每次 `GetCapacity` 回来更新一次（`pkg/capacity/capacity.go`）。

两份驱动的差别在这里很直接：

| 驱动 | 部署 | CSIDriver 的 `storageCapacity` | 是否产生 CSIStorageCapacity | 调度器的容量检查 |
| --- | --- | --- | --- | --- |
| hostpath | `deploy/kubernetes-distributed` | `true` | 有，每个节点每个 kind 一个 | 生效 |
| hostpath | `deploy/kubernetes-latest` | 未设置 | 没有，provisioner 也没带 `--enable-capacity` | 跳过 |
| nfs | 只有一个 Deployment | 未设置 | 没有 | 跳过 |

算例按 `kubernetes-distributed` 那套部署推：它的驱动带 `--capacity=fast=100Gi`，`GetCapacity` 返回的可用容量是 100Gi 减去已用（`pkg/hostpath/controllerserver.go` 的 `GetCapacity`），`MaximumVolumeSize` 再与 `--max-volume-size` 的默认值 1Ti 取小。本系列时间线用的是 `kubernetes-latest`，没有容量上报，这条检查直接跳过；把 node-1 的 `fast` 池填到已用 98Gi，它真正起作用的样子是：可用 2Gi，`MaximumVolumeSize` 是 2Gi，`data-pg-0` 请求 5Gi，`capacitySufficient` 为假，Filter 在 node-1 上给出 `ErrReasonNotEnoughSpace`，Pod 于是落到池子还空着的 node-2。**这条约束只存在于带 `--enable-capacity` 的部署里**，集中部署没有 `CSIStorageCapacity` 对象，第 2 步就直接返回 `true`。

### 3.4 卷数量上限：CSINode.allocatable.count

上一节讲的是「还装得下多大的卷」，这一节讲「一个节点上最多挂几块」，它来自另一条链路。`CSINode` 里每个驱动的 `allocatable.count` 由 kubelet 在注册时写入，值来自驱动 `NodeGetInfo` 返回的 `MaxVolumesPerNode`：

```go {linenos=inline}
// pkg/scheduler/framework/plugins/nodevolumelimits/csi.go
// getVolumeLimits reads the volume limits from CSINode object and returns a map of volume limits.
// The key is the driver name and the value is the maximum number of volumes that can be attached to the node.
// If a key is not found in the map, it means there is no limit for the driver on the node.
func getVolumeLimits(csiNode *storagev1.CSINode) map[string]int64 {
	nodeVolumeLimits := make(map[string]int64)
	if csiNode == nil {
		return nodeVolumeLimits
	}
	for _, d := range csiNode.Spec.Drivers {
		if d.Allocatable != nil && d.Allocatable.Count != nil {
			nodeVolumeLimits[d.Name] = int64(*d.Allocatable.Count)
		}
	}
	return nodeVolumeLimits
}
```

`getVolumeLimits` 只收 `Allocatable` 与 `Count` 都非空的驱动（第 11–13 行），所以「没有上限」和「上限是 0」在对象上长得不一样：前者什么都不写，后者写一个 0。过滤逻辑在 `Filter` 的末尾：

```go {linenos=inline}
// pkg/scheduler/framework/plugins/nodevolumelimits/csi.go
	for driverName, count := range newVolumeCount {
		maxVolumeLimit, ok := nodeVolumeLimits[driverName]
		if ok {
			currentVolumeCount := attachedVolumeCount[driverName]
			logger.V(5).Info("Found plugin volume limits", "node", node.Name, "driverName", driverName,
				"maxLimits", maxVolumeLimit, "currentVolumeCount", currentVolumeCount, "newVolumeCount", count,
				"pod", klog.KObj(pod))
			if currentVolumeCount+count > int(maxVolumeLimit) {
				return fwk.NewStatus(fwk.Unschedulable, ErrReasonMaxVolumeCountExceeded)
			}
		}
	}

	return nil
}
```

这段代码的输入是 `Filter` 前面算好的两张表：`nodeVolumeLimits`（每驱动的上限）和 `attachedVolumeCount`（每驱动已挂数，来自本节点已有 Pod 与 VolumeAttachment）。第 3 行的 `ok` 是关键：

1. 驱动不在 `nodeVolumeLimits` 里，`ok` 为假，第 9–11 行的超限判断整段跳过。
2. 在表里则比较 `currentVolumeCount+count` 与上限，超过返回 `Unschedulable` 与 `node(s) exceed max volume count`。

hostpath 的 `--maxvolumespernode` 默认是 0，`NodeGetInfo` 原样返回 0，kubelet 只在 `maxAttachLimit > 0` 时写 `allocatable.count`（`pkg/volume/csi/nodeinfomanager/nodeinfomanager.go` 的 `keepAllocatableCount` 与 `installDriverToCSINode`），于是 `data-pg-0` 这一项完全没有触发。`deploy/kubernetes-latest` 的 `csi-hostpath-driverinfo.yaml` 没有写 `attachRequired`，默认补成 `true`，VolumeAttachment 是存在的、也会参与计数；只是上限本身没写进 `CSINode`，这项检查仍然不触发。nfs 同理。

## 四、Reserve 与 PreBind：从内存到 apiserver

### 4.1 Reserve 只改缓存

前三章都在调度周期，`CycleState` 里已经有一份「node-1 上现建 `data-pg-0`」的方案。这一节回答 Reserve 做了什么，为什么此时 PVC 上还看不到注解。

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
		if err != nil {
			pvcs := convertDynamicProvisionsToPVCs(newProvisionedPVCs)
			b.revertAssumedPVs(newBindings)
			b.revertAssumedPVCs(pvcs)
			return
		}

		newProvisionedPVCs = append(newProvisionedPVCs, &DynamicProvision{PVC: claimClone})
	}

	podVolumes.StaticBindings = newBindings
	podVolumes.DynamicProvisions = newProvisionedPVCs
	return
}
```

`AssumePodVolumes` 对 `DynamicProvisions` 的处理分四步：

1. 第 5–7 行深拷贝 PVC，注释写明方法参数可能指向 watch 缓存，不能就地修改。
2. 第 8 行在副本上设 `volume.kubernetes.io/selected-node: node-1`。
3. 第 9 行把副本放进 `pvcCache`。这是一份调度器自己的假设缓存，`GetAPIObj` 仍返回 apiserver 里的真实对象。
4. 第 20–22 行把处理过的 `PodVolumes` 存回 `CycleState`，供 PreBind 使用。

**Reserve 之后，只有调度器自己认为 `data-pg-0` 选了 node-1。** 这样安排的原因是绑定周期可能失败、可能被抢占、可能整个 Pod 被删，而写 apiserver 是有代价且不可回滚的操作，能晚则晚。

### 4.2 PreBind 第一条：把 PVC 写进 apiserver

上一节的注解只活在 `pvcCache` 里。这一节看 PreBind 怎么把它变成真实对象，这也是图里那条唯一的实线。

```go {linenos=inline}
// pkg/scheduler/framework/plugins/volumebinding/binder.go
func (b *volumeBinder) bindAPIUpdate(ctx context.Context, pod *v1.Pod, bindings []*BindingInfo, claimsToProvision []*v1.PersistentVolumeClaim) error {
	logger := klog.FromContext(ctx)
	podName := getPodName(pod)
	if bindings == nil {
		return fmt.Errorf("failed to get cached bindings for pod %q", podName)
	}
	if claimsToProvision == nil {
		return fmt.Errorf("failed to get cached claims to provision for pod %q", podName)
	}

	lastProcessedBinding := 0
	lastProcessedProvisioning := 0
	defer func() {
		// only revert assumed cached updates for volumes we haven't successfully bound
		if lastProcessedBinding < len(bindings) {
			b.revertAssumedPVs(bindings[lastProcessedBinding:])
		}
		// only revert assumed cached updates for claims we haven't updated,
		if lastProcessedProvisioning < len(claimsToProvision) {
			b.revertAssumedPVCs(claimsToProvision[lastProcessedProvisioning:])
		}
	}()

	var (
		binding *BindingInfo
		i       int
		claim   *v1.PersistentVolumeClaim
	)

	// Do the actual prebinding. Let the PV controller take care of the rest
	// There is no API rollback if the actual binding fails
	for _, binding = range bindings {
		// TODO: does it hurt if we make an api call and nothing needs to be updated?
		logger.V(5).Info("Updating PersistentVolume: binding to claim", "pod", klog.KObj(pod), "PV", klog.KObj(binding.pv), "PVC", klog.KObj(binding.pvc))
		newPV, err := b.kubeClient.CoreV1().PersistentVolumes().Update(ctx, binding.pv, metav1.UpdateOptions{})
		if err != nil {
			logger.V(4).Info("Updating PersistentVolume: binding to claim failed", "pod", klog.KObj(pod), "PV", klog.KObj(binding.pv), "PVC", klog.KObj(binding.pvc), "err", err)
			return err
		}

		logger.V(2).Info("Updated PersistentVolume with claim. Waiting for binding to complete", "pod", klog.KObj(pod), "PV", klog.KObj(binding.pv), "PVC", klog.KObj(binding.pvc))
		// Save updated object from apiserver for later checking.
		binding.pv = newPV
		lastProcessedBinding++
	}

	// Update claims objects to trigger volume provisioning. Let the PV controller take care of the rest
	// PV controller is expected to signal back by removing related annotations if actual provisioning fails
	for i, claim = range claimsToProvision {
		logger.V(5).Info("Updating claims objects to trigger volume provisioning", "pod", klog.KObj(pod), "PVC", klog.KObj(claim))
		newClaim, err := b.kubeClient.CoreV1().PersistentVolumeClaims(claim.Namespace).Update(ctx, claim, metav1.UpdateOptions{})
		if err != nil {
			logger.V(4).Info("Updating PersistentVolumeClaim: binding to volume failed", "PVC", klog.KObj(claim), "err", err)
			return err
		}

		// Save updated object from apiserver for later checking.
		claimsToProvision[i] = newClaim
		lastProcessedProvisioning++
	}

	return nil
}
```

`bindAPIUpdate` 先处理静态绑定、再处理动态建卷，对 `data-pg-0` 只走后半段：

1. 第 12–23 行的 defer 记录两个游标，只回滚还没写成功的对象。已写成功的不会撤销，注释写明 `There is no API rollback if the actual binding fails`。
2. 第 33–46 行逐个 `Update` PV，把 `claimRef` 写上去。`data-pg-0` 没有静态候选，这一段空转。
3. 第 50–61 行逐个 `Update` PVC。`data-pg-0` 的更新请求里带着 `selected-node` 注解，第 59 行把 apiserver 返回的新版本存回切片，供后面比对 resourceVersion。

这一步之后，PV 控制器的 claim informer 收到 Update，走 [csi 03](/posts/csi-03-pv-controller/) 4.5 节的 `provisionClaim` 分支，写下 `storage-provisioner` 注解。序列在这里接上了。

### 4.3 PreBind 第二条：每秒查一次，直到绑定完成

上一节写完了 PVC，但卷还没建，PVC 也没有 `volumeName`。这一节回答调度器此时为什么不能直接返回。

```go {linenos=inline}
// pkg/scheduler/framework/plugins/volumebinding/binder.go
func (b *volumeBinder) BindPodVolumes(ctx context.Context, assumedPod *v1.Pod, podVolumes *PodVolumes) (err error) {
	logger := klog.FromContext(ctx)
	logger.V(4).Info("BindPodVolumes", "pod", klog.KObj(assumedPod), "node", klog.KRef("", assumedPod.Spec.NodeName))

	defer func() {
		if err != nil {
			metrics.VolumeSchedulingStageFailed.WithLabelValues("bind").Inc()
		}
	}()

	bindings := podVolumes.StaticBindings
	claimsToProvision := convertDynamicProvisionsToPVCs(podVolumes.DynamicProvisions)

	// Start API operations
	err = b.bindAPIUpdate(ctx, assumedPod, bindings, claimsToProvision)
	if err != nil {
		return err
	}

	err = wait.PollUntilContextTimeout(ctx, time.Second, b.bindTimeout, false, func(ctx context.Context) (bool, error) {
		b, err := b.checkBindings(logger, assumedPod, bindings, claimsToProvision)
		return b, err
	})
	if err != nil {
		return fmt.Errorf("binding volumes: %w", err)
	}
	return nil
}
```

`BindPodVolumes` 只有两步：第 16 行发起 API 更新，第 21–24 行进入轮询。轮询间隔写死为 `time.Second`，超时是 `b.bindTimeout`，默认 600 秒（`pkg/scheduler/apis/config/v1/defaults.go` 里 `BindTimeoutSeconds` 的默认值）。**调度器在这里等的是「PVC 变成 Bound」，不是「卷建好了」。**

每轮检查由 `checkBindings` 完成，对动态建卷的 PVC 只看三件事：

```go {linenos=inline}
// pkg/scheduler/framework/plugins/volumebinding/binder.go
	for _, claim := range claimsToProvision {
		pvc, err := b.pvcCache.GetAPIObj(getPVCName(claim))
		if err != nil {
			return false, fmt.Errorf("failed to check provisioning pvc: %w", err)
		}

		// Because we updated PVC in apiserver, skip if API object is older
		// and wait for new API object propagated from apiserver.
		if versioner.CompareResourceVersion(claim, pvc) > 0 {
			return false, nil
		}

		// Check if selectedNode annotation is still set
		if pvc.Annotations == nil {
			return false, fmt.Errorf("selectedNode annotation reset for PVC %q", pvc.Name)
		}
		selectedNode := pvc.Annotations[volume.AnnSelectedNode]
		if selectedNode != pod.Spec.NodeName {
			// If provisioner fails to provision a volume, selectedNode
			// annotation will be removed to signal back to the scheduler to
			// retry.
			return false, fmt.Errorf("provisioning failed for PVC %q", pvc.Name)
		}

		// If the PVC is bound to a PV, check its node affinity
		if pvc.Spec.VolumeName != "" {
			pv, err := b.pvCache.GetAPIObj(pvc.Spec.VolumeName)
			if err != nil {
				if apierrors.IsNotFound(err) {
					// We tolerate NotFound error here, because PV is possibly
					// not found because of API delay, we can check next time.
					// And if PV does not exist because it's deleted, PVC will
					// be unbound eventually.
					return false, nil
				}
				return false, fmt.Errorf("failed to get pv %q from cache: %w", pvc.Spec.VolumeName, err)
			}

			pv, err = b.tryTranslatePVToCSI(logger, pv, csiNode)
			if err != nil {
				return false, err
			}

			if err := volume.CheckNodeAffinity(pv, node.Labels); err != nil {
				return false, fmt.Errorf("pv %q node affinity doesn't match node %q: %w", pv.Name, node.Name, err)
			}
		}

		// Check if pvc is fully bound
		if !b.isPVCFullyBound(pvc) {
			return false, nil
		}
	}
// ...
func (b *volumeBinder) isPVCFullyBound(pvc *v1.PersistentVolumeClaim) bool {
	return pvc.Spec.VolumeName != "" && metav1.HasAnnotation(pvc.ObjectMeta, volume.AnnBindCompleted)
}
```

`checkBindings` 读的是 `GetAPIObj` 拿到的 apiserver 版本，不是 assume 缓存，因为它要与 PV 控制器、provisioner 共享同一份事实。判断顺序如下：

1. 第 8–12 行比对 resourceVersion。本地刚 Update 过、缓存还是旧版本时返回 `false, nil`，静默等下一轮。
2. 第 14–24 行检查 `selected-node` 还在、且仍等于本节点。被 provisioner 删掉时返回错误 `provisioning failed for PVC %q`。
3. 第 26–48 行，PVC 已有 `volumeName` 时检查对应 PV 的 `nodeAffinity` 是否仍然满足节点 label。
4. 第 50–57 行用 `isPVCFullyBound` 判断是否真的绑完：**同时要求 `spec.volumeName` 非空和 `pv.kubernetes.io/bind-completed` 注解存在**。

四个条件都满足，轮询返回 true，PreBind 成功，`Bind` 写 Pod 的 `spec.nodeName: node-1`，事件 `Scheduled` 出现。调度器在这一刻才彻底放手。

## 五、等待期间其他组件在做什么

### 5.1 一条时间线

第四章停在轮询里。这一节把等待期间各组件看到什么、做什么排成一条时间线，回答「600 秒里到底谁在动」。

| 时刻 | 组件 | 看到什么 | 做什么 |
| --- | --- | --- | --- |
| t0 | kube-scheduler | Reserve 完成，`pvcCache` 里 PVC 带 `selected-node` | 进入绑定周期，`bindAPIUpdate` Update PVC |
| t0+ | PV 控制器 | claim Update 事件 | `setClaimProvisioner` 写两个 `storage-provisioner` 注解 |
| t0+ | external-provisioner | PVC 注解等于自己的驱动名，且 `selected-node` 非空 | `Provision`：`CreateVolume`，建 PV 对象 |
| t1 | PV 控制器 | 新 PV 的 `claimRef` 指向 `data-pg-0` | `bind`：PVC 写 `volumeName` 与 `bind-completed` |
| t1+ | kube-scheduler | 轮询读到 `bind-completed` | 轮询返回 true，`Bind` 写 `spec.nodeName` |
| t1+ | kube-scheduler | Pod 已绑定 | `Unreserve` 不执行，`pvcCache` 随 CycleState 释放 |

1 秒的轮询间隔意味着从 t0 到 t1 之间的每一秒，调度器都在读一次 PVC。这段时间里 PVC 会经历三种可观察状态：只带 `selected-node`、加上 `storage-provisioner`、最后带上 `volumeName` 与 `bind-completed`。

### 5.2 走查：provisioner 返回 ResourceExhausted

上一节是顺利路径。这一节沿同一条时间线走一遍失败：假设 node-1 上 `fast` 池在调度之后被别人占满，驱动在 `CreateVolume` 里返回 `ResourceExhausted`。

`checkError` 把 `ResourceExhausted` 映射为 `ProvisioningReschedule`，前提是 `mayReschedule`：驱动声明了拓扑且 `selected-node` 非空（`pkg/controller/controller.go` 的 `Provision`）。随后 lib 的 `provisionVolumeErrorHandling` 调 `rescheduleProvisioning`，把 `selected-node` 从 PVC 上删掉。此时：

1. PV 控制器下一次同步看到 PVC 没有 `selected-node`，回到「发 `WaitForFirstConsumer` 事件」的分支，不再推进。
2. 调度器的下一轮轮询读到的 `selectedNode` 与 `pod.Spec.NodeName` 不符，返回 `provisioning failed for PVC "data-pg-0"`，PreBind 失败。
3. 绑定周期失败后走 `handleBindingCycleError`：`UnreserveAndForgetFromCache` 撤销 Reserve，`MoveAllToActiveOrBackoffQueue` 以 `EventAssignedPodDelete` 把 Pod 放回队列。PreBind 之后的失败不会被记为 Unschedulable，注释写明应进入 BackoffQ 重试。
4. `pg-0` 重新调度。这次 node-1 的容量检查读到的 `CSIStorageCapacity` 已经变小，Filter 在 node-1 上给出 `ErrReasonNotEnoughSpace`，Pod 落到 node-2。

这条路径说明 `selected-node` 是双向信号：调度器用它通知 provisioner，provisioner 用删除它通知调度器「这个节点不行」。

### 5.3 超时与 Pod 被删

上一节的失败有明确回执。这一节看两种没有回执的情况，它们的处理方式不同。

1. provisioner 一直不返回：600 秒后 `PollUntilContextTimeout` 到期，`BindPodVolumes` 返回 `binding volumes: ...` 错误，同样进入 `handleBindingCycleError` 重排。PVC 上的 `selected-node` 还在，下一次调度时 3.1 节那段快速路径（代码块第 33–40 行）只接受 node-1，Pod 会再试一次同一节点。
2. 等待期间 `pg-0` 被删除：`checkBindings` 开头的 `podLister` 检查发现 Pod 已不在，返回 `pod does not exist any more`，轮询立即结束，不必等满 600 秒。

两种情况下 `Bind` 都不会执行，Pod 的 `spec.nodeName` 保持为空。

## 六、失败码与唤醒条件

### 6.1 为什么是 UnschedulableAndUnresolvable

第五章的容量失败在 Filter 里返回的是 `UnschedulableAndUnresolvable`，而不是普通的 `Unschedulable`。这一节回答这个区别为什么重要。

调度框架的 PostFilter 阶段会尝试抢占：删掉节点上的低优先级 Pod，给待调度 Pod 腾位置。抢占的候选节点只从状态为 `Unschedulable` 的节点里取（`pkg/scheduler/framework/preemption/preemption.go` 的 `findCandidates` 用 `NodesForStatusCode(..., fwk.Unschedulable)`）。**存储类失败被标成 `UnschedulableAndUnresolvable`，意思是「腾出资源也没用」，抢占直接跳过这些节点。**

对 `data-pg-0` 来说这是对的：node-1 上 `fast` 池的容量与节点上跑了哪些 Pod 无关，删掉别的 Pod 不会让 100Gi 的池子变大。如果标成 `Unschedulable`，抢占会反复评估这些节点，白费一轮计算。`0/2 nodes are available` 的消息里同时出现抢占提示时，说明失败的是别的插件。

### 6.2 EventsToRegister：哪些变化能唤醒 pg-0

上一节解释了失败之后不该抢占。这一节回答另一个问题：Pod 进了不可调度队列之后，靠什么事件回到队列。

VolumeBinding 注册了七类集群事件，其中五个带 `QueueingHintFn`，由它决定「这次变化值不值得重新调度」：

```go {linenos=inline}
// pkg/scheduler/framework/plugins/volumebinding/volume_binding.go
func (pl *VolumeBinding) EventsToRegister(_ context.Context) ([]fwk.ClusterEventWithHint, error) {
	events := []fwk.ClusterEventWithHint{
		// Pods may fail because of missing or mis-configured storage class
		// (e.g., allowedTopologies, volumeBindingMode), and hence may become
		// schedulable upon StorageClass Add or Update events.
		{Event: fwk.ClusterEvent{Resource: fwk.StorageClass, ActionType: fwk.Add | fwk.Update}, QueueingHintFn: pl.isSchedulableAfterStorageClassChange},

		// We bind PVCs with PVs, so any changes may make the pods schedulable.
		{Event: fwk.ClusterEvent{Resource: fwk.PersistentVolumeClaim, ActionType: fwk.Add | fwk.Update}, QueueingHintFn: pl.isSchedulableAfterPersistentVolumeClaimChange},
		{Event: fwk.ClusterEvent{Resource: fwk.PersistentVolume, ActionType: fwk.Add | fwk.Update}},

		// Pods may fail to find available PVs because the node labels do not
		// match the storage class's allowed topologies or PV's node affinity.
		// A new or updated node may make pods schedulable.
		{Event: fwk.ClusterEvent{Resource: fwk.Node, ActionType: fwk.Add | fwk.UpdateNodeLabel}},

		// We rely on CSI node to translate in-tree PV to CSI.
		// TODO: kube-schduler will unregister the CSINode events once all the volume plugins has completed their CSI migration.
		{Event: fwk.ClusterEvent{Resource: fwk.CSINode, ActionType: fwk.Add | fwk.Update}, QueueingHintFn: pl.isSchedulableAfterCSINodeChange},

		// When CSIStorageCapacity is enabled, pods may become schedulable
		// on CSI driver & storage capacity changes.
		{Event: fwk.ClusterEvent{Resource: fwk.CSIDriver, ActionType: fwk.Update}, QueueingHintFn: pl.isSchedulableAfterCSIDriverChange},
		{Event: fwk.ClusterEvent{Resource: fwk.CSIStorageCapacity, ActionType: fwk.Add | fwk.Update}, QueueingHintFn: pl.isSchedulableAfterCSIStorageCapacityChange},
	}
	return events, nil
}
```

对 `pg-0` 有实际意义的是下面几条：

| 事件 | 对 `pg-0` 是否唤醒 | 判断依据 |
| --- | --- | --- |
| PVC Add / Update | 是 | `isSchedulableAfterPersistentVolumeClaimChange` 遍历 Pod 的卷，名字对得上就 `Queue` |
| PV Add / Update | 是 | 没有 hint，无条件重排 |
| StorageClass Add / Update | 仅 `allowedTopologies` 变化 | `isSchedulableAfterStorageClassChange` 比较该字段 |
| CSIStorageCapacity Add / Update | 仅容量上限变大 | `volumeLimit` 新值大于旧值才 `Queue` |
| CSINode Add / Update | 按 hint 判断 | 驱动注册或 topologyKeys 变化 |
| Node Add / UpdateNodeLabel | 是 | 没有 hint，节点 label 变化可能满足 PV 的 `nodeAffinity` |

第 17 行 `PersistentVolumeClaim` 那条就是第五章里「provisioner 删 `selected-node` 后 Pod 被唤醒」的机制之一，另一条是失败路径主动调用的 `MoveAllToActiveOrBackoffQueue`。**即使没有主动唤醒，PVC 的任何更新也会让 `pg-0` 重新进队列**，这是 `selected-node` 这种「用注解传递状态」的设计能成立的前提。

## 七、小结

`pg-0` 从 Pending 到 `spec.nodeName: node-1`，调度器做的事可以收成四句：

1. PreFilter 把 `data-pg-0` 归到「延迟绑定的未绑定」一类并放行，VolumeZone 与 VolumeRestrictions 对这类 PVC 主动 Skip。
2. Filter 在每个节点上判断能不能现建：StorageClass 的 `allowedTopologies`、`CSIStorageCapacity` 报出的容量、`CSINode.allocatable.count` 报出的数量上限，三处都过才留下。
3. Reserve 只在 `pvcCache` 里给 PVC 副本加 `selected-node`；PreBind 的 `bindAPIUpdate` 才写进 apiserver，这一次 Update 就是调度器交给 PV 控制器的信号。
4. 写完不返回，每秒用 `checkBindings` 读一次 PVC，等到 `volumeName` 与 `bind-completed` 都在才 `Bind`；`selected-node` 被删则按失败处理，回到队列重来。

注解 `selected-node` 的值只有节点名，卷长什么样、在哪创建，调度器并不关心。接手这份信息的是 external-provisioner：它读到 `selected-node`，把它翻译成 `CreateVolumeRequest` 里的拓扑约束，再去跟驱动要一块卷。这是 [csi 05 external-provisioner：从 selected-node 到 CreateVolume](/posts/csi-05-provisioning/) 的内容。
