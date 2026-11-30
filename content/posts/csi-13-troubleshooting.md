---
title: 'csi 13 排障：从现象倒推卡在哪一环'
date: 2026-11-29T02:10:00+08:00
draft: false
tags: ["kubernetes", "csi", "存储", "排障", "事件", "日志", "调度器"]
categories: ["存储"]
series: ["csi"]
author: "LinPr"
description: "存储故障的现象大多相似：PVC Pending、Pod ContainerCreating、删除卡住。本篇按「现象 → 先看哪个对象 → 哪个组件的日志 → 源码里哪条分支产生这条消息」的顺序，把 PVC Pending 的五种原因、FailedScheduling 的存储消息、FailedAttachVolume 与多节点争抢、FailedMount 超时、驱动未注册、扩容与删除卡住的源码出处逐条对上，最后给出一张组件 × 日志位置 × 关键字的速查表。"
---

[csi 12](/posts/csi-12-teardown/) 把正常路径走完了：挂载、detach、回收依次发生。本篇反过来，从现象出发，回答「这一步是谁没做完」。两者的分界很清楚：正常路径上每一步都有对象状态作为凭据，故障时凭据缺失，问题就是找出缺在哪一环。

场景是这样坏掉的：`demo` 里的 `pg` 有两个副本，hostpath 驱动按仓库里的 `deploy/kubernetes-latest` 部署——一个 StatefulSet `csi-hostpathplugin`、一个 Pod、七个容器（驱动、liveness-probe、node-driver-registrar，加上 attacher、provisioner、resizer、snapshotter 四个 sidecar；完整清单见[前传 4.3 节](/posts/csi-in-tree-to-csi/)），落在 `node-1` 上。运维升级时把这个 Pod 删掉，它正在重建；`pg-1` 恰好也在这时被重建。调度器只能把它放回 `node-1`（PV 的 `nodeAffinity` 只允许这台机器），kubelet 开始挂载时，注册表里还没有这个驱动。

```text {linenos=inline}
$ kubectl -n demo get pod -o wide
NAME   READY   STATUS              NODE
pg-0   1/1     Running             node-1
pg-1   0/1     ContainerCreating   node-1

$ kubectl -n default get pod -l app.kubernetes.io/name=csi-hostpathplugin
NAME                   READY   STATUS    AGE
csi-hostpathplugin-0   0/1     Pending   8s

$ kubectl -n demo describe pod pg-1 | sed -n '/Events/,$p'
Events:
  Type     Reason       Age   From     Message
  ----     ------       ----  ----     -------
  Warning  FailedMount  6s    kubelet  MountVolume.MountDevice failed for volume "data" :
    kubernetes.io/csi: attacher.MountDevice failed to create newCsiDriverClient:
    driver name hostpath.csi.k8s.io not found in the list of registered CSI drivers
```

三行输出里只有最后一行是有用的线索，前面两项看着都正常：PVC 是 `Bound`，PV 在，`VolumeAttachment` 的 `status.attached` 甚至是 `true`。原因是**控制面上的「已附着」和节点上的「能挂载」由两套记录维护**：前者是 external-attacher 写的对象字段，后者是 kubelet 进程内的注册表，两者之间没有任何同步机制。

这条消息本身被 kubelet 当成可重试的失败（`NewTransientOperationFailure`），退避之后会再试一次。驱动 Pod 起来、registrar 完成注册之后，`pg-1` 通常会自己走到 `Running`；只有一直不恢复时，才需要在 registrar 上找原因。

这类消息只给出最后一层的原因，前面的阶段都是成功的。要把现象和组件对上，需要知道每条消息是哪段代码发出来的、它依赖哪个对象的状态。图 13-1 是这张对照表：

{{< figure src="/images/posts/csi/13-troubleshoot-map.svg" link="/images/posts/csi/13-troubleshoot-map.svg" caption="从现象倒推：每一行是一类现象，从左到右依次是下一个该打开的对象、负责的组件和产生这条消息的源码位置（点击查看大图）" >}}

## 一、先确定问题在哪一层

### 1.1 对象的顺序就是排查的顺序

存储链路上的对象有严格的先后关系，任何一个卡住，它后面的对象都不会出现。所以第一步不是搜日志，而是确认链条走到哪一格：

1. PVC 是否 `Bound`，没绑定之前，Pod 不可能被调度到能挂载它的节点上；
2. PV 是否存在且 `Bound`，动态供给失败时 PV 根本不会出现；
3. Pod 是否拿到 `spec.nodeName`，调度失败和挂载失败是两个完全不同的排查方向；
4. `VolumeAttachment` 是否存在且 `status.attached: true`；
5. `node.status.volumesAttached` 与 `volumesInUse` 里有没有这块卷；
6. 容器是否创建，卡在 `ContainerCreating` 说明 kubelet 的挂载没完成。

这六个格子分别由 PV 控制器、external-provisioner、调度器、attacher、AD 控制器和 kubelet 写入，同一个组件可能负责不止一格。**排障的依据是字段有没有值**。

这套顺序之所以有效，是因为每个字段只有一个写入者：`spec.nodeName` 只由调度器写，`VolumeAttachment.status` 只由 attacher 写，`node.status.volumesInUse` 只由 kubelet 写。字段有值就说明对应的组件已经完成了它的那一步，字段缺值就是那个组件没做完。日志只是用来解释「为什么没做完」，不是用来猜「谁没做完」。

### 1.2 消息的两种来源

