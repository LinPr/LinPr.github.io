---
title: 'csi 10 在线扩容：resizer、kubelet 与驱动的三方接力'
date: 2026-11-29T01:40:00+08:00
draft: false
tags: ["kubernetes", "csi", "存储", "扩容", "external-resizer", "kubelet", "源码分析"]
categories: ["Kubernetes"]
series: ["csi"]
author: "LinPr"
description: "把 data-pg-0 从 5Gi 扩到 10Gi，沿着 apiserver 准入、external-resizer 的 ControllerExpandVolume、kubelet 的 NodeExpandVolume 走一遍，讲清 allocatedResourceStatuses 状态机如何在三方之间交接，以及失败后怎样把请求改回去。"
---

[上一篇](/posts/csi-09-runtime/)讲了卷在用的时候 kubelet 怎样定期统计容量、探测健康，以及节点故障时 AD 控制器怎样强制 detach。容量统计会告诉你 `data-pg-0` 快满了，这一篇接着讲满了之后的动作：在 Pod 不停的情况下把卷从 5Gi 扩到 10Gi。

一次在线扩容要经过四方：apiserver 的准入插件决定这次修改能不能写进去，external-resizer（容器名 `csi-resizer`）调驱动的 `ControllerExpandVolume` 扩后端存储，kubelet 再调 `NodeExpandVolume` 扩节点上的文件系统，最后由 kubelet 把 `status.capacity` 改成 10Gi。三方之间不直接通信，**全部交接都靠 PVC 的 `status.allocatedResourceStatuses` 这一个字段**。

```bash {linenos=inline}
$ kubectl -n demo patch pvc data-pg-0 --type merge \
    -p '{"spec":{"resources":{"requests":{"storage":"10Gi"}}}}'
persistentvolumeclaim/data-pg-0 patched

$ kubectl -n demo get pvc data-pg-0 -o jsonpath='{.status.allocatedResourceStatuses}{"\n"}{.status.capacity}{"\n"}'
{"storage":"NodeResizePending"}
{"storage":"5Gi"}

$ kubectl -n demo get events --field-selector involvedObject.name=data-pg-0
REASON                       MESSAGE
ExternalExpanding            waiting for an external controller to expand this PVC
Resizing                     External resizer is resizing volume pvc-7c1e2b3a-5d4f-4e8a-9b6c-2f1d0e9a8b7c
FileSystemResizeRequired     Require file system resize of volume on node
FileSystemResizeSuccessful   MountVolume.NodeExpandVolume succeeded for volume "pvc-7c1e2b3a-5d4f-4e8a-9b6c-2f1d0e9a8b7c" node-1
```

这段输出有四点要解释：

1. 第 6~7 行是在控制面扩容完成、节点扩容开始前取到的快照：后端已经是 10Gi，`status.capacity` 却还是 5Gi，状态停在 `NodeResizePending`。
2. 第 11 行的 `ExternalExpanding` 来自 kube-controller-manager 的 expand 控制器，它对 CSI 卷什么也不做，只是声明「等外部控制器」。
3. 第 12~13 行来自 external-resizer，`FileSystemResizeRequired` 说明驱动要求节点侧再扩一次。
4. 第 14 行来自 node-1 上的 kubelet，同一条事件同时发给 Pod 和 PVC。

{{< figure src="/images/posts/csi/10-expansion-flow.svg" link="/images/posts/csi/10-expansion-flow.svg" caption="data-pg-0 从 5Gi 扩到 10Gi：左列是每一步之后 PVC 的 allocatedResourceStatuses，右侧是 apiserver、expand 控制器、csi-resizer、kubelet 与 hostpath 驱动之间的调用与写入（点击查看大图）" >}}

本文的源码版本：kubernetes 为 ce9710e5（1.38 开发分支），external-resizer、csi-driver-host-path、csi-driver-nfs 取本地仓库的当前版本。

## 一、apiserver：哪些修改能写进去

开头的 `kubectl patch` 只改了 `spec.resources.requests.storage`。这一节回答它在 apiserver 里要过哪两道检查：一道是对象校验，管「能不能改、能改成多少」；另一道是准入插件，管「这个 StorageClass 允不允许扩」。

### 1.1 对象校验：只放开 requests.storage，且不能低于 capacity

PVC 创建后 spec 基本不可变，扩容能成立是因为校验函数给 `requests.storage` 开了口子。

```go {linenos=inline}
// pkg/apis/core/validation/validation.go
func ValidatePersistentVolumeClaimUpdate(newPvc, oldPvc *core.PersistentVolumeClaim, opts PersistentVolumeClaimSpecValidationOptions) field.ErrorList {
	// ...
	// lets make sure storage values are same.
	if newPvc.Status.Phase == core.ClaimBound && newPvcClone.Spec.Resources.Requests != nil {
		newPvcClone.Spec.Resources.Requests["storage"] = oldPvc.Spec.Resources.Requests["storage"] // +k8s:verify-mutation:reason=clone
	}
	// ...
	oldSize := oldPvc.Spec.Resources.Requests["storage"]
	newSize := newPvc.Spec.Resources.Requests["storage"]
	statusSize := oldPvc.Status.Capacity["storage"]

	if !apiequality.Semantic.DeepEqual(newPvcClone.Spec, oldPvcClone.Spec) {
		specDiff := diff.Diff(oldPvcClone.Spec, newPvcClone.Spec)
		allErrs = append(allErrs, field.Forbidden(field.NewPath("spec"), fmt.Sprintf("spec is immutable after creation except resources.requests and volumeAttributesClassName for bound claims\n%v", specDiff)))
	}
	if newSize.Cmp(oldSize) < 0 {
		// This validation permits reducing pvc requested size up to capacity recorded in pvc.status
		// so that users can recover from volume expansion failure, but Kubernetes does not actually
		// support volume shrinking
		if newSize.Cmp(statusSize) <= 0 {
			allErrs = append(allErrs, field.Forbidden(field.NewPath("spec", "resources", "requests", "storage"), "field can not be less than status.capacity"))
		}
	}
	// ...
}
```

这段校验做了三件事：

1. 第 5~7 行：对 Bound 的 PVC，先把新对象副本里的 `storage` 改回旧值，于是第 13 行的整体比较会忽略这一项差异，其他 spec 字段的改动照样被拒。
2. 第 17~24 行：允许把请求调小，但新值必须严格大于 `status.capacity`。`data-pg-0` 的 capacity 是 5Gi 时，可以从 10Gi 改到 8Gi，不能改到 5Gi。
3. 第 18~20 行的注释说明了调小的用途：给扩容失败留一条退路，第五节会用到。Kubernetes 本身并不支持缩卷。

