---
title: 'csi 07 kubelet 的 VolumeManager：期望状态与实际状态'
date: 2026-11-29T01:10:00+08:00
draft: false
tags: ["kubernetes", "csi", "存储", "kubelet", "VolumeManager", "挂载"]
categories: ["存储"]
series: ["csi"]
author: "LinPr"
description: "pg-0 在 node-1 上一直 ContainerCreating 的那段时间，kubelet 的 VolumeManager 在做什么。本篇按源码拆解 desiredStateOfWorld 与 actualStateOfWorld 的填充与比对、reconciler 的三条分支、VerifyControllerAttachedVolume 等的是哪个 node 字段、operationexecutor 的互斥与退避，以及 FailedMount 事件的两个来源。"
---

[csi 06](/posts/csi-06-binding-and-attach/) 结束时，apiserver 里该有的记录都齐了：`data-pg-0` 是 `Bound`，`pg-0` 的 `spec.nodeName` 是 `node-1`，VolumeAttachment 的 `status.attached` 是 true，`node-1` 的 `status.volumesAttached` 里有这块卷。但 `kubectl -n demo get pod` 仍然是 `ContainerCreating`。

从 kubelet 这一侧看，这几秒里它只在重复一件事：把「Pod 需要的卷」和「节点上已经就绪的卷」对一遍，不齐就等。日志里能看到这个过程：

```text
$ kubectl -n demo describe pod pg-0 | sed -n '/Events:/,$p'
Events:
  Type     Reason       Age   From     Message
  ----     ------       ----  ----     -------
  Normal   Scheduled    8s    default-scheduler  Successfully assigned demo/pg-0 to node-1
  Normal   Pulling      2s    kubelet            Pulling image "postgres:16"
  Warning  FailedMount  1s    kubelet            MountVolume.WaitForAttach failed for volume "pvc-7c1e2b3a-5d4f-4e8a-9b6c-2f1d0e9a8b7c" : volume 2b8f6f4e-9d3c-11f0-9a1e-3a7c5d2e1b40 is not attached for volume attachment csi-ae1415a6155f896a137ce7068559d6cd73159eb8917f7b80a6827a9ce9771530
```

这条 `FailedMount` 不是驱动返回的，而是 kubelet 自己读 VolumeAttachment 时产生的：`status.attached` 还没被 external-attacher 写上去，`WaitForAttach` 就先失败了。它说明 `pg-0` 已经落到 `node-1`、kubelet 已经开始挂载，只是附着的结果还没同步到它这一侧。本篇讲 kubelet 内部怎么把 `nodeName`、`volumesInUse`、`volumesAttached` 这些记录变成一次挂载，两级挂载本身的细节留给 [csi 08](/posts/csi-08-stage-and-publish/)。

{{< figure src="/images/posts/csi/07-volume-manager.svg" link="/images/posts/csi/07-volume-manager.svg" caption="kubelet 的 VolumeManager：populator 填 desiredStateOfWorld，reconciler 比对 actualStateOfWorld 后派发 mount 操作，操作完成后回写 actualStateOfWorld（点击查看大图）" >}}

## 一、SyncPod 里的两分零三秒

kubelet 对每个 Pod 有一个 `SyncPod` 循环。卷的处理被放在很靠前的位置：容器还没开始创建，先等卷。`pkg/kubelet/kubelet.go` 里这几行就是入口：

```go {linenos=inline}
// pkg/kubelet/kubelet.go
	// Wait for volumes to attach/mount
	if err := kl.volumeManager.WaitForAttachAndMount(ctx, pod); err != nil {
		var volumeAttachLimitErr *volumemanager.VolumeAttachLimitExceededError
		if errors.As(err, &volumeAttachLimitErr) {
			kl.rejectPod(ctx, pod, volumemanager.VolumeAttachmentLimitExceededReason, volumeAttachLimitErr.Error())
			recordAdmissionRejection(volumemanager.VolumeAttachmentLimitExceededReason)
			return true, nil, nil
		}
		if !wait.Interrupted(err) {
			kl.recorder.WithLogger(logger).Eventf(pod, v1.EventTypeWarning, events.FailedMountVolume, "Unable to attach or mount volumes: %v", err)
			logger.Error(err, "Unable to attach or mount volumes for pod; skipping pod", "pod", klog.KObj(pod))
		}
		return false, nil, err
	}
```

1. 卷管理器的错误分两类处理：`VolumeAttachLimitExceededError` 直接把 Pod 拒绝掉（第 4–9 行），这是节点挂载数到上限的情况；
2. 其余错误先看 `wait.Interrupted`（第 10 行），这个函数只在错误是 `errWaitTimeout`、`context.Canceled`、`context.DeadlineExceeded` 时返回 true；
3. 超时错误不发事件（第 10–13 行只在非超时分支里发 `FailedMount`），因为超时是预期内的，kubelet 会在下一轮 `SyncPod` 重试；
4. 无论如何都返回错误，容器这轮不会被创建（第 14 行）。

第 3 点是排查时最容易误判的地方：**`ContainerCreating` 卡住而事件里只有一两条 `FailedMount`，说明大多数重试都超时返回、被静默了；想看那部分原因得看 kubelet 日志里的 `Unable to attach or mount volumes for pod`。**

### 1.1 WaitForAttachAndMount 在等什么

`WaitForAttachAndMount` 本身很短：算出这个 Pod 期望的卷列表，然后每 300ms 查一次，最多等 2 分 3 秒。三个数值都在 `pkg/kubelet/volumemanager/volume_manager.go` 顶部：`podAttachAndMountTimeout` 是 `2*time.Minute + 3*time.Second`，`podAttachAndMountRetryInterval` 是 `300 * time.Millisecond`，给 `MountDevice` 用的 `waitForAttachTimeout` 是 10 分钟。

等待条件由 `verifyVolumesMountedFunc` 给出：对每个期望的卷，`getUnmountedVolumes` 里找不到「已挂载」就直接返回 false。超时后它会拼一条汇总消息：

```text
unmounted volumes=[data], unattached volumes=[], failed to process volumes=[]: timed out waiting for the condition
```

先交代两个缩写：DSW（desiredStateOfWorld）记「应该挂上哪些卷」，ASW（actualStateOfWorld）记「已经挂上了哪些」，1.2 节会把两张表展开。三个括号分别对应这两张表里的三个集合：

1. `unmounted volumes`：DSW 里有这条卷，但 ASW 里当前 Pod 不是 `VolumeMounted`；
2. `unattached volumes`：`getUnattachedVolumes` 筛出的、`PluginIsAttachable` 为真但 ASW 里根本没有的卷；
3. `failed to process volumes`：在 DSW 里也找不到，通常是 `createVolumeSpec` 报过错。

第 3 个括号为空，说明问题出在挂载阶段而不是状态同步——有 DSW 记录、也没停在附着，就是 `NodeStage`/`NodePublish` 没成功。

### 1.2 DSW 与 ASW 是什么

VolumeManager 里没有「卷现在处于什么状态」这样的单一变量，只有两份表：