同一条现象可能由两种方式暴露出来，来源不同，找到源码的方法也不同：

1. Event：`kubectl describe` 或 `kubectl get events` 里的 `Reason` 加 `Message`，按 `Reason` 常量名搜 `pkg/controller/volume/events` 或 `pkg/kubelet/events`；
2. 日志：组件的 stdout，带 `I0101 …` 前缀，按消息里的固定部分搜对应仓库。

事件里的 `Message` 有两种写法。一种是常量，比如 `volume is still in use by node, according to Node status`，这类直接全文搜索就能定位；另一种是格式化字符串，对象名、节点名都被拼了进去，要先按其中的固定部分（比如 `waiting for detach before it can be attached`）搜到 `fmt.Sprintf`，再看它有几个参数。

## 二、PVC 一直 Pending

### 2.1 延迟绑定：等第一个消费者

`WaitForFirstConsumer` 下 PVC 刚创建就是 `Pending`，这是正常的。PVC 事件里能看到一句 `waiting for first consumer to be created before binding`，出处是 `pkg/controller/volume/persistentvolume/pv_controller.go`：

```go {linenos=inline}
// pkg/controller/volume/persistentvolume/pv_controller.go
func (ctrl *PersistentVolumeController) emitEventForUnboundDelayBindingClaim(claim *v1.PersistentVolumeClaim) error {
	reason := events.WaitForFirstConsumer
	message := "waiting for first consumer to be created before binding"
	podNames, err := ctrl.findNonScheduledPodsByPVC(claim)
	if err != nil {
		return err
	}
	if len(podNames) > 0 {
		reason = events.WaitForPodScheduled
		if len(podNames) > 1 {
			// Although only one pod is taken into account in
			// volume scheduling, more than one pods can reference
			// the PVC at the same time. We can't know which pod is
			// used in scheduling, all pods are included.
			message = fmt.Sprintf("waiting for pods %s to be scheduled", strings.Join(podNames, ","))
		} else {
			message = fmt.Sprintf("waiting for pod %s to be scheduled", podNames[0])
		}
	}
	ctrl.eventRecorder.Event(claim, v1.EventTypeNormal, reason, message)
	return nil
}
```

三种原因对应三条消息：

1. 没有任何 Pod 引用这个 PVC，`reason` 是 `WaitForFirstConsumer`（第 3–4 行）；
2. 有 Pod 引用但没拿到 `nodeName`，`reason` 变成 `WaitForPodScheduled`，消息是 `waiting for pod pg-1 to be scheduled`（第 9–19 行）；
3. 有多个 Pod 引用，消息用逗号连起来（第 11–16 行）。

这三种情况的共同点是：PVC 本身没有坏，坏的是它前面的那一步。`WaitForFirstConsumer` 在等 Pod，`WaitForPodScheduled` 在等调度器，而调度器又在等别的条件，环环相扣。排查时不要盯着 PVC 看，顺着它等的东西往下找。

**三种都是 Normal 事件，说明 PV 控制器认为「还没轮到它」**。真正的故障在这条事件之后：Pod 为什么一直不被调度。

### 2.2 动态供给：等外部 provisioner

PVC 有了 StorageClass、PV 控制器又不该延迟绑定时，会调用 `provisionClaim`。CSI 卷的 provisioner 名字不是 `kubernetes.io/` 开头，所以 `findProvisionablePlugin` 直接返回 `nil, class, nil`，PV 控制器只留一条事件就收工：

```go {linenos=inline}
// pkg/controller/volume/persistentvolume/pv_controller.go
	claim = newClaim
	msg := fmt.Sprintf("Waiting for a volume to be created either by the external provisioner '%s' "+
		"or manually by the system administrator. If volume creation is delayed, please verify that "+
		"the provisioner is running and correctly registered.", provisionerName)
	// External provisioner has been requested for provisioning the volume
	// Report an event and wait for external provisioner to finish
	ctrl.eventRecorder.Event(claim, v1.EventTypeNormal, events.ExternalProvisioning, msg)
	// ...
```

这条 `ExternalProvisioning` 事件会周期性重复，`provisionerName` 就是 `storageclass.provisioner` 的值，比如 `hostpath.csi.k8s.io`。事件里那句 `please verify that the provisioner is running and correctly registered` 已经是运维提示，但很多人会忽略掉后半句：**provisioner 名字必须和 external-provisioner 启动时用的 `--name` 或驱动名一致**，否则那一份 sidecar 根本不会看这个 PVC。

### 2.3 供给失败：ProvisioningFailed 里才是真错误

`ProvisioningFailed` 有两种来源，先分清是谁发的：

1. PV 控制器自己发的，比如 StorageClass 不存在、找不到可用的 provisioner 插件。前者的事件内容是 `storageclass.storage.k8s.io "csi-hostpath-sc" not found`，来自 `findProvisionablePlugin` 里 `classLister.Get` 的返回值；
2. external-provisioner 的库发的，内容是 `err.Error()`，也就是驱动返回的 gRPC 错误。比如 hostpath 容量超限时是 `rpc error: code = OutOfRange desc = Requested capacity 53687091200 exceeds maximum allowed 34359738368`。

库这边有两条分支，事件文本能直接区分：

1. `Volume provisioning failed with infeasible error. Retries will be delayed. …`：驱动返回了 `codes.InvalidArgument`，库把它放进 slowSet，退避时间拉长；
2. 其他 `err.Error()`：普通失败，交给 `checkError` 决定状态。

