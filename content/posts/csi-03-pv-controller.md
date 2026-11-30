---
title: 'csi 03 PVC 刚创建时：PV 控制器与 WaitForFirstConsumer'
date: 2026-11-29T00:30:00+08:00
draft: false
tags: ["kubernetes", "csi", "存储", "PV 控制器", "StatefulSet", "WaitForFirstConsumer", "finalizer"]
categories: ["存储"]
series: ["csi"]
author: "LinPr"
description: "data-pg-0 刚被 StatefulSet 控制器建出来时一直是 Pending，这段时间里 apiserver、PV 控制器各做了什么。本篇按源码讲清 pvc-protection finalizer 何时加上、syncUnboundClaim 怎么按 volumeBindingMode 分叉、storage-provisioner 注解在哪一刻写上，以及 Immediate 模式为什么会把卷建错节点。"
---

[csi 02](/posts/csi-02-registration/) 结束时，hostpath 驱动已经注册完毕：`node-1` 的 `CSINode` 里有 `hostpath.csi.k8s.io` 这一项，`topologyKeys` 是 `topology.hostpath.csi/node`，`node-1` 上也打好了同名 label；`node-2` 上没有驱动 Pod，它的 `CSINode` 里没有这一项。驱动就位，接下来提交业务负载：

```yaml {linenos=inline}
# StorageClass 与 StatefulSet（namespace demo 已存在）
apiVersion: storage.k8s.io/v1
kind: StorageClass
metadata:
  name: csi-hostpath-sc
provisioner: hostpath.csi.k8s.io
parameters:
  kind: fast
reclaimPolicy: Delete
volumeBindingMode: WaitForFirstConsumer
allowVolumeExpansion: true
---
apiVersion: apps/v1
kind: StatefulSet
metadata:
  name: pg
  namespace: demo
spec:
  serviceName: pg
  replicas: 1
  selector:
    matchLabels:
      app: pg
  template:
    metadata:
      labels:
        app: pg
    spec:
      containers:
      - name: postgres
        image: postgres:17
        # env: POSTGRES_PASSWORD ...
        volumeMounts:
        - name: data
          mountPath: /var/lib/postgresql/data
  volumeClaimTemplates:
  - metadata:
      name: data
    spec:
      accessModes: ["ReadWriteOnce"]
      storageClassName: csi-hostpath-sc
      resources:
        requests:
          storage: 5Gi
```

这份清单里和存储有关的配置集中在三处：

1. 第 6 行 `provisioner: hostpath.csi.k8s.io` 决定由哪个驱动建卷，它必须和驱动 `GetPluginInfo` 返回的名字一致。第 7–8 行的 `kind: fast` 不带任何前缀，会原样进入 `CreateVolume` 请求的 `parameters`，由驱动自己解释——hostpath 拿它选节点上的一块目录当容量池，这个键从哪来、怎么用，[csi 05](/posts/csi-05-provisioning/) 拆请求时详述。
2. 第 10 行 `volumeBindingMode: WaitForFirstConsumer` 让绑定推迟到 Pod 被调度之后，是本篇的主角。
3. 第 36–44 行的 `volumeClaimTemplates` 是 PVC 模板，StatefulSet 控制器按它给每个副本生成一个 PVC，`pg` 只有一个副本，所以只生成 `data-pg-0`。

`kubectl apply` 之后立刻查看 PVC，它停在 `Pending`，没有 `VOLUME`，也没有 `CAPACITY`：

```text
$ kubectl get pvc -n demo
NAME        STATUS    VOLUME   CAPACITY   ACCESS MODES   STORAGECLASS      VOLUMEATTRIBUTESCLASS   AGE
data-pg-0   Pending                                      csi-hostpath-sc   <unset>                 2s

$ kubectl describe pvc data-pg-0 -n demo
...
Finalizers:    [kubernetes.io/pvc-protection]
...
Events:
  Type    Reason                Age   From                         Message
  ----    ------                ----  ----                         -------
  Normal  WaitForFirstConsumer  2s    persistentvolume-controller  waiting for first consumer to be created before binding
  Normal  ExternalProvisioning  1s    persistentvolume-controller  Waiting for a volume to be created either by the external provisioner 'hostpath.csi.k8s.io' or manually by the system administrator. If volume creation is delayed, please verify that the provisioner is running and correctly registered.
```

这段输出里有三个现象需要解释：

1. `Finalizers` 里已经有 `kubernetes.io/pvc-protection`，但清单里没有写，它是谁加的；
2. 第一条事件说「等第一个使用者」，此时 PVC 上还没有任何关于驱动的注解，PV 控制器为什么不直接去建卷；
3. 一秒后第二条事件变成 `ExternalProvisioning`，中间发生了什么，让 PV 控制器改了主意。

这一篇回答这三个问题，范围从 `kubectl apply` 到 PVC 上出现 `volume.kubernetes.io/storage-provisioner` 注解为止。调度器怎么选出 node-1 留给 [csi 04](/posts/csi-04-scheduler/)，external-provisioner 怎么建卷留给 [csi 05](/posts/csi-05-provisioning/)。