### 1.2 准入插件：StorageClass 必须写明 allowVolumeExpansion

对象校验只看 PVC 自身，查不到 StorageClass。「这个 class 允不允许扩」由准入插件 `PersistentVolumeClaimResize` 判断，它在 `pkg/kubeapiserver/options/plugins.go` 第 172 行的默认开启列表里。

```go {linenos=inline}
// plugin/pkg/admission/storage/persistentvolume/resize/admission.go
func (pvcr *persistentVolumeClaimResize) Validate(ctx context.Context, a admission.Attributes, o admission.ObjectInterfaces) error {
	// ...
	oldSize := oldPvc.Spec.Resources.Requests[api.ResourceStorage]
	newSize := pvc.Spec.Resources.Requests[api.ResourceStorage]

	if newSize.Cmp(oldSize) <= 0 {
		return nil
	}

	if oldPvc.Status.Phase != api.ClaimBound {
		return admission.NewForbidden(a, fmt.Errorf("Only bound persistent volume claims can be expanded"))
	}

	// Growing Persistent volumes is only allowed for PVCs for which their StorageClass
	// explicitly allows it
	if !pvcr.allowResize(pvc, oldPvc) {
		return admission.NewForbidden(a, fmt.Errorf("only dynamically provisioned pvc can be resized and "+
			"the storageclass that provisions the pvc must support resize"))
	}

	return nil
}

func (pvcr *persistentVolumeClaimResize) allowResize(pvc, oldPvc *api.PersistentVolumeClaim) bool {
	pvcStorageClass := apihelper.GetPersistentVolumeClaimClass(pvc)
	oldPvcStorageClass := apihelper.GetPersistentVolumeClaimClass(oldPvc)
	if pvcStorageClass == "" || oldPvcStorageClass == "" || pvcStorageClass != oldPvcStorageClass {
		return false
	}
	sc, err := pvcr.scLister.Get(pvcStorageClass)
	if err != nil {
		return false
	}
	if sc.AllowVolumeExpansion != nil {
		return *sc.AllowVolumeExpansion
	}
	return false
}
```

插件的判断顺序如下：

1. 第 7~9 行：只拦「变大」。调小或不变直接放行，调小的下限已经由 1.1 节的校验管住。
2. 第 11~13 行：只有 Bound 的 PVC 能扩，Pending 的 PVC 直接改 spec 也会被拒。
3. 第 28~30 行：PVC 必须有 StorageClass 名字，且前后一致。手工创建、`storageClassName: ""` 的静态 PV 因此无法走这条路扩容。
4. 第 35~38 行：`allowVolumeExpansion` 不写等同于 `false`，必须显式写 `true`。

贯穿例子的 StorageClass 满足这个条件：

```yaml {linenos=inline}
apiVersion: storage.k8s.io/v1
kind: StorageClass
metadata:
  name: csi-hostpath-sc
provisioner: hostpath.csi.k8s.io
volumeBindingMode: WaitForFirstConsumer
allowVolumeExpansion: true
```

第 5 行决定由哪个驱动的 resizer 接手，第 7 行是准入插件第 35~36 行读的字段。csi-driver-host-path 自带的 `examples/csi-storageclass.yaml` 第 8 行也是这一行。

到这里 apiserver 已经把 `spec.resources.requests.storage: 10Gi` 存了下来，但没有任何组件改过 status。下一节先看 status 里那个让三方交接的字段长什么样。

## 二、allocatedResourceStatuses：三方共用的状态机

上一节结束时，PVC 只有 spec 变成了 10Gi。这一节回答：controller 和 kubelet 分处两地，靠什么知道「轮到谁干活、该扩到多大」。

### 2.1 两个 status 字段

答案是 `PersistentVolumeClaimStatus` 里的两个 map，它们都以资源名为键，扩容只用 `storage` 这一个键。

```go {linenos=inline}
// staging/src/k8s.io/api/core/v1/types.go
const (
	// State set when resize controller starts resizing the volume in control-plane.
	PersistentVolumeClaimControllerResizeInProgress ClaimResourceStatus = "ControllerResizeInProgress"

	// State set when resize has failed in resize controller with a terminal unrecoverable error.
	// Transient errors such as timeout should not set this status and should leave allocatedResourceStatus
	// unmodified, so as resize controller can resume the volume expansion.
	PersistentVolumeClaimControllerResizeInfeasible ClaimResourceStatus = "ControllerResizeInfeasible"

	// State set when resize controller has finished resizing the volume but further resizing of volume
	// is needed on the node.
	PersistentVolumeClaimNodeResizePending ClaimResourceStatus = "NodeResizePending"
	// State set when kubelet starts resizing the volume.
	PersistentVolumeClaimNodeResizeInProgress ClaimResourceStatus = "NodeResizeInProgress"
	// State set when resizing has failed in kubelet with a terminal unrecoverable error. Transient errors
	// shouldn't set this status
	PersistentVolumeClaimNodeResizeInfeasible ClaimResourceStatus = "NodeResizeInfeasible"
)

type PersistentVolumeClaimStatus struct {
	// ...
	AllocatedResources ResourceList `json:"allocatedResources,omitempty" protobuf:"bytes,5,rep,name=allocatedResources,casttype=ResourceList,castkey=ResourceName"`
	// ...
	AllocatedResourceStatuses map[ResourceName]ClaimResourceStatus `json:"allocatedResourceStatuses,omitempty" protobuf:"bytes,7,rep,name=allocatedResourceStatuses"`
	// ...
}
```

这段定义交代了三点：

1. 第 4~18 行：状态共五个值，两个属于控制面（`Controller*`），三个属于节点（`Node*`）。
2. 第 6~8 行和第 16~17 行：只有「终态、不可恢复」的错误才写 `*Infeasible`，超时一类的临时错误保持原状态不动，留给下一轮重试。
3. 第 23 行的 `AllocatedResources` 记的是「正在扩向的目标值」。上游注释说明配额按它和 `spec.resources` 中较大的一个计算，所以请求调小后只要 `allocatedResources` 没降，配额就不会释放。

字段注释里还写着 `ControllerResizeFailed`、`NodeResizeFailed`，那是旧名字，常量块里已经没有这两个值，状态校验（`ValidatePersistentVolumeClaimStatusUpdate` 里的 `resizeStatusSet`）也只接受上面五个。