**`checkError` 决定「这次失败算不算终态」，它只看 gRPC 状态码**：

1. `ResourceExhausted` 且驱动声明了 `VOLUME_ACCESSIBILITY_CONSTRAINTS`、PVC 已有 `selected-node` 时（`mayReschedule`）返回 `ProvisioningReschedule`，库会删掉 PVC 上的 `selected-node` 注解，让调度器换节点重来；不满足时按终态处理。
2. `Canceled`、`DeadlineExceeded`、`Unavailable`、`Aborted` 返回 `ProvisioningInBackground`，库假定「上一次 CreateVolume 可能还在跑」，继续等；
3. 其余错误返回 `ProvisioningFinished`，等 PVC 下次变更再试。

所以看到 PVC 上的 `volume.kubernetes.io/selected-node` 注解反复消失，说明驱动在返回 `ResourceExhausted`，问题多半是节点的存储容量，而不是 controller 本身。

反过来，注解**一直不消失**、事件却在重复，也有一种典型情况：驱动没有部署到调度器选中的节点。本系列的单 Pod hostpath 在两节点集群里就会撞上（[00 篇 1.4 节](/posts/csi-00-overview/)）：

```text {linenos=inline}
$ kubectl -n demo get pvc data-pg-0 -o jsonpath='{.metadata.annotations.volume\.kubernetes\.io/selected-node}{"\n"}'
node-2

$ kubectl -n demo describe pvc data-pg-0 | sed -n '/Events/,$p'
  Warning  ProvisioningFailed  12s (x7 over 3m)  hostpath.csi.k8s.io_csi-hostpathplugin-0_<id>  error generating accessibility requirements: no topology key found for node node-2
```

两段输出要连起来读：

1. 第 2 行说明调度器选了 `node-2`。调度器不看 CSINode，`node-2` 上没有驱动也照样能通过 Filter。
2. 第 5 行的错误来自 provisioner 的 `GenerateAccessibilityRequirements`：`node-2` 的 CSINode 里没有这个驱动的拓扑键。它被映射成 `ProvisioningNoChange`，不是 `ProvisioningReschedule`，所以注解不会被删，`(x7 over 3m)` 会一直涨。
3. 调度器重试时看到 PVC 已有 `selected-node: node-2`，也只放行 `node-2`。两边互相等，不会自愈。

修法有两种：短期删掉这个注解（`kubectl annotate pvc data-pg-0 volume.kubernetes.io/selected-node-`），让调度器重新选；长期把驱动改成每节点一个 DaemonSet，让每台机器的 CSINode 都有拓扑键。

### 2.4 其余两种 Pending

还有两种情况会表现为 Pending，但和 provisioner 无关：

1. PVC 指定了 `volumeName` 但那个 PV 已经被别的 PVC 占用，事件是 `FailedBinding`，内容是 `volume "pv-xxx" already bound to a different claim.`；
2. 完全没有 StorageClass，也没有可匹配的现成 PV，事件是 `no persistent volumes available for this claim and no storage class is set`。

前者是用户写错了 `volumeName`，后者通常是 StatefulSet 的 `volumeClaimTemplates` 里漏了 `storageClassName`，而集群又没有默认 StorageClass。

两种 `FailedBinding` 都是 Warning 事件且只在同步时发一次，不像 `ExternalProvisioning` 那样周期性重复。事件少不代表问题轻：它说明 PV 控制器连「交给谁供给」这一步都没走到，先修对象本身。

### 2.5 分清「没人领」和「领了但失败」

PVC 的事件里同时出现 `ExternalProvisioning` 和 `Provisioning` 时，说明两件事都发生了：前者是 PV 控制器在等，后者是 external-provisioner 真的接手了。两条事件的时间差很有用：

1. 只有 `ExternalProvisioning`、始终没有 `Provisioning`：没有任何 provisioner 认领这个 PVC。检查 StorageClass 的 `provisioner` 名与 sidecar 的 `--name` 是否一致，以及 sidecar 是否在跑；
2. 有 `Provisioning` 但随后是 `ProvisioningFailed`：provisioner 领了，调用 `CreateVolume` 失败，去读失败消息里的 gRPC 码；
3. 两条都有、之后没有任何事件，PVC 却仍是 `Pending`：provisioner 的调用还在进行，或者它已经成功但 PV 的 `claimRef` 没对上，去看 PV 对象是否存在。

`Provisioning` 这条 Normal 事件来自库的 `provisionClaimOperation`，内容是 `External provisioner is provisioning volume for claim "demo/data-pg-1"`。它不保证成功，只说明请求进了驱动的 `CreateVolume`。

## 三、Pod Pending：FailedScheduling 里的存储消息

### 3.1 消息来自调度器的 Filter

`FailedScheduling` 的 message 由调度框架拼出来，格式是 `0/N nodes are available: <各节点的失败原因>.`。存储相关的部分来自 `pkg/scheduler/framework/plugins/volumebinding/binder.go` 里四个常量：

| 消息 | 常量 | 触发条件 |
| --- | --- | --- |
| `node(s) didn't find available persistent volumes to bind` | `ErrReasonBindConflict` | PreBind 后 PV 仍未绑定 |
| `node(s) didn't match PersistentVolume's node affinity` | `ErrReasonNodeConflict` | PV 的 `nodeAffinity` 与节点不匹配 |
| `node(s) did not have enough free storage` | `ErrReasonNotEnoughSpace` | `CSIStorageCapacity` 不够 |
| `node(s) unavailable due to one or more pvc(s) bound to non-existent pv(s)` | `ErrReasonPVNotExist` | PVC 的 `volumeName` 指向不存在的 PV |