| 数据结构 | 里面有什么 | 谁写 | 谁读 |
| --- | --- | --- | --- |
| desiredStateOfWorld（DSW） | `volumesToMount[volumeName]`，每个卷带 `podsToMount[podName]`、`pluginIsAttachable`、`pluginIsDeviceMountable`、`reportedInUse` | `desiredStateOfWorldPopulator` 的 `AddPodToVolume` | reconciler、节点状态上报 |
| actualStateOfWorld（ASW） | `attachedVolumes[volumeName]`，每个卷带 `devicePath`、`deviceMountState`、`mountedPods[podName].volumeMountStateForPod` | operationexecutor 完成操作后回写 | reconciler、`WaitForAttachAndMount` |

DSW 是「应该有的样子」，ASW 是「已经做到的样子」。reconciler 每 100ms 比一次，差什么补什么。这套设计的好处是 kubelet 重启后 ASW 可以是空的，只要能把 DSW 重新填出来、把磁盘上的挂载重建进 ASW，就不需要保存状态。

ASW 里两个状态字段各有取值，`pkg/volume/util/operationexecutor/operation_executor.go` 里定义：

| 字段 | 取值 | 含义 |
| --- | --- | --- |
| `deviceMountState` | `DeviceNotMounted` | 还没做 staging |
|  | `DeviceGloballyMounted` | staging 已成功（驱动支持 NodeStage 时） |
|  | `DeviceMountUncertain` | 可能成功了，也可能没有 |
| `volumeMountStateForPod` | `VolumeNotMounted` | 还没挂到这个 Pod |
|  | `VolumeMounted` | 已经挂上 |
|  | `VolumeMountUncertain` | 可能挂上了，也可能没有 |

`PodExistsInVolume` 只把 `VolumeMounted` 当作成功：`VolumeMountUncertain` 会返回 false 让 reconciler 重来，`VolumeNotMounted` 也是 false。这解释了 `WaitForAttachAndMount` 为什么能被 `UncertainProgressError` 拖住——挂载本身可能已经成功，但 kubelet 不敢认，于是一直等到超时。`MarkVolumeAsUncertain` 与 `MarkVolumeAsMounted` 的差别就在这里：前者只改状态，后者还会把 `Mounter` 存进 ASW，供后续卸载时调用 `TearDown`。

本例在 t4 时刻的两份表大致是：

```text
DSW.volumesToMount["kubernetes.io/csi/hostpath.csi.k8s.io^2b8f6f4e-..."]
  podsToMount:        {"a3f6d2c8-...": {outerVolumeSpecNames: ["data"]}}
  pluginIsAttachable: true
  reportedInUse:      false

ASW.attachedVolumes["kubernetes.io/csi/hostpath.csi.k8s.io^2b8f6f4e-..."]
  devicePath:       ""
  deviceMountState: DeviceNotMounted
  mountedPods:      {}
```

`reportedInUse: false` 是下一步的关键：它要等 `node.status.volumesInUse` 里出现这个卷名才会变成 true。

## 二、谁往 DSW 里放东西

DSW 由 `desiredStateOfWorldPopulator`（下称 DSWP）填充。它在 VolumeManager 启动时作为独立 goroutine 跑起来，循环间隔也是 100ms：

```go {linenos=inline}
// pkg/kubelet/volumemanager/populator/desired_state_of_world_populator.go
func (dswp *desiredStateOfWorldPopulator) populatorLoop(ctx context.Context) {
	logger := klog.FromContext(ctx)
	dswp.findAndAddNewPods(ctx)
	dswp.findAndRemoveDeletedPods(logger)
}

// Iterate through all pods and add to desired state of world if they don't
// exist but should
func (dswp *desiredStateOfWorldPopulator) findAndAddNewPods(ctx context.Context) {
	for _, pod := range dswp.podManager.GetPods() {
		// Keep consistency of adding pod during reconstruction
		if dswp.hasAddedPods && dswp.podStateProvider.ShouldPodContainersBeTerminating(pod.UID) {
			// Do not (re)add volumes for pods that can't also be starting containers
			continue
		}

		if !dswp.hasAddedPods && dswp.podStateProvider.ShouldPodRuntimeBeRemoved(pod.UID) {
			// When kubelet restarts, we need to add pods to dsw if there is a possibility
			// that the container may still be running
			continue
		}

		dswp.processPodVolumes(ctx, pod)
	}
}
```

`podManager.GetPods()` 返回的是「分配给本节点的 Pod」，这个集合由 kubelet 的 ListWatch 维护，字段选择器是 `spec.nodeName=<本节点>`，所以 DSWP 不需要自己筛节点。两个 `continue` 是为了 kubelet 重启后的过渡期：容器正在终止的 Pod 不再加卷，可能还在运行的 Pod 不能漏掉。

DSWP 还负责「重新处理」。`WaitForAttachAndMount` 一开始就调用 `ReprocessPod(uniquePodName)`，它转调 `markPodProcessingFailed`：把 `processedPods` 里该 Pod 的标记置回 false，并把 `reprocessSeq` 加一。下一轮 `processPodVolumes` 读到 false，会重新走一遍 `AddPodToVolume`。重新加卷时会调 `actualStateOfWorld.MarkRemountRequired`，让 reconciler 对那些 `RequiresRemount` 的卷（Downward API 之类）再 `SetUp` 一次。**CSI 卷的 `RequiresRemount` 是 false，所以重复处理对它们只起到「重新确认一次」的作用，不会产生额外挂载。**

### 2.1 processPodVolumes 的两道前置检查

真正加卷的是 `processPodVolumes` 里的 `addVolumeToDesiredState` 闭包。它自己只做四件事，「这一卷能不能进 DSW」由它调用的两个函数决定：`createVolumeSpec` 检查 PVC 的状态，`getPVSpec` 检查 PV 是否仍指向这个 PVC。也就是标题说的两道前置检查：

```go {linenos=inline}
// pkg/kubelet/volumemanager/populator/desired_state_of_world_populator.go
			dswp.createVolumeSpec(ctx, podVolume, pod, volMounts, volDevices)
		if err != nil {
			logger.Error(err, "Error processing volume", "pod", klog.KObj(pod), "volumeName", podVolume.Name)
			dswp.desiredStateOfWorld.AddErrorToPod(uniquePodName, err.Error())
			allVolumesAdded = false
			return
		}

		// Add volume to desired state of world
		uniqueVolumeName, err := dswp.desiredStateOfWorld.AddPodToVolume(
			logger, uniquePodName, pod, volumeSpec, podVolume.Name, volumeGIDValue, seLinuxCtxs)
		if err != nil {
			logger.Error(err, "Failed to add volume to desiredStateOfWorld", "pod", klog.KObj(pod), "volumeName", podVolume.Name, "volumeSpecName", volumeSpec.Name())
			dswp.desiredStateOfWorld.AddErrorToPod(uniquePodName, err.Error())
			allVolumesAdded = false
			return
		}

		logger.V(4).Info("Added volume to desired state", "pod", klog.KObj(pod), "volumeName", podVolume.Name, "volumeSpecName", volumeSpec.Name())
		dswp.checkVolumeFSResize(logger, pod, podVolume, pvc, volumeSpec, uniqueVolumeName)
	}
```