### 2.2 谁写哪个状态

状态值本身不说明是谁写的，下表按源码把写入方对上。表中「删除」指删掉 `storage` 键；map 空了就整个置为 nil，这也是扩容结束的标志。

| 状态 | 写入方 | 函数 | 同时写的 condition |
| --- | --- | --- | --- |
| `ControllerResizeInProgress` | external-resizer | `markControllerResizeInProgress` | `Resizing` |
| `ControllerResizeInfeasible` | external-resizer | `markControllerExpansionInfeasible` | `ControllerResizeError` |
| `NodeResizePending` | external-resizer | `markForPendingNodeExpansion` | `FileSystemResizePending` |
| 删除（不需要节点扩容） | external-resizer | `markOverallExpansionAsFinished` | 清空 resize 类 condition |
| `NodeResizeInProgress` | kubelet | `util.MarkNodeExpansionInProgress` | 不变 |
| `NodeResizeInfeasible` | kubelet | `util.MarkNodeExpansionInfeasible` | `NodeResizeError` |
| 删除（节点扩容完成） | kubelet | `util.MarkNodeExpansionFinishedWithRecovery` | 清空 resize 类 condition |

external-resizer 的函数在 `pkg/controller/resize_status.go`，kubelet 用的在 kubernetes 的 `pkg/volume/util/resize_util.go`。**`NodeResizePending` 是控制面到节点的唯一交接点**：external-resizer 写下它就不再管这个 PVC，kubelet 看到它才会动手。

这张表说清了交接的格式。下一节进入第一个干活的组件 external-resizer，看它怎样从 `spec: 10Gi` 走到 `NodeResizePending`。

## 三、external-resizer：从 spec 10Gi 走到 NodeResizePending

上一节把状态机的写入方对上了，前三个状态都归 external-resizer 管。这一节回答它启动时怎样决定扩容方式、收到 PVC 更新后扩到多大、调完驱动又怎样把结果写回 PV 和 PVC。

### 3.1 启动时按驱动能力选 resizer

external-resizer 先问驱动支持哪些能力，再决定后面每次扩容用哪种 resizer。这个选择只做一次，之后不再变化。

```go {linenos=inline}
// pkg/resizer/csi_resizer.go（external-resizer）
func NewResizerFromClient(
	csiClient csi.Client,
	timeout time.Duration,
	k8sClient kubernetes.Interface,
	driverName string) (Resizer, error) {

	supportControllerService, err := supportsPluginControllerService(csiClient, timeout)
	// ...
	if !supportControllerService {
		return nil, controllerServiceNotSupportErr
	}

	supportControllerResize, err := supportsControllerResize(csiClient, timeout)
	// ...
	if !supportControllerResize {
		supportsNodeResize, err := supportsNodeResize(csiClient, timeout)
		// ...
		if supportsNodeResize {
			klog.InfoS("The CSI driver supports node resize only, using trivial resizer to handle resize requests")
			return newTrivialResizer(driverName), nil
		}
		return nil, ResizeNotSupportErr
	}
	// ...
	return &csiResizer{
		name:    driverName,
		client:  csiClient,
		timeout: timeout,

		k8sClient: k8sClient,
	}, nil
}
```

工厂函数有三条出路：

1. 第 10~12 行：驱动没有 controller service，直接报错退出，sidecar 起不来。
2. 第 16~23 行：有 controller service 但没声明 controller 的 `EXPAND_VOLUME`，只在节点侧声明了扩容能力时，返回 `trivialResizer`；两边都没有就返回 `ResizeNotSupportErr`。
3. 第 26~31 行：controller 支持扩容，返回真正会发 gRPC 的 `csiResizer`。

`trivialResizer` 的实现只有一行：

```go {linenos=inline}
// pkg/resizer/trivial_resizer.go（external-resizer）
func (r *trivialResizer) DriverSupportsControlPlaneExpansion() bool {
	return false
}

func (r *trivialResizer) Resize(pv *v1.PersistentVolume, requestSize resource.Quantity) (newSize resource.Quantity, fsResizeRequired bool, err error) {
	return requestSize, true, nil
}
```

两个方法的含义如下：

1. 第 6~8 行：不调驱动，直接认为后端已扩到请求值，并要求节点扩容（第二个返回值为 `true`）。
2. 第 2~4 行：告诉控制器「控制面没有真正扩过」，第五节的恢复逻辑会据此选择目标大小。

**也就是说，只做节点扩容的驱动仍然要部署 csi-resizer**，因为 PV 的 `spec.capacity` 和 `NodeResizePending` 都由它来写。hostpath 两边都支持，走的是 `csiResizer`。

### 3.2 expandAndRecover：这次扩到多大

选好 resizer 后，控制器在 `syncPVC`（`pkg/controller/controller.go`）里先用 `pvcNeedResize` 过滤：PVC 是 Bound，且 `spec.resources.requests.storage` 大于 `status.capacity`。`data-pg-0` 的 10Gi 大于 5Gi，进入 `expandAndRecover`。这里要回答的问题是目标大小取哪个值。

```go {linenos=inline}
// pkg/controller/expand_and_recover.go（external-resizer）
func (ctrl *resizeController) expandAndRecover(pvc *v1.PersistentVolumeClaim, pv *v1.PersistentVolume) (*v1.PersistentVolumeClaim, *v1.PersistentVolume, error, bool) {
	// ...
	pvcSpecSize := pvc.Spec.Resources.Requests[v1.ResourceStorage]
	pvcStatusSize := pvc.Status.Capacity[v1.ResourceStorage]
	pvSize := pv.Spec.Capacity[v1.ResourceStorage]

	newSize := pvcSpecSize
	resizeStatus := pvc.Status.AllocatedResourceStatuses[v1.ResourceStorage]
	// ...
	if pvSize.Cmp(pvcSpecSize) < 0 {
		// ...
		switch resizeStatus {
		// ...
		case v1.PersistentVolumeClaimNodeResizePending,
			v1.PersistentVolumeClaimNodeResizeInProgress:
			if allocatedSize != nil {
				newSize = *allocatedSize
			}
			// ...
			if pvSize.Cmp(newSize) >= 0 {
				return pvc, pv, nil, resizeNotCalled
			}
		// ...
		default:
			newSize = pvcSpecSize
		}
	} else {
		// ...
		switch resizeStatus {
		case v1.PersistentVolumeClaimNodeResizeInProgress,
			v1.PersistentVolumeClaimNodeResizePending:
			// we don't need to do any work. We could be here because of a spurious update event.
			// This is case #1
			return pvc, pv, nil, resizeNotCalled
		// ...
		}
	}
	// ...
	pvc, err = ctrl.markControllerResizeInProgress(pvc, newSize, updateStatus)
	// ...
	ctrl.eventRecorder.Event(pvc, v1.EventTypeNormal, util.VolumeResizing,
		fmt.Sprintf("External resizer is resizing volume %s", pv.Name))
	// ...
	pvc, pv, err = ctrl.callResizeOnPlugin(pvc, pv, newSize, pvcStatusSize)
	// ...
}
```

