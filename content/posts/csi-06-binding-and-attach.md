---
title: 'csi 06 绑定与附着：PV 控制器收尾，AD 控制器接手'
date: 2026-11-29T01:00:00+08:00
draft: false
tags: ["kubernetes", "csi", "存储", "VolumeAttachment", "attacher", "PV 控制器"]
categories: ["存储"]
series: ["csi"]
author: "LinPr"
description: "external-provisioner 交回 PV 之后，PVC 还差 volumeName 和 bind-completed 两个字段，调度器 PreBind 在等它们；随后 attach/detach 控制器建出 VolumeAttachment，external-attacher 把 status.attached 写上去。本篇按源码讲清这两次交接，以及 hostpath 与 nfs 在这条路上的分叉。"
---

[csi 05](/posts/csi-05-provisioning/) 结束时，external-provisioner 已经把 `pvc-7c1e2b3a-5d4f-4e8a-9b6c-2f1d0e9a8b7c` 这个 PV 创建好，`spec.csi.volumeHandle` 是驱动返回的 `2b8f6f4e-9d3c-11f0-9a1e-3a7c5d2e1b40`，`spec.claimRef` 也已经指向 `demo/data-pg-0`。但在这一刻，PVC 仍然是 `Pending`，`pg-0` 还停在调度器的 PreBind 里、没有 `spec.nodeName`——卷建好了，绑定与附着都还没发生。

从 `kubectl` 看，接下来几秒里三件事依次发生：

```text
$ kubectl -n demo get pvc data-pg-0
NAME        STATUS   VOLUME                                     CAPACITY   ACCESS MODES   STORAGECLASS      AGE
data-pg-0   Bound    pvc-7c1e2b3a-5d4f-4e8a-9b6c-2f1d0e9a8b7c   5Gi        RWO            csi-hostpath-sc   12s

$ kubectl get volumeattachment
NAME                                                                  ATTACHER              PV                                         NODE     ATTACHED   AGE
csi-ae1415a6155f896a137ce7068559d6cd73159eb8917f7b80a6827a9ce9771530  hostpath.csi.k8s.io   pvc-7c1e2b3a-5d4f-4e8a-9b6c-2f1d0e9a8b7c   node-1   true       4s

$ kubectl -n demo describe pod pg-0 | sed -n '/Events:/,$p'
Events:
  Type    Reason                     Age   From                     Message
  ----    ------                     ----  ----                     -------
  Normal  Scheduled                  9s    default-scheduler        Successfully assigned demo/pg-0 to node-1
  Normal  SuccessfulAttachVolume     4s    attachdetach-controller  AttachVolume.Attach succeeded for volume "pvc-7c1e2b3a-5d4f-4e8a-9b6c-2f1d0e9a8b7c"
```

这三行输出对应本篇要讲的两级交接：**PV 控制器和调度器把「哪块卷归哪个 PVC、Pod 在哪台机器」写进 PVC/PV 的字段，kube-controller-manager 里的 attach/detach 控制器（下文简称 AD 控制器）与驱动一侧的 external-attacher 再把这些字段变成一条 VolumeAttachment**。VolumeAttachment 是存储 API 里的一个对象，记「某块 PV 已经附着到某台节点」，`spec.attacher` 写驱动名，`status.attached` 由 external-attacher 回填。kubelet 到 `08` 篇才登场，本篇只讲到它该读的对象被写好的那一刻。

{{< figure src="/images/posts/csi/06-binding-attach.svg" link="/images/posts/csi/06-binding-attach.svg" caption="绑定的两次交接：PV 控制器写 PVC 的 volumeName 与 bind-completed，调度器写 Pod 的 nodeName，AD 控制器与 external-attacher 合伙写出 VolumeAttachment（点击查看大图）" >}}

## 一、绑定：PV 控制器补上最后两个字段

上一节的 `Bound` 不是 provisioner 造成的。provisioner 只创建 PV 并写好 `claimRef` 的 Name/Namespace/UID 三件套（`vendor/sigs.k8s.io/sig-storage-lib-external-provisioner/v13/controller/controller.go` 里那句 `volume.Spec.ClaimRef = claimRef`），注释直接写了 "the PV controller will bind and set annBoundByController for us"。绑定这一步仍然归 kube-controller-manager 里的 PV 控制器。

### 1.1 PV 已经在了，PVC 还差什么

PV 控制器有两个 informer：卷的 Add/Update 会进 `syncVolume`，PVC 的 Add/Update 会进 `syncClaim`。新 PV 到达时，`syncVolume` 先看 `volume.Spec.ClaimRef`：UID 已经非空，说明这块卷已经被 provisioner 预留给某个 PVC。它不直接绑定，而是把对应的 claim 重新入队，让 `syncClaim` 去补 PVC 那一半：

```go {linenos=inline}
// pkg/controller/volume/persistentvolume/pv_controller.go
		} else if claim.Spec.VolumeName == "" {
			if storagehelpers.CheckVolumeModeMismatches(&claim.Spec, &volume.Spec) {
				// Binding for the volume won't be called in syncUnboundClaim,
				// because findBestMatchForClaim won't return the volume due to volumeMode mismatch.
				volumeMsg := fmt.Sprintf("Cannot bind PersistentVolume to requested PersistentVolumeClaim %q due to incompatible volumeMode.", claim.Name)
				ctrl.eventRecorder.Event(volume, v1.EventTypeWarning, events.VolumeMismatch, volumeMsg)
				claimMsg := fmt.Sprintf("Cannot bind PersistentVolume %q to requested PersistentVolumeClaim due to incompatible volumeMode.", volume.Name)
				ctrl.eventRecorder.Event(claim, v1.EventTypeWarning, events.VolumeMismatch, claimMsg)
				// Skipping syncClaim
				return nil
			}

			if metav1.HasAnnotation(volume.ObjectMeta, storagehelpers.AnnBoundByController) {
				// The binding is not completed; let PVC sync handle it
				logger.V(4).Info("Synchronizing PersistentVolume, volume not bound yet, waiting for syncClaim to fix it", "volumeName", volume.Name)
			} else {
				// Dangling PV; try to re-establish the link in the PVC sync
				logger.V(4).Info("Synchronizing PersistentVolume, volume was bound and got unbound (by user?), waiting for syncClaim to fix it", "volumeName", volume.Name)
			}
			// In both cases, the volume is Bound and the claim is Pending.
			// Next syncClaim will fix it. To speed it up, we enqueue the claim
			// into the controller, which results in syncClaim to be called
			// shortly (and in the right worker goroutine).
			// This speeds up binding of provisioned volumes - provisioner saves
			// only the new PV and it expects that next syncClaim will bind the
			// claim to it.
			ctrl.claimQueue.Add(claimToClaimKey(claim))
			return nil
```

这段代码做三件事：

1. 检查 PV 与 PVC 的 `volumeMode` 是否一致，不一致就发 `VolumeMismatch` 事件并返回（第 3–11 行）；
2. 只打日志，`AnnBoundByController` 存在与否只影响日志措辞（第 14–20 行）；
3. 把 claim 推进 `claimQueue`（第 28 行），让专门的 worker 去跑 `syncClaim`。

注释说明第 3 点为什么值得单写一行：provisioner 保存 PV 时就指望「下一次 syncClaim 会把 claim 绑上去」，主动入队能把这个等待从 informer 的 resync 周期缩短到毫秒级。

`syncClaim` 走 `syncUnboundClaim`，因为 PVC 上还没有 `bind-completed`。它用 `findBestMatchForClaim` 遍历现有 PV，匹配函数是 `staging/src/k8s.io/component-helpers/storage/volume/pv_helpers.go` 里的 `FindMatchingVolume`。WaitForFirstConsumer 下它有一个 `if node == nil && delayBinding { continue }`，会跳过所有未预绑定的 PV——这正是 `03` 篇里 PVC 一直 Pending 的原因。但我们这块 PV 的 `claimRef` 已经指向它自己，`IsVolumeBoundToClaim` 为真，在循环里走的是另一条提前返回：

