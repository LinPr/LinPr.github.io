---
title: 'csi 11 快照与克隆：snapshot-controller、csi-snapshotter 和 dataSource'
date: 2026-11-29T01:50:00+08:00
draft: false
tags: ["kubernetes", "csi", "存储", "快照", "external-snapshotter", "external-provisioner", "克隆"]
categories: ["存储"]
series: ["csi"]
author: "LinPr"
description: "给 data-pg-0 打一个快照，再用它恢复出一块新卷，中间经过 snapshot-controller、csi-snapshotter、external-provisioner 和驱动四方交接。本篇按源码讲清 VolumeSnapshot 与 VolumeSnapshotContent 的绑定、readyToUse 和 restoreSize 从哪来、dataSource 怎么变成 CreateVolumeRequest 里的 VolumeContentSource，以及 hostpath 与 nfs 的快照实现为什么不同。"
---

[csi 10](/posts/csi-10-expansion/) 结束时，`data-pg-0` 已经在线扩到 10Gi，hostpath 驱动 `state.json` 里这块卷的 `VolSize` 也随 `ControllerExpandVolume` 改成了 10Gi。下一步是做一次快照。在 `demo` 命名空间里提交一个 VolumeSnapshot：

```yaml {linenos=inline}
# VolumeSnapshotClass 与 VolumeSnapshot（集群里已装好 external-snapshotter 的 CRD）
apiVersion: snapshot.storage.k8s.io/v1
kind: VolumeSnapshotClass
metadata:
  name: csi-hostpath-snapclass
driver: hostpath.csi.k8s.io
deletionPolicy: Delete
---
apiVersion: snapshot.storage.k8s.io/v1
kind: VolumeSnapshot
metadata:
  name: data-pg-0-snap1
  namespace: demo
spec:
  volumeSnapshotClassName: csi-hostpath-snapclass
  source:
    persistentVolumeClaimName: data-pg-0
```

这两个对象对应快照里的两层配置：

1. 第 2–7 行是 VolumeSnapshotClass，和 csi-driver-host-path 仓库 `deploy/kubernetes-1.35/hostpath/csi-hostpath-snapshotclass.yaml` 一致。`driver` 决定哪个 csi-snapshotter 处理，`deletionPolicy` 决定删 VolumeSnapshot 时底层快照删不删。
2. 第 9–17 行是 VolumeSnapshot。`spec.source` 里 `persistentVolumeClaimName` 和 `volumeSnapshotContentName` 必须二选一，CRD 的 CEL 规则写着 `exactly one of volumeSnapshotContentName and persistentVolumeClaimName must be set`，两者设置后都不可修改。

提交后马上 `kubectl get volumesnapshot -n demo`，`READYTOUSE` 一栏先是 `false`，几秒后变成 `true`，`RESTORESIZE` 显示 `10Gi`，`SNAPSHOTCONTENT` 一栏多出一个 `snapcontent-` 开头的名字。随后再建一个 `dataSource` 指向它的 PVC，就能得到一块内容相同的新卷。

这一篇回答三个问题：

1. 一个 VolumeSnapshot 是怎么变成驱动里的一份快照文件的，`readyToUse`、`restoreSize`、`creationTime` 和 `snapshotHandle` 分别由谁写；
2. 新 PVC 的 `dataSource` 怎么被 external-provisioner 翻译成 `CreateVolumeRequest.volume_content_source`，中间有哪些校验；
3. 快照删除和恢复同时发生时，哪几个 finalizer 在保护数据。

## 一、两个控制器，一条交接链

### 1.1 snapshot-controller 与 csi-snapshotter 的分工

开头场景里，用户只提交了一个 VolumeSnapshot，却多出一个集群级的 VolumeSnapshotContent。这一节先回答：这两个对象分别由谁维护，为什么快照功能要拆成两个进程。

external-snapshotter 仓库编出两个二进制，代码分别在 `pkg/common-controller` 和 `pkg/sidecar-controller`：

| 组件 | 部署形态 | watch 的对象 | 写的对象 | 调 CSI RPC |
| --- | --- | --- | --- | --- |
| snapshot-controller | 集群里一个 Deployment，与驱动无关 | VolumeSnapshot、VolumeSnapshotContent、PVC | 创建 VolumeSnapshotContent；写 VolumeSnapshot 的 status 和 finalizer；给源 PVC 加 finalizer | 不调 |
| csi-snapshotter | 驱动 Pod 里的 sidecar，每个驱动一份 | VolumeSnapshotContent（只处理 `spec.driver` 等于自己驱动名的） | VolumeSnapshotContent 的 status、注解和 finalizer | `CreateSnapshot`、`DeleteSnapshot`、`ListSnapshots` |

**两者之间不直接通信，唯一的交接点是 VolumeSnapshotContent。** snapshot-controller 只负责「命名空间里的请求」和「集群里的快照记录」之间的绑定，csi-snapshotter 只负责「快照记录」和「存储系统里的快照」之间的同步。

这与 PVC/PV 的分工一一对应：PV 控制器在 kube-controller-manager 里管绑定，external-provisioner 管 `CreateVolume`。快照的 CRD 不在 Kubernetes 主仓库，绑定逻辑也就放进了独立的 snapshot-controller。

### 1.2 一次快照经过的对象

1.1 给出了分工，下面用一张图把开头的两步操作串起来：左列是创建快照，右列是从快照恢复。

{{< figure src="/images/posts/csi/11-snapshot-flow.svg" link="/images/posts/csi/11-snapshot-flow.svg" caption="创建快照时 snapshot-controller 和 csi-snapshotter 靠 VolumeSnapshotContent 交接，恢复时 external-provisioner 读快照对象的 status 拼出 CreateVolume 请求（点击查看大图）" >}}

图里的交接按顺序有五次：

1. snapshot-controller 看到 `data-pg-0-snap1`，按 class 和源 PV 创建 VolumeSnapshotContent；
2. csi-snapshotter 看到 `status` 为空的 Content，调驱动的 `CreateSnapshot`；
3. csi-snapshotter 把驱动返回的 `snapshot_id`、`size_bytes`、`ready_to_use`、`creation_time` 写进 Content 的 `status`；
4. snapshot-controller 把 Content 的 `status` 复制到 VolumeSnapshot 的 `status`；
5. 恢复时 external-provisioner 读 VolumeSnapshot 的 `readyToUse`、`restoreSize` 和 Content 的 `snapshotHandle`，放进 `CreateVolumeRequest`。

前四步属于快照本身，第五步属于卷供应。下一节从第 1 步开始，看 snapshot-controller 怎么建出 VolumeSnapshotContent。

## 二、snapshot-controller：从 VolumeSnapshot 到 VolumeSnapshotContent