## 一、三个组件，两个注解

### 1.1 谁在 PVC 上写了什么

开头的三个现象分别来自三个组件。这一节先把它们和各自写下的字段对上号，后面几章再逐个进源码。

{{< figure src="/images/posts/csi/03-pvc-pending.svg" link="/images/posts/csi/03-pvc-pending.svg" caption="data-pg-0 从创建到出现 storage-provisioner 注解：StatefulSet 控制器建 PVC，apiserver 准入加 finalizer，PV 控制器按 volumeBindingMode 走三条分支之一（点击查看大图）" >}}

图里第一行是创建，第二行是 PV 控制器的判断，第三行是三条分支。**在 WaitForFirstConsumer 模式下，PV 控制器第一次看到 `data-pg-0` 时什么都不写，只发一条事件。** 三个组件留下的痕迹如下：

| 组件 | 进程 | 触发 | 在 `data-pg-0` 上写下的内容 |
| --- | --- | --- | --- |
| StatefulSet 控制器 | kube-controller-manager | StatefulSet 副本数大于现有 Pod 数 | 创建对象本身：名字、namespace、模板里的 spec、selector 的 label |
| StorageObjectInUseProtection 准入插件 | kube-apiserver | PVC 的 CREATE 请求 | `metadata.finalizers` 追加 `kubernetes.io/pvc-protection` |
| PV 控制器 | kube-controller-manager | claim informer 事件、15s 一次 resync | `status.phase: Pending`；条件满足时写 `volume.kubernetes.io/storage-provisioner` 与 `volume.beta.kubernetes.io/storage-provisioner` |

表里缺的一个注解是 `volume.kubernetes.io/selected-node`，它由 kube-scheduler 写，是 PV 控制器改变主意的原因。

### 1.2 注解是组件之间的接口

上一节列出了两个注解，这一节说明它们为什么能起到交接作用。PV 控制器、调度器、external-provisioner 三方互不调用，各自 watch 同一个 PVC，以注解为信号：

1. `volume.kubernetes.io/selected-node` 由调度器写，意思是「这个 PVC 的使用者已经选定了节点，可以在这个节点能访问到的位置建卷」。
2. `volume.kubernetes.io/storage-provisioner` 由 PV 控制器写，意思是「这个 PVC 需要动态建卷，由名字等于注解值的 provisioner 负责」。
3. `volume.beta.kubernetes.io/storage-provisioner` 与第 2 项同值，是为旧版 provisioner 保留的旧名字，源码里标着 `TODO: remove the beta storage provisioner anno after the deprecation period`。

external-provisioner 只认第 2、3 项，不读 StorageClass 来判断归属。**storage-provisioner 注解出现的时刻，就是建卷责任从 kube-controller-manager 交给 sidecar 的时刻。** 下面按创建顺序，从 StatefulSet 控制器开始看。

## 二、StatefulSet 控制器：PVC 比 Pod 先创建

### 2.1 名字由模板名、StatefulSet 名和序号拼成

第一章说 `data-pg-0` 由 StatefulSet 控制器创建。这一节回答它的名字和内容从哪来，以及为什么 Pod 重建后还能找回同一个 PVC。

```go {linenos=inline}
// pkg/controller/statefulset/stateful_set_utils.go
func getPersistentVolumeClaimName(set *apps.StatefulSet, claim *v1.PersistentVolumeClaim, ordinal int) string {
	// NOTE: This name format is used by the heuristics for zone spreading in ChooseZoneForVolume
	return fmt.Sprintf("%s-%s-%d", claim.Name, set.Name, ordinal)
}
// ...
func getPersistentVolumeClaims(set *apps.StatefulSet, pod *v1.Pod) map[string]v1.PersistentVolumeClaim {
	ordinal := getOrdinal(pod)
	templates := set.Spec.VolumeClaimTemplates
	claims := make(map[string]v1.PersistentVolumeClaim, len(templates))
	for i := range templates {
		claim := templates[i].DeepCopy()
		claim.Name = getPersistentVolumeClaimName(set, claim, ordinal)
		claim.Namespace = set.Namespace
		if claim.Labels != nil {
			for key, value := range set.Spec.Selector.MatchLabels {
				claim.Labels[key] = value
			}
		} else {
			claim.Labels = set.Spec.Selector.MatchLabels
		}
		claims[templates[i].Name] = *claim
	}
	return claims
}
```

这两个函数决定了 PVC 的身份：

1. 第 4 行按 `<模板名>-<StatefulSet 名>-<序号>` 拼名字，模板 `data`、StatefulSet `pg`、序号 0 得到 `data-pg-0`。名字只和序号有关，Pod `pg-0` 删掉重建后，算出来的仍是同一个名字。
2. 第 12 行深拷贝模板，第 13–14 行改名并落到 StatefulSet 的 namespace `demo`，spec（访问模式、`storageClassName`、5Gi 请求）原样保留。
3. 第 15–21 行把 `spec.selector.matchLabels` 合进 PVC 的 label，所以 `data-pg-0` 带着 `app: pg`。