这段消息只列失败的节点，通过 Filter 的节点不会出现在里面。所以「0/2 nodes are available」后面跟着几条原因，就说明有几台机器被挡在门外；如果一台都没通过，原因列表会覆盖所有节点，读的时候按节点数量对一遍，就能知道每台机器各自卡在哪。读消息的顺序是「先看总数，再看每种原因的数量，最后看原因本身」。

**这四个常量加上 PreFilter 的两条，就是「节点都不可用」那段消息里所有与存储有关的内容**。PreFilter 的两条失败码是 `UnschedulableAndUnresolvable`，重启调度也不会变：

1. `pod has unbound immediate PersistentVolumeClaims`，PVC 的 `volumeBindingMode` 是 `Immediate` 却没绑上；
2. `persistentvolumeclaim "data-pg-1" is being deleted`，PVC 带着 `deletionTimestamp`。

### 3.2 等待超时的那条消息

`WaitForFirstConsumer` 失败时更常见的形态是：调度器选中了节点，写了 `volume.kubernetes.io/selected-node`，然后在 PreBind 里等 PV 出现，一直等到 `bindTimeoutSeconds` 用完。这时 Pod 上的事件不是「节点都不满足」，而是 PreBind 的错误：

```text {linenos=inline}
Warning  FailedScheduling  running PreBind plugin "VolumeBinding": binding volumes: context deadline exceeded
```

**这里没有「超时」这个中文词，超时以 `context deadline exceeded` 的形式出现**。消息由两段拼接而成：

1. `running PreBind plugin "VolumeBinding"` 来自调度框架，`pkg/scheduler/framework/runtime/framework.go` 在调用每个 PreBind 插件时用 `%w` 包了一层；
2. `binding volumes: context deadline exceeded` 来自 `pkg/scheduler/framework/plugins/volumebinding/binder.go` 的 `BindPodVolumes`，它用 `wait.PollUntilContextTimeout` 每秒查一次 `checkBindings`，超时时间来自 `bindTimeoutSeconds`，默认 600 秒，定义在 `pkg/scheduler/apis/config/v1/defaults.go`。

`checkBindings` 返回的错误直接指向不同原因：

1. `provisioning failed for PVC %q`：PVC 上的 `volume.kubernetes.io/selected-node` 注解被删了，说明 provisioner 放弃了这次供给；
2. `ClaimRef got reset for pv %q`：PV 的 `claimRef` 被别的对象改过，通常是有人手动介入；
3. `pv %q node affinity doesn't match node %q`：供给出来的 PV 拓扑与选中节点不一致，常见于驱动返回的 `accessible_topology` 写错。

只有第一种是 provisioner 侧的常态，后两种都意味着有人或某个控制器在改对象。信号也很直接：前者的 PVC 事件里有 `ProvisioningFailed`，后两者没有。

## 四、FailedAttachVolume：绕过了调度器会发生什么

### 4.1 本例里为什么见不到跨节点争抢

先排除一个常见的误解：这个环境里不会出现「两个节点同时挂一块 RWO 卷」。原因有三条：

1. StatefulSet 的每个副本有独立 PVC，`data-pg-0` 和 `data-pg-1` 是两块卷，不会共享；
2. 即使两个 Pod 引用同一个 PVC，hostpath 的 PV 带 `nodeAffinity`，只允许 `node-1`，调度器会把两个 Pod 都放到 `node-1`，不会产生跨节点的第二次 attach；
3. 于是 `FailedAttachVolume` 里的多附着消息，只在绕过调度器、或者驱动不提供拓扑信息时才看得到。

触发条件很具体：Pod 的 `spec.nodeName` 直接写死成 `node-2`，调度器完全不知道有这个 Pod。

```yaml {linenos=inline}
# 绕过调度器的 Pod（只用于观察现象，生产环境不要这么写）
apiVersion: v1
kind: Pod
metadata:
  name: pg-debug
  namespace: demo
spec:
  nodeName: node-2          # 调度器不参与，直接指定节点
  containers:
  - name: shell
    image: busybox
    command: ["sleep", "3600"]
    volumeMounts:
    - name: data
      mountPath: /data
  volumes:
  - name: data
    persistentVolumeClaim:
      claimName: data-pg-0  # 同一块 RWO 卷，已经挂在 node-1
```

两个 kubelet 会同时想要这块卷：`node-1` 上的 `pg-0` 正在用，`node-2` 上的 `pg-debug` 也开工。AD 控制器按 ASW 里的记录发现卷已经附着在 `node-1`，而 RWO 不允许第二处附着，于是在 `pg-debug` 上发 `FailedAttachVolume`：

```go {linenos=inline}
// pkg/controller/volume/attachdetach/reconciler/reconciler.go
		var msg string
		if len(localPodNames) > 0 {
			msg = fmt.Sprintf("Volume is already used by pod(s) %s", strings.Join(localPodNames, ", "))
			if otherPods > 0 {
				msg = fmt.Sprintf("%s and %d pod(s) in different namespaces", msg, otherPods)
			}
		} else {
			// No local pods, there are pods only in different namespaces.
			msg = fmt.Sprintf("Volume is already used by %d pod(s) in different namespaces", otherPods)
		}
		simpleMsg, _ := volumeToAttach.GenerateMsg("Waiting for detach", msg)
		rc.recorder.Eventf(scheduledPod, v1.EventTypeWarning, kevents.FailedAttachVolume, "%s", simpleMsg)
		// ...
```