### 2.1 syncSnapshot 的入口顺序

上一节说 snapshot-controller 只做绑定。这一节看它收到 `data-pg-0-snap1` 后按什么顺序处理，Content 又是在哪一步建出来的。

`syncSnapshot` 对每个 VolumeSnapshot 依次做五件事：

1. `checkandRemovePVCFinalizer`：源 PVC 不再被任何快照使用时，摘掉它上面的 `snapshot.storage.kubernetes.io/pvc-as-source-protection`；
2. 有 `DeletionTimestamp` 时走 `processSnapshotWithDeletionTimestamp`，删除逻辑放到第七节；
3. 再校验一次 `PersistentVolumeClaimName` 与 `VolumeSnapshotContentName` 恰好设置一个，否则发 `SnapshotValidationError` 事件；
4. `checkandAddSnapshotFinalizers` 补上 finalizer（第七节的表格列出全部）；
5. 快照未就绪或未绑定时进 `syncUnreadySnapshot`，否则进 `syncReadySnapshot`。

`syncUnreadySnapshot` 再按来源分三种：`spec.source.volumeSnapshotContentName` 非空的是预先导入的快照，直接去绑定已有 Content；属于 VolumeGroupSnapshot（一次为多块卷取同一时刻快照的对象，第八节展开）的成员由组快照流程处理；剩下的动态快照先按名字找 Content，找不到才调 `createSnapshotContent`。

### 2.2 createSnapshotContent 填了哪些字段

2.1 的最后一步落到 `createSnapshotContent`。它决定了 csi-snapshotter 之后能拿到的全部输入：

```go {linenos=inline}
// pkg/common-controller/snapshot_controller.go（external-snapshotter）
func (ctrl *csiSnapshotCommonController) createSnapshotContent(snapshot *crdv1.VolumeSnapshot) (*crdv1.VolumeSnapshotContent, error) {
	// ...
	err := ctrl.ensurePVCFinalizer(snapshot)
	if err != nil {
		klog.Errorf("createSnapshotContent failed to add finalizer for source of snapshot %s", err)
		return nil, err
	}

	class, volume, contentName, snapshotterSecretRef, err := ctrl.getCreateSnapshotInput(snapshot)
	// ...
	snapshotContent := &crdv1.VolumeSnapshotContent{
		ObjectMeta: metav1.ObjectMeta{
			Name: contentName,
		},
		Spec: crdv1.VolumeSnapshotContentSpec{
			VolumeSnapshotRef: *snapshotRef,
			Source: crdv1.VolumeSnapshotContentSource{
				VolumeHandle: &volume.Spec.CSI.VolumeHandle,
			},
			VolumeSnapshotClassName: &(class.Name),
			DeletionPolicy:          class.DeletionPolicy,
			Driver:                  class.Driver,
		},
	}
	// ...
	if updateContent, err = ctrl.clientset.SnapshotV1().VolumeSnapshotContents().Create(context.TODO(), snapshotContent, metav1.CreateOptions{}); err == nil || apierrs.IsAlreadyExists(err) {
		// Save succeeded.
		if err != nil {
			klog.V(3).Infof("volume snapshot content %q for snapshot %q already exists, reusing", snapshotContent.Name, utils.SnapshotKey(snapshot))
			err = nil
			updateContent = snapshotContent
		} else {
			// ...
		}
	}
	// ...
	msg := fmt.Sprintf("Waiting for a snapshot %s to be created by the CSI driver.", utils.SnapshotKey(snapshot))
	ctrl.eventRecorder.Event(snapshot, v1.EventTypeNormal, "CreatingSnapshot", msg)
	// ...
}
```

这段代码分四步：

1. 先给源 PVC 加 finalizer（第 4–8 行），保证快照做完之前 `data-pg-0` 删不掉；
2. `getCreateSnapshotInput`（第 10 行）取 class、源 PV 和 Content 名。没有 class 会报 `failed to take snapshot %s without a snapshot class`；`contentName` 来自 `utils.GetDynamicSnapshotContentNameForSnapshot`，值是 `"snapcontent-" + string(snapshot.UID)`；
3. 拼出 Content（第 12–25 行）：`VolumeHandle` 直接取 PV 的 `spec.csi.volumeHandle`，`Driver` 和 `DeletionPolicy` 取自 class；
4. 创建时把 `AlreadyExists` 当成功（第 27–32 行），最后发 `CreatingSnapshot` 事件（第 38–39 行）。

**Content 名由 VolumeSnapshot 的 UID 决定，所以重复创建总会撞到同一个名字。** 控制器重启或 informer 缓存落后时，第二次 `Create` 只会得到 `AlreadyExists`，不会多出一份 Content，更不会多调一次驱动。

### 2.3 status 怎么从 Content 回到 VolumeSnapshot

2.2 建出的 Content 此时还没有 `status`。等 csi-snapshotter 写完 Content 的 `status`，snapshot-controller 再通过 `updateSnapshotStatus` 把它搬回 VolumeSnapshot：

```go {linenos=inline}
// pkg/common-controller/snapshot_controller.go（external-snapshotter）
func (ctrl *csiSnapshotCommonController) updateSnapshotStatus(snapshot *crdv1.VolumeSnapshot, content *crdv1.VolumeSnapshotContent) (*crdv1.VolumeSnapshot, error) {
	// ...
	boundContentName := content.Name
	var createdAt *time.Time
	if content.Status != nil && content.Status.CreationTime != nil {
		unixTime := time.Unix(0, *content.Status.CreationTime)
		createdAt = &unixTime
	}
	var size *int64
	if content.Status != nil && content.Status.RestoreSize != nil {
		size = content.Status.RestoreSize
	}
	var readyToUse bool
	if content.Status != nil && content.Status.ReadyToUse != nil {
		readyToUse = *content.Status.ReadyToUse
	}
	// ...
	if snapshotObj.Status == nil {
		newStatus = &crdv1.VolumeSnapshotStatus{
			BoundVolumeSnapshotContentName: &boundContentName,
			ReadyToUse:                     &readyToUse,
		}
		if createdAt != nil {
			newStatus.CreationTime = &metav1.Time{Time: *createdAt}
		}
		if size != nil {
			newStatus.RestoreSize = resource.NewQuantity(*size, resource.BinarySI)
		}
		// ...
```

四个字段在两个对象上的形态不同：