`FindMatchingVolume` 里更早的一段对预绑定 PV 单独处理：`IsVolumeBoundToClaim(volume, claim)` 为真时，只要 `nodeAffinity` 对得上就 `return volume, nil`，不看 `status.phase`，也不受 `delayBinding` 那个 `continue` 影响。**这就是 WaitForFirstConsumer 下动态供给的 PV 能在 PV 控制器这一侧完成绑定的原因：供给器已经把 claimRef 写好了，匹配不需要节点信息。**

`nodeAffinityValid` 在 `node == nil` 时恒为 true（`FindMatchingVolume` 只在 `node != nil` 时调用 `CheckNodeAffinity`），所以 PV 控制器不会因为拓扑拒绝这块卷；拓扑检查留给调度器。

### 1.2 bind 的四次写

拿到 PV 之后，`syncUnboundClaim` 调用 `bind`。名字只有四个字母，里面是四次 API 写：

```go {linenos=inline}
// pkg/controller/volume/persistentvolume/pv_controller.go
func (ctrl *PersistentVolumeController) bind(ctx context.Context, volume *v1.PersistentVolume, claim *v1.PersistentVolumeClaim) error {
	var err error
	// use updateClaim/updatedVolume to keep the original claim/volume for
	// logging in error cases.
	var updatedClaim *v1.PersistentVolumeClaim
	var updatedVolume *v1.PersistentVolume

	logger := klog.FromContext(ctx)
	logger.V(4).Info("Binding volume to claim", "PVC", klog.KObj(claim), "volumeName", volume.Name)

	if updatedVolume, err = ctrl.bindVolumeToClaim(ctx, volume, claim); err != nil {
		logger.V(3).Info("Error binding volume to claim: failed saving the volume", "PVC", klog.KObj(claim), "volumeName", volume.Name, "err", err)
		return err
	}
	volume = updatedVolume

	if updatedVolume, err = ctrl.updateVolumePhase(ctx, volume, v1.VolumeBound, ""); err != nil {
		logger.V(3).Info("Error binding volume to claim: failed saving the volume status", "PVC", klog.KObj(claim), "volumeName", volume.Name, "err", err)
		return err
	}
	volume = updatedVolume

	if updatedClaim, err = ctrl.bindClaimToVolume(ctx, claim, volume); err != nil {
		logger.V(3).Info("Error binding volume to claim: failed saving the claim", "PVC", klog.KObj(claim), "volumeName", volume.Name, "err", err)
		return err
	}
	claim = updatedClaim

	if updatedClaim, err = ctrl.updateClaimStatus(ctx, claim, v1.ClaimBound, volume); err != nil {
		logger.V(3).Info("Error binding volume to claim: failed saving the claim status", "PVC", klog.KObj(claim), "volumeName", volume.Name, "err", err)
		return err
	}
	claim = updatedClaim

	logger.V(4).Info("Volume bound to claim", "PVC", klog.KObj(claim), "volumeName", volume.Name)
	logger.V(4).Info("Volume status after binding", "volumeName", volume.Name, "volumeStatus", getVolumeStatusForLogging(volume))
	logger.V(4).Info("Claim status after binding", "PVC", klog.KObj(claim), "claimStatus", getClaimStatusForLogging(claim))
	return nil
}
```

这四步的顺序有讲究：

1. `bindVolumeToClaim`（第 12 行）：给 PV 写 `spec.claimRef`，若原本没绑过，加注解 `pv.kubernetes.io/bound-by-controller: "yes"`；
2. `updateVolumePhase`（第 18 行）：把 PV 的 `status.phase` 改成 `Bound`；
3. `bindClaimToVolume`（第 24 行）：给 PVC 写 `spec.volumeName`、`bound-by-controller`、`bind-completed`；
4. `updateClaimStatus`（第 30 行）：把 PVC 的 `status.phase` 改成 `Bound`，`status.capacity` 抄自 PV。

先 PV 后 PVC，是为了让中间态始终「PV 指向 claim，claim 还没指回 PV」。这个方向的中间态可以被 `syncClaim` 重入修复；反过来，claim 指向一个 `claimRef` 还没写好的 PV，会让别的 PVC 误以为这块卷可以被抢。

四次写里任何一次失败，函数都在原地返回，下一轮 `syncClaim` 从第一步重来。重入之所以安全，是因为每一步都先比对再写：`GetBindVolumeToClaim` 发现 `claimRef` 已经一致就返回 `dirty=false`，`bindClaimToVolume` 发现 `volumeName` 已经相等就只补注解。**这套写法允许绑定被拆成多次 API 调用，也允许控制器在任意一步崩溃后继续。**

第三步里有两个注解，作用完全不同：

```go {linenos=inline}
// pkg/controller/volume/persistentvolume/pv_controller.go
func (ctrl *PersistentVolumeController) bindClaimToVolume(ctx context.Context, claim *v1.PersistentVolumeClaim, volume *v1.PersistentVolume) (*v1.PersistentVolumeClaim, error) {
	logger := klog.FromContext(ctx)
	logger.V(4).Info("Updating PersistentVolumeClaim: binding to volume", "PVC", klog.KObj(claim), "volumeName", volume.Name)

	dirty := false

	// Check if the claim was already bound (either by controller or by user)
	shouldBind := false
	if volume.Name != claim.Spec.VolumeName {
		shouldBind = true
	}

	// The claim from method args can be pointing to watcher cache. We must not
	// modify these, therefore create a copy.
	claimClone := claim.DeepCopy()

	if shouldBind {
		dirty = true
		// Bind the claim to the volume
		claimClone.Spec.VolumeName = volume.Name

		// Set AnnBoundByController if it is not set yet
		if !metav1.HasAnnotation(claimClone.ObjectMeta, storagehelpers.AnnBoundByController) {
			metav1.SetMetaDataAnnotation(&claimClone.ObjectMeta, storagehelpers.AnnBoundByController, "yes")
		}
	}

	// Set AnnBindCompleted if it is not set yet
	if !metav1.HasAnnotation(claimClone.ObjectMeta, storagehelpers.AnnBindCompleted) {
		metav1.SetMetaDataAnnotation(&claimClone.ObjectMeta, storagehelpers.AnnBindCompleted, "yes")
		dirty = true
	}

	if dirty {
		logger.V(2).Info("Volume bound to claim", "PVC", klog.KObj(claim), "volumeName", volume.Name)
		newClaim, err := ctrl.kubeClient.CoreV1().PersistentVolumeClaims(claim.Namespace).Update(ctx, claimClone, metav1.UpdateOptions{})
		if err != nil {
			logger.V(4).Info("Updating PersistentVolumeClaim: binding to volume failed", "PVC", klog.KObj(claim), "volumeName", volume.Name, "err", err)
			return newClaim, err
		}
		err = ctrl.claims.AssumeWritten(newClaim)
		if err != nil {
			logger.V(4).Info("Updating PersistentVolumeClaim: cannot update internal cache", "PVC", klog.KObj(claim), "err", err)
			return newClaim, err
		}
		logger.V(4).Info("Updating PersistentVolumeClaim: bound to volume", "PVC", klog.KObj(claim), "volumeName", volume.Name)
		return newClaim, nil
	}

	logger.V(4).Info("Updating PersistentVolumeClaim: already bound to volume", "PVC", klog.KObj(claim), "volumeName", volume.Name)
	return claim, nil
}
```

1. `pv.kubernetes.io/bound-by-controller`（第 23–26 行）：表示「这个绑定不是用户手工写的」，删除 PVC 时回收逻辑据此判断能否把 PV 退回 Available；
2. `pv.kubernetes.io/bind-completed`（第 29–33 行）：只表示「绑定完成」，调度器和 kubelet 用它判断 PVC 是否已经可用。