`GenerateMsg` 的格式是 `%v for volume %q %v`，三个参数依次是前缀 `Waiting for detach`、VolumeSpec 名、上面拼出来的 `msg`（第 12 行）。所以 `pg-debug` 上的事件是：

```text {linenos=inline}
Warning  FailedAttachVolume  Waiting for detach for volume "data" Volume is already used by pod(s) pg-0
```

同一段逻辑还有一条分支（`reportMultiAttachError` 的 else 分支，即上面 go 代码块第 8–11 行）：如果持有卷的那个 Pod 已经删掉，`GetVolumePodsOnNodes` 返回空，消息变成 `Volume is already exclusively attached to one node, waiting on detach before it can be attached to another node`。这条分支说明**卷还挂在旧节点上，但已经没有 Pod 用它**，正常几秒内就会 detach 完；一直停在这里，说明旧节点的 kubelet 没拆干净。

### 4.2 同一个 Pod 上的第二条消息

AD 控制器拦住的是「附着」，kubelet 拦住的是「挂载」，两者依据不同。`node-2` 上的 kubelet 拿到 `pg-debug` 之后，第一件事是查 PV 的 `nodeAffinity`：

```go {linenos=inline}
// pkg/volume/util/operationexecutor/operation_generator.go
func checkNodeAffinity(og *operationGenerator, volumeToMount VolumeToMount) error {
	pv := volumeToMount.VolumeSpec.PersistentVolume
	if pv != nil {
		nodeLabels, err := og.volumePluginMgr.Host.GetNodeLabels()
		if err != nil {
			return err
		}
		err = storagehelpers.CheckNodeAffinity(pv, nodeLabels)
		if err != nil {
			return err
		}
	}
	return nil
}
```

`CheckNodeAffinity` 在 `pv.Spec.NodeAffinity != nil` 且没有任何 `NodeSelectorTerms` 匹配当前节点时返回 `no matching NodeSelectorTerms`。所以 `pg-debug` 上还会有一条：

```text {linenos=inline}
Warning  FailedMount  MountVolume.NodeAffinity check failed for volume "data" : no matching NodeSelectorTerms
```

两条消息合起来正好说明调度器平时做了什么：**调度器既替 Pod 选节点，也替卷选节点**，绕过第一件事，第二件事就会在 kubelet 上暴露出来。修法是删掉 `pg-debug` 重新建一个不带 `nodeName` 的 Pod，让 `VolumeBinding` 决定位置。

### 4.3 attach 本身失败

还有一种 `FailedAttachVolume` 来自 attach 调用的返回值，事件文本是 `AttachVolume.Attach failed for volume "data" : <err>`，由 `operation_generator.go` 的 `GenerateError` 生成。`<err>` 可能是：

1. `kubernetes.io/csi: attacher.Attach failed: ...`，`csiAttacher.Attach` 建 `VolumeAttachment` 失败；
2. `timed out waiting for external-attacher of <driver> CSI driver to attach volume <volumeHandle>`，attacher 在两分钟内没把 `status.attached` 置真；
3. attacher 写进 `VolumeAttachment.status.attachError.Message` 的内容，`verifyAttachmentStatus` 会把它原样返回。

第 2 条对 hostpath 不会发生：它没有声明 `PUBLISH_UNPUBLISH_VOLUME`，attacher 用的是 `trivialHandler`，启动后立刻把 `status.attached` 置真，不等驱动。声明了这项能力的驱动（比如某些云厂商驱动）才会出现两分钟超时。

第 3 条最有用：`kubectl get volumeattachment csi-<hash> -o yaml` 的 `status.attachError` 里是驱动自己的报错，比 Pod 事件更完整。事件里只有 `err.Error()`，而 `attachError` 还带 `time`。

## 五、FailedMount：驱动不见了

挂载失败在事件上有两种 reason，区别在于是「附着」还是「挂载」出了问题：`FailedAttachVolume` 由 AD 控制器或 attach 操作发出，`FailedMount` 由 kubelet 的挂载操作发出。同一个 Pod 上可能先后出现两者，顺序通常是先 attach 后 mount——这也是排查时的天然分层：先确认 `VolumeAttachment` 是否 `attached`，再去看 kubelet 的挂载日志。

### 5.1 最容易被搜到的一条消息

```text {linenos=inline}
MountVolume.MountDevice failed for volume "data" : kubernetes.io/csi:
attacher.MountDevice failed to create newCsiDriverClient: driver name hostpath.csi.k8s.io
not found in the list of registered CSI drivers
```

这条消息有三层，从外到里分别是 kubelet 的操作名、CSI 插件的包装和具体错误：

1. `MountVolume.MountDevice failed` 是 `operation_generator.go` 里 `GenerateMountVolumeFunc` 的固定前缀；
2. `kubernetes.io/csi: attacher.MountDevice failed to create newCsiDriverClient` 来自 `csi_attacher.go` 的 `MountDevice`，它用 `NewTransientOperationFailure` 包了一层；
3. `driver name ... not found in the list of registered CSI drivers` 来自 `csi_client.go` 的 `newCsiDriverClient`，也就是下面这段的第 7–10 行：