| 字段 | VolumeSnapshotContent.status | VolumeSnapshot.status | 转换（行号） |
| --- | --- | --- | --- |
| 创建时间 | `creationTime`，int64 纳秒 | `creationTime`，`metav1.Time` | `time.Unix(0, ...)`（第 6–9、24–26 行） |
| 大小 | `restoreSize`，int64 字节 | `restoreSize`，Quantity | `resource.NewQuantity(..., resource.BinarySI)`（第 27–29 行） |
| 就绪 | `readyToUse` | `readyToUse` | 原样复制，缺省 `false`（第 14–17 行） |
| 快照 ID | `snapshotHandle` | 无此字段 | 不复制 |

**`snapshotHandle` 只存在 Content 上，VolumeSnapshotStatus 里根本没有这个字段。** 所以恢复时 external-provisioner 必须顺着 `boundVolumeSnapshotContentName` 再读一次 Content，第五节会看到这一步。`restoreSize` 的 10737418240 字节用 `BinarySI` 格式化后，`kubectl` 里显示为 `10Gi`。

到这里 snapshot-controller 的两次交接都讲完了：建 Content、搬 status。中间真正调驱动的是 csi-snapshotter，下一节看它怎么决定「调 `CreateSnapshot`」还是「什么都不做」。

## 三、csi-snapshotter：调 CreateSnapshot 并回写 status

### 3.1 syncContent 的三条路

第二节结束时，集群里多了一个 `status` 为空的 `snapcontent-<UID>`。csi-snapshotter 只看 `spec.driver` 等于自己驱动名的 Content（`snapshot_controller_base.go` 里比较 `content.Spec.Driver != ctrl.driverName`），对每个 Content 执行 `syncContent`：

```go {linenos=inline}
// pkg/sidecar-controller/snapshot_controller.go（external-snapshotter）
func (ctrl *csiSnapshotSideCarController) syncContent(content *crdv1.VolumeSnapshotContent) (requeue bool, err error) {
	// ...
	if ctrl.shouldDelete(content) {
		// ...
		if content.Spec.DeletionPolicy == crdv1.VolumeSnapshotContentDelete &&
			content.Status != nil && content.Status.SnapshotHandle != nil && content.Status.VolumeGroupSnapshotHandle == nil {
			// ...
			content, err = ctrl.deleteCSISnapshot(content)
			// ...
		}
		// ...
		err := ctrl.removeContentFinalizer(content)
		// ...
		return false, nil
	}

	// ...
	_, groupSnapshotMember := content.Annotations[utils.VolumeGroupSnapshotHandleAnnotation]
	if content.Spec.Source.VolumeHandle != nil && content.Status == nil && !groupSnapshotMember {
		klog.V(5).Infof("syncContent: Call CreateSnapshot for content %s", content.Name)
		return ctrl.createSnapshot(content)
	}

	// ...
	if contentIsReady(content) {
		// ...
		_, err = ctrl.removeAnnVolumeSnapshotBeingCreated(content)
		// ...
		return false, nil
	}
	return ctrl.checkandUpdateContentStatus(content)
}
```

三条路按顺序判断：

1. `shouldDelete` 为真时走删除（第 4–15 行）：策略是 `Delete`、`SnapshotHandle` 已有且不属于组快照，才调 `DeleteSnapshot`；随后摘掉 Content 的 finalizer；
2. `VolumeHandle` 非空、`Status` 为空、不是组成员时调 `createSnapshot`（第 19–22 行），这是动态快照的第一次调用；
3. 已就绪就只清理注解后返回（第 25–30 行），否则进 `checkandUpdateContentStatus` 继续轮询（第 31 行）。

**第 3 条里的「轮询」对动态快照不是调 `ListSnapshots`，而是再调一次 `CreateSnapshot`。** `checkandUpdateContentStatusOperation` 只对预先导入的快照和组成员调 `GetSnapshotStatus`（底层是 `ListSnapshots`），动态快照走 `createSnapshotWrapper`，依赖驱动对同名请求的幂等返回。驱动可以先返回 `ready_to_use: false`（比如云盘还在上传），sidecar 会反复调到它变成 `true`。

### 3.2 createSnapshotWrapper 和 being-created 注解

3.1 的第 2、3 条最后都进 `createSnapshotWrapper`。它在调驱动前后各写一次 Content：

```go {linenos=inline}
// pkg/sidecar-controller/snapshot_controller.go（external-snapshotter）
func (ctrl *csiSnapshotSideCarController) createSnapshotWrapper(content *crdv1.VolumeSnapshotContent) (*crdv1.VolumeSnapshotContent, error) {
	// ...
	class, snapshotterCredentials, err := ctrl.getCSISnapshotInput(content)
	// ...
	content, err = ctrl.setAnnVolumeSnapshotBeingCreated(content)
	// ...
	parameters, err := utils.RemovePrefixedParameters(class.Parameters)
	// ...
	if ctrl.extraCreateMetadata {
		parameters[utils.PrefixedVolumeSnapshotNameKey] = content.Spec.VolumeSnapshotRef.Name
		parameters[utils.PrefixedVolumeSnapshotNamespaceKey] = content.Spec.VolumeSnapshotRef.Namespace
		parameters[utils.PrefixedVolumeSnapshotContentNameKey] = content.Name
	}
	// ...
	driverName, snapshotID, creationTime, size, readyToUse, accessibleTopology, err := ctrl.handler.CreateSnapshot(content, parameters, snapshotterCredentials, accessibilityRequirements)
	if err != nil {
		// ...
		if isCSIFinalError(err) {
			var removeAnnotationErr error
			if content, removeAnnotationErr = ctrl.removeAnnVolumeSnapshotBeingCreated(content); removeAnnotationErr != nil {
				return content, fmt.Errorf("failed to remove VolumeSnapshotBeingCreated annotation from the content %s: %s", content.Name, removeAnnotationErr)
			}
		}

		return content, fmt.Errorf("failed to take snapshot of the volume %s: %q", *content.Spec.Source.VolumeHandle, err)
	}
	// ...
	if creationTime.IsZero() {
		creationTime = time.Now()
	}
	// ...
```

这段的关键是注解 `snapshot.storage.kubernetes.io/volumesnapshot-being-created` 的生命周期：

1. 调驱动前先打上注解（第 6 行），表示请求已经发给存储系统；
2. 开了 `--extra-create-metadata` 时，往参数里加 `csi.storage.k8s.io/volumesnapshot/name` 等三个键（第 10–14 行），驱动可以拿来给后端快照打标签；
3. `CreateSnapshot` 出错时，只有 `isCSIFinalError` 为真才摘注解（第 19–24 行）；
4. 驱动没返回 `creation_time` 时用当前时间（第 29–31 行），之后调 `updateSnapshotContentStatus` 写 `snapshotHandle`、`readyToUse`、`creationTime`、`restoreSize`，再摘注解。