模板里没有 finalizer，也没有任何注解。此时 PVC 上只有用户声明的内容。

### 2.2 先建 PVC，再建 Pod

上一节算出了 PVC 的内容，这一节回答它和 Pod 的创建顺序。顺序决定了调度器看到 Pod 时 PVC 是否已经存在。

```go {linenos=inline}
// pkg/controller/statefulset/stateful_pod_control.go
func (spc *StatefulPodControl) CreateStatefulPod(ctx context.Context, set *apps.StatefulSet, pod *v1.Pod) error {
	// Create the Pod's PVCs prior to creating the Pod
	if err := spc.createPersistentVolumeClaims(set, pod); err != nil {
		spc.recordPodEvent("create", set, pod, err)
		return err
	}
	// If we created the PVCs attempt to create the Pod
	err := spc.objectMgr.CreatePod(ctx, pod, set)
	// ...
}
// ...
func (spc *StatefulPodControl) createPersistentVolumeClaims(set *apps.StatefulSet, pod *v1.Pod) error {
	var errs []error
	for _, claim := range getPersistentVolumeClaims(set, pod) {
		pvc, err := spc.objectMgr.GetClaim(claim.Namespace, claim.Name)
		switch {
		case apierrors.IsNotFound(err):
			err := spc.objectMgr.CreateClaim(&claim, set)
			if err != nil {
				errs = append(errs, fmt.Errorf("failed to create PVC %s: %w", claim.Name, err))
			}
			if err == nil || !apierrors.IsAlreadyExists(err) {
				spc.recordClaimEvent("create", set, pod, &claim, err)
			}
		case err != nil:
			errs = append(errs, fmt.Errorf("failed to retrieve PVC %s: %w", claim.Name, err))
			spc.recordClaimEvent("create", set, pod, &claim, err)
		default:
			if pvc.DeletionTimestamp != nil {
				errs = append(errs, fmt.Errorf("pvc %s is being deleted", claim.Name))
			}
		}
		// TODO: Check resource requirements and accessmodes, update if necessary
	}
	return errorutils.NewAggregate(errs)
}
```

创建顺序由这段代码保证，分四步：

1. 第 4–7 行先调 `createPersistentVolumeClaims`，出错直接返回，第 9 行的 `CreatePod` 不会执行。**只要 Pod `pg-0` 存在，`data-pg-0` 就一定已经提交给 apiserver。**
2. 第 16–19 行查 lister，不存在才 `CreateClaim`。PVC 已存在时走第 29 行的 `default` 分支，不覆盖已有内容，这是 Pod 重建后复用旧卷的原因。
3. 第 23–24 行在成功时记一条事件。`recordClaimEvent` 把 verb 首字母大写，拼出 reason `SuccessfulCreate` 和消息 `Create Claim data-pg-0 Pod pg-0 in StatefulSet pg success`，事件记在 StatefulSet 对象上，不在 PVC 上。
4. 第 30–31 行处理同名 PVC 正在删除的情况，返回错误，Pod 也不会被创建，等下一轮同步。

StatefulSet 控制器的职责到 `CreateClaim` 返回为止。PVC 在 etcd 里的样子还要经过 apiserver 的准入链。

## 三、apiserver 准入：pvc-protection finalizer

### 3.1 finalizer 在 CREATE 请求里就加上了

上一章 StatefulSet 控制器提交的 PVC 不带 finalizer，开头的 `kubectl describe` 却显示 `Finalizers: [kubernetes.io/pvc-protection]`。这一节回答它是在哪个环节加上的。

```go {linenos=inline}
// plugin/pkg/admission/storage/storageobjectinuseprotection/admission.go
func (c *storageProtectionPlugin) Admit(ctx context.Context, a admission.Attributes, o admission.ObjectInterfaces) error {
	switch a.GetResource().GroupResource() {
	case pvResource:
		return c.admitPV(a)
	case pvcResource:
		return c.admitPVC(a)
	// ...
	}
}
// ...
func (c *storageProtectionPlugin) admitPVC(a admission.Attributes) error {
	if len(a.GetSubresource()) != 0 {
		return nil
	}

	pvc, ok := a.GetObject().(*api.PersistentVolumeClaim)
	// if we can't convert the obj to PVC, just return
	if !ok {
		return nil
	}

	for _, f := range pvc.Finalizers {
		if f == volumeutil.PVCProtectionFinalizer {
			// Finalizer is already present, nothing to do
			return nil
		}
	}

	klog.V(4).Infof("adding PVC protection finalizer to %s/%s", pvc.Namespace, pvc.Name)
	pvc.Finalizers = append(pvc.Finalizers, volumeutil.PVCProtectionFinalizer)
	return nil
}
```

这个准入插件是 mutating 插件，处理逻辑有三点：