函数按「PV 有没有达到 spec」分成两支，再按当前状态选目标：

1. 第 4~9 行：取三个大小和当前状态。`data-pg-0` 第一次进来时 spec 为 10Gi，status 和 PV 都是 5Gi，状态为空。
2. 第 11、25~26 行：PV 小于 spec 且状态为空，走 `default`，目标就是 spec 的 10Gi。
3. 第 15~22 行：如果节点扩容还没做完，目标沿用 `allocatedResources` 里的旧目标；PV 已经达到旧目标就直接返回，等 kubelet 做完再说。
4. 第 28~35 行：PV 已达到 spec、状态是 `Node*`，说明控制面这一步已经做完，这次更新事件只是噪声，什么也不做。
5. 第 40 行：把 `allocatedResources.storage` 写成 10Gi、状态写成 `ControllerResizeInProgress`，并加上 `Resizing` condition。第 42~43 行发出开头看到的 `Resizing` 事件。

**先写状态、后调驱动**，这个顺序保证 sidecar 在第 45 行崩溃后，重启的实例能从 `ControllerResizeInProgress` 和 `allocatedResources` 知道上一次扩向哪里。其余分支（`*Infeasible`、spec 被调小）留到第五节用表格整理。

### 3.3 调驱动并写回 PV 与 PVC

目标定为 10Gi 之后，剩下的问题是驱动返回什么、PV 和 PVC 分别怎样更新。

```go {linenos=inline}
// pkg/controller/expand_and_recover.go（external-resizer）
func (ctrl *resizeController) callResizeOnPlugin(
	pvc *v1.PersistentVolumeClaim,
	pv *v1.PersistentVolume,
	newSize, oldSize resource.Quantity) (*v1.PersistentVolumeClaim, *v1.PersistentVolume, error) {
	updatedSize, fsResizeRequired, err := ctrl.resizer.Resize(pv, newSize)
	// ...
	if err != nil {
		// ...
		if util.IsFinalError(err) {
			var markExpansionFailedError error
			ctrl.addFinalError(pvcKey)
			if util.IsInfeasibleError(err) {
				pvc, markExpansionFailedError = ctrl.markControllerExpansionInfeasible(pvc, err)
				// ...
			} else {
				// remvoe key from slowSet because controller expansion failed with non-infeasible error
				ctrl.slowSet.Remove(pvcKey)
				pvc, markExpansionFailedError = ctrl.markControllerExpansionFailedCondition(pvc, err)
				// ...
			}
		} else {
			// ...
		}
		return pvc, pv, fmt.Errorf("resize volume %q by resizer %q failed: %v", pv.Name, ctrl.name, err)
	}
	// ...
	pv, err = ctrl.updatePVCapacity(pv, oldSize, updatedSize, fsResizeRequired)
	// ...
	if fsResizeRequired {
		pvc, err = ctrl.markForPendingNodeExpansion(pvc)
		return pvc, pv, err
	}
	pvc, err = ctrl.markOverallExpansionAsFinished(pvc, updatedSize)
	return pvc, pv, err
}
```

成功路径和失败路径分别是：

1. 第 6 行：`csiResizer.Resize`（`pkg/resizer/csi_resizer.go`）取 `pv.Spec.CSI.VolumeHandle` 作为卷 ID，读出 `controllerExpandSecretRef` 指向的 Secret，然后发 `ControllerExpandVolume`，`capacity_range.required_bytes` 为 10737418240。返回值来自响应里的 `capacity_bytes` 和 `node_expansion_required`。
2. 第 28 行：把 PV 的 `spec.capacity.storage` 改成驱动返回的大小。`AnnotateFsResize` gate（external-resizer 自己的 gate，Beta、默认开启）打开且需要节点扩容时，还会给 PV 加注解 `volume.alpha.kubernetes.io/pre-resize-capacity: 5Gi`。
3. 第 30~32 行：驱动要求节点扩容，状态改为 `NodeResizePending`，加 `FileSystemResizePending` condition，发 `FileSystemResizeRequired` 事件。
4. 第 34 行：驱动说不需要节点扩容，直接把 `status.capacity` 改成新大小、删掉状态，并给 PVC 加 `volume.kubernetes.io/node-expansion-not-required: "true"`，告诉 kubelet 不必再做。
5. 第 10~24 行：失败时按错误码分类处理，第五节展开。

hostpath 的 `ControllerExpandVolume`（`pkg/hostpath/controllerserver.go`）只把内部记录的 `VolSize` 调大，返回 `NodeExpansionRequired: !hp.config.DisableNodeExpansion`，默认就是 `true`，所以 `data-pg-0` 停在了 `NodeResizePending`。

external-resizer 的工作到此结束，它不会去确认文件系统是否真的变大。下一节转到 node-1，看 kubelet 怎样发现这个变化。

## 四、kubelet：NodeExpandVolume 与 status.capacity

上一节结束时，PV 已经是 10Gi，PVC 停在 `NodeResizePending`，`status.capacity` 仍是 5Gi。这一节回答三个问题：kubelet 怎样发现要扩，凭什么判断「现在可以扩」，扩完怎样收尾。

### 4.1 发现：DSW 的 PV 大小大于 ASW

[第 07 篇](/posts/csi-07-kubelet-volume-manager/)讲过 volume manager 的两张表。扩容也靠这两张表的差值触发，两边各存一个大小：

1. populator 每处理一次 Pod，`checkVolumeFSResize`（`pkg/kubelet/volumemanager/populator/desired_state_of_world_populator.go`）就把 PV 的 `spec.capacity` 写进 DSW，这里是 10Gi。
2. ASW 里记的是卷挂载时 PVC 的 `status.capacity`，由 `InitializeClaimSize` 设置，这里是 5Gi。

reconciler 每轮调 `PodExistsInVolume` 比较两者，比较逻辑在下面这个函数里：

