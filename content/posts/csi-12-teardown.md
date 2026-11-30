---
title: 'csi 12 删除与回收：finalizer 怎么保证顺序'
date: 2026-11-29T02:00:00+08:00
draft: false
tags: ["kubernetes", "csi", "存储", "finalizer", "回收策略", "attacher", "provisioner"]
categories: ["存储"]
series: ["csi"]
author: "LinPr"
description: "把 demo 里的 pg 删掉，观察同一个 StatefulSet 的卷怎样从节点上拆下来、从 apiserver 里解除附着、最后被驱动删掉。本篇按源码讲清 kubelet 的 TearDownAt 与 UnmountDevice、AD 控制器与 external-attacher 的 detach、StatefulSet 的 PVC 保留策略、pvc-protection 与 pv-protection 两个 finalizer、external-provisioner 的 finalizer 与 shouldDelete，以及 hostpath 和 nfs 的 DeleteVolume 为什么一个删目录、一个还能保留数据。"
---

[csi 11](/posts/csi-11-snapshot-and-clone/) 把 `data-pg-0-snap1` 做到了 `readyToUse: true`，`data-pg-0` 上的数据多了一份归档。快照是加法，本篇讲减法：同一条链上的对象怎样一个一个消失，以及为什么这个顺序不能颠倒。

场景从一次删除开始：

```text {linenos=inline}
$ kubectl -n demo delete pod pg-0
pod "pg-0" deleted

$ kubectl -n demo get pod pg-0
NAME   READY   STATUS        RESTARTS   AGE
pg-0   1/1     Terminating   0          46m

$ kubectl -n demo get pvc data-pg-0
NAME        STATUS   VOLUME                                     CAPACITY   ACCESS MODES   STORAGECLASS
data-pg-0   Bound    pvc-7c1e2b3a-5d4f-4e8a-9b6c-2f1d0e9a8b7c   5Gi        RWO            csi-hostpath-sc
```

Pod 在 `Terminating` 上停留十几秒是正常的，kubelet 要先把两级挂载拆完；PVC 仍然是 `Bound`，因为 StatefulSet 的 PVC 不随 Pod 删除。两件事背后是同一套机制：**每拆掉一层，都要先确认下层已经没有使用者，再让上层的对象消失**。这个「确认」在各处由 finalizer 和 `status` 字段承担。

## 一、一条删除链上的三类对象

### 1.1 谁在等谁

kubelet 拆挂载、AD 控制器 detach、PV 控制器回收、external-provisioner 删后端卷，这四步串起来才是「卷真的没了」。图 12-1 把每一步的负责人、调用的 RPC 和对象状态变化排在一起：

{{< figure src="/images/posts/csi/12-teardown-flow.svg" link="/images/posts/csi/12-teardown-flow.svg" caption="pg-0 删除后挂载、附着、后端存储的拆除顺序：kubelet 先拆两级挂载，AD 控制器再删 VolumeAttachment，最后由 PV 控制器与 external-provisioner 回收 PV（点击查看大图）" >}}

四个 finalizer 的共同点是「删除前置条件」，区别在于判断依据：pvc-protection 看 Pod，pv-protection 看 `phase`，provisioner 的 finalizer 看后端是否删成功，attacher 的 finalizer 看驱动是否 unpublish 成功。**越靠后的 finalizer，失败时需要人工介入的概率越高**——前面的都能靠集群自己收敛，后面两个依赖驱动。

图里出现的四个 finalizer 分别挂在三类对象上，加它们和移除它们的组件如下：

| 对象 | finalizer | 谁加上 | 谁移除 |
| --- | --- | --- | --- |
| `PersistentVolumeClaim` | `kubernetes.io/pvc-protection` | PVC 准入（`pkg/registry/core/persistentvolumeclaim` 的 strategy） | pvc-protection 控制器，确认没有 Pod 使用后 |
| `PersistentVolume` | `kubernetes.io/pv-protection` | PV 准入 | pv-protection 控制器，确认 `phase != Bound` 后 |
| `PersistentVolume` | `external-provisioner.volume.kubernetes.io/finalizer` | external-provisioner，PV 变成 `Bound` 之后 | external-provisioner，`DeleteVolume` 成功并删掉 PV 之后 |
| `VolumeAttachment` | `external-attacher/<driver>` | external-attacher 处理 attach 时 | external-attacher，`ControllerUnpublishVolume` 成功之后 |

### 1.2 顺序为什么不能反过来

如果先删后端存储再拆挂载，节点上仍然挂着的那个目录会指向已经不存在的存储：`NodeUnpublishVolume` 的 `umount` 找不到源，容器的写入落在错误的位置，进程还可能因为 I/O 错误被杀掉。同理，`VolumeAttachment` 如果先于 `ControllerUnpublishVolume` 消失，attacher 就失去了「这个卷还挂在 node-1 上」的记录，下次这块卷需要挂到别的节点时，没有任何东西能拦住第二次 attach。

所以链条上每一环都有「先做完再放行」的检查点，形式各不相同：

1. kubelet 用 `WaitForUnmount` 阻塞 Pod 的终结，直到 `actualStateOfWorld` 里这块卷不再挂载；
2. AD 控制器看 `VolumeAttachment` 的 `status.attached`，attacher 看自己维护的 finalizer；
3. PV 控制器看 `claimRef` 指向的 PVC 是否还在，pv-protection 看 `phase`；
4. external-provisioner 看 `VolumeAttachment` 列表里还有没有卷引用这个 PV。

这四道检查一个比一个靠后，下一节从最靠前的 kubelet 开始。

## 二、节点侧：kubelet 先拆两级挂载

### 2.1 SyncTerminatedPod 等 unmount 结束

容器进程退出不等于挂载消失。kubelet 的 pod worker 在 `SyncTerminatingPod` 之后进入 `SyncTerminatedPod`，这里第一步就是等 VolumeManager 把这块卷卸掉：

```go {linenos=inline}
// pkg/kubelet/kubelet.go
func (kl *Kubelet) SyncTerminatedPod(ctx context.Context, pod *v1.Pod, podStatus *kubecontainer.PodStatus) error {
	// ...
	// volumes are unmounted after the pod worker reports ShouldPodRuntimeBeRemoved (which is satisfied
	// before syncTerminatedPod is invoked)
	if err := kl.volumeManager.WaitForUnmount(ctx, pod); err != nil {
		return err
	}
	// ...
	if err := wait.PollUntilContextCancel(ctx, 100*time.Millisecond, true, func(ctx context.Context) (bool, error) {
		volumesExist := kl.podVolumesExist(logger, pod.UID)
		if volumesExist {
			logger.V(3).Info("Pod is terminated, but some volumes have not been cleaned up", "pod", klog.KObj(pod), "podUID", pod.UID)
		}
		return !volumesExist, nil
	}); err != nil {
		return err
	}
	// ...
}
```