1. 第 3–7 行按资源分发，PV 走 `admitPV`，PVC 走 `admitPVC`。插件注册时用的是 `admission.NewHandler(admission.Create)`，只拦 CREATE，更新请求不经过这里。
2. 第 13–15 行跳过子资源，`status` 更新不受影响。
3. 第 23–28 行已有 finalizer 就直接返回，否则在第 31 行追加 `volumeutil.PVCProtectionFinalizer`，常量值在 `pkg/volume/util/finalizer.go` 里是 `kubernetes.io/pvc-protection`。

插件名 `StorageObjectInUseProtection` 在 `pkg/kubeapiserver/options/plugins.go` 的 `DefaultOffAdmissionPlugins` 里属于默认开启的一组。**finalizer 和 PVC 一起写进 etcd，任何控制器 watch 到的第一个版本就已经带着它。**

### 3.2 finalizer 由谁摘掉

上一节说明了 finalizer 的来源，这一节交代它的去向，因为后续篇章的删除流程依赖它。添加和移除不是同一个组件，三种动作如下：

| 动作 | 组件 | 源码位置 | 条件 |
| --- | --- | --- | --- |
| 添加 | StorageObjectInUseProtection 准入插件 | `plugin/pkg/admission/storage/storageobjectinuseprotection/admission.go` | PVC CREATE 请求，且 finalizer 尚不存在 |
| 补加 | pvc-protection 控制器 | 同一控制器的 `processPVC` 末尾 `NeedToAddFinalizer` 分支 | PVC 未被删除却缺 finalizer，源码注释说明这是给准入插件启用之前创建的旧 PVC 补上 |
| 移除 | pvc-protection 控制器（kube-controller-manager） | `pkg/controller/volume/pvcprotection/pvc_protection_controller.go` 的 `processPVC` | PVC 已有 `deletionTimestamp`，且没有 Pod 在使用它 |

在本篇的时间段里，`data-pg-0` 还没有被删除，pvc-protection 控制器不会动它。finalizer 的作用是：在 Pod `pg-0` 还在用这块卷时执行 `kubectl delete pvc`，PVC 只会进入 `Terminating`，不会立即消失。

到这里 PVC 已经完整地存进了 etcd：带 finalizer，phase 为空，没有注解。下一个看到它的是 PV 控制器。

## 四、PV 控制器：syncUnboundClaim 的分叉

### 4.1 入口：没有 bind-completed 就是未绑定

上一章结束时 PVC 刚写入 etcd。这一节回答 PV 控制器从哪里接手，以及它用什么判断一个 PVC 是否需要处理。

PV 控制器运行在 kube-controller-manager 里，事件源名是 `persistentvolume-controller`（`pv_controller_base.go` 里 `v1.EventSource{Component: "persistentvolume-controller"}`），开头事件的 `From` 一栏就是它。claim informer 的 Add/Update 事件把 PVC 放进队列，此外每隔 `--pvclaimbinder-sync-period`（默认 15s，`pkg/controller/volume/persistentvolume/config/v1alpha1/defaults.go`）把所有 PVC 重新同步一遍。两条路最后都进 `syncClaim`：

```go {linenos=inline}
// pkg/controller/volume/persistentvolume/pv_controller.go
func (ctrl *PersistentVolumeController) syncClaim(ctx context.Context, claim *v1.PersistentVolumeClaim) error {
	logger := klog.FromContext(ctx)
	logger.V(4).Info("Synchronizing PersistentVolumeClaim", "PVC", klog.KObj(claim), "claimStatus", getClaimStatusForLogging(claim))

	// Set correct "migrated-to" annotations on PVC and update in API server if
	// necessary
	newClaim, err := ctrl.updateClaimMigrationAnnotations(ctx, claim)
	if err != nil {
		// Nothing was saved; we will fall back into the same
		// condition in the next call to this method
		return err
	}
	claim = newClaim

	if !metav1.HasAnnotation(claim.ObjectMeta, storagehelpers.AnnBindCompleted) {
		return ctrl.syncUnboundClaim(ctx, claim)
	} else {
		return ctrl.syncBoundClaim(ctx, claim)
	}
}
```

`syncClaim` 做两件事：

1. 第 8 行处理 in-tree 插件迁移到 CSI 的注解。`csi-hostpath-sc` 的 provisioner 本身就是 CSI 驱动名，这一步不改任何东西。
2. 第 16–20 行按 `pv.kubernetes.io/bind-completed` 注解分流。`data-pg-0` 没有这个注解，进 `syncUnboundClaim`。绑定完成后 PV 控制器才会写上它，那是 [csi 06](/posts/csi-06-binding-and-attach/) 的内容。

### 4.2 syncUnboundClaim：先找 PV，找不到再分三路

上一节确认 `data-pg-0` 进入 `syncUnboundClaim`。这一节回答本篇的核心问题：PV 控制器拿到一个未绑定的 PVC 后，凭什么决定建卷、等待还是报错。