这个闭包对每个卷做四件事：

1. `createVolumeSpec` 把 Pod 里的 `volume` 引用解析成 PV/PVC 对应的 `volume.Spec`（第 2 行）；
2. 失败时把错误记进 DSW 的 per-Pod 错误表（第 4–7 行），`WaitForAttachAndMount` 的 `PopPodErrors` 会把它取出来直接返回；
3. 成功则 `AddPodToVolume` 写进 DSW（第 11–12 行）；
4. 最后检查这个卷是否需要扩容（第 21 行），那是 `10` 篇的内容。

`createVolumeSpec` 里对 PVC 的检查决定了「PVC 还没绑定」时 kubelet 报什么：

```go {linenos=inline}
// pkg/kubelet/volumemanager/populator/desired_state_of_world_populator.go
	if pvc.ObjectMeta.DeletionTimestamp != nil && !slices.Contains(pvc.Finalizers, util.PVCProtectionFinalizer) {
		return nil, errors.New("PVC is being deleted")
	}

	if pvc.Status.Phase != v1.ClaimBound {
		return nil, errors.New("PVC is not bound")
	}
	if pvc.Spec.VolumeName == "" {
		return nil, errors.New("PVC has empty pvc.Spec.VolumeName")
	}

	return pvc, nil
```

三条错误对应三种 PVC 状态：

1. `PVC is being deleted`：PVC 正在删除且已经没有 `kubernetes.io/pvc-protection` finalizer（第 2–4 行）；
2. `PVC is not bound`（第 6–8 行）；
3. `PVC has empty pvc.Spec.VolumeName`（第 9–11 行）。

**这三句话在 kubelet 日志里出现，说明卡点不在挂载，而在 PVC 或 PV 还没就绪**——`03` 到 `06` 篇的任何一步没完成，kubelet 都会停在 `createVolumeSpec`，连 DSW 都进不去。紧接着的 `getPVSpec` 还会校验 `pv.Spec.ClaimRef.UID` 等于 PVC 的 UID，防止 PVC 被删掉重建后 kubelet 拿旧 PV 去挂。

`getPVSpec` 的失败也会走同一条路：它先 Get PV，再比对 `pv.Spec.ClaimRef.UID` 与 PVC 的 UID，不一致时返回 `found PV object ... but its pv.Spec.ClaimRef.UID ... does not point to claim.UID ...`。这类错误被 `AddErrorToPod` 记下，`WaitForAttachAndMount` 在第一次轮询就用 `PopPodErrors` 把它取出来返回，不会傻等 2 分钟。**所以「PVC 快」和「PVC 慢」的表现不一样：参数错是立即失败，状态没就绪才是超时。**

### 2.2 AddPodToVolume 决定卷的唯一名

DSW 的键是 `v1.UniqueVolumeName`。这个名字怎么算，取决于卷是否可附着：

```go {linenos=inline}
// pkg/kubelet/volumemanager/cache/desired_state_of_world.go
	attachable := util.IsAttachableVolume(volumeSpec, dsw.volumePluginMgr)
	deviceMountable := util.IsDeviceMountableVolume(volumeSpec, dsw.volumePluginMgr)
	if attachable || deviceMountable {
		// For attachable/device-mountable volumes, use the unique volume name as reported by
		// the plugin.
		volumeName, err =
			util.GetUniqueVolumeNameFromSpec(volumePlugin, volumeSpec)
		if err != nil {
			return "", fmt.Errorf(
				"failed to GetUniqueVolumeNameFromSpec for volumeSpec %q using volume plugin %q err=%v",
				volumeSpec.Name(),
				volumePlugin.GetPluginName(),
				err)
		}
	} else {
		// For non-attachable and non-device-mountable volumes, generate a unique name based on the unique pod
		// name (refer to podUID) and the name of the volume within the pod.
		volumeName = util.GetUniqueVolumeNameFromSpecWithPod(podName, volumePlugin, volumeSpec)
	}

	// ...

		vmt := volumeToMount{
			volumeName:                     volumeName,
			podsToMount:                    make(map[types.UniquePodName]podToMount),
			pluginIsAttachable:             attachable,
			pluginIsDeviceMountable:        deviceMountable,
			volumeGIDValue:                 volumeGIDValue,
			reportedInUse:                  false,
			desiredSizeLimit:               sizeLimit,
			effectiveSELinuxMountFileLabel: effectiveSELinuxMountLabel,
			originalSELinuxLabel:           seLinuxFileLabel,
		}
```

1. 可附着或可 device mount 的卷用插件给的名字（第 4–16 行），CSI 卷就是 `kubernetes.io/csi/hostpath.csi.k8s.io^2b8f6f4e-...`；
2. 两者都不支持的卷（`emptyDir`、`configMap` 之类）按 Pod UID + 卷名生成（第 16–20 行），因为这类卷本来就不跨 Pod 共享；
3. 新建的 `volumeToMount` 把 `pluginIsAttachable` 和 `reportedInUse` 一起记下来（第 24–34 行），后续分支全看这两个字段。

**CSI 的持久卷永远走第一条分支**，因为 `CanAttach` 或 `CanDeviceMount` 至少有一个为真。这带来一个副作用：同一个 VolumeHandle 在两个 Pod 里出现时，DSW 里只有一条记录，`podsToMount` 里挂两个 Pod。`ReadWriteOnce` 卷被两个 Pod 同时引用时，kubelet 不会报错，它认为这是同一个卷的两个使用方；真正拒绝的是调度器和 AD 控制器。

这个名字也是可复现的：kubelet 重启后 DSW 是空的，重新 `AddPodToVolume` 会算出同样的 `driver^handle`，所以重建出来的 ASW 条目能和 DSW 对上。反过来，如果 PV 的 `spec.csi.driver` 被改（正常不会发生），旧名字对应的 ASW 条目就成了孤儿，只能等 `cleanOrphanVolumes` 处理。

## 三、reconciler 的一轮循环

DSW 有了内容之后，`reconciler` 每 100ms 跑一轮 `reconcile`：

```go {linenos=inline}
// pkg/kubelet/volumemanager/reconciler/reconciler.go
func (rc *reconciler) reconcile(ctx context.Context) {
	logger := klog.FromContext(ctx)
	readyToUnmount := rc.readyToUnmount()
	if readyToUnmount {
		// Unmounts are triggered before mounts so that a volume that was
		// referenced by a pod that was deleted and is now referenced by another
		// pod is unmounted from the first pod before being mounted to the new
		// pod.
		rc.unmountVolumes(logger)
	}

	// Next we mount required volumes. This function could also trigger
	// attach if kubelet is responsible for attaching volumes.
	// If underlying PVC was resized while in-use then this function also handles volume
	// resizing.
	rc.mountOrAttachVolumes(logger)

	// Unmount volumes only when DSW and ASW are fully populated to prevent unmounting a volume
	// that is still needed, but it did not reach DSW yet.
	if readyToUnmount {
		// Ensure devices that should be detached/unmounted are detached/unmounted.
		rc.unmountDetachDevices(logger)

		// Clean up any orphan volumes that failed reconstruction.
		rc.cleanOrphanVolumes(logger)
	}
```