这段代码里有两道等待：

1. `WaitForUnmount`（第 6–8 行）调 populator 的 `ReprocessPod`，然后每 300ms 查一次 `PodHasMountedVolumes`，最多等 `podAttachAndMountTimeout`，也就是 2 分 3 秒；
2. 超时仍未卸完时，`WaitForUnmount` 返回 `mounted volumes=[...]: context deadline exceeded`，`SyncTerminatedPod` 直接把错误还给 pod worker，Pod 停在 `Terminating`；
3. `WaitForUnmount` 通过后，再轮询 `podVolumesExist`（第 10–18 行），确认 `kubernetes.io~csi/<pv>` 这些目录在磁盘上也没了，才让状态管理器删掉 Pod 对象。

第二道等待是兜底：VolumeManager 的内存状态已经清了，但目录可能还留在 `/var/lib/kubelet/pods/<uid>/volumes/` 下，这种情况常见于驱动删 target 路径失败。

### 2.2 TearDownAt：NodeUnpublishVolume

真正发出 RPC 的是 `csiMountMgr.TearDownAt`，它拆的是卷在节点上的最后一层挂载，也就是 Pod 的 target 路径：

```go {linenos=inline}
// pkg/volume/csi/csi_mounter.go
func (c *csiMountMgr) TearDownAt(dir string) error {
	// ...
	if err := csi.NodeUnpublishVolume(ctx, volID, dir); err != nil {
		return errors.New(log("Unmounter.TearDownAt failed: %v", err))
	}
	// Removal of target_path provided in the NodePublish RPC call
	// (in this case location `dir`) MUST be done by the CSI plugin according
	// to the spec.
	// ...
	if err := removeMountDir(c.plugin, dir); err != nil {
		return errors.New(log("Unmounter.TearDownAt failed to clean mount dir [%s]: %v", dir, err))
	}
	return nil
}
```

1. 第 4–6 行调 `NodeUnpublishVolume`，参数是 `volID` 和 target 路径 `/var/lib/kubelet/pods/<uid>/volumes/kubernetes.io~csi/<pv>/mount`；
2. 失败时返回的错误是 `Unmounter.TearDownAt failed: ...`，带上 `kubernetes.io/csi:` 前缀，最后变成 Pod 上的 `FailedMount` 事件；
3. 第 11 行调 `removeMountDir` 删除目录和 kubelet 自己写的 `vol_data.json`。CSI 规范要求驱动删 target 路径，但驱动可能没遵守，所以 kubelet 在确认目录已卸载且为空时再删一次。

hostpath 驱动在这一步会做三件事：从 `state.json` 读出卷，确认 `Published` 集合里有这个路径，`umount` 之后 `os.RemoveAll`。nfs 驱动更直接：`CleanupMountPoint` 卸掉 NFS 挂载，再把空目录删掉。两者都不在这里碰后端数据。

### 2.3 UnmountDevice：NodeUnstageVolume

target 路径拆掉之后，轮到 staging 路径，也就是 `.../plugins/kubernetes.io/csi/<driver>/<sha256>/globalmount`。负责这一步的是 `csiAttacher.UnmountDevice`：

```go {linenos=inline}
// pkg/volume/csi/csi_attacher.go
func (c *csiAttacher) UnmountDevice(deviceMountPath string) error {
	// ...
	data, err := loadVolumeData(dataDir, volDataFileName)
	if err == nil {
		driverName = data[volDataKey.driverName]
		volID = data[volDataKey.volHandle]
	} else {
		if errors.Is(err, os.ErrNotExist) {
			klog.V(4).Info(log("attacher.UnmountDevice skipped because volume data file [%s] does not exist", dataDir))
			return nil
		}
		return err
	}
	// ...
	stageUnstageSet, err := csi.NodeSupportsStageUnstage(ctx)
	if err != nil {
		return errors.New(log("attacher.UnmountDevice failed to check whether STAGE_UNSTAGE_VOLUME set: %v", err))
	}
	if !stageUnstageSet {
		klog.Info(log("attacher.UnmountDevice STAGE_UNSTAGE_VOLUME capability not set. Skipping UnmountDevice..."))
		if err := removeMountDir(c.plugin, deviceMountPath); err != nil {
			return errors.New(log("failed to clean up global mount %s: %s", dataDir, err))
		}
		return nil
	}
	err = csi.NodeUnstageVolume(ctx,
		volID,
		deviceMountPath)
	if err != nil {
		return errors.New(log("attacher.UnmountDevice failed: %v", err))
	}
	// ...
	return nil
}
```

这里有两个容易忽略的细节：

1. `vol_data.json` 不存在时直接返回 `nil`（第 9–12 行）。kubelet 重启后，ASW 是重建出来的，有些卷只剩目录没有元数据，这时不能报错，否则 Pod 永远清不掉；
2. 驱动能力决定走哪条路（第 20–26 行）。没有 `STAGE_UNSTAGE_VOLUME` 的驱动（nfs 就是）根本没有 staging 这一步，kubelet 只删 `globalmount` 目录；有能力的驱动才会收到 `NodeUnstageVolume`（第 27–29 行）。

hostpath 的 `NodeUnstageVolume` 会检查 `Staged` 集合，如果卷还有 `Published` 路径就返回 `Internal`：`volume %q is still published at %q on node %q`。这条错误就是「先拆 target 再拆 staging」这个顺序在驱动侧的硬约束。

### 2.4 volumesInUse 为什么最后才更新

AD 控制器决定能不能 detach，依据是 Node 对象的 `status.volumesInUse`。这个字段由 kubelet 的 nodestatus setter 上报，取的是 VolumeManager 里「期望挂载」和「实际已附着」两个集合的并集：