两个注解都是在 `shouldBind` 为真或注解缺失时才写，所以重复执行 `bind` 不会产生额外的 API 写（第 35 行的 `dirty`）。

对本例来说，t2 时刻 `data-pg-0` 的 metadata 变成：

```yaml {linenos=inline}
# demo/data-pg-0（节选）
metadata:
  name: data-pg-0
  namespace: demo
  annotations:
    volume.kubernetes.io/selected-node: node-1
    volume.kubernetes.io/storage-provisioner: hostpath.csi.k8s.io
    pv.kubernetes.io/bind-completed: "yes"
    pv.kubernetes.io/bound-by-controller: "yes"
spec:
  volumeName: pvc-7c1e2b3a-5d4f-4e8a-9b6c-2f1d0e9a8b7c
status:
  phase: Bound
  capacity:
    storage: 5Gi
```

第 6 行的 `selected-node` 是调度器在 `04` 篇里写的，第 9–10 行是本节的 `bind` 写的。这四行注解加上 `volumeName`，就是 PVC 在这一段里被改动的全部内容。

### 1.3 调度器等的就是这个注解

调度器这一侧，`VolumeBinding` 插件的 PreBind 在拿到 Reserve 阶段的假设结果后调用 `BindPodVolumes`：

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

`bindAPIUpdate` 负责在 Reserve 阶段已经写好的 `selected-node` 基础上启动供给（那是 `05` 篇的内容），随后就是一个 1 秒间隔的轮询（第 21–24 行），上限是 `b.bindTimeout`，默认 600 秒——`pkg/scheduler/apis/config/v1/defaults.go` 里 `BindTimeoutSeconds` 的默认值。轮询体是 `checkBindings`，它对本例这种「需要供给」的 PVC 只看四件事：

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

	// All pvs and pvcs that we operated on are bound
	logger.V(2).Info("All PVCs for pod are bound", "pod", klog.KObj(pod))
	return true, nil
}

func (b *volumeBinder) isPVCFullyBound(pvc *v1.PersistentVolumeClaim) bool {
	return pvc.Spec.VolumeName != "" && metav1.HasAnnotation(pvc.ObjectMeta, volume.AnnBindCompleted)
}
```

这段是对 `claimsToProvision` 的检查，逐条对应：

1. 缓存里的 PVC 版本号必须不旧于刚写下去的那次更新（第 10–12 行），否则等 apiserver 回传；
2. `selected-node` 必须还在，且等于本 Pod 的目标节点（第 15–24 行）——provisioner 失败时会删掉这个注解，调度器据此重新调度；
3. PVC 若已有 `volumeName`，对应 PV 的 `nodeAffinity` 必须匹配节点（第 27–48 行）；
4. `isPVCFullyBound` 必须为真（第 51 行），它的定义在第 61–63 行：`volumeName` 非空并且带 `bind-completed` 注解。

**第 4 条把调度器的等待和 PV 控制器的那次 `bindClaimToVolume` 直接连了起来：`volumeName` 由 provisioner 间接产生，`bind-completed` 只有 PV 控制器会写。** 两个条件都满足，`checkBindings` 返回 true，`BindPodVolumes` 返回，调度器框架随后调用 `DefaultBinder.Bind`，构造一个 `v1.Binding` 写到 apiserver，apiserver 把它落到 Pod 的 `spec.nodeName`。

反过来的情况值得单独走一遍：provisioner 因为配额不足返回 `ResourceExhausted`，它删除 PVC 上的 `selected-node` 让调度器重来（`05` 篇）。`checkBindings` 在第 18–24 行读到 `selectedNode` 为空或不再是本节点，返回 `provisioning failed for PVC "data-pg-0"`，`BindPodVolumes` 把它包成 `binding volumes: ...` 返回，PreBind 失败。

对这个 Pod 来说，这一轮调度以「Pod 回到待调度队列」结束，`spec.nodeName` 始终没被写过；对 PVC 来说，`volumeName` 还是空，下一轮调度重新 Filter、重新写 `selected-node`，provisioner 再试一次。

这个过程在对象上不留痕迹：失败信息只出现在调度器的日志和 Pod 的 `FailedScheduling` 事件里，PVC 的注解与状态都不变。

```yaml {linenos=inline}
# demo/pg-0（节选）
spec:
  nodeName: node-1
  volumes:
  - name: data
    persistentVolumeClaim:
      claimName: data-pg-0