顺序是「先摘旧的，再挂新的，最后摘设备」：

1. `readyToUnmount` 为真时先 `unmountVolumes`（第 5–11 行）。注释给的理由是同一个卷可能刚从一个 Pod 卸下又要给另一个 Pod 挂上，先卸后挂才不会冲突；
2. `mountOrAttachVolumes`（第 17 行）：挂载与附着都在这里发起；
3. `readyToUnmount` 再判一次，然后 `unmountDetachDevices`（第 23 行），把不再被任何 Pod 使用的全局挂载摘掉；
4. `cleanOrphanVolumes`（第 26 行）清理重建失败、又确认无主的目录。

`readyToUnmount` 不是简单的时间判断，它要求 DSW 已经完成首次填充（`populatorHasAddedPods()`）、并且 ASW 里没有待修正的 devicePath。**这个前提是为了避免在 kubelet 刚启动、ASW 还是空的时候把卷误判成孤儿摘掉。** 慢启动的节点上，头几百毫秒里这一步一直是 false。

先摘后挂的顺序也有代价：如果摘除操作卡住，后面的挂载要等它结束。注释里给的理由是「同一个卷可能刚从一个 Pod 卸下又要给另一个 Pod 挂上」，在 RWO 卷换 Pod 重建时确实会遇到。`unmountVolumes` 只处理 DSW 里已经不存在的卷（Pod 删除、卷从 spec 里移除），所以正常的 Pod 更新不会触发它。

`readyToUnmount` 为 false 时 `unmountDetachDevices` 也一起被跳过，这意味着 kubelet 刚启动的那几秒里不会有人去摘全局挂载——即使磁盘上确实有孤儿。这段时间里的摘除全部推迟到重建完成之后。

### 3.1 mountOrAttachVolumes 的三条分支

挂载的核心判断在 `mountOrAttachVolumes`：

```go {linenos=inline}
// pkg/kubelet/volumemanager/reconciler/reconciler_common.go
func (rc *reconciler) mountOrAttachVolumes(logger klog.Logger) {
	// Ensure volumes that should be attached/mounted are attached/mounted.
	for _, volumeToMount := range rc.desiredStateOfWorld.GetVolumesToMount() {
		if rc.operationExecutor.IsOperationPending(volumeToMount.VolumeName, nestedpendingoperations.EmptyUniquePodName, nestedpendingoperations.EmptyNodeName) {
			continue
		}
		volMounted, devicePath, err := rc.actualStateOfWorld.PodExistsInVolume(logger, volumeToMount.PodName, volumeToMount.VolumeName, volumeToMount.DesiredPersistentVolumeSize, volumeToMount.SELinuxLabel)
		volumeToMount.DevicePath = devicePath
		if cache.IsSELinuxMountMismatchError(err) {
			// The volume is mounted, but with an unexpected SELinux context.
			// It will get unmounted in unmountVolumes / unmountDetachDevices and
			// then removed from actualStateOfWorld.
			rc.desiredStateOfWorld.AddErrorToPod(volumeToMount.PodName, err.Error())
			continue
		} else if cache.IsVolumeNotAttachedError(err) {
			rc.waitForVolumeAttach(logger, volumeToMount)
		} else if !volMounted || cache.IsRemountRequiredError(err) {
			// ...
			rc.mountAttachedVolumes(logger, volumeToMount, err)
		} else if cache.IsFSResizeRequiredError(err) {
			fsResizeRequiredErr, _ := err.(cache.FsResizeRequiredError)
			rc.expandVolume(logger, volumeToMount, fsResizeRequiredErr.CurrentSize)
		}
	}
}
```

`PodExistsInVolume` 的返回值和错误决定走哪条路：

1. 已有同卷操作在跑就跳过（第 5–7 行），这是第二道互斥，第一道在 operationexecutor 内部——它是 kubelet 里真正执行挂载、卸载 goroutine 的那一层，第五节展开；三元的 key 里 pod 与 node 都传空串，所以只要这个卷上有任何操作在跑，不管是哪个 Pod 触发的，这一轮都跳过；
2. 卷根本不在 ASW 的 `attachedVolumes` 里，返回 `volumeNotAttachedError`，走 `waitForVolumeAttach`（第 16–17 行）；
3. 在 ASW 里但当前 Pod 没挂上，或需要 remount，走 `mountAttachedVolumes`（第 18–20 行）；
4. 已挂上但要扩容，走 `expandVolume`（第 21–23 行）；
5. SELinux 上下文不匹配则记错误、等 `unmountVolumes` 摘掉重来（第 10–15 行）。

本例在 DSW 刚填充、ASW 还是空的时候命中第 2 条。

### 3.2 waitForVolumeAttach 只是转发

`waitForVolumeAttach` 名字里有 wait，实际不阻塞，它只决定「谁来等附着」：

```go {linenos=inline}
// pkg/kubelet/volumemanager/reconciler/reconciler_common.go
func (rc *reconciler) waitForVolumeAttach(logger klog.Logger, volumeToMount cache.VolumeToMount) {
	if rc.controllerAttachDetachEnabled || !volumeToMount.PluginIsAttachable {
		//// lets not spin a goroutine and unnecessarily trigger exponential backoff if this happens
		if volumeToMount.PluginIsAttachable && !volumeToMount.ReportedInUse {
			logger.V(5).Info(volumeToMount.GenerateMsgDetailed("operationExecutor.VerifyControllerAttachedVolume failed", " volume not marked in-use"), "pod", klog.KObj(volumeToMount.Pod))
			return
		}
		// Volume is not attached (or doesn't implement attacher), kubelet attach is disabled, wait
		// for controller to finish attaching volume.
		logger.V(5).Info(volumeToMount.GenerateMsgDetailed("Starting operationExecutor.VerifyControllerAttachedVolume", ""), "pod", klog.KObj(volumeToMount.Pod))
		err := rc.operationExecutor.VerifyControllerAttachedVolume(
			logger,
			volumeToMount.VolumeToMount,
			rc.nodeName,
			rc.actualStateOfWorld)
		if err != nil && !isExpectedError(err) {
			logger.Error(err, volumeToMount.GenerateErrorDetailed(fmt.Sprintf("operationExecutor.VerifyControllerAttachedVolume failed (controllerAttachDetachEnabled %v)", rc.controllerAttachDetachEnabled), err).Error(), "pod", klog.KObj(volumeToMount.Pod))
		}
		if err == nil {
			logger.Info(volumeToMount.GenerateMsgDetailed("operationExecutor.VerifyControllerAttachedVolume started", ""), "pod", klog.KObj(volumeToMount.Pod))
		}
	} else {
```