```go {linenos=inline}
// pkg/kubelet/volumemanager/volume_manager.go
func (vm *volumeManager) GetVolumesInUse() []v1.UniqueVolumeName {
	desiredVolumes := vm.desiredStateOfWorld.GetVolumesToMount()
	allAttachedVolumes := vm.actualStateOfWorld.GetAttachedVolumes()
	volumesToReportInUse := make([]v1.UniqueVolumeName, 0, len(desiredVolumes)+len(allAttachedVolumes))

	for _, volume := range desiredVolumes {
		if volume.PluginIsAttachable {
			volumesToReportInUse = append(volumesToReportInUse, volume.VolumeName)
		}
	}
	for _, volume := range allAttachedVolumes {
		if volume.PluginIsAttachable {
			volumesToReportInUse = append(volumesToReportInUse, volume.VolumeName)
		}
	}
	slices.Sort(volumesToReportInUse)
	return slices.Compact(volumesToReportInUse)
}
```

三个条件决定了这块卷什么时候从列表里消失：

1. Pod 从 `desiredStateOfWorld` 移除，条件是 populator 判定 `ShouldPodRuntimeBeRemoved`，也就是容器都退了；
2. VolumeManager 的 reconciler 执行完 unmount，ASW 里不再有它；
3. nodestatus setter 下一次上报，且 `ReconcilerStatesHasBeenSynced()` 已经为真。

第三条是个闸门：`pkg/kubelet/nodestatus/setters.go` 的 `VolumesInUse` 只有在 reconciler 完成第一次同步后才写 `node.Status.VolumesInUse`，否则 kubelet 刚启动时会上报一个空列表，AD 控制器会以为节点上没有卷，提前 detach。

节点侧到这里结束。接下来 apiserver 里还留着 `VolumeAttachment`，它决定了这块卷在控制面上算不算「挂在 node-1」。

## 三、控制面：删 VolumeAttachment 才算 detach

### 3.1 Reconciler 的两道闸

kubelet 那边的 `volumesInUse` 更新之后，AD 控制器的 reconciler 才能开始 detach。它在 `pkg/controller/volume/attachdetach/reconciler/reconciler.go` 里逐个检查 ASW 中已附着的卷，决定放行的条件是 `attachedVolume.MountedByNode`、强制 detach、`node.kubernetes.io/out-of-service` 污点三者的组合：`MountedByNode` 为假就直接往下走，为真时才看另外两个。

`forceDetach` 由三个条件同时成立才为真：

1. `elapsedTime > rc.maxWaitForUnmountDuration`，默认值在 `attach_detach_controller.go` 里是 6 分钟；
2. 节点 `NotReady`，`nodeIsHealthy` 返回 false；
3. `disableForceDetachOnTimeout` 没有打开。

`MountedByNode` 是 AD 控制器根据 kubelet 上报的 `node.status.volumesInUse` 推算出来的，在 `attach_detach_controller.go` 的 `processVolumesInUse` 里调用 `SetVolumesMountedByNode`。所以正常删除时，是 kubelet 的 unmount 让 `MountedByNode` 变 false，控制面才跟着动。

放行之后还要过一道 `verifySafeToDetach`（`pkg/volume/util/operationexecutor/operation_generator.go` 的 `verifyVolumeIsSafeToDetach`）：它重新读一次 Node 对象，如果 `node.Status.VolumesInUse` 里还有这个卷，就返回 `DetachVolume failed: volume is still in use by node, according to Node status`。

这条消息是排查「Pod 删了但卷不 detach」时最常见的一条：节点还在上报这个卷，说明 kubelet 侧没拆干净，去看 `FailedMount` 与 `/var/lib/kubelet/pods/<uid>/volumes/` 更直接。

如果节点已经宕机，`volumesInUse` 永远不会更新，这条路就走不通了。此时只有两个选择：等 `maxWaitForUnmountDuration` 到期后由 `forceDetach` 硬拆，或者给节点打上 `node.kubernetes.io/out-of-service` 污点，让 `hasOutOfServiceTaint` 为真、跳过 `verifySafeToDetach`。**两者都会绕过「节点确认」，代价是旧节点重启后可能还挂着这块卷**，所以打污点之前要确认节点真的不会再回来。

### 3.2 csiAttacher.Detach 只做一件事

真正发请求的不是 AD 控制器，而是 `pkg/volume/csi` 里的 `csiAttacher`。它不调 `ControllerUnpublishVolume`，只删 `VolumeAttachment` 对象，把剩下的活交给 external-attacher：

```go {linenos=inline}
// pkg/volume/csi/csi_attacher.go
	attachID = getAttachmentName(volID, driverName, string(nodeName))
	if err := c.k8s.StorageV1().VolumeAttachments().Delete(context.TODO(), attachID, metav1.DeleteOptions{}); err != nil {
		if apierrors.IsNotFound(err) {
			return nil
		}
		return errors.New(log("detacher.Detach failed to delete VolumeAttachment [%s]: %v", attachID, err))
	}
	// ...
	return c.waitForVolumeDetachmentWithLister(volID, attachID, c.watchTimeout)
}
```

`attachID` 不是随便起的名字，`getAttachmentName` 用 `csi-<sha256(volName+driver+node)>` 算出来，所以删除时不需要查列表，直接按名字删。删完调 `waitForVolumeDetachmentWithLister` 轮询同一个名字，直到返回 `NotFound`，超时是 `c.watchTimeout`，值等于 `csiTimeout`，也就是 2 分钟。

如果 attacher 挂了，这一步会超时：`timed out waiting for external-attacher of hostpath.csi.k8s.io CSI driver to detach volume <volumeHandle>`。`VolumeAttachment` 已经带上 `deletionTimestamp`，但上面的 finalizer 还在，所以对象删不掉，kubelet 那边的 `DetachVolume` 持续失败。

### 3.3 external-attacher：先 ControllerUnpublish，再去 finalizer

external-attacher 的 `csiHandler` 收到 `VolumeAttachment` 的删除事件后走 `syncDetach`（`pkg/controller/csi_handler.go`）。它先做幂等判断：对象上没有自己的 finalizer、也没有待消费的强制同步，说明上一次已经 detach 完，直接返回。

真正干活的是 `csiDetach`，它做三件事：

1. 从 PV lister 取 `volumeHandle`，从 VolumeAttachment 的注解 `csi.alpha.kubernetes.io/node-id` 取 `nodeID`；
2. 用 `context.WithTimeout(ctx, h.timeout)` 调 `ControllerUnpublishVolume`；
3. 失败时把错误写进 `status.detachError`（`Message` 和 `Time` 两个字段），返回 `failed to detach: ...`，外层 `SyncNewOrUpdatedVolumeAttachment` 用 rate limited 队列重试。