```go {linenos=inline}
// pkg/volume/csi/csi_client.go
func newCsiDriverClient(driverName csiDriverName) (*csiDriverClient, error) {
	if driverName == "" {
		return nil, fmt.Errorf("driver name is empty")
	}

	existingDriver, driverExists := csiDrivers.Get(string(driverName))
	if !driverExists {
		return nil, fmt.Errorf("driver name %s not found in the list of registered CSI drivers", driverName)
	}

	return newCsiDriverClientForEndpoint(driverName, existingDriver.endpoint), nil
}
```

`csiDrivers` 是 kubelet 进程内的注册表，只有 node-driver-registrar 通过插件注册流程调用 kubelet 的 `RegistrationHandler.RegisterPlugin` 之后才会写入。所以这条消息的含义非常确定：**这个节点上的 kubelet 没有完成该驱动的注册**，和 apiserver 里有没有 CSIDriver 对象、和 controller 侧能不能供给都没有关系。

同一次失败会在三个地方留下记录，内容侧重不同：

| 位置 | 内容 | 能排除什么 |
| --- | --- | --- |
| Pod 事件 | `MountVolume.MountDevice failed ... not found in the list of registered CSI drivers` | 直接定位到 kubelet 与驱动注册 |
| kubelet 日志 | 同样一句话，加上前后的重试记录与间隔 | 判断是持续失败还是几秒内自愈 |
| `VolumeAttachment` | `status.attached: true`，`status.attachError` 为空 | 排除 attacher 与驱动 Controller 侧的失败 |

第三行是这个场景的关键：既然 `attached` 已经是 `true`，attach 就已经完成，问题只可能在节点侧。反过来，如果 `attachError` 有内容，先去读那条消息，别在 kubelet 上花时间。

排查顺序是固定的：

1. `kubectl -n default get pod csi-hostpathplugin-0` 看驱动 Pod 是否 `Running` 且 `READY 1/1`——七个容器全起来才算；
2. Pod 在跑但没注册，看 registrar 容器的日志里有没有 `Registration Server started`，以及 `Health check failed` 一类的报错；
3. 还不行，看 `node-1` 上 `/var/lib/kubelet/plugins_registry/hostpath.csi.k8s.io-reg.sock` 是否存在，registrar 的 `buildSocketPath` 就是按 `<driver 名>-reg.sock` 拼的；
4. 最后看驱动容器本身：`kubectl -n default logs csi-hostpathplugin-0 -c hostpath`，socket 没在监听时 registrar 注册也会失败。

### 5.2 聚合消息与它的前提

`ContainerCreating` 卡住时常见的另一条事件是：

```text {linenos=inline}
Unable to attach or mount volumes: unmounted volumes=[data],
unattached volumes=[data kube-api-access-xxxxx], failed to process volumes=[]:
error processing PVC demo/data-pg-1: persistentvolumeclaim "data-pg-1" not found
```

`Unable to attach or mount volumes` 由 `pkg/kubelet/kubelet.go` 发出，后面的三段来自 `volume_manager.go` 的 `WaitForAttachAndMount`：`getUnmountedVolumes`、`getUnattachedVolumes`、`getVolumesNotInDSW`，最后用 `%w` 接上真正的原因。

```go {linenos=inline}
// pkg/kubelet/volumemanager/volume_manager.go
		return fmt.Errorf(
			"unmounted volumes=%v, unattached volumes=%v, failed to process volumes=%v: %w",
			unmountedVolumes,
			unattachedVolumes,
			volumesNotInDSW,
			err)
		// ...
```

三段列表的含义分别是：期望挂载但 ASW 里没有（`unmounted volumes`）、期望附着但 ASW 里没有（`unattached volumes`）、根本不在 desiredStateOfWorld 里（`failed to process volumes`）。第三段非空时，问题在 populator 构造 volume spec 的阶段，而不是挂载。

这条事件有一个前提，源码里写得很清楚：

```go {linenos=inline}
// pkg/kubelet/kubelet.go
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

第 9 行的 `wait.Interrupted(err)` 判断的是「这次失败是不是超时」，它同时认 `context.Canceled` 和 `context.DeadlineExceeded`。`WaitForAttachAndMount` 的超时时间 `podAttachAndMountTimeout` 是 2 分 3 秒，超时返回的错误会被认定为 interrupted，此时 kubelet 只写日志、不发事件。

`WaitForAttachAndMount` 每次调用都会先 `ReprocessPod`，也就是让 populator 重新检查这个 Pod 的卷。所以超时之后不是「什么都不做」，下一轮 `SyncPod` 会重新进来再等两分钟。一个卡住的 Pod 会一直处在这个循环里，直到卷挂上、Pod 被删掉，或者 `SyncPod` 因为别的原因退出。

**所以「挂载超时」本身不会出现在 Pod 事件里，能看到的事件都来自更具体的失败**：`MountVolume.MountDevice failed` 是每次挂载尝试失败时发的，`Unable to attach or mount volumes` 是 desiredStateOfWorld 里积攒了 Pod 级错误时发的。只盯着事件会漏掉纯超时的情况，那时要看 kubelet 日志里的 `Unable to attach or mount volumes for pod; skipping pod`。

## 六、扩容与删除卡住

### 6.1 扩容：卡在控制器侧还是节点侧

扩容的进度写在 PVC 的 `status.allocatedResourceStatuses` 里，值决定下一步该看谁：

| `allocatedResourceStatuses[storage]` | 卡在谁 | 看什么 |
| --- | --- | --- |
| `ControllerResizeInProgress` | csi-resizer | PVC 事件 `VolumeResizeFailed`，或 resizer 日志 `resize volume ... failed` |
| `NodeResizePending` | kubelet | Pod 事件 `VolumeResizeFailed`，`MountVolume.NodeExpandVolume failed` |
| `NodeResizeInProgress` | kubelet | kubelet 日志里的 `NodeExpandVolume` |
| 没有状态但 `spec` > `status.capacity` | in-tree 的 expand 控制器 | PVC 事件 `ExternalExpanding` |

`ExternalExpanding` 的内容是 `waiting for an external controller to expand this PVC`，来自 `pkg/controller/volume/expand/expand_controller.go`。它是 Normal 事件，含义是「CSI 卷不归 in-tree 控制器管」，不是错误。

判断扩容有没有在推进，最快的办法是同时看 PVC 的两个字段：`spec.resources.requests.storage` 是用户要的大小，`status.capacity.storage` 是实际可用的大小，两者的差决定还要不要继续等；`status.allocatedResourceStatuses` 则告诉你卡在哪一段。四个值对应四段不同的代码路径，混在一起看只会得到「还在扩容」这种没有信息量的结论。

resizer 侧最常见的失败是离线扩容限制，事件是 `VolumeResizeFailed`：

```go {linenos=inline}
// pkg/controller/expand_and_recover.go
	if ctrl.usedPVCs.hasInUseErrors(pvc) && ctrl.usedPVCs.checkForUse(pvc) {
		// Record an event to indicate that resizer is not expanding the pvc
		msg := fmt.Sprintf("Unable to expand %s because CSI driver %s only supports offline expansion and volume is currently in-use", klog.KObj(pvc), ctrl.resizer.Name())
		ctrl.eventRecorder.Event(pvc, v1.EventTypeWarning, util.VolumeResizeFailed, msg)
		return pvc, pv, errors.New(msg), resizeNotCalled
	}