三个条件决定路径：

1. `controllerAttachDetachEnabled` 为 true（kubelet 默认值，对应 `--enable-controller-attach-detach=true`）：附着归 AD 控制器，kubelet 只验证；
2. 卷本身不可附着（nfs 就是这一类）：直接走验证，验证函数会立刻把它记为已附着；
3. 两个都为 false（kubelet 自己负责 attach 的老模式）：才调用 `operationExecutor.AttachVolume`，也就是 `06` 篇里那个 `Attach` 被 kubelet 调用的场景——它在 `csi_attacher.Attach` 第一行就被拒绝了。

第 5–8 行是最容易被忽略的等待：**可附着的卷如果在 DSW 里还是 `reportedInUse: false`，这次连验证都不做，直接返回。** 它要等 kubelet 的节点状态上报把卷名写进 `node.status.volumesInUse`。

第 23 行之后还有一个 `else` 分支，是 kubelet 自己负责附着的旧模式（`--enable-controller-attach-detach=false`）：它调用 `operationExecutor.AttachVolume`，最终落到 `pkg/volume/csi/csi_attacher.go` 的 `Attach`，而那个函数开头就把 host 断言成 `volume.KubeletVolumeHost`，是的话直接返回 `attaching volumes from the kubelet is not supported`。

**CSI 卷不走 kubelet 附着这条路。** 把 `--enable-controller-attach-detach` 关掉之后，CSI 卷会一直停在 `attaching volumes from the kubelet is not supported` 上，表现是 `ContainerCreating` 加上一条以 `AttachVolume.Attach failed` 开头的 `FailedAttachVolume` 事件——而这条事件是 kubelet 发的，不是 AD 控制器发的。

## 四、等的是 node.status.volumesInUse

`volumesInUse` 和 `06` 篇的 `volumesAttached` 是两个不同的字段，写在同一个 Node 对象上：

| 字段 | 谁写 | 含义 |
| --- | --- | --- |
| `status.volumesInUse` | kubelet | 这个节点正在用（或马上要用）的卷 |
| `status.volumesAttached` | AD 控制器 | 这个节点上已附着的卷 |

### 4.1 volumesInUse 由谁写

kubelet 的节点状态管理器里有一组 setter，`VolumesInUse` 这个 setter 的两个入参就是 VolumeManager 的两个方法：

```go {linenos=inline}
// pkg/kubelet/nodestatus/setters.go
// VolumesInUse returns a Setter that updates the volumes in use on the node.
func VolumesInUse(syncedFunc func() bool, // typically Kubelet.volumeManager.ReconcilerStatesHasBeenSynced
	volumesInUseFunc func() []v1.UniqueVolumeName, // typically Kubelet.volumeManager.GetVolumesInUse
) Setter {
	return func(ctx context.Context, node *v1.Node) error {
		// Make sure to only update node status after reconciler starts syncing up states
		if syncedFunc() {
			node.Status.VolumesInUse = volumesInUseFunc()
		}
		return nil
	}
}
```

1. 只有 reconciler 已经同步过状态时才写（第 8–10 行），否则会把空列表推上去；
2. 写入的内容来自 `GetVolumesInUse`：