`isCSIFinalError` 把 `Canceled`、`DeadlineExceeded`、`Unavailable`、`ResourceExhausted`、`Aborted` 当作非最终错误，非 gRPC 错误也算非最终。这五种情况下存储系统可能已经建了快照只是没来得及回复，所以注解必须留着。

### 3.3 时间线：超时期间删除快照

3.2 留下的注解只有和删除一起看才有意义。设想 `CreateSnapshot` 超时（csi-snapshotter 的 `--timeout` 默认 1 分钟），同时用户删掉了 `data-pg-0-snap1`：

| 时刻 | csi-snapshotter | Content `snapcontent-<UID>` | 用户 / snapshot-controller |
| --- | --- | --- | --- |
| t0 | 打注解，发 `CreateSnapshot` | 有 being-created 注解，`status` 为空 | |
| t1 | 等待驱动 | 同上 | `kubectl delete volumesnapshot`；snapshot-controller 给 Content 打 being-deleted 注解并发起删除 |
| t2 | 返回 `DeadlineExceeded`，非最终错误，注解保留 | 有 `deletionTimestamp`，两个注解都在 | |
| t3 | 重新入队；`shouldDelete` 看到 being-created 注解返回 `false`，再调 `CreateSnapshot` | 同上 | |
| t4 | 驱动按名字 `snapshot-<VS UID>` 返回已存在的快照，写 `status.snapshotHandle`，摘 being-created | `status` 有值 | |
| t5 | `shouldDelete` 为真，`DeleteSnapshot`，摘 finalizer | 被删除 | VolumeSnapshot 的 bound finalizer 随之摘掉 |

**being-created 注解把「删除」推迟到「确认后端到底有没有快照」之后。** 如果 t3 直接删 Content，`status.snapshotHandle` 为空，sidecar 不知道该删哪个后端快照，t0 时可能已经建好的快照就泄漏了。t4 能拿回同一个快照，靠的是 `makeSnapshotName` 用 VolumeSnapshot 的 UID 生成请求名，加上驱动对同名请求的幂等处理。

csi-snapshotter 的部分到此结束：它把 Content 变成了带 `snapshotHandle` 的就绪快照。下一节看两个驱动在 `CreateSnapshot` 里实际做了什么，它们返回的 `size_bytes` 又会直接决定恢复时能申请多大的卷。

## 四、驱动侧：hostpath 和 nfs 的快照实现

### 4.1 hostpath：tar 一个目录，大小取 VolSize

前三节的控制器都与驱动无关，真正产生数据副本的是驱动的 `CreateSnapshot`。hostpath 的实现在加锁、按名字查重之后是这样的：

```go {linenos=inline}
// pkg/hostpath/controllerserver.go（csi-driver-host-path）
	snapshotID := uuid.NewUUID().String()
	creationTime := timestamppb.Now()
	file := hp.getSnapshotPath(snapshotID)
	opts, err := optionsFromParameters(hostPathVolume, req.Parameters)
	// ...
	if err := hp.createSnapshotFromVolume(hostPathVolume, file, opts...); err != nil {
		return nil, err
	}
	// ...
	snapshot.Path = file
	snapshot.CreationTime = creationTime
	snapshot.SizeBytes = hostPathVolume.VolSize
	snapshot.ReadyToUse = true

// pkg/hostpath/hostpath.go
func (hp *hostPath) createSnapshotFromVolume(vol state.Volume, file string, opts ...string) error {
	// ...
	} else {
		klog.V(4).Infof("Creating snapshot of Filesystem Mode Volume")
		cmdName = "tar"
		opts = append(
			[]string{"czf", file, "-C", vol.VolPath},
			opts...,
		)
		args = []string{"."}
	}
```

hostpath 做快照分三步：

1. 生成新的 UUID 作为 `snapshot_id`，文件路径是 `getSnapshotPath` 返回的 `<statedir>/<id>.snap`（第 2–4 行），`statedir` 默认 `/csi-data-dir`；
2. 文件系统卷执行 `tar czf <file> -C <VolPath> .`（第 21–26 行）；块设备卷改用 `cp` 整个文件。class 参数 `ignoreFailedRead: "true"` 会追加 `--ignore-failed-read`（`optionsFromParameters`，第 5 行）；
3. `SizeBytes` 直接取源卷的 `VolSize`，`ReadyToUse` 固定为 `true`（第 13–14 行）。

命令同步执行，返回时快照已经完整落盘，所以 hostpath 第一次调用就返回就绪。`data-pg-0` 在 csi 10 扩容后 `VolSize` 是 10737418240，这就是 `restoreSize: 10Gi` 的来源，与目录里实际有多少数据无关。

### 4.2 nfs：TarPack 打包，大小取归档文件

4.1 的 hostpath 把容量当大小。csi-driver-nfs 同样用 tar 格式，但打包方式和大小来源都不同：

```go {linenos=inline}
// pkg/nfs/controllerserver.go（csi-driver-nfs）
	dstPath := filepath.Join(snapInternalVolPath, snapshot.archiveName(cs.Driver.enableSnapshotCompression))
	// ...
	limits := cs.Driver.snapshotTarLimits()
	if cs.useTarCommandForSnapshot(limits) {
		var tarArgs []string
		if cs.Driver.enableSnapshotCompression {
			tarArgs = []string{"-C", srcPath, "-czvf", dstPath, "."}
		} else {
			tarArgs = []string{"-C", srcPath, "-cvf", dstPath, "."}
		}
		// ...
	} else {
		if err := TarPack(srcPath, dstPath, cs.Driver.enableSnapshotCompression, limits); err != nil {
			return nil, status.Errorf(codes.Internal, "failed to create archive for snapshot: %v", err)
		}
	}
	// ...
	var snapshotSize int64
	fi, err := os.Stat(dstPath)
	if err != nil {
		klog.Warningf("failed to determine snapshot size: %v", err)
	} else {
		snapshotSize = fi.Size()
	}
```

nfs 的流程有三处与 hostpath 不同：

1. 归档写到 VolumeSnapshotClass 参数 `server`、`share` 指定的 NFS 共享（缺省用源卷所在的共享，`newNFSSnapshot`），先 `internalMount` 快照目标和源卷，文件名由 `archiveName` 决定，压缩时是 `<src>.tar.gz`（第 2 行）；
2. 默认走 Go 实现的 `TarPack`（第 13–17 行）。只有 `--use-tar-command-in-snapshot=true` 且没设置大小限制时才调外部 `tar`（第 5–12 行）；
3. `SizeBytes` 是归档文件的实际大小（第 19–25 行），压缩默认开启（`--enable-snapshot-compression` 默认 `true`）。