```

第 2 行的 `hasInUseErrors` 只有在驱动返回过 `codes.FailedPrecondition` 之后才会置位——`inUseError(err)` 就是只认这一个码的判断函数，`callResizeOnPlugin` 在它返回真时把 PVC 记进 `usedPVCs`。**所以驱动返回的原话只出现一次，之后就变成 resizer 自己的解读**。修掉的办法只有一个：把用这个 PVC 的 Pod 删掉，扩容完成后再建回来。

节点侧扩容失败时，事件来自 kubelet 的 `operation_generator.go`：`NodeExpandVolume.NodeExpandVolume failed for volume "data" : <err>`，PVC 和 Pod 上各发一条，`Reason` 都是 `VolumeResizeFailed`。这一条常见于文件系统层面，比如 `resize2fs` 找不到设备，或者驱动忘了实现 `NodeExpandVolume` 而 `ControllerExpandVolume` 返回了 `node_expansion_required: true`。

### 6.2 删除卡住：按 finalizer 分工

删除链路上的三处卡点，消息各不相同：

1. PVC 停在 `Terminating`：pvc-protection 的日志里是 `Keeping PVC because it is being used`，按第 12 篇的判定，只有已调度的 Pod 引用才算「在用」；
2. PV 停在 `Terminating`：`kubectl get pv -o yaml` 看 `finalizers`。有 `external-provisioner.volume.kubernetes.io/finalizer` 时，provisioner 日志里会有 `Volume deletion postponed` 或 `Volume deletion failed`，事件分别是 `VolumeDelete` 与 `VolumeFailedDelete`，都由库的 `deleteVolumeOperation` 发出；
3. `VolumeAttachment` 停在 `Terminating`：attacher 把失败写进 `status.detachError`，Pod 侧的事件是 `DetachVolume.Detach failed`，而 AD 控制器自己的日志里是 `volume is still in use by node, according to Node status`。

**三条里只有第 3 条有结构化的第一手材料：`VolumeAttachment.status.detachError`**。源码里 `saveDetachError` 只写两个字段：`Message` 是 `failed to detach: <驱动返回的错误>`，`Time` 是失败时刻。拿到了驱动的原话，剩下的问题和 attach 失败一样，去驱动的 `ControllerUnpublishVolume` 里找。

### 6.3 删除卡住时先看哪个对象

上一节是从消息出发，这一节反过来从对象出发，两者说的是同一批失败。三个对象的删除各有各的拦路者，先看 `finalizers` 字段能省掉一半时间：

| 对象状态 | 先看 | 再看的日志 |
| --- | --- | --- |
| PVC `Terminating` | `finalizers` 里有 `kubernetes.io/pvc-protection` | controller-manager 里的 `Keeping PVC because it is being used` |
| PV `Terminating` | `finalizers` 里有 `kubernetes.io/pv-protection` | 同上的 `Keeping PV because it is being used`，以及 `phase` 是否还是 `Bound` |
| PV `Terminating` | `finalizers` 里有 `external-provisioner.volume.kubernetes.io/finalizer` | provisioner 容器的 `Volume deletion postponed` / `Volume deletion failed` |
| `VolumeAttachment` `Terminating` | `status.detachError` | attacher 容器的 `failed to detach` |

同一块 PV 上可能同时挂着后两个 finalizer，此时先看 pv-protection：它在准入时就加上，`phase` 一变就放行；provisioner 的 finalizer 只有在 `DeleteVolume` 成功之后才摘，后者才是需要驱动配合的那一个。

## 七、速查表

### 7.1 组件 × 日志位置 × 关键字

表里的「日志位置」是按默认部署写的：hostpath 的 sidecar 与驱动在同一个 Pod 的不同容器里，nfs 的 provisioner 是独立 Deployment。`-c` 后面是容器名，用 `kubectl logs <pod> -c <容器>` 取。

| 组件 | 日志位置 | 关键字 |
| --- | --- | --- |
| kube-scheduler | `kube-system` 下 scheduler Pod | `FailedScheduling`、`binding volumes`、`didn't find available persistent volumes`、`didn't match PersistentVolume's node affinity` |
| kube-controller-manager | `kube-system` 下 controller-manager Pod | `Volume is released and reclaim policy will be executed`、`Keeping PVC because it is being used`、`Keeping PV because it is being used`、`Cannot detach volume because it is still mounted`、`External deleter for volume requested` |
| kubelet | 节点上 `journalctl -u kubelet` | `Register new plugin`、`MountVolume.`、`Unable to attach or mount volumes`、`not found in the list of registered CSI drivers`、`Pod termination unmounted volumes`、`NodeExpandVolume failed` |
| node-driver-registrar | 驱动 Pod 的 `node-driver-registrar` 容器 | `Registration Server started`、`Health check failed`、`invalid driver name` |
| external-provisioner | 驱动 Pod 或独立 Deployment 的 `csi-provisioner` 容器 | `Provisioning`、`ProvisioningFailed`、`VolumeFailedDelete`、`shouldDelete is false`、`waiting for detach` |
| external-attacher | 驱动 Pod 的 `csi-attacher` 容器 | `failed to detach`、`Finalizer removed`、`Marked VolumeAttachment as attached` |
| external-resizer | 驱动 Pod 的 `csi-resizer` 容器 | `External resizer is resizing volume`、`resize volume`、`Unable to expand` |
| external-snapshotter | 驱动 Pod 的 `csi-snapshotter` 容器 | `could not sync content`、`error getting content` |
| hostpath 驱动 | 驱动 Pod 的 `hostpath` 容器 | `volume id ... does not exist in the volumes list`、`still used (attached`、`deleted hostpath volume` |
| nfs 驱动 | 驱动 Pod 的 `nfs` 容器 | `failed to get nfs volume for volume id`、`is set to retain`、`removing subdirectory` |