成功之后调 `markAsDetached`，它的注释解释了 finalizer 为什么必须在 status 之前改：

```go {linenos=inline}
// pkg/controller/util.go
	// Remove the finalizer first. A VolumeAttachment with DeletionTimestamp and without Finalizer will be considered as detached
	// even when status says `attached: true`. Therefore the attacher won't re-try detaching already detached volume.
	// The other way around (mark as detached and then remove the finalizer) leads to a second ControllerUnpublish call,
	// because a VolumeAttachment with the finalizer present and `attached: false` could mean the attachment could have timed out
	// previously and the attacher needs to confirm the volume is detached with ControllerUnpublish.
	if finalizerFound {
		clone := va.DeepCopy()
		clone.Finalizers = newFinalizers
		patch, err := createMergePatch(va, clone)
		// ...
		newVA, err := client.StorageV1().VolumeAttachments().Patch(ctx, va.Name, types.MergePatchType, patch, metav1.PatchOptions{})
		// ...
		va = newVA
	}
```

attacher 还有一个周期性动作会改写 finalizer 的处理路径：`ReconcileVA` 拿驱动 `ListVolumes` 返回的 `attached` 状态与 `VolumeAttachment.status.attached` 对比，不一致时打印 `VolumeAttachment attached status and actual state do not match`，并给这个对象打上 forceSync 标记。下一次进队列时 `consumeForceSync` 返回真，即使 `attached` 已经是期望值也会重新走一遍 attach 或 detach。

顺序反过来会多一次 detach：`attached: false` 加 finalizer 还在，在 attacher 看来是「上次可能超时了，需要靠 `ControllerUnpublish` 再确认一次」的状态，于是会再发一遍 RPC。先把 finalizer 摘掉，apiserver 立刻回收对象，队列里的重试看到 `NotFound` 也就结束了。

### 3.4 没有 attach 的驱动走的是另一条路

`VolumeAttachment` 会不会出现，取决于两件事，而且这两件事经常被混为一谈：

1. `CSIDriver.spec.attachRequired`，默认 `true`（`pkg/apis/storage/v1/defaults.go` 里补的默认值），决定 kubelet 的 `csiPlugin.CanAttach` 返回值；
2. 驱动有没有声明 `PUBLISH_UNPUBLISH_VOLUME`，决定 external-attacher 用 `csiHandler` 还是 `trivialHandler`。

hostpath 的部署正好落在一个交叉点上：`deploy/kubernetes-latest/hostpath/csi-hostpath-driverinfo.yaml` 没写 `attachRequired`，所以是 `true`；但 `hostpathplugin` 的 `--enable-attach` 默认是 `false`，`ControllerGetCapabilities` 里就不会有 `PUBLISH_UNPUBLISH_VOLUME`。结果是 AD 控制器照样建 `VolumeAttachment`，attacher 却用 `trivialHandler`：它只把 `status.attached` 置为 `true`，删对象时什么都不做，`SyncNewOrUpdatedPersistentVolume` 是空函数，也不会给 PV 加 finalizer。

nfs 则两个条件都关掉了：`deploy/csi-nfs-driverinfo.yaml` 写的是 `attachRequired: false`，驱动也没有 `ControllerPublishVolume` 实现（返回 `Unimplemented`）。没有 `VolumeAttachment`，`node.status.volumesAttached` 里也不会出现这块卷。

所以 hostpath 上的删除会多绕一圈：`VolumeAttachment` 存在、attacher 立刻放行，`ControllerUnpublishVolume` 一次也不会发出。这一圈在 `kubectl get volumeattachment` 里能看到，也仅此而已。

## 四、PVC：StatefulSet 不删它，pvc-protection 守着它

### 4.1 保留策略决定 ownerReference

把 `pg` 整个删掉之后，`data-pg-0` 仍然在。这不是遗漏，而是 StatefulSet 的默认策略：`pkg/controller/statefulset/stateful_set_utils.go` 的 `getPersistentVolumeClaimRetentionPolicy` 在 `spec.persistentVolumeClaimRetentionPolicy` 为空时返回 `WhenDeleted: Retain`、`WhenScaled: Retain`。

策略怎么生效，看 `updateClaimOwnerRefForSetAndPod` 的 `switch`：

```go {linenos=inline}
// pkg/controller/statefulset/stateful_set_utils.go
	policy := getPersistentVolumeClaimRetentionPolicy(set)
	const retain = apps.RetainPersistentVolumeClaimRetentionPolicyType
	const delete = apps.DeletePersistentVolumeClaimRetentionPolicyType
	switch {
	default:
		// Nothing to do
	case policy.WhenScaled == retain && policy.WhenDeleted == retain:
		// Nothing to do
	case policy.WhenScaled == retain && policy.WhenDeleted == delete:
		refs = addControllerRef(refs, set, controllerKind)
	case policy.WhenScaled == delete && policy.WhenDeleted == retain:
		podScaledDown := !podInOrdinalRange(pod, set)
		if podScaledDown {
			refs = addControllerRef(refs, pod, podKind)
		}
	case policy.WhenScaled == delete && policy.WhenDeleted == delete:
		podScaledDown := !podInOrdinalRange(pod, set)
		if podScaledDown {
			refs = addControllerRef(refs, pod, podKind)
		}
		if !podScaledDown {
			refs = addControllerRef(refs, set, controllerKind)
		}
	}
```

关键在于 **PVC 自己不判断该不该删，它只是被挂上了不同的 owner**，真正执行删除的是垃圾回收器：

1. 两个策略都是 `Retain` 时（默认），`refs` 里没有任何 owner 变动，PVC 独立存在（第 8–9 行）；
2. `WhenDeleted: Delete` 时挂 set 的 controllerRef，删 StatefulSet 会级联删 PVC（第 10–11 行）；
3. `WhenScaled: Delete` 时只在「pod 序号超出副本数」的情况下挂 pod 的 ref，也就是缩容删掉的那个 Pod 才带走 PVC（第 12–16 行）；
4. 两个都是 `Delete` 时按是否缩容二选一（第 17–24 行）。

最小清单长这样，两个取值都是 `Retain`/`Delete`：

```yaml {linenos=inline}
# StatefulSet spec 片段
spec:
  replicas: 1
  persistentVolumeClaimRetentionPolicy:
    whenDeleted: Retain
    whenScaled: Delete   # 缩容时删除多出来的 PVC
  # ...
```