| | hostpath | nfs |
| --- | --- | --- |
| 快照存在哪 | 驱动节点 `<statedir>/<id>.snap` | NFS 共享上的 `<src>.tar.gz` 或 `<src>.tar` |
| 打包方式 | 外部 `tar czf` | 默认 Go 的 `TarPack`，可切到外部 `tar` |
| `size_bytes` | 源卷 `VolSize` | 归档文件字节数 |
| 恢复命令 | `tar zxvf <id>.snap -C <新卷>` | `TarUnpack`，先找 `.tar.gz` 再找 `.tar` |

**两者的 `size_bytes` 含义不同，直接影响恢复：hostpath 的快照要求新卷至少 10Gi，nfs 的快照可能只要求几 MB。** 原因在于两个驱动的容量概念：hostpath 在 `state.json` 里记录了每块卷的 `VolSize`，nfs 的卷只是共享上的一个子目录，没有容量记录可取。

nfs 默认用 Go 实现打包，是为了能在打包过程中检查 `snapshotTarLimits` 给出的大小上限，外部 `tar` 做不到这一点，所以设了限制时会忽略 `--use-tar-command-in-snapshot`。

驱动返回后，`data-pg-0-snap1` 就绪。下一节转到图的右列：新 PVC 怎么引用这个快照。

## 五、从快照恢复：dataSource 到 VolumeContentSource

### 5.1 dataSource 与 dataSourceRef

第四节结束时 `data-pg-0-snap1` 已经是 `readyToUse: true`、`restoreSize: 10Gi`。恢复用的是一个普通 PVC，只是多了一个来源字段：

```yaml {linenos=inline}
# PersistentVolumeClaim：从快照恢复
apiVersion: v1
kind: PersistentVolumeClaim
metadata:
  name: data-pg-0-restore
  namespace: demo
spec:
  storageClassName: csi-hostpath-sc
  accessModes: ["ReadWriteOnce"]
  resources:
    requests:
      storage: 10Gi
  dataSource:
    apiGroup: snapshot.storage.k8s.io
    kind: VolumeSnapshot
    name: data-pg-0-snap1
```

第 13–16 行是来源。PVC 有两个来源字段，apiserver 在 `pkg/registry/core/persistentvolumeclaim/strategy.go` 的 `PrepareForCreate` 里按三步处理：

1. `DropDisabledFields`：CrossNamespaceVolumeDataSource 关闭时，丢掉带 `namespace` 的 `dataSourceRef`；
2. `EnforceDataSourceBackwardsCompatibility`：`dataSourceRef` 为空且 `dataSource` 既不是 PVC 也不是 VolumeSnapshot 时，把 `dataSource` 静默清空，保留历史行为；
3. `NormalizeDataSources`：只写了一个字段时把它复制到另一个，跨命名空间的 `dataSourceRef` 不回填 `dataSource`。

所以上面这个 PVC 存进 etcd 后两个字段都有值，内容相同。

**指向任意 CRD（交给 volume populator）的来源只能写在 `dataSourceRef` 里——volume populator 是集群里单独部署的控制器，它读 `dataSourceRef` 指向的对象，把数据写进新卷——写在 `dataSource` 里会被第 2 步丢掉。** 控制这一能力的 AnyVolumeDataSource gate 在 1.33 GA，随后在 1.37 周期被删除（kubernetes 提交 9a1b8cbe492），现在 `dataSourceRef` 总是可用。

### 5.2 external-provisioner 的校验

5.1 的 PVC 进入 external-provisioner 后，`p.dataSource` 先把两个字段归一成一个 `v1.ObjectReference`：有 `DataSource` 用它，命名空间取 PVC 自己的；否则用 `DataSourceRef`，带了 `namespace` 而 gate 关闭时报 `dataSourceRef namespace specified but the CrossNamespaceVolumeDataSource feature is disabled`。

`prepareProvision` 按 `Kind` 分派：VolumeSnapshot 且 `APIVersion` 是 `snapshot.storage.k8s.io` 设 `rc.snapshot`，PersistentVolumeClaim 设 `rc.clone`，其他 kind 发事件 `Assuming an external populator will provision the volume` 后放手。快照来源进 `getSnapshotSource`：

```go {linenos=inline}
// pkg/controller/controller.go（external-provisioner）
func (p *csiProvisioner) getSnapshotSource(ctx context.Context, claim *v1.PersistentVolumeClaim, sc *storagev1.StorageClass, dataSource *v1.ObjectReference) (*csi.VolumeContentSource, error) {
	snapshotObj, err := p.snapshotClient.SnapshotV1().VolumeSnapshots(dataSource.Namespace).Get(ctx, dataSource.Name, metav1.GetOptions{})
	// ...
	if snapshotObj.ObjectMeta.DeletionTimestamp != nil {
		if !checkFinalizer(snapshotObj, snapshotSourceProtectionFinalizer) {
			return nil, fmt.Errorf("snapshot %s is being deleted", dataSource.Name)
		}
	}

	if snapshotObj.Status == nil || snapshotObj.Status.BoundVolumeSnapshotContentName == nil {
		return nil, fmt.Errorf(snapshotNotBound, dataSource.Name)
	}

	snapContentObj, err := p.snapshotClient.SnapshotV1().VolumeSnapshotContents().Get(ctx, *snapshotObj.Status.BoundVolumeSnapshotContentName, metav1.GetOptions{})
	// ...
	if snapContentObj.Spec.Driver != sc.Provisioner {
		return nil, fmt.Errorf(snapshotDifferentDriver, *snapshotObj.Status.BoundVolumeSnapshotContentName, dataSource.Name, sc.Name)
	}

	if snapshotObj.Status.ReadyToUse == nil || !*snapshotObj.Status.ReadyToUse {
		return nil, fmt.Errorf("snapshot %s is not Ready", dataSource.Name)
	}
	// ...
	if snapContentObj.Status == nil || snapContentObj.Status.SnapshotHandle == nil {
		return nil, fmt.Errorf("snapshot handle %s is not available", dataSource.Name)
	}

	snapshotSource := csi.VolumeContentSource_Snapshot{
		Snapshot: &csi.VolumeContentSource_SnapshotSource{
			SnapshotId: *snapContentObj.Status.SnapshotHandle,
		},
	}

	if snapshotObj.Status.RestoreSize != nil {
		capacity, exists := claim.Spec.Resources.Requests[v1.ResourceName(v1.ResourceStorage)]
		// ...
		volSizeBytes := capacity.Value()
		if int64(volSizeBytes) < int64(snapshotObj.Status.RestoreSize.Value()) {
			return nil, fmt.Errorf("requested volume size %d is less than the size %d for the source snapshot %s", int64(volSizeBytes), int64(snapshotObj.Status.RestoreSize.Value()), snapshotObj.Name)
		}
		// ...
	}
	// ...
```