两张表要配合用：先用图 13-1 找到组件，再在 7.1 里按组件找关键字。**不要反过来先 grep 全集群日志**，同一个消息可能被多个组件重复打印（比如 `VolumeResizeFailed` 在 resizer 和 kubelet 都会出现），先定位组件能省掉大部分噪音。

### 7.2 一次完整的排查路径

回到开头的 `pg-1`，按顺序走一遍：

1. `kubectl -n demo get pvc data-pg-1 -o wide` 确认 `Bound`、`VOLUME` 一列有值，排除供给问题；
2. `kubectl -n demo get pod pg-1 -o wide` 看 `NODE`，本例是 `node-1`，与 PV 的 `nodeAffinity` 一致，排除拓扑问题；
3. `kubectl -n demo describe pod pg-1` 拿到 `MountVolume.MountDevice failed ... driver name hostpath.csi.k8s.io not found`；
4. `kubectl -n default get pod csi-hostpathplugin-0` 确认驱动 Pod 正在重建，`READY` 还不到 `1/1`；
5. `kubectl -n default logs csi-hostpathplugin-0 -c node-driver-registrar` 等 `Registration Server started` 出现，再看 `pg-1` 是否恢复。

这五步结束时，结论是「驱动 Pod 正在重建，`node-1` 的 kubelet 还没有这个驱动的注册信息」，修法是等 Pod 起完，顺便确认它没有再崩。第 4 步用 `kubectl get pod` 而不是 `kubectl get statefulset`：StatefulSet 的 `READY` 只统计已就绪的副本数，卡在 `CrashLoopBackOff` 时要看 Pod 的 `READY` 列和重启次数。

## 结语

存储故障的排查路径，本质上是沿着对象的创建顺序往回走：

1. PVC `Pending` 时，问题在 PV 控制器或 external-provisioner，看 `WaitForFirstConsumer`、`ExternalProvisioning`、`ProvisioningFailed` 三种事件；
2. Pod `Pending` 时，问题在调度器的 `VolumeBinding`，看四个 `ErrReason` 常量与 PreBind 的超时错误；
3. Pod `ContainerCreating` 且事件是 `FailedAttachVolume`，先分清是 AD 控制器拒绝（多附着、绕过调度器）还是 attach 调用失败，后者看 `VolumeAttachment.status.attachError`；
4. 事件是 `FailedMount`，问题在 kubelet 与驱动注册，看 `driver name ... not found in the list of registered CSI drivers` 这类消息；
5. PVC 扩容或删除卡住，问题在 resizer、pvc-protection、provisioner 的 finalizer，看 `allocatedResourceStatuses` 与 `finalizers` 字段。

事件里的重复次数也值得看一眼。kubelet 与调度器的事件会聚合成 `Warning FailedScheduling 3m (x12 over 5m)` 这种形式，次数就是重试轮数：一直增长说明每次尝试都撞上同一个分支，停在一个固定值说明操作卡住了、连重试都没发生。两种情况的排查方向不同，前者读源码分支，后者看组件是否还在工作。

这套路径能用的前提是知道每条消息出自哪个函数。下一篇换一个方向：不再从故障出发，而是从「写一个驱动」出发，把这一路上所有约定——幂等、错误码、能力声明、volume ID 设计、并发锁、重启恢复——整理成一份可以被 csi-sanity 验证的清单：[csi 14](/posts/csi-14-sanity-and-checklist/)。