```

第 2 行就是这条链路的终点：从 `kubectl apply` 到这一刻，调度器才第一次知道 `pg-0` 在哪台机器上。此后所有组件都只读这个字段，不再询问调度器。

到这里，绑定完成了：PVC 有 `volumeName` 和 `bind-completed`，PV 有 `claimRef` 和 `Bound`，Pod 有 `nodeName`。但这三样东西都还没有说明「这块卷此刻挂在哪台机器上」——那是另一条控制链路的事。

## 二、附着：AD 控制器把卷和节点绑在一起

绑定只回答了「谁用哪块卷」，附着要回答「这块卷此刻分配给哪个节点」。做这件事的是 kube-controller-manager 里的 attach/detach 控制器（下称 AD 控制器），它和 PV 控制器在同一个进程里，但用完全不同的两组 cache 和 goroutine。

### 2.1 什么 Pod 会进 AD 控制器的 desiredStateOfWorld

AD 控制器的起点也是 informer：Pod 的 Add 事件触发 `podAdd`，进而调用 `ProcessPodVolumes`。它在内存里维护两个集合：`desiredStateOfWorld`（下文简称 DSW，记「哪些卷应该附着到哪些节点」，来自 Pod 与 Node 事件）和 `actualStateOfWorld`（下文简称 ASW，记「实际上已经附着」的卷与节点，来自 VolumeAttachment 与节点状态）。两者都不落盘，控制器重启后重新填一遍。`ProcessPodVolumes` 的第一段就在过滤「什么样的 Pod 才值得进 DSW」：

```go {linenos=inline}
// pkg/controller/volume/attachdetach/util/util.go
	nodeName := types.NodeName(pod.Spec.NodeName)
	if nodeName == "" {
		logger.V(10).Info("Skipping processing of pod, it is not scheduled to a node", "pod", klog.KObj(pod))
		return
	} else if !desiredStateOfWorld.NodeExists(nodeName) {
		// If the node the pod is scheduled to does not exist in the desired
		// state of the world data structure, that indicates the node is not
		// yet managed by the controller. Therefore, ignore the pod.
		logger.V(4).Info("Skipping processing of pod, it is scheduled to node which is not managed by the controller", "node", klog.KRef("", string(nodeName)), "pod", klog.KObj(pod))
		return
	}

	// Process volume spec for each volume defined in pod
	for _, podVolume := range pod.Spec.Volumes {
		volumeSpec, err := CreateVolumeSpecWithNodeMigration(logger, podVolume, pod, nodeName, volumePluginMgr, pvcLister, pvLister, csiMigratedPluginManager, csiTranslator)
		if err != nil {
			logger.V(10).Info("Error processing volume for pod", "pod", klog.KObj(pod), "volumeName", podVolume.Name, "err", err)
			continue
		}

		attachableVolumePlugin, err :=
			volumePluginMgr.FindAttachablePluginBySpec(volumeSpec)
		if err != nil || attachableVolumePlugin == nil {
			logger.V(10).Info("Skipping volume for pod, it does not implement attacher interface", "pod", klog.KObj(pod), "volumeName", podVolume.Name, "err", err)
			continue
		}

		uniquePodName := util.GetUniquePodName(pod)
```

过滤条件有三层：

1. Pod 没有 `spec.nodeName` 就跳过（第 3–5 行），还没调度的 Pod 不产生附着；
2. 节点必须已经在 AD 控制器的 desiredStateOfWorld 里（第 6–11 行）。节点进 DSW 的条件是它带 `volumes.kubernetes.io/controller-managed-attach-detach` 注解，这个注解由 kubelet 在启动时给自己打上（`pkg/kubelet/kubelet_node_status.go` 里 `registerWithAPIServer` 路径上写 `vol.kubernetes.io/controller-managed-attach-detach: "true"`）。kubelet 没启动或者被 `--enable-controller-attach-detach=false` 关掉的节点，AD 控制器完全不管；
3. 卷必须实现 Attacher 接口（第 22–27 行）。这一步问的是 `FindAttachablePluginBySpec`，而 CSI 插件对它的回答由 `CSIDriver` 决定。

第三条是 hostpath 与 nfs 分叉的地方。`pkg/volume/csi/csi_plugin.go` 的 `CanAttach` 先排除 Ephemeral 卷，再看 `skipAttach`：

```go {linenos=inline}
// pkg/volume/csi/csi_plugin.go
func (p *csiPlugin) skipAttach(driver string) (bool, error) {
	csiDriver, err := p.getCSIDriver(driver)
	if err != nil {
		if apierrors.IsNotFound(err) {
			// Don't skip attach if CSIDriver does not exist
			return false, nil
		}
		return false, err
	}
	if csiDriver.Spec.AttachRequired != nil && *csiDriver.Spec.AttachRequired == false {
		return true, nil
	}
	return false, nil
}
```

1. `CSIDriver` 对象不存在时返回 `false`（第 4–7 行），即不跳过附着——缺对象按最保守的方式处理；
2. `attachRequired` 显式为 `false` 时返回 `true`，AD 控制器就不会处理这个驱动的卷（第 10–12 行）；
3. 其余情况返回 `false`，正常附着。

hostpath 的 `CSIDriver`（`deploy/kubernetes-latest/hostpath/csi-hostpath-driverinfo.yaml`）没有写 `attachRequired`，而 `pkg/apis/storage/v1/defaults.go` 的 `SetDefaults_CSIDriver` 会把它补成 `true`，所以 hostpath 走的是第 3 条，会建 VolumeAttachment。csi-driver-nfs 的 `CSIDriver` 显式写了 `attachRequired: false`，走第 2 条，**整条 VolumeAttachment 链路对 nfs 卷不存在**。

### 2.2 reconciler 的三道检查

DSW 里有了「卷 → 节点」这一条之后，AD 控制器的 reconciler 每隔 `ReconcilerLoopPeriod`（默认 100ms）跑一次 `attachDesiredVolumes`：

```go {linenos=inline}
// pkg/controller/volume/attachdetach/reconciler/reconciler.go
func (rc *reconciler) attachDesiredVolumes(logger klog.Logger) {
	// Ensure volumes that should be attached are attached.
	for _, volumeToAttach := range rc.desiredStateOfWorld.GetVolumesToAttach() {
		if util.IsMultiAttachAllowed(volumeToAttach.VolumeSpec) {
			// Don't even try to start an operation if there is already one running for the given volume and node.
			if rc.attacherDetacher.IsOperationPending(volumeToAttach.VolumeName, "" /* podName */, volumeToAttach.NodeName) {
				logger.V(10).Info("Operation for volume is already running for node. Can't start attach", "node", klog.KRef("", string(volumeToAttach.NodeName)), "volumeName", volumeToAttach.VolumeName)
				continue
			}
		} else {
			// Don't even try to start an operation if there is already one running for the given volume
			if rc.attacherDetacher.IsOperationPending(volumeToAttach.VolumeName, "" /* podName */, "" /* nodeName */) {
				logger.V(10).Info("Operation for volume is already running. Can't start attach for node", "node", klog.KRef("", string(volumeToAttach.NodeName)), "volumeNames", volumeToAttach.VolumeName)
				continue
			}
		}

		// Because the attach operation updates the ActualStateOfWorld before
		// marking itself complete, IsOperationPending() must be checked before
		// GetAttachState() to guarantee the ActualStateOfWorld is
		// up-to-date when it's read.
		// See https://github.com/kubernetes/kubernetes/issues/93902
		attachState := rc.actualStateOfWorld.GetAttachState(volumeToAttach.VolumeName, volumeToAttach.NodeName)
		if attachState == cache.AttachStateAttached {
			// Volume/Node exists, touch it to reset detachRequestedTime
			logger.V(10).Info("Volume attached--touching", "volume", volumeToAttach)
			rc.actualStateOfWorld.ResetDetachRequestTime(logger, volumeToAttach.VolumeName, volumeToAttach.NodeName)
			continue
		}

		if !util.IsMultiAttachAllowed(volumeToAttach.VolumeSpec) {
			nodes := rc.actualStateOfWorld.GetNodesForAttachedVolume(volumeToAttach.VolumeName)
			if len(nodes) > 0 {
				if !volumeToAttach.MultiAttachErrorReported {
					rc.reportMultiAttachError(logger, volumeToAttach, nodes)
					rc.desiredStateOfWorld.SetMultiAttachError(volumeToAttach.VolumeName, volumeToAttach.NodeName)
				}
				continue
			}
		}

		// Volume/Node doesn't exist, spawn a goroutine to attach it
		logger.V(5).Info("Starting attacherDetacher.AttachVolume", "volume", volumeToAttach)
		err := rc.attacherDetacher.AttachVolume(logger, volumeToAttach.VolumeToAttach, rc.actualStateOfWorld)
		if err == nil {
			logger.Info("attacherDetacher.AttachVolume started", "volumeName", volumeToAttach.VolumeName, "nodeName", volumeToAttach.NodeName, "scheduledPods", klog.KObjSlice(volumeToAttach.ScheduledPods))
		}
		if err != nil && !exponentialbackoff.IsExponentialBackoff(err) {
			// Ignore exponentialbackoff.IsExponentialBackoff errors, they are expected.
			// Log all other errors.
			logger.Error(err, "attacherDetacher.AttachVolume failed to start", "volumeName", volumeToAttach.VolumeName, "nodeName", volumeToAttach.NodeName, "scheduledPods", klog.KObjSlice(volumeToAttach.ScheduledPods))
		}
	}
```

对每个待附着的卷，它依次做三道检查，任何一道命中就 `continue`：

1. 是否已有同卷的操作在跑（第 5–17 行）。不允许多重附着的卷只按卷名查（第 13 行传空的 nodeName），整个集群里同一时刻只允许一个 attach 在跑；允许多重附着的卷按「卷 + 节点」查（第 7 行），不同节点可以并行；
2. ASW 里是否已记录为已附着（第 24–30 行）。已附着就只重置 `detachRequestedTime`，相当于「心跳」，防止稍后的 detach 逻辑把它摘掉；
3. 对不允许多重附着的卷，ASW 里是否已经挂在别的节点上（第 32–41 行）。命中就发多附着事件，本篇第五节展开。

三道都过了才调用 `AttachVolume`（第 45 行）。注意它建的是 goroutine，`attachDesiredVolumes` 本身不等结果；真正的 attach 在 operationexecutor 的 `volume_attach` 操作里跑，失败后按 500ms 起、2m2s 封顶的指数退避重试（`pkg/util/goroutinemap/exponentialbackoff`）。

第 2.1 节的第二个过滤条件值得再写一句：节点没带 `volumes.kubernetes.io/controller-managed-attach-detach` 注解时，Pod 会被 `ProcessPodVolumes` 静默跳过，DSW 里没有这条卷，reconciler 也就不会去建 VolumeAttachment。表现出来是 Pod 卡在 `ContainerCreating`、事件里没有任何 `FailedAttachVolume`，只有 kubelet 自己反复的重试日志。`kubectl get node node-1 -o jsonpath='{.metadata.annotations}'` 能看到这个注解，值通常是 `"true"`；用 `--enable-controller-attach-detach=false` 启动的 kubelet 不会写它。

### 2.3 csi_attacher.Attach 只做两件事

operationexecutor 最终调到的是 `pkg/volume/csi/csi_attacher.go` 的 `Attach`。这段代码的第一行就说明它只在 kube-controller-manager 里有效：

```go {linenos=inline}
// pkg/volume/csi/csi_attacher.go
func (c *csiAttacher) Attach(spec *volume.Spec, nodeName types.NodeName) (string, error) {
	_, ok := c.plugin.host.(volume.KubeletVolumeHost)
	if ok {
		return "", errors.New("attaching volumes from the kubelet is not supported")
	}

	if spec == nil {
		klog.Error(log("attacher.Attach missing volume.Spec"))
		return "", errors.New("missing spec")
	}

	pvSrc, err := getPVSourceFromSpec(spec)
	if err != nil {
		return "", errors.New(log("attacher.Attach failed to get CSIPersistentVolumeSource: %v", err))
	}

	node := string(nodeName)
	attachID := getAttachmentName(pvSrc.VolumeHandle, pvSrc.Driver, node)

	attachment, err := c.plugin.volumeAttachmentLister.Get(attachID)
	if err != nil && !apierrors.IsNotFound(err) {
		return "", errors.New(log("failed to get volume attachment from lister: %v", err))
	}

	if attachment == nil {
		var vaSrc storage.VolumeAttachmentSource
		if spec.InlineVolumeSpecForCSIMigration {
			// inline PV scenario - use PV spec to populate VA source.
			// The volume spec will be populated by CSI translation API
			// for inline volumes. This allows fields required by the CSI
			// attacher such as AccessMode and MountOptions (in addition to
			// fields in the CSI persistent volume source) to be populated
			// as part of CSI translation for inline volumes.
			vaSrc = storage.VolumeAttachmentSource{
				InlineVolumeSpec: &spec.PersistentVolume.Spec,
			}
		} else {
			// regular PV scenario - use PV name to populate VA source
			pvName := spec.PersistentVolume.GetName()
			vaSrc = storage.VolumeAttachmentSource{
				PersistentVolumeName: &pvName,
			}
		}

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
		if err != nil {
			if !apierrors.IsAlreadyExists(err) {
				return "", errors.New(log("attacher.Attach failed: %v", err))
			}
			klog.V(4).Info(log("attachment [%v] for volume [%v] already exists (will not be recreated)", attachID, pvSrc.VolumeHandle))
		} else {
			klog.V(4).Info(log("attachment [%v] for volume [%v] created successfully", attachID, pvSrc.VolumeHandle))
		}
	}

	// Attach and detach functionality is exclusive to the CSI plugin that runs in the AttachDetachController,
	// and has access to a VolumeAttachment lister that can be polled for the current status.
	if err := c.waitForVolumeAttachmentWithLister(spec, pvSrc.VolumeHandle, attachID, c.watchTimeout); err != nil {
		return "", err
	}

	klog.V(4).Info(log("attacher.Attach finished OK with VolumeAttachment object [%s]", attachID))

	// Don't return attachID as a devicePath. We can reconstruct the attachID using getAttachmentName()
	return "", nil
}
```

按顺序读：

1. 第 3–6 行：host 是 kubelet 就直接报错。附着功能只属于 AD 控制器，kubelet 不能自己建 VolumeAttachment；
2. 第 19 行：`attachID := getAttachmentName(pvSrc.VolumeHandle, pvSrc.Driver, node)`，名字是 `csi-` 加 `sha256(volumeHandle + driver + nodeName)` 的十六进制；
3. 第 21–25 行：先查 lister，已有同名 VA 就不再创建；
4. 第 26–127 行：构造 `VolumeAttachment{Spec:{NodeName, Attacher, Source:{PersistentVolumeName}}}` 并 `Create`，`AlreadyExists` 视为成功；
5. 第 131 行：`waitForVolumeAttachmentWithLister`，用 informer 等 `status.attached` 变成 true，超时是 `csiTimeout` 的 2 分钟；
6. 第 138 行：返回空字符串。注释写明不把 attachID 当 devicePath 用，因为 kubelet 可以自己用同样的公式算出来。

失败时 `GenerateAttachVolumeFunc` 先 `MarkVolumeAsUncertain` 把这块卷记成「可能挂上了也可能没有」，再发 `FailedAttachVolume` 事件，事件文本以 `AttachVolume.Attach failed` 开头。之所以不直接记为失败，是因为 `Create` 之前失败和 `waitForVolumeAttachmentWithLister` 超时是两回事：前者可以确定没建出对象，后者可能对象已经建了、attacher 只是还没处理。**不确定状态会让这一轮 detach 逻辑跳过它，避免把正在附着的卷摘掉。**

第 2 步的公式值得算一遍。本例的输入是：

```text
handle  = 2b8f6f4e-9d3c-11f0-9a1e-3a7c5d2e1b40
driver  = hostpath.csi.k8s.io
node    = node-1

sha256("2b8f6f4e-9d3c-11f0-9a1e-3a7c5d2e1b40" + "hostpath.csi.k8s.io" + "node-1")
      = ae1415a6155f896a137ce7068559d6cd73159eb8917f7b80a6827a9ce9771530
```

所以 VA 叫 `csi-ae1415a6155f896a137ce7068559d6cd73159eb8917f7b80a6827a9ce9771530`。三个输入都用 `%s` 直接拼接、中间没有分隔符，这是 `getAttachmentName` 的写法决定的；换一个驱动名或节点名，名字完全不同，所以在排查时只能按 PV 反查，不能凭记忆拼。

`Create` 之后，这块 VA 的 `status` 还是空的。填它的是另一个进程。

## 三、VolumeAttachment 的另一半：external-attacher

external-attacher 是每个驱动一份的 sidecar，watch 所有 `spec.attacher` 等于自己驱动名的 VolumeAttachment，然后调用驱动的 `ControllerPublishVolume`。

hostpath 的 `deploy/kubernetes-latest`（指向 `kubernetes-1.36`）把它和另外六个 sidecar、一个驱动放进同一个单副本 StatefulSet `csi-hostpathplugin`（`replicas: 1`），七个容器依次是：

1. `hostpath`：`registry.k8s.io/sig-storage/hostpathplugin:v1.18.0`，参数 `--drivername=hostpath.csi.k8s.io --v=5 --endpoint=$(CSI_ENDPOINT) --nodeid=$(KUBE_NODE_NAME)`，没有 `--enable-attach`；
2. `node-driver-registrar`：`csi-node-driver-registrar:v2.18.0`；
3. `liveness-probe`：`livenessprobe:v2.20.0`；
4. `csi-attacher`：`csi-attacher:v4.13.0`，参数 `--v=5 --csi-address=/csi/csi.sock`；
5. `csi-provisioner`：`csi-provisioner:v6.4.0`，参数 `--v=5 --csi-address=/csi/csi.sock --feature-gates=Topology=true`，既没有 `--enable-capacity` 也没有 `--node-deployment`；
6. `csi-resizer`：`csi-resizer:v2.3.0`；
7. `csi-snapshotter`：`csi-snapshotter:v8.7.0`。

这个形态决定了 `CSIDriver` 里也不写 `storageCapacity`（容量跟踪关着，调度器不读 `CSIStorageCapacity`），`attachRequired` 同样不写、按默认 true 处理。仓库里另有一套 `deploy/kubernetes-distributed`：每节点一个 DaemonSet，只有 provisioner、registrar、驱动、livenessprobe 四个容器，`CSIDriver` 写 `attachRequired: false` 与 `storageCapacity: true`，没有 attacher、resizer、snapshotter——那种形态下本篇这条 VolumeAttachment 链路整个不存在，只在对照时提一句。

### 3.1 两种 handler

启动时它先问驱动两个问题：支持 Controller service 吗？支持 `PUBLISH_UNPUBLISH_VOLUME` 吗？答案决定它用哪个 handler：

```go {linenos=inline}
// cmd/csi-attacher/main.go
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
				clientset,
				csiAttacher,
				volAttacher,
				CSIVolumeLister,
				pvLister,
				csiNodeLister,
				vaLister,
				timeout,
				supportsReadOnly,
				supportsSingleNodeMultiWriter,
				csitrans.New(),
				*defaultFSType,
			)
			logger.V(2).Info("CSI driver supports ControllerPublishUnpublish, using real CSI handler")
		} else {
			handler = controller.NewTrivialHandler(clientset)
			logger.V(2).Info("CSI driver does not support ControllerPublishUnpublish, using trivial handler")
		}
	}