`getSnapshotSource` 依次检查五件事，任何一步失败都返回错误，PVC 留在 `Pending` 等下一次重试：

1. 快照正在删除时，只有带 `provisioner.storage.kubernetes.io/volumesnapshot-as-source-protection` finalizer 才放行（第 5–9 行），说明这次恢复已经在进行中；
2. `status.boundVolumeSnapshotContentName` 必须有值（第 11–13 行），再顺着它读 Content（第 15 行）；
3. Content 的 `spec.driver` 必须等于新 PVC 的 StorageClass 的 `provisioner`（第 17–19 行），快照不能跨驱动恢复；
4. `readyToUse` 为真、Content 有 `status.snapshotHandle`（第 21–27 行），后者成为 `SnapshotId`（第 29–33 行）；
5. 请求容量不能小于 `restoreSize`（第 35–43 行）。

**provisioner 只拒绝「比快照小」，不拒绝「比快照大」。** 第 42 行省略的分支只打日志。新卷比快照大时，CSI 规范要求驱动在 `CreateVolume` 里把文件系统扩展到请求的容量，做不到就应当报错。

### 5.3 走查：data-pg-0-restore 的四次状态变化

5.2 的检查都通过后，`prepareProvision` 把结果放进 `req.VolumeContentSource`，并给快照加上 5.2 第 1 条里的 finalizer。用开头的对象走一遍，`demo` 里 `data-pg-0-snap1` 的 UID 记作 `7f3c…`：

1. 初始：PVC `data-pg-0-restore` 为 `Pending`，`spec.dataSource.name: data-pg-0-snap1`；`csi-hostpath-sc` 是 `WaitForFirstConsumer`，调度器给 PVC 写上 `volume.kubernetes.io/selected-node` 之后 provisioner 才开始；
2. `prepareProvision`：`getSnapshotSource` 读到 `restoreSize` 10737418240、请求也是 10737418240，通过；`setSnapshotFinalizer` 给 `data-pg-0-snap1` 加上 `provisioner.storage.kubernetes.io/volumesnapshot-as-source-protection`；
3. `CreateVolume`：请求里 `capacity_range.required_bytes: 10737418240`，`volume_content_source.snapshot.snapshot_id` 是 Content 的 `status.snapshotHandle`（hostpath 生成的 UUID）。
   hostpath 先 `createVolume` 建空目录，再 `loadFromSnapshot` 执行 `tar zxvf <statedir>/<snapshot_id>.snap -C <新卷目录>`，记下 `ParentSnapID`，响应里原样带回 `content_source`；
4. 收尾：provisioner 确认 `rep.GetVolume().ContentSource` 非空，创建 PV `pvc-<restore PVC UID>`，之后 `removeSnapshotFinalizer` 摘掉第 2 步的 finalizer；PV 控制器绑定，PVC 变成 `Bound`。

第 4 步的非空检查有实际作用：驱动如果忽略了 `volume_content_source` 返回一块空卷，provisioner 报 `volume content source missing`，调 `cleanupVolume` 删掉这块卷，避免用户拿到一块看似恢复成功的空盘。换成 nfs 驱动，第 3 步改为 `TarUnpack` 解开归档，第 2 步的容量比较用的是归档大小，请求 1Gi 也能通过。

### 5.4 跨命名空间恢复

5.3 的快照和 PVC 在同一个命名空间。快照放在 `backup` 命名空间、要在 `demo` 里恢复时，只能写 `dataSourceRef.namespace`，这需要 CrossNamespaceVolumeDataSource，它从 1.26 起一直是 Alpha、默认关闭，要同时打开两处：

| 位置 | 开关 | 关闭时的表现 |
| --- | --- | --- |
| kube-apiserver | `--feature-gates=CrossNamespaceVolumeDataSource=true` | `DropDisabledFields` 丢掉带 `namespace` 的 `dataSourceRef`，PVC 变成空卷 |
| external-provisioner | `--feature-gates=CrossNamespaceVolumeDataSource=true` | `p.dataSource` 报 gate 关闭的错误 |

gate 打开之后，`p.dataSource` 还会在来源所在的命名空间列出 Gateway API 的 ReferenceGrant——它是跨命名空间的授权对象，写明「哪个命名空间里的哪类对象可以引用我这里的快照」——`IsGranted` 不通过就拒绝（`pkg/controller/controller.go` 的 `dataSource` 函数末尾）。授权由来源命名空间的管理员决定，PVC 所在命名空间的用户没法自己给自己授权。

恢复这条路走完了，用的是快照里的数据。如果来源换成另一个 PVC，数据从活着的卷直接复制，下一节看克隆的不同之处。

## 六、克隆：dataSource 指向 PVC

### 6.1 getPVCSource 的检查

5.2 里 `prepareProvision` 遇到 PersistentVolumeClaim 时设 `rc.clone`，然后进 `getPVCSource`。它要求源卷此刻是一块健康、已绑定、同驱动的卷：

```go {linenos=inline}
// pkg/controller/controller.go（external-provisioner）
	if string(sourcePVC.Status.Phase) != "Bound" {
		return nil, fmt.Errorf("the PVC DataSource %s must have a status of Bound.  Got %v", dataSource.Name, sourcePVC.Status)
	}
	if sourcePVC.ObjectMeta.DeletionTimestamp != nil {
		return nil, fmt.Errorf("the PVC DataSource %s is currently being deleted", dataSource.Name)
	}
	// ...
	capacity := claim.Spec.Resources.Requests[v1.ResourceName(v1.ResourceStorage)]
	requestedSize := capacity.Value()
	srcCapacity := sourcePVC.Spec.Resources.Requests[v1.ResourceName(v1.ResourceStorage)]
	srcPVCSize := srcCapacity.Value()
	if requestedSize < srcPVCSize {
		return nil, fmt.Errorf("error, new PVC request must be greater than or equal in size to the specified PVC data source, requested %v but source is %v", requestedSize, srcPVCSize)
	}
	// ...
	if sourcePV.Spec.CSI.Driver != sc.Provisioner {
		klog.Warningf("the source volume %s for PVC %s/%s is handled by a different CSI driver than requested by StorageClass %s", sourcePVC.Spec.VolumeName, sourcePVC.Namespace, sourcePVC.Name, *claim.Spec.StorageClassName)
		return nil, fmt.Errorf("claim in dataSource not bound or invalid")
	}
```

这些检查和快照来源的思路一致，但对象换成了源 PVC 和它的 PV：