```go {linenos=inline}
// pkg/controller/volume/persistentvolume/pv_controller.go
func (ctrl *PersistentVolumeController) syncUnboundClaim(ctx context.Context, claim *v1.PersistentVolumeClaim) error {
	// ...
	if claim.Spec.VolumeName == "" {
		// User did not care which PV they get.
		delayBinding, err := storagehelpers.IsDelayBindingMode(claim, ctrl.classLister)
		if err != nil {
			return err
		}

		// [Unit test set 1]
		volume, err := ctrl.volumes.findBestMatchForClaim(claim, delayBinding)
		if err != nil {
			// ...
			return fmt.Errorf("error finding PV for claim %q: %w", claimToClaimKey(claim), err)
		}
		if volume == nil {
			// ...
			updated, err := ctrl.assignDefaultStorageClass(ctx, claim)
			// ...
			if updated {
				// ...
				return nil
			}

			switch {
			case delayBinding && !storagehelpers.IsDelayBindingProvisioning(claim):
				// Scheduler does not observe any pod using this claim.
				if err = ctrl.emitEventForUnboundDelayBindingClaim(claim); err != nil {
					return err
				}
			case storagehelpers.GetPersistentVolumeClaimClass(claim) != "":
				// ...
				if err = ctrl.provisionClaim(ctx, claim); err != nil {
					return err
				}
				return nil
			default:
				ctrl.eventRecorder.Event(claim, v1.EventTypeNormal, events.FailedBinding, "no persistent volumes available for this claim and no storage class is set")
			}

			// Mark the claim as Pending and try to find a match in the next
			// periodic syncClaim
			if _, err = ctrl.updateClaimStatus(ctx, claim, v1.ClaimPending, nil); err != nil {
				return err
			}
			return nil
		} else /* pv != nil */ {
			// Found a PV for this claim
			// ...
			if err = ctrl.bind(ctx, volume, claim); err != nil {
				// ...
				return err
			}
			// ...
			return nil
		}
	}
	// ...
}
```

这段代码按顺序做五件事：

1. 第 4 行只处理 `spec.volumeName` 为空的 PVC，也就是用户没有手工指定 PV。`data-pg-0` 符合。
2. 第 6 行用 `IsDelayBindingMode` 查 StorageClass：`csi-hostpath-sc` 的 `volumeBindingMode` 是 `WaitForFirstConsumer`，`delayBinding` 为 `true`。
3. 第 12 行在已有 PV 里找匹配项。集群里还没有任何 PV，`volume` 为 `nil`，进入第 17 行的分支。
4. 第 19 行尝试补默认 StorageClass，`data-pg-0` 已经写了 `storageClassName`，`updated` 为 `false`，继续往下。
5. 第 26–40 行的 `switch` 决定去向，第 44 行把 phase 写成 `Pending`。

`switch` 的三个分支对应图里第三行的三张卡片：

| 分支 | 条件 | 动作 | `data-pg-0` 第一次同步时 |
| --- | --- | --- | --- |
| 第 27 行 | 延迟绑定，且 PVC 上没有 `selected-node` | 发事件，写 `Pending` | 命中 |
| 第 32 行 | 有 StorageClass（Immediate，或延迟绑定且已有 `selected-node`） | `provisionClaim`，直接返回 | 调度器写注解之后命中 |
| 第 38 行 | 没有 StorageClass | 发 `FailedBinding`，写 `Pending` | 不会命中 |

第 27 行的 `IsDelayBindingProvisioning` 只检查一件事：`claim.Annotations` 里有没有 `volume.kubernetes.io/selected-node`（`staging/src/k8s.io/component-helpers/storage/volume/pv_helpers.go`）。**WaitForFirstConsumer 下，PV 控制器把「是否开始建卷」的决定权完全交给了调度器。**

### 4.3 延迟绑定时为什么不绑现成的 PV

上一节提到第 12 行的 `findBestMatchForClaim` 带着 `delayBinding` 参数。这一节回答：如果集群里恰好有一个大小合适的空闲 PV，WaitForFirstConsumer 的 PVC 会不会被 PV 控制器直接绑上。

`findBestMatchForClaim` 按访问模式分组后，调用 component-helpers 里的 `FindMatchingVolume`，第三个参数 `node` 传 `nil`：

```go {linenos=inline}
// staging/src/k8s.io/component-helpers/storage/volume/pv_helpers.go
	for _, volume := range volumes {
		// ...
		if volume.Spec.ClaimRef != nil && !IsVolumeBoundToClaim(volume, claim) {
			continue
		}
		// ... 容量、volumeMode、VAC、deletionTimestamp 检查
		if IsVolumeBoundToClaim(volume, claim) {
			// ...
			return volume, nil
		}

		if node == nil && delayBinding {
			// PV controller does not bind this claim.
			// Scheduler will handle binding unbound volumes
			// Scheduler path will have node != nil
			continue
		}
		// ... phase、selector、class、nodeAffinity 检查，记下最小的匹配卷
	}
```

循环里对每个 PV 的处理分三步：

1. 第 4–6 行跳过已经预留给别的 PVC 的 PV。
2. 第 8–11 行：PV 的 `claimRef` 已经指向这个 PVC 时直接返回，延迟绑定也一样。这是动态建卷完成后 PV 控制器能接上绑定的原因，external-provisioner 建出的 PV 正是带着这样的 `claimRef`。
3. 第 13–18 行：PV 控制器调用（`node == nil`）且是延迟绑定时，跳过所有空闲 PV。