```go {linenos=inline}
// pkg/kubelet/volumemanager/cache/actual_state_of_world.go
func (asw *actualStateOfWorld) volumeNeedsExpansion(logger klog.Logger, volumeObj attachedVolume, desiredVolumeSize resource.Quantity) (resource.Quantity, bool) {
	currentSize := volumeObj.persistentVolumeSize.DeepCopy()
	if volumeObj.volumeInUseErrorForExpansion {
		return currentSize, false
	}
	if volumeObj.persistentVolumeSize.IsZero() || desiredVolumeSize.IsZero() {
		return currentSize, false
	}
	// ...
	if desiredVolumeSize.Cmp(volumeObj.persistentVolumeSize) > 0 {
		volumePlugin, err := asw.volumePluginMgr.FindNodeExpandablePluginBySpec(volumeObj.spec)
		// ...
		if volumePlugin.RequiresFSResize() {
			return currentSize, true
		}
	}
	return currentSize, false
}
```

这段比较的规则是：

1. 第 4~6 行：驱动曾对这个卷返回 in-use 错误（只支持离线扩容）时，标志位被置上，在线扩容不再触发。
2. 第 11 行：DSW 的 10Gi 大于 ASW 的 5Gi。
3. 第 14~15 行：CSI 插件的 `RequiresFSResize()`（`pkg/volume/csi/expander.go`）固定返回 `true`。于是 `PodExistsInVolume` 返回 `FsResizeRequiredError`，reconciler（`reconciler_common.go` 的 `expandVolume`）提交 `volume_fs_resize` 操作。

**触发条件只看 PV 大小，不看 PVC 状态**，所以 kubelet 有可能早于 `NodeResizePending` 动手。是否真的调驱动，由下一小节的预检决定。

### 4.2 NodeExpander：预检、调用、收尾

`volume_fs_resize` 操作最终进入 `nodeExpandVolume`（`pkg/volume/util/operationexecutor/operation_generator.go`）。它不读 informer 缓存，而是直接 GET 一次最新的 PVC，然后把 `status.allocatedResources.storage` 作为 `NewSize` 交给 `NodeExpander`。

```go {linenos=inline}
// pkg/volume/util/operationexecutor/node_expander.go
func (ne *NodeExpander) runPreCheck() bool {
	ne.pvcStatusCap = ne.pvc.Status.Capacity[v1.ResourceStorage]

	allocatedResourceStatus := ne.pvc.Status.AllocatedResourceStatuses
	if currentStatus, ok := allocatedResourceStatus[v1.ResourceStorage]; ok {
		ne.resizeStatus = currentStatus
	}
	// ...
	if ne.pvcStatusCap.Cmp(ne.pluginResizeOpts.NewSize) >= 0 && ne.resizeStatus == "" {
		ne.pvcAlreadyUpdated = true
	}
	// ...
	// recovery features will only work for newer version of resize controller
	if ne.resizeStatus == "" {
		return false
	}

	resizeStatusVal := ne.resizeStatus

	// if resizestatus is nil or NodeExpansionInProgress or NodeExpansionPending then we
	// should allow volume expansion on the node to proceed.
	if resizeStatusVal == v1.PersistentVolumeClaimNodeResizePending ||
		resizeStatusVal == v1.PersistentVolumeClaimNodeResizeInProgress {
		return true
	}
	return false
}

func (ne *NodeExpander) expandOnPlugin() (bool, resource.Quantity, error) {
	allowExpansion := ne.runPreCheck()
	if !allowExpansion {
		// ...
		return false, ne.pluginResizeOpts.OldSize, nil
	}
	// ...
	if !ne.pvcAlreadyUpdated {
		ne.pvc, err = util.MarkNodeExpansionInProgress(ne.pvc, ne.kubeClient)
		// ...
	}
	_, resizeErr := ne.volumePlugin.NodeExpand(ne.pluginResizeOpts)
	if resizeErr != nil {
		// ...
	}
	simpleMsg, detailedMsg := ne.vmt.GenerateMsg("MountVolume.NodeExpandVolume succeeded", nodeName)
	ne.recorder.Eventf(ne.vmt.Pod, v1.EventTypeNormal, kevents.FileSystemResizeSuccess, "%s", simpleMsg)
	ne.recorder.Eventf(ne.pvc, v1.EventTypeNormal, kevents.FileSystemResizeSuccess, "%s", simpleMsg)
	// ...
	ne.pvc, err = util.MarkNodeExpansionFinishedWithRecovery(ne.pvc, ne.pluginResizeOpts.NewSize, ne.kubeClient)
	// ...
}
```

这两个函数把 kubelet 的动作分成四步：

1. 第 10~12 行：`status.capacity` 已经不小于目标、状态也为空，说明别的节点或上一轮已经收尾，`pvcAlreadyUpdated` 置真，后面不再写 PVC。
2. 第 15~27 行：**只有状态是 `NodeResizePending` 或 `NodeResizeInProgress` 时才允许调驱动**。`ControllerResizeInProgress`、`*Infeasible` 和空状态都返回 `false`。
3. 第 32~35 行：预检不通过时返回 `false` 和旧大小，不报错。上层 `GenerateExpandInUseVolumeFunc` 打一条 `Waiting for volume to be expandable on the node` 日志，ASW 保持 5Gi，下一轮 reconciler 会再试。
4. 第 37~49 行：先写 `NodeResizeInProgress`，再调插件的 `NodeExpand`，成功后给 Pod 和 PVC 各发一条 `FileSystemResizeSuccessful` 事件，最后调 `MarkNodeExpansionFinishedWithRecovery`：`status.capacity` 改为 10Gi，删掉 `storage` 状态，清空 resize 类 condition。

第 41 行的 `NodeExpand` 在 CSI 插件里（`pkg/volume/csi/expander.go`）先查节点能力：驱动没声明节点 `EXPAND_VOLUME` 时返回 `OperationNotSupportedError`；声明了就发 `NodeExpandVolume`，`volume_path` 是 Pod 的 target 路径，`staging_target_path` 是 globalmount 路径，`capacity_range.required_bytes` 为 10737418240。操作成功后 `doOnlineExpansion` 调 `MarkVolumeAsResized` 把 ASW 改成 10Gi，两张表重新一致。

hostpath 的 `NodeExpandVolume`（`pkg/hostpath/nodeserver.go`）不改任何东西，只检查请求大小不超过 `--max-volume-size-node`，再确认 `volume_path` 的类型与卷的访问类型一致（目录对应 mount 卷，设备对应 block 卷）。真实驱动在这里调 `resize2fs`、`xfs_growfs` 之类的工具扩文件系统。