1. 源 PVC 必须 `Bound` 且没有在删除（第 2–7 行）；
2. 新 PVC 的请求不能小于源 PVC 的 `spec.resources.requests.storage`（第 9–15 行），比较的是请求值，不是源 PV 的实际容量；
3. 源 PV 必须由同一个驱动创建（第 17–20 行）。省略部分还要求两边都写了 `storageClassName`、源 PV 的 `claimRef` 指回源 PVC、`volumeMode` 一致。

**克隆没有 `restoreSize` 这样的中间记录，大小下限直接取源 PVC 的请求值。** `data-pg-0` 扩容后请求是 10Gi，克隆它就必须申请至少 10Gi；不同驱动在这一点上没有差异。检查通过后 `getPVCSource` 构造 `VolumeContentSource_Volume`，`volume_id` 是源 PV 的 `spec.csi.volumeHandle`。

两个驱动的复制方式如下：

| | hostpath `loadFromVolume` | nfs `copyFromVolume` |
| --- | --- | --- |
| 额外检查 | 源卷 `VolSize` 不大于新卷容量；访问类型一致 | 无 |
| 文件系统卷 | `cp -a <src>/. <dst>/`，源目录为空时跳过 | 两个卷都 `internalMount` 后执行 `cp -a` |
| 块设备卷 | `dd if=<src> of=<dst>` | 不支持块设备 |

### 6.2 源 PVC 的 cloning-protection finalizer

6.1 的检查只在 `prepareProvision` 那一刻成立。复制可能持续很久，期间源 PVC 被删就会复制到一半。provisioner 在 `prepareProvision` 里调 `setCloneFinalizer`，给源 PVC 加上 `provisioner.storage.kubernetes.io/cloning-protection`，再由 `CloningProtectionController` 决定何时摘掉：

```go {linenos=inline}
// pkg/controller/clone_controller.go（external-provisioner）
// syncClaim removes finalizers from a PVC, when cloning is finished
func (p *CloningProtectionController) syncClaim(ctx context.Context, claim *v1.PersistentVolumeClaim) error {
	if !checkFinalizer(claim, pvcCloneFinalizer) {
		return nil
	}

	// Checking for PVCs in the same namespace to have other states aside from Pending, which means that cloning is still in progress
	pvcList, err := p.claimLister.PersistentVolumeClaims(claim.Namespace).List(labels.Everything())
	if err != nil {
		return err
	}

	// Check for pvc state with DataSource pointing to claim
	for _, pvc := range pvcList {
		if pvc.Spec.DataSource == nil {
			continue
		}

		// Requeue when at least one PVC is still works on cloning
		if pvc.Spec.DataSource.Kind == pvcKind &&
			pvc.Spec.DataSource.Name == claim.Name &&
			pvc.Status.Phase == v1.ClaimPending {
			return fmt.Errorf("PVC '%s' is in 'Pending' state, cloning in progress", pvc.Name)
		}
	}
	// ...
```

`syncClaim` 的判断分三步：

1. 源 PVC 上没有 `pvcCloneFinalizer` 就什么也不做（第 4–6 行）；
2. 列出同一命名空间的所有 PVC（第 9 行），找 `DataSource.Kind` 为 PersistentVolumeClaim、`Name` 等于源 PVC 名的那些（第 21–22 行）；
3. 只要有一个还是 `Pending` 就返回错误重新入队（第 23–24 行），全部不是 `Pending` 时才摘 finalizer。

判断依据是「目标 PVC 是否还 `Pending`」，不看 provisioner 内部状态，所以 provisioner 重启后也能正确收尾。

第 9 行只列 `claim.Namespace`：这个控制器只认同一命名空间里的克隆目标，跨命名空间克隆（需要 CrossNamespaceVolumeDataSource）的目标 PVC 不在它的检查范围内。

快照和克隆都讲完了，它们在各自的源对象上都加了 finalizer。下一节把这些 finalizer 放在一起，看删除和恢复交错时谁挡住了谁。

## 七、finalizer 与删除保护

### 7.1 五个 finalizer 各保护什么

第五、六节分别提到了快照和源 PVC 上的 finalizer，加上 snapshot-controller 自己的，`data-pg-0-snap1` 完整生命周期里会出现五个：

| finalizer | 加在 | 由谁加 / 摘 | 保护什么 |
| --- | --- | --- | --- |
| `snapshot.storage.kubernetes.io/pvc-as-source-protection` | 源 PVC `data-pg-0` | snapshot-controller，`ensurePVCFinalizer` / `checkandRemovePVCFinalizer` | 快照没做完之前源 PVC 不被删 |
| `snapshot.storage.kubernetes.io/volumesnapshot-as-source-protection` | VolumeSnapshot | snapshot-controller，`checkandAddSnapshotFinalizers` 无条件加；删除时没有 `Pending` 的 PVC 在用它才摘 | 有 `Pending` 的 PVC 正在用它恢复 |
| `snapshot.storage.kubernetes.io/volumesnapshot-bound-protection` | VolumeSnapshot | snapshot-controller，已绑定且 `deletionPolicy: Delete` 时加 | 先删 Content 再删 VolumeSnapshot |
| `snapshot.storage.kubernetes.io/volumesnapshotcontent-bound-protection` | VolumeSnapshotContent | snapshot-controller 的 `addContentFinalizer` 加，csi-snapshotter 的 `removeContentFinalizer` 摘 | 后端快照删除成功前 Content 不消失 |
| `provisioner.storage.kubernetes.io/volumesnapshot-as-source-protection` | VolumeSnapshot | external-provisioner，`setSnapshotFinalizer` / `removeSnapshotFinalizer` | 已经通过校验、正在 `CreateVolume` 的恢复 |

第 2 行和第 5 行名字后缀相同，前缀不同，由两个组件各自维护。克隆的 `provisioner.storage.kubernetes.io/cloning-protection` 在 6.2 讲过，不在快照对象上。

### 7.2 恢复进行中删除快照

7.1 的表格列出了「保护什么」，这一节看它们在恢复和删除交错时怎么配合。`kubectl delete volumesnapshot data-pg-0-snap1` 之后，snapshot-controller 在 `checkandRemoveSnapshotFinalizersAndCheckandDeleteContent` 里先做两项阻塞检查：