所以即使有一块空闲的 5Gi PV，PV 控制器也不会替 `data-pg-0` 选它。同一个函数在调度器的 VolumeBinding 插件里会带着具体节点再调一次，那时 `node != nil`，才检查 PV 的 nodeAffinity 并选中它。**空闲 PV 只能由知道 Pod 去哪个节点的调度器来选。**

### 4.4 WaitForFirstConsumer 事件与 WaitForPodScheduled 事件

上一节说明 PV 控制器不绑空闲 PV，4.2 节说明它也不建卷，唯一的动作是第 27 行分支里的发事件。这一节回答开头那条 `WaitForFirstConsumer` 事件的内容怎么来的，以及什么时候换成另一条。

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
			// ...
			message = fmt.Sprintf("waiting for pods %s to be scheduled", strings.Join(podNames, ","))
		} else {
			message = fmt.Sprintf("waiting for pod %s to be scheduled", podNames[0])
		}
	}
	ctrl.eventRecorder.Event(claim, v1.EventTypeNormal, reason, message)
	return nil
}
// ...
func (ctrl *PersistentVolumeController) findNonScheduledPodsByPVC(pvc *v1.PersistentVolumeClaim) ([]string, error) {
	pvcKey := fmt.Sprintf("%s/%s", pvc.Namespace, pvc.Name)
	pods, err := ctrl.findPodsByPVCKey(pvcKey)
	// ...
	podNames := []string{}
	for _, pod := range pods {
		if util.IsPodTerminated(pod, pod.Status) {
			continue
		}
		if len(pod.Spec.NodeName) == 0 {
			podNames = append(podNames, pod.Name)
		}
	}
	return podNames, nil
}
```

事件内容取决于 PV 控制器看到了哪些 Pod：

1. 第 3–4 行是默认值，reason 为 `WaitForFirstConsumer`。
2. 第 5 行通过 Pod informer 的索引找引用 `demo/data-pg-0` 的 Pod，第 26–33 行只保留未终止且 `spec.nodeName` 为空的 Pod。
3. 第 9–16 行：找到了就把 reason 换成 `WaitForPodScheduled`，消息里带上 Pod 名。
4. 第 18 行发的是 `Normal` 事件。**PVC 在 WaitForFirstConsumer 下停在 Pending 是设计内的状态，不是故障。**

开头输出里第一条是 `WaitForFirstConsumer`，原因是 2.2 节的顺序：PVC 先于 Pod 创建，PV 控制器第一次同步时 Pod `pg-0` 可能还不在 informer 缓存里。如果调度一直没完成，15s 后的 resync 会再发一条，内容变成 `waiting for pod pg-0 to be scheduled`。

### 4.5 selected-node 到达之后：写 storage-provisioner 注解

上一节的事件只是等待。这一节回答等待怎么结束：调度器写上 `selected-node` 后，PV 控制器再次同步时走 4.2 节第 32 行的分支，经 `provisionClaim` 进入 `provisionClaimOperationExternal`。

```go {linenos=inline}
// pkg/controller/volume/persistentvolume/pv_controller.go
func (ctrl *PersistentVolumeController) provisionClaimOperationExternal(
	ctx context.Context,
	claim *v1.PersistentVolumeClaim,
	storageClass *storage.StorageClass) (string, error) {
	// ...
	provisionerName := storageClass.Provisioner
	if ctrl.csiMigratedPluginManager.IsMigrationEnabledForPlugin(storageClass.Provisioner) {
		// ...
	}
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
	return provisionerName, nil
}