### 4.3 resizer 与 kubelet 的先后

4.1 节提到 kubelet 只看 PV 大小就会触发，而 external-resizer 是先改 PV、后写 `NodeResizePending`（3.3 节代码第 28、31 行），两次 PATCH 之间有空档。下表按时间顺序列出 `data-pg-0` 的字段，T3 就是这个空档：

| 时刻 | 动作 | PV `capacity` | PVC `allocatedResources` | PVC 状态 | PVC `capacity` | kubelet DSW / ASW |
| --- | --- | --- | --- | --- | --- | --- |
| T0 | 用户 patch spec 为 10Gi | 5Gi | 无 | 无 | 5Gi | 5Gi / 5Gi |
| T1 | resizer `markControllerResizeInProgress` | 5Gi | 10Gi | `ControllerResizeInProgress` | 5Gi | 5Gi / 5Gi |
| T2 | resizer 调 `ControllerExpandVolume` 成功，`updatePVCapacity` | 10Gi | 10Gi | `ControllerResizeInProgress` | 5Gi | 5Gi / 5Gi |
| T3 | populator 读到新 PV，reconciler 提交扩容；预检读到 `ControllerResizeInProgress`，放弃 | 10Gi | 10Gi | `ControllerResizeInProgress` | 5Gi | 10Gi / 5Gi |
| T4 | resizer `markForPendingNodeExpansion` | 10Gi | 10Gi | `NodeResizePending` | 5Gi | 10Gi / 5Gi |
| T5 | 下一轮 reconciler 再次提交；预检通过，写 `NodeResizeInProgress` | 10Gi | 10Gi | `NodeResizeInProgress` | 5Gi | 10Gi / 5Gi |
| T6 | `NodeExpandVolume` 成功，`MarkNodeExpansionFinishedWithRecovery` | 10Gi | 10Gi | 无 | 10Gi | 10Gi / 10Gi |

这张表说明了两点：

1. T3 时 kubelet 先到也不会出错，预检返回 `false` 后 ASW 不变，差值留到下一轮。kubelet 每次都 GET 最新的 PVC，所以 T4 写入后下一轮必然看到 `NodeResizePending`。
2. T6 之后 `allocatedResources` 仍保留 10Gi，它记录的是最近一次扩容的目标，不随完成而清除。

T6 是控制面与节点都顺利走完的路径。下一小节看另一种情况：控制面已经扩完，节点扩容还没做，kubelet 重启了。

### 4.4 走查：kubelet 重启后，节点扩容重来一次

T4 之后 `data-pg-0` 停在 `NodeResizePending`，只等 node-1 上的 kubelet 调 `NodeExpandVolume`。假设这时 kubelet 重启（升级、崩溃后被拉起都算）。控制面不动：PV 已是 10Gi，external-resizer 看到 `Node*` 状态直接返回；节点侧的内存表全丢了，要重新判断该不该扩，依据是 populator 里的这段代码。

```go {linenos=inline}
// pkg/kubelet/volumemanager/populator/desired_state_of_world_populator.go
func (dswp *desiredStateOfWorldPopulator) checkVolumeFSResize(
	logger klog.Logger,
	pod *v1.Pod,
	podVolume v1.Volume,
	pvc *v1.PersistentVolumeClaim,
	volumeSpec *volume.Spec,
	uniqueVolumeName v1.UniqueVolumeName) {
	// ...
	if volumeSpec.ReadOnly {
		// This volume is used as read only by this pod, we don't perform resize for read only volumes.
		logger.V(5).Info("Skip file system resize check for the volume, as the volume is mounted as readonly", "pod", klog.KObj(pod), "volumeName", podVolume.Name)
		return
	}

	pvCap := volumeSpec.PersistentVolume.Spec.Capacity.Storage().DeepCopy()
	pvcStatusCap := pvc.Status.Capacity.Storage().DeepCopy()
	dswp.desiredStateOfWorld.UpdatePersistentVolumeSize(uniqueVolumeName, pvCap)
	logger.V(5).Info("NodeExpandVolume updating size", "actualSize", pvcStatusCap.String(), "desiredSize", pvCap.String(), "volumeName", uniqueVolumeName)
	// in case the actualStateOfWorld was rebuild after kubelet restart ensure that claimSize is set to accurate value
	dswp.actualStateOfWorld.InitializeClaimSize(logger, uniqueVolumeName, pvcStatusCap)
}
```

函数只做三件事，但决定了换节点之后会发生什么：

1. 第 10~14 行：Pod 以只读方式挂载时直接返回，DSW 不更新。只读 Pod 不会引发节点扩容，时间推迟到第一个读写挂载发生。
2. 第 16~17 行：期望大小取 PV 的 `spec.capacity`，实际大小取 PVC 的 `status.capacity`；第 18~19 行把期望值写进 DSW。
3. 第 21 行：实际值通过 `InitializeClaimSize` 写进 ASW，且只在 ASW 里该卷的大小为 0 时写入，已有值不覆盖。

`data-pg-0` 在 kubelet 重启后的完整过程：

1. kubelet 启动时 VolumeManager 调 `reconstructVolumes` 扫全局挂载目录，把 `data-pg-0` 重新放进 ASW，此时它的 `persistentVolumeSize` 是 0。
2. populator 重新处理 `pg-0`，调 `checkVolumeFSResize`：DSW 记 PV 的 10Gi，ASW 由第 21 行的 `InitializeClaimSize` 用 PVC 当前的 `status.capacity` 填成 5Gi。
3. reconciler 比较 10Gi > 5Gi，提交 `volume_fs_resize`；`nodeExpandVolume` 的 recovery 分支把 `NewSize` 换成 `status.allocatedResources.storage` 的 10Gi，交给 `NodeExpander`。
4. `runPreCheck` 读到 `NodeResizePending`，预检通过，kubelet 再调一次 `NodeExpandVolume`；成功后 `status.capacity` 写 10Gi、状态清空。4.3 节的 T5、T6 被重放了一遍。

第 2 步为什么用 PVC 的 `status.capacity` 初始化 ASW，而不是 PV 的 `spec.capacity`，可以反过来推：如果 ASW 一上来就填成 PV 的 10Gi，它与 DSW 相等，第 3 步不会触发，`NodeResizePending` 会被当成已完成——节点扩容永远做不了。用 PVC 的 `status.capacity` 才能区分「控制面扩完了」和「节点也扩完了」：前者是 PV 10Gi、status 5Gi，后者两者都是 10Gi。