```go {linenos=inline}
// pkg/common-controller/snapshot_controller.go（external-snapshotter）
	if content != nil && ctrl.isVolumeBeingCreatedFromSnapshot(snapshot) {
		klog.V(4).Infof("checkandRemoveSnapshotFinalizersAndCheckandDeleteContent[%s]: snapshot is being used to restore a PVC", utils.SnapshotKey(snapshot))
		ctrl.eventRecorder.Event(snapshot, v1.EventTypeWarning, "SnapshotDeletePending", "Snapshot is being used to restore a PVC")
		return fmt.Errorf("snapshot %s is in use (being used to restore a PVC), will retry deletion", utils.SnapshotKey(snapshot))
	}
	// ...
	if snapshot.Status != nil && snapshot.Status.VolumeGroupSnapshotName != nil {
		groupSnapshot, err := ctrl.groupSnapshotLister.VolumeGroupSnapshots(snapshot.Namespace).Get(*snapshot.Status.VolumeGroupSnapshotName)
		if err == nil {
			// ...
			return errors.New(msg)
		}
		// ...
	}
	// ...
	if content != nil {
		// ...
		updatedContent, err := ctrl.setAnnVolumeSnapshotBeingDeleted(content)
		// ...
```

删除按三步推进：

1. `isVolumeBeingCreatedFromSnapshot` 找到 `dataSource` 指向这个快照、仍是 `Pending` 的 PVC 时，发 `SnapshotDeletePending` 警告并返回错误重新入队（第 2–6 行）；
2. 快照属于一个还存在的 VolumeGroupSnapshot 时同样拒绝（第 8–14 行），成员快照只能随组一起删；
3. 都通过后给 Content 打 `snapshot.storage.kubernetes.io/volumesnapshot-being-deleted` 注解（第 17–19 行），这就是 3.1 里 `shouldDelete` 等待的信号。

**第 1 步和 provisioner 的 finalizer 是两道独立的保护，覆盖的时间窗不同。** 用 5.3 的对象把时间线排开：

| 时刻 | 用户 | snapshot-controller | external-provisioner | `data-pg-0-snap1` 状态 |
| --- | --- | --- | --- | --- |
| t0 | 创建 `data-pg-0-restore` | | 等 `selected-node` | 无删除标记 |
| t1 | `kubectl delete` | 第 1 步发现 `Pending` PVC，重新入队 | | 有 `deletionTimestamp` |
| t2 | 调度器写入 `selected-node` | 继续重试 | `getSnapshotSource` 看到删除标记，快照上没有 provisioner 的 finalizer，返回错误，PVC 仍 `Pending` | 同上 |
| t3 | 删除 `data-pg-0-restore` | 第 1 步不再命中，打 being-deleted 注解 | | Content 进入删除 |

t2 这一行说明了 provisioner finalizer 的意义：它只在 `prepareProvision` 已经通过、`setSnapshotFinalizer` 已经执行之后才存在。

如果 t1 的删除发生在 5.3 第 2 步之后，`getSnapshotSource` 的第 5–9 行放行，`CreateVolume` 照常完成；如果发生在之前，新 PVC 会一直报错，直到用户删掉它或重新创建快照。

到这里单个快照的生命周期讲完了。多块卷需要同一时刻的快照时，单个 VolumeSnapshot 做不到，下一节简要看 VolumeGroupSnapshot。

## 八、VolumeGroupSnapshot

### 8.1 一次请求，多块卷同一时刻

第七节的最后一项阻塞检查涉及组快照。PostgreSQL 把数据和 WAL 放在两块卷上时，分别打两个 VolumeSnapshot 得到的是两个不同时刻，恢复后可能不一致。VolumeGroupSnapshot 用标签选择器一次选中多块卷，驱动用一次 `CreateVolumeGroupSnapshot` 完成：

```yaml {linenos=inline}
# VolumeGroupSnapshot：对 app=pg 的所有 PVC 做一组快照
apiVersion: groupsnapshot.storage.k8s.io/v1
kind: VolumeGroupSnapshot
metadata:
  name: pg-group-snap1
  namespace: demo
spec:
  volumeGroupSnapshotClassName: csi-hostpath-groupsnapclass
  source:
    selector:
      matchLabels:
        app: pg
```

第 9–12 行是选择范围，和 VolumeSnapshot 一样，`selector` 与 `volumeGroupSnapshotContentName` 二选一。这个对象的处理链和单个快照对应：

1. snapshot-controller 创建 VolumeGroupSnapshotContent，csi-snapshotter 调 `CreateVolumeGroupSnapshot`（请求名前缀由 `--groupsnapshot-name-prefix` 决定，默认 `groupsnapshot`）；
2. 驱动返回每块卷的 `snapshot_id` 后，snapshot-controller 为每个成员各建一个 VolumeSnapshot 和 Content，成员的 `status.volumeGroupSnapshotName` 指回组，带 `volumesnapshot-in-group-protection` finalizer；
3. 恢复时仍然是每块卷一个 PVC，`dataSource` 指向成员 VolumeSnapshot，流程与第五节相同。

版本状态需要分开看：

| 项 | 当前状态 | 位置 |
| --- | --- | --- |
| feature gate `CSIVolumeGroupSnapshot` | GA，默认开启 | external-snapshotter `pkg/features/features.go` |
| CRD 版本 | `v1`、`v1beta2` 提供服务，`v1beta1` 标为 deprecated；存储版本仍是 `v1beta2` | `client/config/crd/groupsnapshot.storage.k8s.io_volumegroupsnapshots.yaml` |
| hostpath | 实现了 `CreateVolumeGroupSnapshot`，对每块卷各执行一次 `createSnapshotFromVolume` | `pkg/hostpath/groupcontrollerserver.go` |
| nfs | 没有实现 GroupController 服务 | csi-driver-nfs `pkg/nfs` 中无 `CreateVolumeGroupSnapshot` |

hostpath 的实现是在 `hp.mutex` 下逐个 tar，并不是存储层面的原子快照；它只保证同一请求里各卷之间没有其他 CSI 调用插入，真正的一致性要靠支持一致性组的存储后端。

## 结语

`data-pg-0-snap1` 从提交到可用，经过了五个组件：

1. snapshot-controller 按 VolumeSnapshot 的 UID 建出 `snapcontent-<UID>`，并把 Content 的 `status` 搬回 VolumeSnapshot；
2. csi-snapshotter 用 `snapshot-<UID>` 作为请求名调 `CreateSnapshot`，being-created 注解保证超时期间不会泄漏后端快照；
3. 驱动决定 `size_bytes` 的含义：hostpath 取 `VolSize`，nfs 取归档大小，这个值成为恢复时的容量下限；
4. external-provisioner 把 `dataSource` 翻译成 `volume_content_source`，并在快照或源 PVC 上加 finalizer，直到新卷建好；
5. 五个 finalizer 和一个删除前检查共同保证「正在被用作来源」的对象不会消失。

快照、恢复、克隆都是在创建数据。[csi 12](/posts/csi-12-teardown/) 反过来看删除：PVC、PV、VolumeAttachment 和节点上的挂载按什么顺序拆掉，`reclaimPolicy` 和各个 finalizer 又在哪一步起作用。