```go {linenos=inline}
// pkg/kubelet/volumemanager/volume_manager.go
func (vm *volumeManager) GetVolumesInUse() []v1.UniqueVolumeName {
	// Report volumes in desired state of world and actual state of world so
	// that volumes are marked in use as soon as the decision is made that the
	// volume *should* be attached to this node until it is safely unmounted.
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

两个来源合并去重：DSW 里「应该挂」的卷和 ASW 里「已经挂」的卷，且都只取 `PluginIsAttachable` 为真的（第 10–14、16–20 行）。注释说明了为什么取并集：从决定要挂这一刻起就报 in-use，直到安全卸载为止，中间不能有缝。

`volumesInUse` 只收 `PluginIsAttachable` 为真的卷（第 11、17 行），所以 nfs 卷从来不会出现在这个字段里。对 nfs 来说这没有影响，因为它不需要附着；但如果一个驱动的 `CSIDriver` 写错了 `attachRequired`，kubelet 报上去的列表和 AD 控制器期望的就会对不上，`VerifyControllerAttachedVolume` 会一直卡在 `ReportedInUse` 那道检查上。

这个 setter 由节点状态管理器按 `nodeStatusUpdateFrequency` 周期调用，默认 10 秒（`pkg/kubelet/apis/config/v1beta1/defaults.go`）。写完 patch 之后，kubelet 还会把返回的 Node 对象交给 `markVolumesFromNode`，进而 `MarkVolumesAsReportedInUse`，把 DSW 里的 `reportedInUse` 置 true（`pkg/kubelet/kubelet_node_status.go`）。

**这就解释了 kubelet 启动后第一块卷为什么可能多等十几秒：`reportedInUse` 要绕一圈 node.status 才变 true。** 源码注释里也写了 "it may take as much as 10 seconds before this clears"。

### 4.2 VerifyControllerAttachedVolume

`reportedInUse` 变 true 之后，reconciler 才会真正调用 `VerifyControllerAttachedVolume`。这个函数的生成器一共做了四处判断：

```go {linenos=inline}
// pkg/volume/util/operationexecutor/operation_generator.go
	// For attachable volume types, lets check if volume is attached by reading from node lister.
	// This would avoid exponential back-off and creation of goroutine unnecessarily. We still
	// verify status of attached volume by directly reading from API server later on.This is necessarily
	// to ensure any race conditions because of cached state in the informer.
	if volumeToMount.PluginIsAttachable {
		cachedAttachedVolumes, _ := og.volumePluginMgr.Host.GetAttachedVolumesFromNodeStatus()
		if cachedAttachedVolumes != nil {
			_, volumeFound := cachedAttachedVolumes[volumeToMount.VolumeName]
			if !volumeFound {
				return volumetypes.GeneratedOperations{}, NewMountPreConditionFailedError(fmt.Sprintf("volume %s is not yet in node's status", volumeToMount.VolumeName))
			}
		}
	}

	// ...

		if !volumeToMount.PluginIsAttachable {
			// If the volume does not implement the attacher interface, it is
			// assumed to be attached and the actual state of the world is
			// updated accordingly.

			addVolumeNodeErr := actualStateOfWorld.MarkVolumeAsAttached(
				logger, volumeToMount.VolumeName, volumeToMount.VolumeSpec, nodeName, "" /* devicePath */)
			if addVolumeNodeErr != nil {
				// On failure, return error. Caller will log and retry.
				eventErr, detailedErr := volumeToMount.GenerateError("VerifyControllerAttachedVolume.MarkVolumeAsAttachedByUniqueVolumeName failed", addVolumeNodeErr)
				return volumetypes.NewOperationContext(eventErr, detailedErr, migrated)
			}
			actualStateOfWorld.InitializeClaimSize(logger, volumeToMount.VolumeName, claimSize)
			return volumetypes.NewOperationContext(nil, nil, migrated)
		}

		if !volumeToMount.ReportedInUse {
			// If the given volume has not yet been added to the list of
			// VolumesInUse in the node's volume status, do not proceed, return
			// error. Caller will log and retry. The node status is updated
			// periodically by kubelet, so it may take as much as 10 seconds
			// before this clears.
			// Issue #28141 to enable on demand status updates.
			eventErr, detailedErr := volumeToMount.GenerateError("Volume has not been added to the list of VolumesInUse in the node's volume status", nil)
			return volumetypes.NewOperationContext(eventErr, detailedErr, migrated)
		}

		// ...

		for _, attachedVolume := range node.Status.VolumesAttached {
			if attachedVolume.Name == volumeToMount.VolumeName {
				addVolumeNodeErr := actualStateOfWorld.MarkVolumeAsAttached(
```

1. 生成阶段先查一次 node lister（第 6–14 行）。不在 `volumesAttached` 里就直接返回 `MountPreConditionFailedError`，连 goroutine 都不启动。这个错误被 `isExpectedError` 归为预期错误，只打 debug 日志，不产生事件；
2. 执行阶段对不可附着的卷（nfs）直接 `MarkVolumeAsAttached`，devicePath 传空串（第 18–32 行）——nfs 卷没有设备，这一步就是它进入 ASW 的全部过程；
3. 可附着的卷还要再查一次 `ReportedInUse`（第 34–43 行），不满足就返回错误让 reconciler 下一轮重试；
4. 最后用 apiserver 的 Node 对象（不是 lister）在 `node.Status.VolumesAttached` 里找这个卷（第 47–49 行），找到就把 `devicePath` 写进 ASW。

第 4 步特意绕开 informer、直连 apiserver，注释给的理由是避免 informer 缓存的竞态。代价是每轮每个卷一次 Node GET，这也是为什么 `reportedInUse` 那道前置检查值得存在——它把大量无谓的 GET 挡在前面。

这个操作生成时还设了 `EventRecorderFunc: nil`，注释写的是 `nil because we do not want to generate event on error`。**所以「等了很久但一条事件都没有」很可能是卡在这一步：验证本身不产生事件，只有它通过之后调用的 `MountVolume` 才会发 `FailedMount`。** 想看它的重试，只能开 kubelet 的 `--v=4` 看 `operationExecutor.VerifyControllerAttachedVolume` 相关日志。

## 五、一次 mount 在 operationexecutor 里经过什么

`mountAttachedVolumes` 调用 `operationExecutor.MountVolume`，后者把工作交给 `nestedpendingoperations` 排队。这一层解决两个问题：同一个卷不能并发操作，失败的卷不能高频重试。

### 5.1 同一个卷同一时刻只有一个操作

`MountVolume` 在提交操作前先选 key：

```go {linenos=inline}
// pkg/volume/util/operationexecutor/operation_executor.go
	// Avoid executing mount/map from multiple pods referencing the
	// same volume in parallel
	podName := nestedpendingoperations.EmptyUniquePodName

	// TODO: remove this -- not necessary
	if !volumeToMount.PluginIsAttachable && !volumeToMount.PluginIsDeviceMountable {
		// volume plugins which are Non-attachable and Non-deviceMountable can execute mount for multiple pods
		// referencing the same volume in parallel
		podName = util.GetUniquePodName(volumeToMount.Pod)
	}

	// TODO mount_device
	return oe.pendingOperations.Run(
		volumeToMount.VolumeName, podName, "" /* nodeName */, generatedOperations)
```

CSI 卷可附着，所以 `podName` 是空串。`Run` 里的 key 是三元组 `operationKey{volumeName, podName, nodeName}`，匹配规则里空串是通配：

```go {linenos=inline}
// pkg/volume/util/nestedpendingoperations/nestedpendingoperations.go
func (grm *nestedPendingOperations) isOperationExists(key operationKey) (bool, int) {

	// If volumeName is empty, operation can be executed concurrently
	if key.volumeName == EmptyUniqueVolumeName {
		return false, -1
	}

	opIndex := -1
	for previousOpIndex, previousOp := range grm.operations {
		volumeNameMatch := previousOp.key.volumeName == key.volumeName

		podNameMatch := previousOp.key.podName == EmptyUniquePodName ||
			key.podName == EmptyUniquePodName ||
			previousOp.key.podName == key.podName

		podNameExactMatch := previousOp.key.podName == key.podName

		nodeNameMatch := previousOp.key.nodeName == EmptyNodeName ||
			key.nodeName == EmptyNodeName ||
			previousOp.key.nodeName == key.nodeName

		nodeNameExactMatch := previousOp.key.nodeName == key.nodeName

		if volumeNameMatch && podNameMatch && nodeNameMatch {
			// nonExactMatch pending first
			if previousOp.operationPending {
				return true, previousOpIndex
			}
			// nonExactMatch with no pending, set opIndex to the first nonExactMatch
			// exactMatch can override opIndex to expected
			if opIndex == -1 || (podNameExactMatch && nodeNameExactMatch) {
				opIndex = previousOpIndex
			}
		}
	}
	return opIndex != -1, opIndex
}
```

1. `volumeName` 为空的 key 不参与互斥（第 5–7 行），这是给 `UnmountDevice` 这类以设备为单位的操作留的例外；
2. 三项都对上（其中 pod/node 允许通配）才算同一个操作（第 13–21 行）；
3. 已有同 key 且 `operationPending` 为 true，`Run` 就返回 `AlreadyExists`，新的调用被丢弃（第 27–29 行返回索引，`Run` 里据此返回错误）；
4. 没有 pending 但还在退避期内，`Run` 返回指数退避错误。

第 3 点的效果是：**同一个卷的 `NodeStage`+`NodePublish` 在一轮里只会有一个 goroutine 在跑，reconciler 下一轮看到的 `IsOperationPending` 为真，直接跳过。** 这也意味着一次 `NodePublish` 卡住时，卡住的不只是这个 Pod，同卷的其它 Pod 也一起等。

`isOperationExists` 还有一个细节：已有操作不在 pending 状态、但退避期已过时，`Run` 会复用同一条记录而不是新增，只把 `operationPending` 重新置 true。所以 `operations` 切片里每个三元组最多一条记录，退避状态跟着记录走，不会因为反复调用而无限增长。

### 5.2 指数退避

退避状态挂在 operation 上，失败一次加一倍：

```go {linenos=inline}
// pkg/util/goroutinemap/exponentialbackoff/exponential_backoff.go
const (
	// initialDurationBeforeRetry is the amount of time after an error occurs
	// that GoroutineMap will refuse to allow another operation to start with
	// the same target (if exponentialBackOffOnError is enabled). Each
	// successive error results in a wait 2x times the previous.
	initialDurationBeforeRetry = 500 * time.Millisecond

	// maxDurationBeforeRetry is the maximum amount of time that
	// durationBeforeRetry will grow to due to exponential backoff.
	// Value is slightly offset from 2 minutes to make timeouts due to this
	// constant recognizable.
	maxDurationBeforeRetry = 2*time.Minute + 2*time.Second
)

func (expBackoff *ExponentialBackoff) Update(err *error) {
	if expBackoff.durationBeforeRetry == 0 {
		expBackoff.durationBeforeRetry = initialDurationBeforeRetry
	} else {
		expBackoff.durationBeforeRetry = 2 * expBackoff.durationBeforeRetry
		if expBackoff.durationBeforeRetry > maxDurationBeforeRetry {
			expBackoff.durationBeforeRetry = maxDurationBeforeRetry
		}
	}

	expBackoff.lastError = *err
	expBackoff.lastErrorTime = time.Now()
}
```

1. 第一次失败等 500ms（第 7 行）；
2. 之后每次翻倍（第 20 行），封顶 2 分 2 秒（第 21–23 行）；
3. 失败时同时记录错误与时间（第 26–27 行），`SafeToRetry` 用它们判断是否还在退避期。

这个序列和 `WaitForAttachAndMount` 的 2 分 3 秒刚好对应：如果错误每轮都发生，第 8 次重试的等待就会接近 2 分钟，正好是 `SyncPod` 那一轮的等待上限。**所以「ContainerCreating 卡住且事件里只有一条 FailedMount」的典型原因是：第一次失败后进入退避，之后的 `SyncPod` 轮次既没成功也没产生新事件。**

### 5.3 MountVolume 内部四步

通过排队后执行的是 `GenerateMountVolumeFunc` 生成的 `volume_mount` 操作。它的主干是四个调用：

1. `volumeAttacher.WaitForAttach`：对 CSI 卷就是 `csi_attacher.WaitForAttach`，按 `getAttachmentName` 算出 VA 名字，Get 一次，看 `status.attached`。不满足就返回 `volume ... is not attached for volume attachment ...`，不阻塞等待——注释写明 kubelet 会重试，见 issue 124398；
2. `volumeDeviceMounter.MountDevice`：即 `NodeStageVolume`，`08` 篇第一节；
3. `volumeMounter.SetUp`：即 `NodePublishVolume`，`08` 篇第三节；
4. `actualStateOfWorld.MarkVolumeAsMounted`：把 `volumeMountStateForPod` 写成 `VolumeMounted`。

这四步里任何一步失败，都会带着 `MountVolume.XXX failed` 前缀返回，最后由 `eventRecorderFunc` 发成 `FailedMount` 事件。事件里的卷名是 `volumeSpecName`，也就是 `pvc-7c1e2b3a-...`，不是 Pod 里那个 `data`——这就是开头 `kubectl describe` 里事件消息用 PV 名的原因。

第二步 `MountDevice` 有一个前置判断：只有 `GetDeviceMountState` 不是 `DeviceGloballyMounted` 时才执行。同一块卷被两个 Pod 使用时，第二个 Pod 的 `MountVolume` 会跳过 staging，直接用已有的全局挂载。这也是 `deviceMountState` 存在的意义——它把「卷级」的准备工作与「Pod 级」的准备工作分开，前者只做一次。

第四步把 `volumeMountStateForPod` 写成 `VolumeMounted` 之后，`WaitForAttachAndMount` 的下一轮轮询才会认为这个卷好了。中间任何一个状态写成 `Uncertain`，都要靠下一轮 `MountVolume` 纠正或者等卸载时清理。

还有一个容易被误解的点：`WaitForAttachAndMount` 超时返回并不代表操作被取消。`MountVolume` 跑在 operationexecutor 的 goroutine 里，`SyncPod` 的 2 分 3 秒只是这一轮等待的上限；超过之后 `SyncPod` 返回错误、容器不启动，但 goroutine 仍会跑完。下一轮 `SyncPod` 进来时，`PodExistsInVolume` 可能已经是 `VolumeMounted`，于是一次就过。**所以「第一次 describe 看到 FailedMount 超时、过一会儿容器自己起来了」是正常现象，不是重试奇迹。**

## 六、ContainerCreating 卡住时，事件从哪来

把本篇和上一篇的事件来源并排，`kubectl describe pod` 里每一条都能对到源码：

| 事件 reason | 消息形态 | 产生位置 |
| --- | --- | --- |
| `FailedMount` | `MountVolume.SetUp failed for volume "pvc-..." : ...` | `operation_generator.go` 的 `eventRecorderFunc`，`OperationName` 为 `volume_mount` |
| `FailedMount` | `Unable to attach or mount volumes: unmounted volumes=[data], ...` | `pkg/kubelet/kubelet.go` 的 `SyncPod`，只在非超时错误时发 |
| `FailedAttachVolume` | `AttachVolume.Attach failed for volume "pvc-..." : ...` | AD 控制器的 `GenerateAttachVolumeFunc`，`OperationName` 为 `volume_attach` |
| `FailedAttachVolume` | `Waiting for detach for volume "pvc-..." ...` | AD 控制器 `reportMultiAttachError`，`06` 篇第五节 |
| 无事件 | 仅日志 `Unable to attach or mount volumes for pod` | `SyncPod` 里被 `wait.Interrupted` 拦下的超时 |

前三行是「操作失败」，第四行是「卷被别处占着」，第五行是「还没成功，也没确定失败」。区分办法是看 `Message` 的前缀：`MountVolume.` 开头是挂载阶段，`AttachVolume.` 开头是附着阶段，`Waiting for detach` 是多重附着。

表里的 reason 在源码里是常量：`kevents.FailedMountVolume` 的值才是字符串 `FailedMount`，`kevents.FailedAttachVolume` 的值就是 `FailedAttachVolume`。拿事件里的字符串去搜代码搜不到时，先换成带 `Volume` 后缀的常量名再搜。

同一类事件在短时间内重复发生时，事件的聚合器会把它们合并成一条带 `(x12 over 5m)` 计数的记录，所以 `kubectl describe` 里的条数不等于重试次数。要看真实重试频率，得去 kubelet 日志里搜 `MountVolume.SetUp failed` 或 `No retries permitted until`——后者是退避期间每次被拒绝时打的日志（`exponential_backoff.go` 的 `GenerateNoRetriesPermittedMsg`）。

## 七、kubelet 重启时

ASW 是内存结构，kubelet 重启后它一开始是空的，而磁盘上的挂载还在。reconciler 的 `Run` 在进入循环之前先做一次重建：

```go {linenos=inline}
// pkg/kubelet/volumemanager/reconciler/reconstruct.go
func (rc *reconciler) reconstructVolumes(logger klog.Logger) {
	// Volumes that are still staged but have no pod directory naming them are
	// found by asking the plugins, which is independent of the walk below and
	// runs even when that walk cannot.
	var globalAttempts []globalAttempt
	if utilfeature.DefaultFeatureGate.Enabled(features.CSIGlobalMountReconstruction) {
		globalAttempts = rc.registerGlobalVolumes(logger)
	}

	// Get volumes information by reading the pod's directory
	podVolumes, err := getVolumesFromPodDir(logger, rc.kubeletPodsDir)
	if err != nil {
		countGlobalAttempts(globalAttempts, nil)
		logger.Error(err, "Cannot get volumes from disk, skip sync states for volume reconstruction")
		return
	}
	reconstructedVolumes := make(map[v1.UniqueVolumeName]*globalVolumeInfo)
	reconstructedVolumeNames := []v1.UniqueVolumeName{}
	for _, volume := range podVolumes {
		if rc.actualStateOfWorld.VolumeExistsWithSpecName(volume.podName, volume.volumeSpecName) {
			logger.V(4).Info("Volume exists in actual state, skip cleaning up mounts", "podName", volume.podName, "volumeSpecName", volume.volumeSpecName)
			// There is nothing to reconstruct
			continue
		}
		reconstructedVolume, err := rc.reconstructVolume(volume)
		if err != nil {
			logger.Info("Could not construct volume information", "podName", volume.podName, "volumeSpecName", volume.volumeSpecName, "err", err)
			// We can't reconstruct the volume. Remember to check DSW after it's fully populated and force unmount the volume when it's orphaned.
			rc.volumesFailedReconstruction = append(rc.volumesFailedReconstruction, volume)
			continue
		}
```

1. `CSIGlobalMountReconstruction` 打开时，先问插件有哪些还 staged 但已经没有 Pod 目录的卷（第 6–9 行）。这个 gate 在 1.38 是 alpha、默认关闭，`pkg/features/kube_features.go` 里 `{Version: 1.38, Default: false, PreRelease: Alpha}`；
2. 主路径是扫 `/var/lib/kubelet/pods/<uid>/volumes/`（第 12 行），每个子目录解析成 `podVolume`；
3. 已在 ASW 里的跳过（第 21–25 行）；
4. 解析失败的记为 `volumesFailedReconstruction`，等 DSW 填好后确认无主再强制卸载（第 26–31 行）。

重建出来的卷先以「不确定」状态进 ASW，随后 `updateReconstructedFromNodeStatus` 用 `node.status.volumesAttached` 校正 devicePath。**整个过程不改动磁盘上的挂载，只重建 kubelet 的认知**——这是 VolumeManager 敢把 ASW 放内存的前提。

重建失败的那批卷进 `volumesFailedReconstruction`，`cleanOrphanVolumes` 会在 DSW 填好之后逐条确认：DSW 里也没有、Pod 也已经不在，才调 `unmountVolumes` 把残留目录摘掉。这个顺序不能反：如果先按磁盘内容卸载，而 DSW 还没填好，所有挂载都可能被当成孤儿摘掉。`readyToUnmount` 里那个 `populatorHasAddedPods()` 检查就是为这种情况加的。

`kubeletPodsDir` 是 `/var/lib/kubelet/pods`，与 `08` 篇的 target 路径同源，扫描时跳过没有 `volumes/` 子目录的 Pod 目录。重建时它读的是每个 Pod 目录下的 `volumes/kubernetes.io~csi/<pv>/vol_data.json`——这份文件之所以在 Pod 目录里再写一遍，就是为了让 kubelet 在没有任何 API 对象的情况下也能认出这块卷。

## 八、hostpath 与 nfs 在这条路上的差别

两份驱动在 VolumeManager 里的差别只有一个字段：`PluginIsAttachable`。它决定了 DSW 的键、`volumesInUse` 有没有这条、以及 `VerifyControllerAttachedVolume` 走哪条分支：

| 环节 | hostpath | nfs |
| --- | --- | --- |
| `CSIDriver.attachRequired` | 默认 `true` | `false` |
| DSW 的 `pluginIsAttachable` | true | false |
| `node.status.volumesInUse` 是否包含该卷 | 是 | 否 |
| `waitForVolumeAttach` 走哪条 | `VerifyControllerAttachedVolume`，等 `volumesAttached` | 同一函数，但第一个判断直接 `MarkVolumeAsAttached` |
| `WaitForAttach` | Get 一次 VA，看 `status.attached` | 无 Attacher，跳过 |
| `devicePath` | 空串（CSI 无设备） | 空串 |
| 启动时多等一轮 node 状态 | 是（`reportedInUse` 要等 10 秒周期） | 否 |

最后一行差异在实践中很明显：nfs 卷的 Pod 在 kubelet 启动后往往几秒内就进入挂载，hostpath 卷则可能多等一个节点状态上报周期。这不是性能问题，而是附着的语义决定的——可附着的卷必须先在 `volumesInUse` 里声明「我要用」，才允许往下走。

把同一个 Pod 的两条路径并排走一遍，差别会更清楚。假设 `pg-0` 用的不是 hostpath 而是 nfs：

1. DSWP 调 `AddPodToVolume`，`pluginIsAttachable` 记为 false，唯一名仍然是 `kubernetes.io/csi/nfs.csi.k8s.io^<handle>`（可 device mount 也算第一条分支）；
2. reconciler 发现 ASW 里没有它，走 `waitForVolumeAttach`，第一个 `if` 就成立，直接调 `VerifyControllerAttachedVolume`；
3. 验证函数执行时 `!PluginIsAttachable` 成立，立刻 `MarkVolumeAsAttached` 并返回；
4. 下一轮 reconciler 看到卷已在 ASW，调 `MountVolume`，`WaitForAttach` 因为找不到 Attacher 被跳过，直接进 `MountDevice` 与 `SetUp`。

hostpath 的第 2、3 步要绕一圈 `node.status.volumesInUse` 和 `volumesAttached`，nfs 则一次 API 读都不需要（除了 `createVolumeSpec` 本身要读 PVC 与 PV）。

## 九、小结

这一段的主线是 DSW 与 ASW 两份状态之间的比对：

1. DSWP 从 podManager 拿 Pod，经 `createVolumeSpec`（PVC 必须 `Bound`、PV 的 `claimRef.UID` 必须匹配）和 `AddPodToVolume` 填出 DSW；
2. reconciler 每 100ms 比一次 DSW 与 ASW，卷不在 ASW 就 `VerifyControllerAttachedVolume` 等 `volumesAttached`，在 ASW 但没挂上就 `MountVolume`；
3. `MountVolume` 经 `nestedpendingoperations` 保证同卷互斥，失败后 500ms 起、2m2s 封顶退避，操作内部是 `WaitForAttach` → `MountDevice` → `SetUp` → 回写 ASW。

整段流程里没有任何一步把状态写进磁盘（除了 `08` 篇要讲的两个 `vol_data.json`），DSW 与 ASW 都是内存结构。kubelet 进程重启后它们从零开始，靠 DSWP 重新扫描 Pod、reconciler 重新扫描磁盘来恢复；这也是为什么「kubelet 重启后需要几分钟才恢复」是预期行为，而不是故障。

到这里，kubelet 已经决定了要挂哪个卷、挂到哪个目录，也把 `NodeStage`/`NodePublish` 排进了队列。这两次 RPC 在节点上留下什么目录、驱动到底做了什么，是下一篇 [csi 08 NodeStage 与 NodePublish](/posts/csi-08-stage-and-publish/) 的内容。