// pkg/controller/volume/persistentvolume/pv_controller_base.go
func (ctrl *PersistentVolumeController) setClaimProvisioner(ctx context.Context, claim *v1.PersistentVolumeClaim, provisionerName string) (*v1.PersistentVolumeClaim, error) {
	if val, ok := claim.Annotations[storagehelpers.AnnStorageProvisioner]; ok && val == provisionerName {
		// annotation is already set, nothing to do
		return claim, nil
	}
	// ...
	claimClone := claim.DeepCopy()
	// TODO: remove the beta storage provisioner anno after the deprecation period
	// ...
	metav1.SetMetaDataAnnotation(&claimClone.ObjectMeta, storagehelpers.AnnBetaStorageProvisioner, provisionerName)
	metav1.SetMetaDataAnnotation(&claimClone.ObjectMeta, storagehelpers.AnnStorageProvisioner, provisionerName)
	updateMigrationAnnotations(logger, ctrl.csiMigratedPluginManager, ctrl.translator, claimClone.Annotations, true)
	newClaim, err := ctrl.kubeClient.CoreV1().PersistentVolumeClaims(claim.Namespace).Update(ctx, claimClone, metav1.UpdateOptions{})
	// ...
	return newClaim, nil
}
```

PV 控制器在这一步只做「登记」，具体分四步：

1. 第 7 行取 StorageClass 的 `provisioner`，即 `hostpath.csi.k8s.io`。第 8–10 行只在 in-tree 迁移场景下换名，本例不涉及。
2. 第 12 行调 `setClaimProvisioner`。第 33–36 行发现注解已是同值就直接返回，所以 resync 反复进来也不会重复 Update。
3. 第 41–44 行在 PVC 副本上写两个注解，再整体 `Update` 回 apiserver。Update 冲突时第 13–19 行发一条 `ProvisioningFailed` 警告，等下一次同步重试。
4. 第 21–26 行发开头看到的 `ExternalProvisioning` 事件。PV 控制器到此为止，不调 CSI，也不建 PV 对象。

`provisionClaim` 外层用 `scheduleOperation` 把这段逻辑放进以 `provision-demo/data-pg-0[<UID>]` 为键的 goroutine 里，同一个 PVC 同时只有一个在跑。

PV 控制器在建卷阶段的工作到此结束。它下一次对 `data-pg-0` 起作用，是 external-provisioner 把 PV 建出来之后的绑定。

## 五、三个组件的时间线

### 5.1 从 apply 到 storage-provisioner 注解

前两章分别讲了 apiserver 和 PV 控制器各自的逻辑。这一节把它们和调度器放到同一条时间线上，回答开头两条事件之间的一秒里发生了什么。

| 时刻 | 组件 | 动作 | `data-pg-0` 的变化 |
| --- | --- | --- | --- |
| t0 | StatefulSet 控制器 | `createPersistentVolumeClaims` 提交 PVC | 对象创建请求发出 |
| t0 | apiserver 准入 | `admitPVC` | `finalizers: [kubernetes.io/pvc-protection]` |
| t0+ | StatefulSet 控制器 | `CreatePod` 提交 `pg-0` | 无 |
| t1 | PV 控制器 | `syncUnboundClaim` 命中 4.2 节第 27 行分支 | `status.phase: Pending`，事件 `WaitForFirstConsumer` |
| t1+ | kube-scheduler | VolumeBinding 插件选中 node-1，PreBind 写注解 | `volume.kubernetes.io/selected-node: node-1` |
| t2 | PV 控制器 | 收到 PVC Update，命中 4.2 节第 32 行分支 | 两个 storage-provisioner 注解，事件 `ExternalProvisioning` |

t1 与 t1+ 的先后并不固定。调度器写注解前如果 PV 控制器还没同步过 `data-pg-0`，第一次同步就会直接走第 32 行，`WaitForFirstConsumer` 事件不会出现，结果一样。**两个组件之间唯一的约定是 `selected-node` 注解，谁先谁后不影响正确性。**

到 t2 为止，`data-pg-0` 的 metadata 是这样的（UID 取本系列示例的值）：

```yaml {linenos=inline}
apiVersion: v1
kind: PersistentVolumeClaim
metadata:
  name: data-pg-0
  namespace: demo
  uid: 7c1e2b3a-5d4f-4e8a-9b6c-2f1d0e9a8b7c
  labels:
    app: pg
  annotations:
    volume.kubernetes.io/selected-node: node-1
    volume.kubernetes.io/storage-provisioner: hostpath.csi.k8s.io
    volume.beta.kubernetes.io/storage-provisioner: hostpath.csi.k8s.io
  finalizers:
  - kubernetes.io/pvc-protection
spec:
  accessModes: ["ReadWriteOnce"]
  storageClassName: csi-hostpath-sc
  volumeMode: Filesystem
  resources:
    requests:
      storage: 5Gi
status:
  phase: Pending