`whenScaled: Delete` 只对「序号不在 `[0, replicas)` 里」的 Pod 生效，所以把 `pg` 从 3 副本缩到 1，`data-pg-1`、`data-pg-2` 会跟着消失，`data-pg-0` 不会。

### 4.2 pvc-protection：还有 Pod 用就不放行

PVC 上一定会有 `kubernetes.io/pvc-protection`：准入阶段加上，`processPVC` 发现老对象缺这个 finalizer 时也会补。删除 PVC 时，这个 finalizer 由 `pkg/controller/volume/pvcprotection/pvc_protection_controller.go` 的 `processPVC` 处理：

```go {linenos=inline}
// pkg/controller/volume/pvcprotection/pvc_protection_controller.go
	if protectionutil.IsDeletionCandidate(pvc, volumeutil.PVCProtectionFinalizer) {
		// PVC should be deleted. Check if it's used and remove finalizer if
		// it's not.
		isUsed, err := c.isBeingUsedWith(ctx, pvc, lazyLivePodList, c.podUsesPVCForDeletion)
		if err != nil {
			return err
		}
		if !isUsed {
			return c.removeFinalizer(ctx, pvc)
		}
		logger.V(2).Info("Keeping PVC because it is being used", "PVC", klog.KObj(pvc))
	}
```

「被使用」的判定在 `podUsesPVCForDeletion` 里，只有两个条件同时成立才算：

1. `pod.Spec.NodeName != ""`，也就是 Pod 已经调度；注释说明了原因，kubelet 只处理调度过的 Pod，没调度的 Pod 引用 PVC 不构成「正在用」；
2. `pod.Spec.Volumes` 里有 `persistentVolumeClaim.claimName` 等于这个 PVC 名，或者它是由这个 Pod 生成的 ephemeral 卷并且 Pod 还没被强删。

第二条对 `pg-0` 不成立，因为它的 volume 来自 `volumeClaimTemplates`，走的是普通 PVC 引用，不是 `ephemeral`。`podIsShutDown` 的判断（`DeletionTimestamp` 非空且 `DeletionGracePeriodSeconds == 0`）只影响 ephemeral 分支。

所以删 `data-pg-0` 时，如果 `pg-0` 还在 `Running`，PVC 会停在 `Terminating`，日志里是一句 `Keeping PVC because it is being used`。这条日志的级别是 V(2)，默认的 `-v=2` 刚好能看到；把 controller-manager 的日志级别调到 1 以下就看不到它了，那时只能靠 `finalizers` 字段判断。把 StatefulSet 删掉、Pod 真正消失之后，下一次同步就放行。这一段的判断顺序，也是第七节「卡在 Terminating」表格里第一行的依据。

## 五、PV：Released、两个 finalizer 与一次 DeleteVolume

### 5.1 谁把 PV 改成 Released

PVC 一旦真正消失，PV 控制器下一次同步就会发现 `claimRef` 指向的对象已经不在了。判断依据是 PV 上存的 `claimRef.uid` 与 apiserver 里 PVC 的 `metadata.uid` 是否一致，所以同名重建的 PVC 不会被误认成原来那个：

```go {linenos=inline}
// pkg/controller/volume/persistentvolume/pv_controller.go
		if claim == nil {
			// Do not overwrite previous Failed state - let the user see that
			// something went wrong, while we still re-try to reclaim the
			// volume.
			if volume.Status.Phase != v1.VolumeReleased && volume.Status.Phase != v1.VolumeFailed {
				logger.V(2).Info("Volume is released and reclaim policy will be executed", "volumeName", volume.Name, "reclaimPolicy", volume.Spec.PersistentVolumeReclaimPolicy)
				if volume, err = ctrl.updateVolumePhase(ctx, volume, v1.VolumeReleased, ""); err != nil {
					return err
				}
			}
			if err = ctrl.reclaimVolume(ctx, volume); err != nil {
				return err
			}
		// ...
```

`reclaimVolume` 按策略分三路，CSI 卷只会走其中两路：

1. `Retain` 什么都不做，打印 `ReclaimVolume: policy is Retain, nothing to do`，PV 停在 `Released`，数据留在后端；
2. `Delete` 把删除任务排进 `scheduleOperation`，名字是 `delete-<pv 名>[<pv uid>]`，随后进 `deleteVolumeOperation`；
3. `Recycle` 走 `recycleVolumeOperation`，这条路径 CSI 卷用不到。

`deleteVolumeOperation` 里最关键的一步是把活交给谁。`findDeletablePlugin` 对 `spec.csi != nil` 的卷直接返回 `nil, nil`，然后记一条 `External deleter for volume requested, ignoring`：in-tree 的 PV 控制器到此为止，真正的删除由 external-provisioner 完成。

### 5.2 pv-protection 只看 phase

PV 上也有准入加的保护 finalizer `kubernetes.io/pv-protection`，它的判断比 PVC 那边简单得多：`isBeingUsed` 只返回 `pv.Status.Phase == v1.VolumeBound`。也就是说 PV 只要还是 `Bound`，删除请求就会被挡住；进到 `Released` 之后，`processPV` 调 `removeFinalizer` 放行。`pkg/controller/volume/pvprotection/pv_protection_controller.go` 里对应的一句日志是 `Keeping PV because it is being used`。

`Bound → Released` 只在「claim 真的没了」时发生，所以删 PVC 的顺序是：PVC 先能被删掉，PV 才会进入 `Released`，pv-protection 才会放手。

这也意味着先删 PV 是无意义的：PV 上有 `deletionTimestamp` 之后，PV 控制器不会再改它的 `phase`，`SplitVolumeFromClaim` 也不会把 PVC 的 `volumeName` 清掉。两个对象会一起停在 `Terminating`，直到 PVC 先消失。

### 5.3 external-provisioner 的 finalizer

external-provisioner 用的库是 `sigs.k8s.io/sig-storage-lib-external-provisioner`，它定义了第二个 finalizer：`external-provisioner.volume.kubernetes.io/finalizer`，常量名是 `finalizerPV`。

`handleProtectionFinalizer` 在 PV 处于 `Bound`、策略是 `Delete`、且还没有 `deletionTimestamp` 时把它加上；策略改成 `Retain` 或 `Recycle` 时摘掉。加它的意义在于：PV 对象被人 `kubectl delete` 之后，库还有机会在被回收之前调一次 `DeleteVolume`。