```

1. 驱动根本不提供 Controller service，直接用 trivial handler（第 14–16 行）；
2. 驱动提供 Controller service，再逐个读 controller capabilities（第 18 行）；
3. 有 `PUBLISH_UNPUBLISH_VOLUME` 就构造真正的 `csiHandler`，把 PV/VA/CSINode 三个 lister 和 attacher 传进去（第 24–44 行）；
4. 没有则退回 trivial handler（第 45–47 行）。

两条日志都写得很直白，`kubectl logs` 里搜 `using trivial handler` 或 `using real CSI handler` 就能知道驱动走了哪条路。

### 3.2 hostpath 默认走 trivial handler

hostpath 的 `ControllerPublishVolume` 第一行就是开关检查：

```go {linenos=inline}
// pkg/hostpath/controllerserver.go
func (hp *hostPath) ControllerPublishVolume(ctx context.Context, req *csi.ControllerPublishVolumeRequest) (*csi.ControllerPublishVolumeResponse, error) {
	if !hp.config.EnableAttach {
		return nil, status.Error(codes.Unimplemented, "ControllerPublishVolume is not supported")
	}
	// ...
```

`EnableAttach` 来自命令行参数，`cmd/hostpathplugin/main.go` 里 `flag.BoolVar(&cfg.EnableAttach, "enable-attach", false, "Enables RPC_PUBLISH_UNPUBLISH_VOLUME capability.")` 的默认值是 false。而 `ControllerGetCapabilities` 只在 `hp.config.EnableAttach` 为真时才追加 `PUBLISH_UNPUBLISH_VOLUME`（`pkg/hostpath/controllerserver.go` 里 `if hp.config.EnableAttach { cl = append(cl, csi.ControllerServiceCapability_RPC_PUBLISH_UNPUBLISH_VOLUME) }`），部署清单 `deploy/kubernetes-latest/hostpath/csi-hostpath-plugin.yaml` 的 `hostpathplugin` 容器参数里也没有 `--enable-attach`。

**所以默认部署里，hostpath 的 VolumeAttachment 是被一个完全不和驱动说话的 handler 标记为已附着的。** `kubectl get volumeattachment` 里的 `ATTACHED=true` 只表示 external-attacher 认了这条记录，不表示驱动做过任何动作。

那个 handler 的代码只有十几行：

```go {linenos=inline}
// pkg/controller/trivial_handler.go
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

// pkg/controller/util.go
func markAsAttached(ctx context.Context, client kubernetes.Interface, va *storage.VolumeAttachment, metadata map[string]string) (*storage.VolumeAttachment, error) {
	logger := klog.FromContext(ctx)
	logger.V(4).Info("Marking as attached")
	clone := va.DeepCopy()
	clone.Status.Attached = true
	clone.Status.AttachmentMetadata = metadata
	clone.Status.AttachError = nil
	patch, err := createMergePatch(va, clone)
	if err != nil {
		return va, err
	}
	newVA, err := client.StorageV1().VolumeAttachments().Patch(ctx, va.Name, types.MergePatchType, patch,
		metav1.PatchOptions{}, "status")
	if err != nil {
		return va, err
	}
	logger.V(4).Info("Marked as attached")
	return newVA, nil
}
```

1. `SyncNewOrUpdatedVolumeAttachment` 发现 `status.attached` 还是 false 就调 `markAsAttached`，metadata 传 `nil`（第 6–8 行）；
2. `markAsAttached` 在内存副本上把 `Attached` 置 true、`AttachmentMetadata` 写成传入的 map、清掉 `AttachError`，然后对 `status` 子资源打一个 merge patch（第 22–31 行）；
3. patch 失败就 `AddRateLimited` 重新入队，成功则 `Forget`（第 10、15 行）。

trivial handler 不加 finalizer，也不碰 PV。这正是 hostpath 的行为：PV 上只有 `pv-protection` 和 provisioner 自己的 finalizer，没有 `external-attacher/hostpath.csi.k8s.io`。

没有 finalizer 还有一个直接后果：**删除 VolumeAttachment 不需要等任何驱动确认**。AD 控制器删掉对象之后 apiserver 立刻回收，`ControllerUnpublishVolume` 从头到尾没被调用过，所谓 detach 只是删一条记录。

对 hostpath 这种单机目录来说这没有危害，因为它本来也没有「从机器上摘掉」这个动作；对真正需要 detach 的云盘驱动，这条路径必须走 `csiHandler`，否则会留下一个已经挂载却没人知道的设备。

### 3.3 挂了 PUBLISH_UNPUBLISH_VOLUME 的驱动走 csiHandler

如果在 hostpath 的启动参数里加上 `--enable-attach`，能力列表里就会多出 `PUBLISH_UNPUBLISH_VOLUME`，external-attacher 改用 `csiHandler`，`syncAttach` → `csiAttach` 的路径会：

1. 从 lister 取 PV，`DeletionTimestamp` 非空的直接拒绝；
2. 调 `addPVFinalizer` 给 PV 加 `external-attacher/<driver>`，防止 attach 期间 PV 被删；
3. 从 CSINode 里取 `nodeID`（不是节点名），写进 VA 的 `spec.nodeID`；
4. 调 `ControllerPublishVolume`，把返回的 `PublishContext` 存进 `status.attachmentMetadata`。

这时 `attachmentMetadata` 才有内容，kubelet 的 `publish_context` 也才有值。第 4 步之后 kubelet 传给驱动的 `NodeStageVolume`/`NodePublishVolume` 就能拿到它——这正是下一节要讲的交接。

失败路径也不同。`csiHandler.syncAttach` 把 `csiAttach` 的错误写进 `status.attachError`（`Message` 与 `Time`，开了 `MutableCSINodeAllocatableCount` 时还带 `ErrorCode`），然后返回错误让 workqueue 重试。kubelet 的 `verifyAttachmentStatus` 读到 `AttachError` 就直接把它当错误消息返回，`FailedMount` 里因此能看到驱动的原始报错，而不是一句笼统的「未附着」。trivial handler 没有这一步，它的 `status.attachError` 永远是空的。

nfs 的情况更简单：它连 `PUBLISH_UNPUBLISH_VOLUME` 都不声明，`pkg/nfs/nfs.go` 的 controller capabilities 只有 `CREATE_DELETE_VOLUME`、`SINGLE_NODE_MULTI_WRITER`、`CLONE_VOLUME`、`CREATE_DELETE_SNAPSHOT`、`EXPAND_VOLUME`；加上 `CSIDriver` 里 `attachRequired: false`，AD 控制器根本不会给 nfs 卷建 VA，external-attacher 在这个部署里也拿不到任何 VA 可处理。

## 四、交接的产物：attachmentMetadata 与 volumesAttached

AD 控制器等到了 `status.attached`，external-attacher 写完了 VA，接下来要有人把「这个卷已附着到 node-1」告诉 apiserver 里的 Node 对象。这一步由 AD 控制器自己完成。

### 4.1 node.status.volumesAttached 由 AD 控制器写

AD 控制器的 `nodeStatusUpdater` 每隔 `--node-status-update-frequency`（默认 10 秒，和 kubelet 的节点状态上报周期同一个参数名但各自独立）扫一遍 ASW，把每个节点上已附着的卷写成 `status.volumesAttached`：

```go {linenos=inline}
// pkg/controller/volume/attachdetach/statusupdater/node_status_updater.go
func (nsu *nodeStatusUpdater) updateNodeStatus(logger klog.Logger, nodeName types.NodeName, nodeObj *v1.Node, attachedVolumes []v1.AttachedVolume) error {
	node := nodeObj.DeepCopy()
	node.Status.VolumesAttached = attachedVolumes
	_, patchBytes, err := nodeutil.PatchNodeStatus(nsu.kubeClient.CoreV1(), nodeName, nodeObj, node)
	if err != nil {
		return err
	}

	logger.V(4).Info("Updating status for node succeeded", "node", klog.KObj(node), "patchBytes", patchBytes, "attachedVolumes", attachedVolumes)
	return nil
}
```

1. `node.Status.VolumesAttached = attachedVolumes`（第 4 行），元素是 `v1.AttachedVolume{Name, DevicePath}`；
2. `PatchNodeStatus` 只 patch status 子资源（第 5 行），不和其他控制器抢 node 的 spec。

写入用 `PatchNodeStatus` 而不是 `Update`，是因为 `volumesAttached` 只是 node.status 的一部分，patch 只带这一个字段，不会和 kubelet 正在写的 `volumesInUse`、conditions 互相覆盖。patch 失败时 `processNodeVolumes` 会把该节点的 `statusUpdateNeeded` 重新置 true，下一轮再试。

本例写进去的是：

```text
status:
  volumesAttached:
  - devicePath: ""
    name: kubernetes.io/csi/hostpath.csi.k8s.io^2b8f6f4e-9d3c-11f0-9a1e-3a7c5d2e1b40
```

这个名字是 `GetUniqueVolumeNameFromSpec` 拼出来的：插件名 `kubernetes.io/csi`、斜杠、`GetVolumeName` 返回的 `hostpath.csi.k8s.io^2b8f6f4e-...`（`pkg/volume/csi/csi_plugin.go` 里 `volNameSep = "^"`）。CSI 卷没有设备路径，`devicePath` 是空串——kubelet 侧也不会用它，真正的路径要等 `08` 篇的两级挂载。

### 4.2 publish_context 从 VA 读到 kubelet

kubelet 侧读 VA 的函数是 `getPublishContext`。kubelet 把挂载拆成两步，`MountDevice` 对应驱动侧的 `NodeStageVolume`、`SetUpAt` 对应 `NodePublishVolume`（`08` 篇讲这两级），两处各调一次，因为 attach 的产物对两级挂载都有用：

```go {linenos=inline}
// pkg/volume/csi/csi_plugin.go
func (p *csiPlugin) getPublishContext(client clientset.Interface, handle, driver, nodeName string) (map[string]string, error) {
	skip, err := p.skipAttach(driver)
	if err != nil {
		return nil, err
	}
	if skip {
		return nil, nil
	}

	attachID := getAttachmentName(handle, driver, nodeName)

	// search for attachment by VolumeAttachment.Spec.Source.PersistentVolumeName
	attachment, err := client.StorageV1().VolumeAttachments().Get(context.TODO(), attachID, meta.GetOptions{})
	if err != nil {
		return nil, err // This err already has enough context ("VolumeAttachment xyz not found")
	}

	if attachment == nil {
		err = errors.New("no existing VolumeAttachment found")
		return nil, err
	}
	return attachment.Status.AttachmentMetadata, nil
}
```

1. 先按 `skipAttach` 判断驱动要不要附着（第 3–9 行）。nfs 这类 `attachRequired: false` 的驱动在这里直接返回 nil，一次 API 调用都不发；
2. 用同一个 `getAttachmentName` 公式算出 VA 名字（第 11 行）；
3. 直接 Get 这个 VA（第 14 行），把 `status.attachmentMetadata` 原样返回（第 23 行）。

这也说明 kubelet 一侧为什么不 watch VA：它用同一个 `getAttachmentName` 公式算出名字，再按名字点名要（`07` 篇按这个思路讲 `WaitForAttach`）。名字算错或 VA 还没建，就会得到 `VolumeAttachment "csi-..." not found`，表现为 `FailedMount`。

失败怎么处理取决于调用点。`MountDevice` 把错误包成 `TransientOperationFailure`，`SetUpAt` 也一样——两者都认为「VA 还没准备好」是暂时的，下一轮重试即可。这与 `NodePublishVolume` 返回 `UncertainProgressError` 的语义不同：前者保证驱动没被调用，后者可能已经调用过。

**同一个 `getPublishContext`，在挂载流程里是前置条件，在卸载流程里则完全不需要。**两次调用之间还有一处缓存：`SetUpAt` 只在 `c.publishContext == nil` 时才去读 VA（`csi_mounter.go` 里 `if c.publishContext == nil` 那个分支），`MountDevice` 则是每次都读。也就是说同一个卷在同一次挂载里最多读两次 VA，其中一次可能被缓存跳过。

hostpath 默认部署下 `attachmentMetadata` 是空的，所以 hostpath 驱动收到的 `publish_context` 是空 map。要在驱动侧验证这一点，`node-driver-registrar` 之外最直接的证据是驱动的 `--v=5` 日志里 `NodePublishVolume` 请求的 `publish_context` 字段为空。

## 五、几秒钟里六个组件各看到什么

上一节把每个组件单看了。真正容易出错的是它们交错的那几秒：调度器还在 PreBind 轮询，PV 控制器可能刚写完 `bind-completed`，AD 控制器可能已经看到了 Pod；而 kubelet 一旦看到 `spec.nodeName` 落下，就会开始 `WaitForAttachAndMount` 的倒计时。下面按时间把本例的顺序列一遍，时间取的是观察到的量级，不是常量。

| 时刻 | 组件 | 看到什么 | 做了什么 |
| --- | --- | --- | --- |
| t0 | kube-scheduler（Reserve） | PVC 无 `volumeName`，节点 `node-1` 通过 Filter | 写 `volume.kubernetes.io/selected-node: node-1` |
| t0+ | external-provisioner | PVC 有 `selected-node`、`storage-provisioner` | 调 `CreateVolume`，创建 PV，`claimRef` 指向 PVC |
| t1 | PV 控制器 `syncVolume` | PV 的 `claimRef.UID` 非空、PVC 的 `volumeName` 为空 | 把 claim 入队 |
| t1+ | PV 控制器 `bind` | 预绑定 PV 匹配成功 | PV 写 `claimRef`/`bound-by-controller`/`Bound`，PVC 写 `volumeName`/`bind-completed`/`Bound` |
| t2 | kube-scheduler（PreBind 轮询） | `checkBindings` 四项全过 | 返回，`DefaultBinder.Bind` 写 `spec.nodeName` |
| t2+ | AD 控制器 `podAdd` | Pod 有 `nodeName`，节点已注册，CSI 卷可 attach | 加入 DSW，reconciler 建 VolumeAttachment |
| t3 | external-attacher | 新 VA，`status.attached` 为 false | trivial handler 打 `status.attached: true` |
| t3+ | AD 控制器 `nodeStatusUpdater` | ASW 里该卷已附着 | patch `node.status.volumesAttached` |
| t3+ | kubelet（`07` 篇） | `WaitForAttachAndMount` 等 `volumesAttached` | 继续 mount |

这张表里有两处竞态值得单独说。

第一处是 t2 与 t2+ 之间。如果 `checkBindings` 在 t2 返回 true，但 `DefaultBinder.Bind` 因为冲突失败，Pod 会带着 `spec.nodeName` 空着回到调度队列；PVC 上却已经留着 `selected-node: node-1`。`04` 篇讲过，`VolumeBinding` 的 `EventsToRegister` 注册了 PVC 与 PV 的更新；这次重试之所以安全，是因为 PVC 上还留着 `selected-node`，新一轮调度的 Reserve 会直接复用这个节点、不会重新供给，等到 PV 控制器写下 `bind-completed`，PreBind 就能通过——所以代价只是多一轮调度。

第二处是 RWO 卷在节点之间的迁移。本例走不到这条：只有 `node-1` 上装了驱动，PV 的 `accessible_topology` 也只写 `node-1`，`pg-0` 重建后仍然落在同一台机器上，AD 控制器看到的始终是同一条「卷已在 node-1 附着」。但如果一块卷在一个节点上的卸载还没完成、Pod 又在另一个节点上被调度，AD 控制器在 `attachDesiredVolumes` 的第 3 道检查处就会命中，走 `reportMultiAttachError`：

```go {linenos=inline}
// pkg/controller/volume/attachdetach/reconciler/reconciler.go
	// Get list of pods that use the volume on the other nodes.
	pods := rc.desiredStateOfWorld.GetVolumePodsOnNodes(otherNodes, volumeToAttach.VolumeName)
	if len(pods) == 0 {
		// We did not find any pods that requests the volume. The pod must have been deleted already.
		simpleMsg, _ := volumeToAttach.GenerateMsg("Waiting for detach", "Volume is already exclusively attached to one node, waiting on detach before it can be attached to another node")
		for _, pod := range volumeToAttach.ScheduledPods {
			rc.recorder.Eventf(pod, v1.EventTypeWarning, kevents.FailedAttachVolume, "%s", simpleMsg)
		}
		// Log detailed message to system admin
		logger.Info("Waiting for detach: volume is already exclusively attached, waiting on detach before it can be attached to another node", "attachedTo", otherNodesStr, "volume", volumeToAttach)
		return
	}

	// There are pods that require the volume and run on another node. Typically
	// it's user error, e.g. a ReplicaSet uses a PVC and has >1 replicas. Let
	// the user know what pods are blocking the volume.
	for _, scheduledPod := range volumeToAttach.ScheduledPods {
		// Each scheduledPod must get a custom message. They can run in
		// different namespaces and user of a namespace should not see names of
		// pods in other namespaces.
		localPodNames := []string{} // Names of pods in scheduledPods's namespace
		otherPods := 0              // Count of pods in other namespaces
		for _, pod := range pods {
			if pod.Namespace == scheduledPod.Namespace {
				localPodNames = append(localPodNames, pod.Name)
			} else {
				otherPods++
			}
		}
```

1. 先算出「已附着在哪些别的节点」（第 2 行），再取这些节点上正在使用这块卷的 Pod（第 3 行）；
2. 如果一个都没有（Pod 已经被删），发 `FailedAttachVolume` 事件，消息是 `Waiting for detach for volume "pvc-7c1e2b3a-..." Volume is already exclusively attached to one node, waiting on detach before it can be attached to another node`（第 6–8 行）；
3. 如果还有 Pod 在别的节点上跑，把 Pod 名字写进事件（第 15–18 行起），方便定位是谁占着卷。

源码里没有 "Multi-Attach error" 这个字符串。**旧资料里常见的这个说法在当前代码里对应的事件文本是 `Waiting for detach`，reason 仍是 `FailedAttachVolume`。** 排查时按 `kubectl describe pod` 里的 `Waiting for detach` 搜，比按旧短语搜有效。同一条代码路径在被当作「用户错误」时也有用：一个 Deployment 用同一个 RWO PVC 起多个副本，不同节点上的副本会互相把对方挡在这里。

`SetMultiAttachError` 会给 DSW 里这一条打标记，避免每 100ms 重复发事件；标记在卷离开「多重附着」状态后才会清掉。

## 六、hostpath 与 nfs：一条 VolumeAttachment 的差别

把两份驱动在本篇这条路上的表现并排放，差异只有三个开关，但结果完全不同：

| 维度 | hostpath | nfs |
| --- | --- | --- |
| `CSIDriver.spec.attachRequired` | 未写，默认 `true` | 显式 `false` |
| Controller capabilities 里的 `PUBLISH_UNPUBLISH_VOLUME` | 默认不声明（需 `--enable-attach`） | 不声明 |
| external-attacher 实际用的 handler | trivial handler | 不处理任何 VA |
| AD 控制器是否为它建 VolumeAttachment | 建 | 不建 |
| `status.attachmentMetadata` | 空 map | 不存在这条对象 |
| kubelet 拿到的 `publish_context` | 空 | 空（`skipAttach` 直接返回 nil） |
| 是否给 PV 加 `external-attacher/<driver>` finalizer | 不加 | 不加 |

上表两列里同一个结果（`publish_context` 为空）来自两条不同的路径：hostpath 是「建了 VA，但 trivial handler 只写 `Attached=true`、metadata 为 nil」；nfs 是「压根没有 VA，`getPublishContext` 在第一步就返回」。排查时区分这两种情况的办法是看 `kubectl get volumeattachment` 有没有那条 `csi-<sha256>`：有就是前者，没有就是后者。

这也说明 `attachRequired` 不是「驱动愿不愿意实现 attach」，而是「Kubernetes 要不要为它跑 attach 这一整套」：nfs 存储本身是网络文件系统，多节点同时挂载是常态，`SINGLE_NODE_MULTI_WRITER` 才是它关心的能力；hostpath 是单机目录，语义上应该独占，但它的示例部署选择不实现真正的 publish，让 VolumeAttachment 退化成一条记录。

两种选择都能工作，但错误的组合会出问题：如果 nfs 的 `CSIDriver` 写成 `attachRequired: true`，而驱动又不提供 `PUBLISH_UNPUBLISH_VOLUME`，AD 控制器就会按 RWO 的语义把卷限制在一个节点上，多副本 Pod 会互相 `Waiting for detach`——这是把「共享文件系统」硬塞进「块设备附着」模型的后果。反过来，hostpath 如果关掉 `attachRequired`，同一块卷在两个节点上被 bind 到不同目录也没人拦，数据各写各的副本。

## 七、小结

本篇这一段的主线是两次交接：

1. PV 控制器把 `volumeName` 和 `bind-completed` 写到 PVC 上，调度器 PreBind 的 `checkBindings` 认这两个字段，写完就 `Bind` 落 `spec.nodeName`；
2. AD 控制器读 `spec.nodeName` 把卷加进 DSW，`csi_attacher.Attach` 按 `sha256(handle+driver+node)` 建 VolumeAttachment，external-attacher 把 `status.attached` 写上去，AD 控制器再把它转成 `node.status.volumesAttached`。

两次交接之间没有直接调用，只有对象字段。hostpath 默认用 trivial handler，所以这条链路上的 `ATTACHED=true` 不代表驱动参与过；nfs 连这条链路都没有。本例里只有 `node-1` 上装了驱动，PV 的 `accessible_topology` 也只写了 `node-1`，所以整条附着链路只在这一台机器上发生一次，`pg-0` 重建后仍然是同一个 VA 名字。

到这里，apiserver 里该有的东西都齐了：PVC `Bound`、Pod 有 `nodeName`、VolumeAttachment `Attached`、Node 有 `volumesAttached`。但这些都还只是记录——`node-1` 上的 kubelet 还什么都没做。它收到 `pg-0` 之后怎么把这些记录变成挂载动作，是下一篇 [csi 07 kubelet 的 VolumeManager](/posts/csi-07-kubelet-volume-manager/) 的内容。