```

这份对象里每一处都能对回前面的源码：

1. 第 4–5、7–8 行来自 2.1 节的 `getPersistentVolumeClaims`，第 6 行 UID 由 apiserver 分配，`app: pg` 是 StatefulSet selector 的 label。
2. 第 10 行由调度器写，第 11–12 行由 4.5 节的 `setClaimProvisioner` 写。
3. 第 13–14 行由 3.1 节的准入插件写。
4. 第 18 行 `volumeMode: Filesystem` 是 apiserver 的默认值，第 23 行 `Pending` 由 4.2 节第 44 行写入。

### 5.2 PV 控制器写完注解之后

上一节停在 t2。这一节说明 t2 之后 PV 控制器还会不会处理 `data-pg-0`，避免读者误以为它在等某个回调。

1. 15s 一次的 resync 仍会让 `data-pg-0` 进 `syncUnboundClaim`。4.2 节第 12 行依然找不到 PV，第 32 行分支再次调用 `provisionClaim`，`setClaimProvisioner` 发现注解同值直接返回，只多一条 `ExternalProvisioning` 事件。
2. external-provisioner 建出名为 `pvc-7c1e2b3a-5d4f-4e8a-9b6c-2f1d0e9a8b7c` 的 PV 后，PV informer 触发同步。此时第 12 行的 `findBestMatchForClaim` 会经 4.3 节第 8–11 行返回这个 PV，走第 51 行的 `bind`。

所以 PV 控制器在建卷期间是靠 informer 和 resync 轮询状态，不依赖 external-provisioner 的任何通知。

PV 控制器的分叉讲完了。最后用 Immediate 模式做对照，说明 WaitForFirstConsumer 要解决的问题。

## 六、对照：Immediate 模式的拓扑问题

### 6.1 Immediate 下 PV 控制器立刻交出建卷责任

前面几章都在讲延迟绑定。这一节回答：如果把 `csi-hostpath-sc` 的 `volumeBindingMode` 改成 `Immediate`，4.2 节的分支怎么走，结果有什么不同。

`IsDelayBindingMode` 返回 `false`，第 27 行的条件不成立，PV 控制器第一次同步就走第 32 行，立即写 storage-provisioner 注解。两种模式的差别如下：

| 项目 | WaitForFirstConsumer | Immediate |
| --- | --- | --- |
| 第一次同步命中的分支 | 第 27 行，发事件等待 | 第 32 行，直接 `provisionClaim` |
| storage-provisioner 注解写入时机 | 调度器写 `selected-node` 之后 | PVC 创建后的第一次同步 |
| `selected-node` 由谁写 | 调度器，值为 Pod 的目标节点 node-1 | 调度器不写；分布式部署下由抢到 PVC 的 provisioner 实例写成自己所在节点 |
| 空闲 PV 由谁挑 | 调度器（4.3 节第 13–18 行跳过） | PV 控制器 |
| 建卷位置由谁决定 | Pod 的调度结果 | provisioner 和驱动，与 Pod 无关 |

### 6.2 卷先建好，Pod 只能跟着卷走

上一节表格最后一行是 Immediate 模式的问题所在。这一节用 hostpath 说明这个问题怎么落到具体节点上。

hostpath 有两种部署，建卷位置的决定方式不同，但都与 Pod 无关：

1. 集中部署（`deploy/kubernetes-latest`）：驱动和 external-provisioner 在同一个单副本 StatefulSet 里。没有 `selected-node` 时，`GenerateAccessibilityRequirements`（`pkg/controller/topology.go`）汇总所有注册了驱动的节点作为 requisite，再用 `getPVCNameHashAndIndexOffset` 按 PVC 名轮转 preferred。hostpath 的 `CreateVolume` 不读这份 `accessibility_requirements`，总在自己所在节点建目录。
2. 分布式部署（`deploy/kubernetes-distributed`）：每个节点一个 DaemonSet Pod，external-provisioner 带 `--node-deployment=true`。Immediate 的 PVC 由各实例随机延迟后抢占，`checkNode` 里的 `becomeOwner` 把抢到者所在节点写进 `selected-node`。

两种情况下 `CreateVolume` 返回的 `AccessibleTopology` 都是 `topology.hostpath.csi/node: <驱动实例的 nodeid>`。

假设建卷的驱动实例在 node-2，接下来会发生三件事：

1. PV 带上 `nodeAffinity`，要求 `topology.hostpath.csi/node In [node-2]`。
2. PV 控制器把 PV 绑给 `data-pg-0`，PVC 变成 `Bound`。
3. 调度 `pg-0` 时，VolumeBinding 插件对已绑定的 PVC 检查 PV 的 nodeAffinity，node-1 被过滤掉，原因是 `node(s) didn't match PersistentVolume's node affinity`。

如果 `pg-0` 另有 nodeSelector 或资源要求只能放在 node-1，它就会一直 Pending，而卷已经建好、无法移动。nfs 不受这个问题影响：`nfs.csi.k8s.io` 不声明 `VOLUME_ACCESSIBILITY_CONSTRAINTS`，PV 不带 nodeAffinity，任何节点都能挂载，所以它的示例 StorageClass `nfs-csi` 直接用 `Immediate`。**卷的可访问范围只覆盖部分节点时，必须先选节点再建卷，这就是 WaitForFirstConsumer 的用途。**

## 七、小结

`data-pg-0` 从创建到出现 storage-provisioner 注解，经过了三个组件：

1. StatefulSet 控制器按 `<模板名>-<StatefulSet 名>-<序号>` 生成 `data-pg-0`，并保证它先于 Pod `pg-0` 提交。
2. apiserver 的 StorageObjectInUseProtection 准入插件在 CREATE 请求里追加 `kubernetes.io/pvc-protection`，移除由 pvc-protection 控制器在删除时负责。
3. PV 控制器在 `syncUnboundClaim` 里按 `IsDelayBindingMode` 和 `selected-node` 注解分叉：延迟绑定且没有 `selected-node` 时只发 `WaitForFirstConsumer` 事件；有了 `selected-node` 后写 `volume.kubernetes.io/storage-provisioner`，把建卷交给 external-provisioner。

本篇把 `selected-node` 当作一个从外部到达的信号。它由 kube-scheduler 的 VolumeBinding 插件在 PreBind 阶段写入，调度器怎样读取 CSINode、CSIStorageCapacity 和 StorageClass 来选出 node-1，以及写完注解后为什么还要停在 PreBind 等待，是 [csi 04 调度器怎么替卷选节点](/posts/csi-04-scheduler/) 的内容。