真正决定「要不要删」的是 `shouldDelete`：

```go {linenos=inline}
// vendor/sigs.k8s.io/sig-storage-lib-external-provisioner/v13/controller/controller.go
func (ctrl *ProvisionController) shouldDelete(ctx context.Context, volume *v1.PersistentVolume) bool {
	// ...
	if ctrl.addFinalizer {
		if !ctrl.checkFinalizer(volume, finalizerPV) && volume.ObjectMeta.DeletionTimestamp != nil {
			// The finalizer was removed, i.e. the volume has been already deleted.
			logger.V(5).Info("shouldDelete is false: finalizer already removed from volume", "PV", volume.Name)
			return false
		}
	}
	if volume.Status.Phase != v1.VolumeReleased {
		logger.V(5).Info("shouldDelete is false: PersistentVolumePhase is not Released", "PV", volume.Name)
		return false
	}
	if volume.Spec.PersistentVolumeReclaimPolicy != v1.PersistentVolumeReclaimDelete {
		logger.V(5).Info("shouldDelete is false: volume does not have Delete reclaim policy", "PV", volume.Name)
		return false
	}
	return true
}
```

三个条件按顺序判断（第 4–18 行）：finalizer 还在、`phase == Released`、策略是 `Delete`。任何一条不满足都会留下一条 `shouldDelete is false: ...` 的 V(5) 日志，这条日志是判断「PV 为什么没被删」最快的一手材料。

`AddFinalizer(true)` 由 `cmd/csi-provisioner/csi-provisioner.go` 传给库，库里的默认值是 `false`，所以用自建镜像或自己写控制器时，这个 finalizer 可能根本不存在。

### 5.4 删除前还要确认没有 VolumeAttachment

`shouldDelete` 通过之后，`deleteVolumeOperation` 调 `csiProvisioner.Delete`。这里有一道与 detach 对接的检查：

```go {linenos=inline}
// pkg/controller/controller.go
	volumeId := p.volumeHandleToId(volume.Spec.CSI.VolumeHandle)
	// ...
	err = p.handleSecretsForDeletion(ctx, volume, &req, migratedVolume)
	if err != nil {
		return err
	}
	deleteCtx, cancel := context.WithTimeout(deleteCtx, p.timeout)
	defer cancel()

	if err := p.canDeleteVolume(volume); err != nil {
		return err
	}

	_, err = p.csiClient.DeleteVolume(deleteCtx, &req)
	return err
}

func (p *csiProvisioner) canDeleteVolume(volume *v1.PersistentVolume) error {
	if p.vaLister == nil {
		// Nothing to check.
		return nil
	}
	vaList, err := p.vaLister.List(labels.Everything())
	if err != nil {
		return fmt.Errorf("failed to list volumeattachments: %v", err)
	}
	for _, va := range vaList {
		if va.Spec.Source.PersistentVolumeName != nil && *va.Spec.Source.PersistentVolumeName == volume.Name {
			return &controller.VolumeInUseError{
				Reason: fmt.Sprintf("persistentvolume %s is still attached to node %s, waiting for detach", volume.Name, va.Spec.NodeName),
			}
		}
	}
	return nil
}
```

`VolumeInUseError` 在库里被单独处理：不算失败，只发一条 Normal 事件 `VolumeDelete`，然后把 PV 放回队列。所以看到 PV 反复出现 `VolumeDelete` 事件、内容以 `persistentvolume ... is still attached to node ...` 结尾，说明 detach 还没完成，问题在第三节而不是这里。

`handleSecretsForDeletion` 取 secret 的优先级是：先看 PV 上删除用的 secret 注解，没有再回退到 StorageClass 的 `csi.storage.k8s.io/*-secret-*` 参数；两边都取不到时只记一条 warning 继续删。**所以删卷失败后再去补 secret 往往来不及，secret 必须在创建时就配对**。

`p.vaLister` 什么时候为 `nil`，由启动参数决定。`cmd/csi-provisioner/csi-provisioner.go` 里判断驱动有没有 `PUBLISH_UNPUBLISH_VOLUME`：有就打印 `CSI driver supports PUBLISH_UNPUBLISH_VOLUME, watching VolumeAttachments` 并创建 lister，没有就打印 `... does not support..., not watching VolumeAttachments`，跳过这项检查。nfs 属于后者，所以它的删除从来不检查 `VolumeAttachment`。

## 六、驱动侧：DeleteVolume 两份实现

### 6.1 hostpath：删目录、删 state.json

到这一层，PV 已经是 `Released`，没有挂载、没有 VA，驱动可以安全地删后端数据。hostpath 的 `DeleteVolume` 先做两个校验，再删目录：

```go {linenos=inline}
// pkg/hostpath/controllerserver.go
func (hp *hostPath) DeleteVolume(ctx context.Context, req *csi.DeleteVolumeRequest) (*csi.DeleteVolumeResponse, error) {
	// ...
	hp.mutex.Lock()
	defer hp.mutex.Unlock()

	volId := req.GetVolumeId()
	vol, err := hp.state.GetVolumeByID(volId)
	if err != nil {
		// Volume not found: might have already deleted
		return &csi.DeleteVolumeResponse{}, nil
	}

	if vol.Attached || !vol.Published.Empty() || !vol.Staged.Empty() {
		msg := fmt.Sprintf("Volume '%s' is still used (attached: %v, staged: %v, published: %v) by '%s' node",
			vol.VolID, vol.Attached, vol.Staged, vol.Published, vol.NodeID)
		if hp.config.CheckVolumeLifecycle {
			return nil, status.Error(codes.Internal, msg)
		}
		klog.Warning(msg)
	}
	if err := hp.deleteVolume(volId); err != nil {
		return nil, fmt.Errorf("failed to delete volume %v: %w", volId, err)
	}
	return &csi.DeleteVolumeResponse{}, nil
}
```

1. 第 9–13 行是幂等的基础：卷 ID 不在 `state.json` 里，说明已经删过，返回成功而不是 `NotFound`。CSI 规范要求 `DeleteVolume` 对不存在的卷返回成功，sanity 测试会专门验这一条；
2. 第 14–21 行是生命周期检查。`--check-volume-lifecycle` 默认关闭，所以默认行为是**打一条 Warning 继续删**，而不是报错；注释里给了原因，kubelet 的 unmount 与驱动状态机的顺序在特定情况下会冲突（kubernetes#101911）；
3. 第 22 行调 `deleteVolume`：块设备先 `DetachFileDevice` 摘 loop 设备，然后 `os.RemoveAll` 数据目录、从 `state.json` 删掉这条记录，最后清掉健康检查留下的标记文件。