**kubelet 不记录「这块卷扩过没有」**，每次重建 ASW 都拿 PV 大小跟 PVC 的 `status.capacity` 比一遍，比出差距就再扩一次。重复调 `NodeExpandVolume` 因此是常态，驱动必须幂等：真实驱动调 `resize2fs`、`xfs_growfs`，文件系统已经是目标大小时这些命令什么都不做；hostpath 只检查上限。RWX 卷会在每个挂载它的节点上各扩一次，6.2 节里 nfs 用 `node-expansion-not-required` 注解关掉的正是这个行为。

`nodeExpandVolume` 对只读卷还有一道防御：第 10~14 行虽然让 populator 跳过了这只卷，但如果因为事件顺序真的走到节点扩容，它会返回「已完成」并给 Pod 和 PVC 各发一条 `FileSystemResizeFailed` 警告，事件内容为 `requested read-only file system`，Pod 不会因此起不来。

到这里成功路径和重启后的重放都走完了。下一节看各种失败停在哪一行、怎样把 PVC 拉回来。

## 五、失败与恢复：把 spec 调回来

上一节的时间表只有成功路径。这一节回答：驱动报错时 PVC 停在哪个状态，哪些错误会被反复重试，用户怎样把一个扩不动的 PVC 拉回可用状态。

### 5.1 gRPC 错误码决定错误类别

3.3 节代码第 10~24 行按 gRPC 错误码把失败分开。external-resizer 用 `IsFinalError` 和 `IsInfeasibleError`（`pkg/util/util.go`），kubelet 用 `pkg/volume/csi/csi_client.go` 的 `isFinalError` 和 `expander.go` 的 `isInfeasibleError`，两边码表一致：

| 类别 | gRPC 码 | controller 侧结果 | node 侧结果 | 重试 |
| --- | --- | --- | --- | --- |
| 非终态 | `Canceled`、`DeadlineExceeded`、`Unavailable`、`ResourceExhausted`、`Aborted` | 状态保持 `ControllerResizeInProgress` | 状态保持 `NodeResizeInProgress` | 指数退避，目标不变 |
| 不可行 | `InvalidArgument`、`OutOfRange`、`NotFound` | `ControllerResizeInfeasible` + `ControllerResizeError` condition | `NodeResizeInfeasible` + `NodeResizeError` condition | 慢速重试，等用户改 spec |
| 其他终态 | 上面以外的码，如 `Internal` | 只加 `ControllerResizeError` condition，状态不变 | 只加 `NodeResizeError` condition | 指数退避 |
| in-use | `FailedPrecondition` | 按「其他终态」处理，另记入 `usedPVCs`，等使用它的 Pod 全部删除后再试 | 加 `NodeResizeError` condition，ASW 置 `volumeInUseErrorForExpansion`，不再在线扩 | 离线扩容 |

**只有「不可行」类错误会改写 `allocatedResourceStatuses`**，其余错误只留下 condition 和事件。非终态错误保持 `*InProgress` 的原因是驱动可能还在后台执行，换目标大小会和正在进行的操作冲突。

### 5.2 slowSet：不可行之后的退避

不可行错误发生后，如果 spec 没变，下一次 `expandAndRecover` 会算出和上次一样的目标。3.2 节省略了这段处理：

1. `markForSlowRetry` 在函数开头把状态为 `ControllerResizeInfeasible` 的 PVC 加入 `slowSet`，记下时间戳。
2. 新目标等于 `allocatedResources` 且 PVC 在 `slowSet` 里时，返回 `NewDelayRetryError`，延迟为 `slowSet.TimeRemaining`。
3. `slowSet` 的保留时长就是 `--retry-interval-max`（`cmd/csi-resizer/main.go`，默认 5 分钟）。

所以一个超出后端上限的请求大约每 5 分钟才会再打到驱动一次，避免了按指数退避上限持续请求。

### 5.3 走查：data-pg-0 误填成 2000Gi

假设用户把 `data-pg-0` 误改成 2000Gi。hostpath 的 `ControllerExpandVolume` 用 `--max-volume-size`（默认 1TiB）检查，超出时返回 `OutOfRange`，属于不可行错误。失败后 PVC 的 status 如下：

```yaml {linenos=inline}
# kubectl get pvc data-pg-0 -o yaml（节选）
spec:
  resources:
    requests:
      storage: 2000Gi
status:
  capacity:
    storage: 5Gi
  allocatedResources:
    storage: 2000Gi
  allocatedResourceStatuses:
    storage: ControllerResizeInfeasible
  conditions:
  - type: Resizing
    status: "True"
  - type: ControllerResizeError
    status: "True"
    message: 'failed to expand pvc with rpc error: code = OutOfRange desc = Requested capacity 2147483648000 exceeds maximum allowed 1099511627776'
```

对照字段：

1. 第 5 行是用户的请求，第 8 行是实际容量，第 10 行记下失败的目标，第 12 行是不可行状态。
2. 第 14~15 行的 `Resizing` 是调驱动前写的；`markControllerExpansionInfeasible` 合并 condition 时保留旧的 resize 类 condition，再追加第 16~18 行的 `ControllerResizeError`。
3. 第 18 行的 message 由 `markControllerExpansionInfeasible` 拼出，后半段是驱动返回的原文。

恢复只要把 spec 改回一个后端能满足的值，比如 10Gi：

1. apiserver：10Gi 小于旧 spec 2000Gi，走缩小分支。`ValidatePersistentVolumeClaimUpdate` 要求新值严格大于 `status.capacity`，10Gi 大于 5Gi，通过；改成 5Gi 会被拒绝，报 `field can not be less than status.capacity`。准入插件只拦扩大，缩小不检查。
2. external-resizer：PV 5Gi 小于 spec 10Gi，状态 `ControllerResizeInfeasible` 不在该分支的任何 `case` 里，走 `default`，目标为 10Gi。
3. 10Gi 不等于 `allocatedResources` 的 2000Gi，`updateStatus` 为真：`allocatedResources` 改为 10Gi，状态改为 `ControllerResizeInProgress`，旧的 `ControllerResizeError` condition 被清掉。
4. 之后与 4.3 节的 T2~T6 相同，最终 `capacity` 为 10Gi、状态为空。

**缩小 spec 只能取消没做成的扩容，不能缩小卷。** PV 已经扩到某个值后，PV 大于等于 spec 的分支会沿用 `allocatedResources`，后端容量不会变小。