`--check-volume-lifecycle` 这个开关的存在本身说明了一件事：Kubernetes 与驱动对「什么时候可以删」的理解可能不一致，kubernetes#101911 记录的就是这个顺序冲突。打开它可以把冲突变成显式错误，代价是某些正常删除也会失败，所以默认关闭。

顺序是「删数据、删记录、删标记」，前两步之间没有事务。如果驱动在 `os.RemoveAll` 之后、写回 `state.json` 之前崩溃，重启后这个卷还留在记录里，但目录已经没了，下一次 `DeleteVolume` 会因为 `os.RemoveAll` 对不存在的路径不报错而正常收尾。

### 6.2 nfs：onDelete 三个取值

nfs 没有「卷」这个实体，只有共享目录下的一个子目录，所以它的删除策略比 hostpath 多一层选择：

```go {linenos=inline}
// pkg/nfs/controllerserver.go
	if nfsVol.onDelete == "" {
		nfsVol.onDelete = cs.Driver.defaultOnDeletePolicy
	}
	// ...
	if !strings.EqualFold(nfsVol.onDelete, retain) {
		// check whether volumeID is in the cache
		cache, err := cs.Driver.volDeletionCache.Get(volumeID, CacheReadTypeDefault)
		if err != nil {
			return nil, status.Errorf(codes.Internal, "%v", err)
		}
		if cache != nil {
			klog.V(2).Infof("DeleteVolume: volume %s is already deleted", volumeID)
			return &csi.DeleteVolumeResponse{}, nil
		}
		// mount nfs base share so we can delete the subdirectory
		// ...
		if strings.EqualFold(nfsVol.onDelete, archive) {
			archivedInternalVolumePath := filepath.Join(internalMountPath, "archived-"+nfsVol.subDir)
			// ...
			if err = os.Rename(internalVolumePath, archivedInternalVolumePath); err != nil {
				return nil, status.Errorf(codes.Internal, "archive subdirectory(%s, %s) failed with %v", internalVolumePath, archivedInternalVolumePath, err)
			}
		} else {
			if err = os.RemoveAll(internalVolumePath); err != nil {
				return nil, status.Errorf(codes.Internal, "delete subdirectory(%s) failed with %v", internalVolumePath, err)
			}
			// ...
			if err = removeEmptyDirs(internalMountPath, parentDir); err != nil {
				return nil, status.Errorf(codes.Internal, "failed to remove empty directories: %v", err)
			}
		}
	} else {
		klog.V(2).Infof("DeleteVolume: volume(%s) is set to retain, not deleting/archiving subdirectory", volumeID)
	}
	cs.Driver.volDeletionCache.Set(volumeID, "")
	// ...
```

`onDelete` 从哪来，有三层来源，优先级从高到低：

1. Volume ID 的第 5 段。`getVolumeIDFromNfsVol` 只在策略是 `retain` 或 `archive` 时给它赋值，默认的 `delete` 留空；空段仍然占位，所以 ID 末尾会多一个 `#`（[csi 16](/posts/csi-driver-nfs-source/) 1.2 节有完整例子）。
2. StorageClass 参数 `ondelete`，合法值是 `""`、`delete`、`retain`、`archive`（`supportedOnDeleteValues`），其他值在 `CreateVolume` 阶段就被 `codes.InvalidArgument` 拒绝；
3. sidecar 的 `--default-ondelete-policy`，默认空字符串，等价于 `delete`。

三种取值的行为差别只在第 18–32 行：

1. `delete`：`os.RemoveAll` 删掉子目录，再向上清理空目录；
2. `archive`：`os.Rename` 把子目录改名成 `archived-<subdir>`，数据保留在同一个 NFS 共享里，方便事后取回；
3. `retain`：整段跳过，只把卷 ID 记进 `volDeletionCache`，`DeleteVolume` 返回成功但数据原封不动。

`volDeletionCache` 是幂等的关键。它缓存「这个 volume ID 已经删过」，所以重试不会再删一遍。`retain` 分支连缓存检查都跳过了（第 6 行），它靠的是「什么都不做」本身幂等。

### 6.3 两份实现的差别

| 维度 | hostpath | nfs |
| --- | --- | --- |
| 卷的实体 | `/csi-data-dir/<volumeID>` 目录 + `state.json` 记录 | NFS 共享根目录下的子目录 |
| 幂等依据 | 卷 ID 不在 `state.json` 里就返回成功 | `volDeletionCache` 命中就返回成功 |
| 删前检查 | `Attached`/`Staged`/`Published`，默认只告警 | 无，`onDelete` 控制删不删 |
| 数据可否保留 | 不能，`reclaimPolicy: Retain` 只能靠 PV 不删 | 可以，`onDelete: retain` 或 `archive` |
| 需要 detach | 视 `--enable-attach` 而定 | 不需要，没有 `VolumeAttachment` |
| 错误码 | 目录删除失败返回普通 error，sidecar 记 `VolumeFailedDelete` | 子目录操作失败返回 `codes.Internal` |

第三行值得展开：`reclaimPolicy: Retain` 对两份驱动的效果完全不同。hostpath 上它只保证 PV 对象不被删、`DeleteVolume` 不被调用；一旦有人手动删了 PV 并调用 `DeleteVolume`，目录照样没了。nfs 上还有第二层保险，`ondelete: retain` 写在 StorageClass 里，即使 `DeleteVolume` 被调用也不会碰数据。

这层保险的位置很关键：`reclaimPolicy` 是 PV 的字段，属于集群层面的「删不删对象」；`ondelete` 是 StorageClass 的 `parameters`，属于驱动层面的「删不删数据」。想要数据留下，两个都要设对——只设前者，PV 一旦被手工删除，后端照样会被清理。

## 七、走查与卡住的原因

### 7.1 data-pg-0 从删除到消失

把前面几节按时间顺序走一遍，每一步都能对上具体的字段变化：