### 5.4 RecoverVolumeExpansionFailure gate 的去向

上面的恢复依赖两件事：apiserver 允许把 spec 调到旧值以下，PVC 上有 `allocatedResources` 和 `allocatedResourceStatuses` 两个字段。它们原本由 `RecoverVolumeExpansionFailure` gate 控制，gate 被删除前在 `pkg/features/kube_features.go` 里的最后一版定义是：

```go {linenos=inline}
// pkg/features/kube_features.go（6b06590525c 的父提交）
	RecoverVolumeExpansionFailure: {
		{Version: version.MustParse("1.23"), Default: false, PreRelease: featuregate.Alpha},
		{Version: version.MustParse("1.32"), Default: true, PreRelease: featuregate.Beta},
		{Version: version.MustParse("1.34"), Default: true, PreRelease: featuregate.GA, LockToDefault: true}, // GA in 1.34; remove in 1.37
	},
	// ...
```

这份版本表说明三点：

1. 第 3 行：1.23 引入，默认关闭。
2. 第 4 行：1.32 Beta 默认开启。external-resizer 在状态为空时打印的 `please upgrade to k8s version 1.32` 指的就是这个版本。
3. 第 5 行：1.34 GA 并锁定为开启。提交 6b06590525c（2026-05-15，「Remove feature gate RecoverVolumeExpansionFailure」）删掉了 gate 和 `validation.go`、`expand_controller.go` 等处的分支，现在这套行为无条件生效，不能再关闭。

恢复手段讲完了。最后把两份驱动放在一起，看同一个扩容请求在它们身上走了哪条路。

## 六、hostpath 与 nfs：同一个请求的两条路

前五节都以 hostpath 为例。这一节回答 nfs 驱动是否支持扩容，以及能力声明不同时，external-resizer 和 kubelet 的路径分别在哪里分开。

### 6.1 nfs 只在 controller 侧「扩容」

nfs 驱动在 `pkg/nfs/nfs.go` 里声明了 controller 的 `EXPAND_VOLUME`，节点能力只有 `GET_VOLUME_STATS`、`SINGLE_NODE_MULTI_WRITER` 和 `UNKNOWN`，没有节点 `EXPAND_VOLUME`。两个 RPC 的实现如下：

```go {linenos=inline}
// pkg/nfs/controllerserver.go（csi-driver-nfs）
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

// pkg/nfs/nodeserver.go（csi-driver-nfs）
// NodeExpandVolume node expand volume
func (ns *NodeServer) NodeExpandVolume(_ context.Context, _ *csi.NodeExpandVolumeRequest) (*csi.NodeExpandVolumeResponse, error) {
	return nil, status.Error(codes.Unimplemented, "")
}
```

nfs 的实现说明了三件事：

1. 第 3~9 行只校验参数，第 11~12 行打一条日志，第 14 行原样返回请求值。NFS 共享目录没有配额，容量只是记账数字，扩容不改变服务端任何东西。
2. 第 14 行没有设置 `NodeExpansionRequired`，取默认值 `false`。
3. 第 19~21 行：节点侧返回 `Unimplemented`，但因为没有声明能力，kubelet 不会调到这里。

### 6.2 两份驱动的路径对比

把 `data-pg-0` 换成 nfs 卷，同样改成 10Gi，各个组件的分支如下表：

| 环节 | hostpath | nfs |
| --- | --- | --- |
| 能力声明 | controller 与 node 都有 `EXPAND_VOLUME`（`--enable-volume-expansion` 默认 true） | 只有 controller 的 `EXPAND_VOLUME` |
| resizer 类型（3.1 节） | `csiResizer` | `csiResizer` |
| `ControllerExpandVolume` | 检查 `--max-volume-size`，更新 `VolSize` | 只校验参数，返回请求值 |
| `node_expansion_required` | `true`（除非 `--disable-node-expansion`） | `false` |
| resizer 收尾 | `markForPendingNodeExpansion`，状态 `NodeResizePending` | `markOverallExpansionAsFinished`，`capacity` 直接为 10Gi，加 `node-expansion-not-required` 注解 |
| kubelet 预检（4.2 节） | 状态为 `NodeResizePending`，调 `NodeExpandVolume` | `capacity` 已达目标且状态为空，`pvcAlreadyUpdated` 为真，不调驱动，只把 ASW 改成 10Gi |
| 用户可见事件 | `Resizing`、`FileSystemResizeRequired`、`FileSystemResizeSuccessful` | `Resizing`、`VolumeResizeSuccessful` |

**nfs 卷改完 spec 立刻显示 10Gi，但写入上限没有任何变化**，由 NFS 服务端的实际磁盘决定。nfs 卷通常是 ReadWriteMany，`runPreCheck` 在 4.2 节代码第 13 行省略了一个 RWX 特例：`pvcAlreadyUpdated` 为真时，ReadWriteMany 卷仍放行节点扩容，因为每个节点都要各扩一次。`node-expansion-not-required` 注解就是用来关掉这个特例的，有了它，nfs 卷不会在每个节点上再走一遍节点扩容流程（即便走了，CSI 插件发现节点没有 `EXPAND_VOLUME` 能力会返回 `OperationNotSupportedError`，`expandOnPlugin` 在 `pvcAlreadyUpdated` 时把它当作完成）。

## 七、小结

`data-pg-0` 从 5Gi 到 10Gi 的接力可以归纳为四点：

1. apiserver 只把关：扩大需要 SC 的 `allowVolumeExpansion: true`，缩小只要求大于 `status.capacity`。
2. external-resizer 先写 `allocatedResources` 和 `ControllerResizeInProgress`，再调 `ControllerExpandVolume`，按 `node_expansion_required` 决定交给 kubelet 还是直接收尾。
3. kubelet 由 PV 大小触发，但只在 `NodeResizePending`/`NodeResizeInProgress` 下调 `NodeExpandVolume`，最后写 `status.capacity`。
4. 失败时只有不可行错误改写状态，用户把 spec 调回可行值即可重新开始；这套恢复机制自 6b06590525c 起不再受 gate 控制。

扩容改的是同一块卷的大小。[下一篇](/posts/csi-11-snapshot-and-clone/)转向从已有的卷生成新卷：snapshot-controller 与 csi-snapshotter 怎样给 `data-pg-0` 打快照，以及 PVC 的 `dataSource` 怎样把快照或另一个 PVC 变成新卷的初始内容。