| 时刻 | 谁 | 做了什么 | 对象变化 |
| --- | --- | --- | --- |
| T+0s | apiserver | 收到 `delete pod pg-0` | Pod 带 `deletionTimestamp` |
| T+1s | kubelet | `SyncTerminatedPod` 调 `WaitForUnmount` | ASW 里 `data-pg-0` 开始 unmount |
| T+2s | kubelet | `NodeUnpublishVolume` + `NodeUnstageVolume` | hostpath 的 `Published`、`Staged` 清空 |
| T+3s | kubelet | 下一次状态上报 | `node.status.volumesInUse` 去掉该卷 |
| T+4s | Pod 对象 | 状态管理器确认卷路径已清 | Pod 从 apiserver 消失 |
| T+5s | StatefulSet | 发现副本数不足，创建新 Pod | 新 `pg-0`，同一 PVC |
| T+30s | kubelet | 新 Pod 调度回 node-1，重新挂载 | `Published`、`Staged` 又有值 |

这张表里有一步容易被忽略：`node.status.volumesInUse` 的更新不是即时的，它发生在 kubelet 下一次状态上报时。上报频率由 kubelet 的 `nodeStatusUpdateFrequency` 控制，默认 10 秒，所以从「挂载拆完」到「控制面开始 detach」通常有几秒的空白，这段时间里 `VolumeAttachment` 看起来毫无动静是正常的。

只删 Pod 时，这条链往往会停在「重新挂载」：AD 控制器的 detach 计时器还没走完，desiredStateOfWorld 里又出现了新的消费者，`MountedByNode` 重新变真，detach 被取消。要看到完整的 detach，得让期望状态彻底消失，也就是删 StatefulSet 或缩容到 0。

删掉 `pg` 之后，PVC 和 PV 的链条才开始走：

| 时刻 | 谁 | 做了什么 | 对象变化 |
| --- | --- | --- | --- |
| T+0s | 用户 | `kubectl delete statefulset pg` | Pod 逐个终结 |
| T+20s | AD 控制器 | `MountedByNode=false`，删 `VolumeAttachment` | VA 带 `deletionTimestamp` |
| T+21s | external-attacher | `ControllerUnpublishVolume`，`markAsDetached` | VA 消失 |
| T+22s | pv-protection | PV 上还没有 `deletionTimestamp`，不动作 | PV 仍是 `Bound`，PVC 还在 |
| T+60s | 用户 | `kubectl delete pvc data-pg-0` | PVC 带 `deletionTimestamp` |
| T+61s | pvc-protection | 没有 Pod 引用，摘 finalizer | PVC 消失 |
| T+62s | PV 控制器 | `claimRef` 查不到，`updateVolumePhase` | PV 变 `Released` |
| T+63s | pv-protection | `phase != Bound` | 摘 `kubernetes.io/pv-protection` |
| T+64s | external-provisioner | `shouldDelete` 为真，`canDeleteVolume` 通过 | 调 `DeleteVolume` |
| T+65s | hostpath 驱动 | 删目录、删 `state.json` 记录 | 后端目录消失 |
| T+66s | external-provisioner | 删 PV 对象，摘自己的 finalizer | PV 消失 |

### 7.2 卡在 Terminating 的六种情况

同样的现象可能卡在不同的 finalizer 上，先看 `kubectl get <对象> -o yaml` 里的 `finalizers` 和 `metadata.deletionTimestamp`：

| 现象 | 卡在哪个 finalizer | 谁应该移除它 | 常见原因 |
| --- | --- | --- | --- |
| PVC `Terminating` | `kubernetes.io/pvc-protection` | pvc-protection 控制器 | 还有已调度的 Pod 引用它 |
| PV `Terminating` | `kubernetes.io/pv-protection` | pv-protection 控制器 | `phase` 还是 `Bound`，PVC 没删掉 |
| PV `Terminating` | `external-provisioner.volume.kubernetes.io/finalizer` | external-provisioner | `DeleteVolume` 失败，或 VA 还在 |
| PV 不消失、事件 `VolumeDelete` | 同上 | external-provisioner | `canDeleteVolume` 返回 `VolumeInUseError` |
| Pod `Terminating` | 不是 finalizer | kubelet | `WaitForUnmount` 超时，挂载没拆掉 |
| `VolumeAttachment` 不消失 | `external-attacher/hostpath-csi-k8s-io` | external-attacher | `ControllerUnpublishVolume` 失败，`status.detachError` 有记录 |

第二行和第三行的区别值得记住：pv-protection 只看 `phase`，provisioner 的 finalizer 看的是后端存储是否删成功。两个 finalizer 可能同时存在，删 PV 时会先摘 pv-protection（因为它在准入时就加上了），然后 provisioner 才有机会调 `DeleteVolume`。

表里前三行都可以用 `kubectl get <对象> -o jsonpath='{.metadata.finalizers}'` 一秒确认；第六行要先看 `VolumeAttachment` 的 `finalizers`，再看 `status.detachError`。**如果 `finalizers` 为空而对象还在，问题不在 finalizer 上**，直接去看对应组件的日志。

第五行是唯一一个「不是 finalizer 的卡住」：Pod 删除不需要等 finalizer，但如果 `SyncTerminatedPod` 返回错误，pod worker 会带着退避重试，Pod 就一直留在 `Terminating`。这时 `kubectl describe pod` 上的 `FailedMount` 事件不会出现（kubelet 只在挂载失败时发它），线索在 kubelet 日志的 `Pod termination unmounted volumes` 有没有打印出来。

## 结语

`pg` 的一次完整删除，实际是四道检查依次放行，每一道都对应一个可以被观察到的字段：

1. kubelet 拆两级挂载，用 `WaitForUnmount` 和 `podVolumesExist` 两道等待确认路径真的空了；
2. AD 控制器等 `volumesInUse` 与 `MountedByNode` 同步后删 `VolumeAttachment`，attacher 再调 `ControllerUnpublishVolume` 并摘掉自己的 finalizer；
3. StatefulSet 的保留策略决定 PVC 的 owner，pvc-protection 决定 PVC 什么时候能删，pv-protection 决定 PV 什么时候能删；
4. external-provisioner 在 `Released` 与 `Delete` 策略下调用 `DeleteVolume`，hostpath 删目录、nfs 按 `onDelete` 决定删还是留。

每一环都有对应的现象和消息，而且都指向一个具体的组件：`volume is still in use by node`、`Keeping PVC because it is being used`、`shouldDelete is false: ...`、`persistentvolume ... is still attached to node ...`。这些消息在第 12 篇里是结论，下一篇把它们当作起点：[csi 13](/posts/csi-13-troubleshooting/) 从现象倒推，先看哪个对象、再看哪个组件的日志、最后落到源码里哪个分支产生了这条消息。
