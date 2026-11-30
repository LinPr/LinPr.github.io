---
title: 'csi 08 NodeStage 与 NodePublish：两级挂载落到磁盘上是什么样'
date: 2026-11-29T01:20:00+08:00
draft: false
tags: ["kubernetes", "csi", "存储", "NodeStage", "NodePublish", "mount"]
categories: ["存储"]
series: ["csi"]
author: "LinPr"
description: "kubelet 的 MountDevice 与 SetUp 最终落到驱动的 NodeStageVolume 与 NodePublishVolume 上。本篇把 staging 路径、target 路径和两份 vol_data.json 用贯穿例子的真实值算出来，讲清 kubelet 传了哪些字段、hostpath 与 nfs 在节点上各自做了什么，以及在节点上用哪些命令能看见这些结果。"
---

[csi 07](/posts/csi-07-kubelet-volume-manager/) 结束时，kubelet 的 ASW 里已经有了 `kubernetes.io/csi/hostpath.csi.k8s.io^2b8f6f4e-...` 这一条，`devicePath` 是空串，`volumeMountStateForPod` 是 `VolumeNotMounted`。`pg-0` 的容器还没起来，因为 `MountVolume` 这个操作还没成功。

这一篇要回答的是「操作成功之后，节点上多了什么」。在 `node-1` 上执行三条命令，能看到三样东西：

```text
$ sudo ls -l /var/lib/kubelet/plugins/kubernetes.io/csi/hostpath.csi.k8s.io/e24ff4965f34d9923c9f87817f8ff4955f2cb5d0a77b1ccab5f9fc2bc1051a33/
total 8
drwxr-x--- 2 root root 4096 Nov 29 01:12 globalmount
-rw------- 1 root root   91 Nov 29 01:12 vol_data.json

$ sudo cat /var/lib/kubelet/plugins/kubernetes.io/csi/hostpath.csi.k8s.io/e24ff496.../vol_data.json
{"driverName":"hostpath.csi.k8s.io","specVolID":"pvc-7c1e2b3a-5d4f-4e8a-9b6c-2f1d0e9a8b7c","volumeHandle":"2b8f6f4e-9d3c-11f0-9a1e-3a7c5d2e1b40","volumeLifecycleMode":"Persistent"}

$ findmnt -T /var/lib/kubelet/pods/a3f6d2c8-1b4e-4f7a-9c05-6d8e2b1f4a77/volumes/kubernetes.io~csi/pvc-7c1e2b3a-5d4f-4e8a-9b6c-2f1d0e9a8b7c/mount
TARGET                                                                                                  SOURCE          FSTYPE OPTIONS
/var/lib/kubelet/pods/a3f6d2c8-1b4e-4f7a-9c05-6d8e2b1f4a77/volumes/kubernetes.io~csi/pvc-7c1e2b3a-.../mount /dev/sda1[/var/lib/csi-hostpath-data/2b8f6f4e-9d3c-11f0-9a1e-3a7c5d2e1b40] ext4 rw,relatime
```

三样东西来自两次 RPC：staging 目录与它的 `vol_data.json` 是 `MountDevice` 调 `NodeStageVolume` 的结果，`findmnt` 看到的 bind mount 是 `SetUpAt` 调 `NodePublishVolume` 的结果；而三个路径名都是 kubelet 在调 RPC 之前算出来的。

{{< figure src="/images/posts/csi/08-stage-publish.svg" link="/images/posts/csi/08-stage-publish.svg" caption="两级挂载的路径来源：kubelet 用 sha256(volumeHandle) 拼出 staging 路径，用 Pod UID 与 PV 名拼出 target 路径，驱动在这两个路径上各做一次动作（点击查看大图）" >}}

## 一、节点上多出来的路径

`MountVolume` 操作内部按顺序调用三个方法：`Attach` 的等待、`MountDevice`、`SetUp`。前两个方法在 `pkg/volume/csi` 里属于 `csiAttacher`，第三个属于 `csiMountMgr`。三个路径都在调 RPC 之前就算好了，所以先把算术做完。

### 1.1 staging 路径是 sha256 拼出来的

`MountDevice` 的 `deviceMountPath` 参数来自 `GetDeviceMountPath`，它只是 `makeDeviceMountPath` 的包装：

```go {linenos=inline}
// pkg/volume/csi/csi_attacher.go
func makeDeviceMountPath(plugin *csiPlugin, spec *volume.Spec) (string, error) {
	if spec == nil {
		return "", errors.New("makeDeviceMountPath failed, spec is nil")
	}

	driver, err := GetCSIDriverName(spec)
	if err != nil {
		return "", err
	}
	if driver == "" {
		return "", errors.New("makeDeviceMountPath failed, csi source driver name is empty")
	}

	csiSource, err := getPVSourceFromSpec(spec)
	if err != nil {
		return "", errors.New(log("makeDeviceMountPath failed to get CSIPersistentVolumeSource: %v", err))
	}

	if csiSource.VolumeHandle == "" {
		return "", errors.New("makeDeviceMountPath failed, CSIPersistentVolumeSource volume handle is empty")
	}

	return filepath.Join(plugin.host.GetPluginDir(plugin.GetPluginName()), driver, globalVolumeDirName(csiSource.VolumeHandle), globalMountInGlobalPath), nil
}

// globalVolumeDirName is the name of the directory MountDevice stages a volume
// under, below the driver's directory. The fallback that finds a global mount
// through a pod's mount reference checks a directory against it as well, so
// both have to compute it the same way.
func globalVolumeDirName(volumeHandle string) string {
	return fmt.Sprintf("%x", sha256.Sum256([]byte(volumeHandle)))
}
```

路径由四段拼成（第 22 行）：

1. `plugin.host.GetPluginDir(plugin.GetPluginName())`：`GetPluginName()` 返回常量 `CSIPluginName = "kubernetes.io/csi"`，`GetPluginDir` 是 `filepath.Join(pluginsDir, pluginName)`，`pluginsDir` 即 `/var/lib/kubelet/plugins`，拼出来是 `/var/lib/kubelet/plugins/kubernetes.io/csi`；
2. `driver`：PV 的 `spec.csi.driver`，本例是 `hostpath.csi.k8s.io`；
3. `globalVolumeDirName(handle)`：**对 VolumeHandle 本身做 sha256，取十六进制**（第 30 行）；
4. `globalMountInGlobalPath`：常量 `"globalmount"`。

第二段的 sha256 值可以直接算：

```text
handle = 2b8f6f4e-9d3c-11f0-9a1e-3a7c5d2e1b40

sha256("2b8f6f4e-9d3c-11f0-9a1e-3a7c5d2e1b40")
     = e24ff4965f34d9923c9f87817f8ff4955f2cb5d0a77b1ccab5f9fc2bc1051a33

staging 路径
= /var/lib/kubelet/plugins/kubernetes.io/csi
  /hostpath.csi.k8s.io
  /e24ff4965f34d9923c9f87817f8ff4955f2cb5d0a77b1ccab5f9fc2bc1051a33
  /globalmount
```

注释里那句「both have to compute it the same way」指的是另一处调用：`csi_global_volumes.go` 在找 orphan 全局挂载时会用同样的公式反推目录名，两处必须一致，否则重建时找不到已经存在的 staging 目录。

为什么不直接拿 VolumeHandle 当目录名？两个原因：handle 是驱动自己定义的字符串，可能包含 `/`、`..` 之类会逃出父目录的字符（nfs 的 handle 就是 `server:share#subDir##` 这种形态）；长度也不可控。sha256 之后固定 64 个十六进制字符，既安全又定长，还能把不同驱动的同名 handle 分开——不过这一层前面已经有驱动名目录了。

**这个 sha256 是整套目录结构的锚点**：`vol_data.json` 放在它的父目录，`NodeStageVolume` 的 `staging_target_path` 就是它本身，卸载时 `NodeUnstageVolume` 也从它反推 VolumeHandle。

### 1.2 target 路径用 Pod UID 和 PV 名

`NodePublishVolume` 的 `target_path` 来自 `csiMountMgr.GetPath`：

```go {linenos=inline}
// pkg/volume/csi/csi_mounter.go
func (c *csiMountMgr) GetPath() string {
	dir := GetCSIMounterPath(filepath.Join(getTargetPath(c.podUID, c.specVolumeID, c.plugin.host)))
	klog.V(4).Info(log("mounter.GetPath generated [%s]", dir))
	return dir
}

func getTargetPath(uid types.UID, specVolumeID string, host volume.VolumeHost) string {
	specVolID := utilstrings.EscapeQualifiedName(specVolumeID)
	return host.GetPodVolumeDir(uid, utilstrings.EscapeQualifiedName(CSIPluginName), specVolID)
}
```

三层拼接：

1. `GetPodVolumeDir(uid, pluginName, volumeName)` 是 `filepath.Join(rootDir, "pods", string(uid), "volumes", pluginName, volumeName)`（`pkg/kubelet/kubelet_getters.go`），即 `/var/lib/kubelet/pods/<podUID>/volumes/<plugin>/<volume>`；
2. 两处 `EscapeQualifiedName` 把斜杠换成 `~`：`kubernetes.io/csi` 变成 `kubernetes.io~csi`（第 9–10 行）。之所以要转义，是因为这个值要做目录名；
3. `GetCSIMounterPath` 再拼一个 `/mount`（第 3 行），与 `vol_data.json` 所在的目录区分开。

本例的 Pod UID 是 `a3f6d2c8-1b4e-4f7a-9c05-6d8e2b1f4a77`，`specVolumeID` 是 PV 名：

```text
target 路径
= /var/lib/kubelet/pods/a3f6d2c8-1b4e-4f7a-9c05-6d8e2b1f4a77
  /volumes/kubernetes.io~csi
  /pvc-7c1e2b3a-5d4f-4e8a-9b6c-2f1d0e9a8b7c
  /mount
```

`specVolumeID` 用的是 PV 名而不是 PVC 名，这一点在 `09` 篇讲 `NodeGetVolumeStats` 时会再出现：kubelet 上报指标时也用 PV 名标识卷。

转义只处理 `/` 一个字符，因为目录名的其他部分受 Kubernetes 对象命名规则约束：PV 名是 DNS 子域名，本来就不允许出现 `/`、空字符之类。`kubernetes.io/csi` 需要转义是因为它带 `/`，这属于插件名而不是对象名。`getPodVolumeDir` 在 Windows 上还会把整个路径转成 Windows 形式，所以 target 路径的「形状」是平台相关的，只有相对结构（`pods/<uid>/volumes/<plugin>/<volume>/mount`）是稳定的。

### 1.3 两份 vol_data.json

两个目录里各有一份 `vol_data.json`，键不完全相同：

| 位置 | 写入者 | 写入了哪些键 |
| --- | --- | --- |
| `<staging 目录的父目录>/vol_data.json` | `MountDevice` | `volumeHandle`、`driverName`、`specVolID`、`volumeLifecycleMode`（+ `seLinuxMountContext`） |
| `<target 目录的父目录>/vol_data.json` | `SetUpAt` | 上面四个再加 `nodeName`、`attachmentID` |

staging 那份的内容（本例实际值）：

```json
{
  "volumeHandle": "2b8f6f4e-9d3c-11f0-9a1e-3a7c5d2e1b40",
  "driverName": "hostpath.csi.k8s.io",
  "specVolID": "pvc-7c1e2b3a-5d4f-4e8a-9b6c-2f1d0e9a8b7c",
  "volumeLifecycleMode": "Persistent"
}
```

键的名字由 `csi_mounter.go` 里的 `volDataKey` 决定，值是字面量 `"specVolID"`、`"volumeHandle"` 等。`saveVolumeData` 用 `json.NewEncoder` 直接编码一个 `map[string]string`，所以键序不固定，`cat` 出来的顺序可能和这里不同。

Pod 目录那份多两个键，因为卸载时 kubelet 需要知道「这块卷挂在哪个节点、对应的 VolumeAttachment 叫什么」，而这两件事只有 Pod 级别才知道。

把本例从 `MountDevice` 到容器启动走一遍，ASW 的变化是这样的：

1. `MountVolume` 开始时 ASW 里没有这条卷（或 `deviceMountState: DeviceNotMounted`、`volumeMountStateForPod: VolumeNotMounted`）；
2. `MountDevice` 成功返回后，`MarkDeviceAsMounted` 把 `deviceMountState` 改成 `DeviceGloballyMounted`，`devicePath` 仍是空串；
3. `SetUpAt` 成功返回后，`MarkVolumeAsMounted` 在 `mountedPods` 里加一条 `volumeMountStateForPod: VolumeMounted`；
4. 下一轮 reconciler 的 `PodExistsInVolume` 返回 true，`WaitForAttachAndMount` 的轮询结束，`SyncPod` 继续往下走容器创建。

如果第 2 步超时（`UncertainProgressError`），ASW 会记成 `DeviceMountUncertain`，第 3 步不会执行；如果第 3 步超时，记 `VolumeMountUncertain`，下一轮 `MountVolume` 会重做。**两个 uncertain 状态的区别在于「要不要重做 stage」：设备级不确定时 kubelet 会重新 `MountDevice`，Pod 级不确定只重做 `SetUp`。**

## 二、MountDevice：把 staging 路径交给驱动

路径算好之后，`MountDevice` 做五件准备，然后发一次 `NodeStageVolume`。

### 2.1 准备动作

第一步是问驱动要不要 stage：

```go {linenos=inline}
// pkg/volume/csi/csi_attacher.go
	// Check whether "STAGE_UNSTAGE_VOLUME" is set
	stageUnstageSet, err := csi.NodeSupportsStageUnstage(ctx)
	if err != nil {
		return err
	}

	// Get secrets and publish context required for mountDevice
	nodeName := string(c.plugin.host.GetNodeName())
	publishContext, err := c.plugin.getPublishContext(c.k8s, csiSource.VolumeHandle, csiSource.Driver, nodeName)

	if err != nil {
		return volumetypes.NewTransientOperationFailure(err.Error())
	}
```

1. `NodeSupportsStageUnstage`（第 3 行）读的是驱动的 Node capabilities，结果缓存在 client 里，每个卷只问一次；
2. `getPublishContext`（第 10 行）按 `csi-<sha256>` 去 Get VolumeAttachment，返回 `status.attachmentMetadata`。这一步在 `06` 篇已经讲过：hostpath 的 metadata 是空的，nfs 则压根没有 VA；
3. 失败时包成 `TransientOperationFailure`（第 13 行），kubelet 会重试。

secrets 的处理与 stage 能力绑定：只有当 `CSIDriver` 支持 `STAGE_UNSTAGE_VOLUME` 且 PV 写了 `nodeStageSecretRef` 时，`MountDevice` 才去读那个 Secret；不支持 stage 的驱动即使写了这个字段也不会读。读到之后以 `secrets` 字段传给 `NodeStageVolume`，与 `SetUpAt` 传给 `NodePublishVolume` 的 `NodePublishSecretRef` 是两个不同的 Secret，不能混用。

接下来按 `stageUnstageSet` 分叉：

```go {linenos=inline}
// pkg/volume/csi/csi_attacher.go
	if !stageUnstageSet {
		klog.Info(log("attacher.MountDevice STAGE_UNSTAGE_VOLUME capability not set. Skipping MountDevice..."))
		// defer does *not* remove the metadata file and it's correct - UnmountDevice needs it there.
		return nil
	}

	// TODO (vladimirvivien) implement better AccessModes mapping between k8s and CSI
	accessMode := v1.ReadWriteOnce
	if spec.PersistentVolume.Spec.AccessModes != nil {
		accessMode = spec.PersistentVolume.Spec.AccessModes[0]
	}

	var nodeStageFSGroupArg *int64
	driverSupportsCSIVolumeMountGroup, err := csi.NodeSupportsVolumeMountGroup(ctx)
	if err != nil {
		return volumetypes.NewTransientOperationFailure(log("attacher.MountDevice failed to determine if the node service has VOLUME_MOUNT_GROUP capability: %v", err))
	}

	err = saveVolumeData(dataDir, volDataFileName, data)
	if err != nil {
		errMsg := log("failed to save volume info data: %v", err)
		klog.Error(errMsg)
		if err := removeMountDir(c.plugin, deviceMountPath); err != nil {
			klog.Error(log("attacher.MountDevice failed to remove mount dir after error [%s]: %v", deviceMountPath, err))
		}
		return errors.New(errMsg)
	}

	if driverSupportsCSIVolumeMountGroup {
		klog.V(3).Infof("Driver %s supports applying FSGroup (has VOLUME_MOUNT_GROUP node capability). Delegating FSGroup application to the driver through NodeStageVolume.", csiSource.Driver)
		nodeStageFSGroupArg = deviceMounterArgs.FsGroup
	}

	fsType := csiSource.FSType
	csiRPCError := csi.NodeStageVolume(ctx,
		csiSource.VolumeHandle,
		publishContext,
		deviceMountPath,
		fsType,
		accessMode,
		nodeStageSecrets,
		csiSource.VolumeAttributes,
		mountOptions,
		nodeStageFSGroupArg)
```

逐条对应：

1. 第 2–6 行：驱动不支持 `STAGE_UNSTAGE_VOLUME` 就直接返回。`globalmount` 目录在更早的 `MkdirAllWithPathCheck` 里以 0750 权限建好，`vol_data.json` 却没有写——注释说的「metadata file 留着」指的是目录，不是文件。nfs 走的就是这条分支；
2. 第 9–12 行：`accessMode` 默认 RWO，实际取 PV 的 `spec.accessModes[0]`，本例是 `ReadWriteOnce`；
3. 第 15–19 行：问驱动是否支持 `VOLUME_MOUNT_GROUP`，支持则把 Pod 的 `fsGroup` 传下去，让驱动自己改权限；
4. 第 21–29 行：写 staging 目录的 `vol_data.json`。**这一步在 `NodeStageVolume` 之前**，所以驱动调用失败时磁盘上仍留着这份文件，`UnmountDevice` 可以据此继续清理；
5. 第 36–45 行：发 RPC，参数是 handle、publish_context、staging 路径、fsType、accessMode、secrets、volumeAttributes、mountOptions、fsGroup。

第 4 点解释了开头 `ls` 里为什么 `vol_data.json` 的时间戳和 `globalmount` 目录几乎一样：一个在 `MountDevice` 里建，一个在紧接着的同一函数里写。

### 2.2 请求体里到底有什么

`csi.NodeStageVolume` 是 `csiDriverClient` 的方法，它把参数组装成 CSI 请求：

```go {linenos=inline}
// pkg/volume/csi/csi_client.go
	req := &csipbv1.NodeStageVolumeRequest{
		VolumeId:          volID,
		PublishContext:    publishContext,
		StagingTargetPath: stagingTargetPath,
		VolumeCapability: &csipbv1.VolumeCapability{
			AccessMode: &csipbv1.VolumeCapability_AccessMode{
				Mode: accessModeMapper(accessMode),
			},
		},
		Secrets:       secrets,
		VolumeContext: volumeContext,
	}

	if fsType == fsTypeBlockName {
		req.VolumeCapability.AccessType = &csipbv1.VolumeCapability_Block{
			Block: &csipbv1.VolumeCapability_BlockVolume{},
		}
	} else {
		mountVolume := &csipbv1.VolumeCapability_MountVolume{
			FsType:     fsType,
			MountFlags: mountOptions,
		}
		if fsGroup != nil {
			mountVolume.VolumeMountGroup = strconv.FormatInt(*fsGroup, 10 /* base */)
		}
		req.VolumeCapability.AccessType = &csipbv1.VolumeCapability_Mount{
			Mount: mountVolume,
		}
	}
```

本例的实际取值：

| 字段 | 值 | 来源 |
| --- | --- | --- |
| `volume_id` | `2b8f6f4e-9d3c-11f0-9a1e-3a7c5d2e1b40` | PV 的 `spec.csi.volumeHandle` |
| `staging_target_path` | `/var/lib/kubelet/plugins/kubernetes.io/csi/hostpath.csi.k8s.io/e24ff496.../globalmount` | `makeDeviceMountPath` |
| `publish_context` | `{}`（hostpath） | VA 的 `status.attachmentMetadata` |
| `volume_context` | PV 的 `spec.csi.volumeAttributes` | provisioner 创建时写入 |
| `volume_capability.access_mode` | RWO 映射后的值 | `accessModeMapper` |
| `volume_capability.mount.fs_type` | `""` | PV 的 `spec.csi.fsType` 为空 |
| `volume_capability.mount.mount_flags` | `[]` | PV 的 `spec.mountOptions` |
| `volume_capability.mount.volume_mount_group` | 不设置 | 驱动不支持 `VOLUME_MOUNT_GROUP` |

`fs_type` 为空是 CSI 的常见情况：插件把「用什么文件系统」留给驱动决定，hostpath 用宿主机上已有目录，nfs 固定 `nfs`。

`mount_flags` 来自 PV 的 `spec.mountOptions`。provisioner 建 PV 时不会自动填这个字段，只有 StorageClass 写了 `mountOptions` 才会带上。本例的 `csi-hostpath-sc` 没写，所以是空数组；nfs 的 StorageClass 通常会写 `nfsvers=4.1` 之类的参数，它们会出现在这里的 `mount_flags` 里，而不是 `volume_context` 里。

SELinux 也走同一处：如果 `CSIDriver.spec.seLinuxMount` 为 true 且 Pod 有 SELinux 选项，kubelet 会把 `context="..."` 追加进 `mount_flags`（`util.AddSELinuxMountOption`），并把 label 记进 `vol_data.json` 的 `seLinuxMountContext`。两份驱动的 `CSIDriver` 都没开这个字段，所以本例的 `mount_flags` 里没有 context 选项。

### 2.3 hostpath 的 NodeStage 只记账

hostpath 的 `NodeStageVolume` 不碰挂载点，只把 staging 路径记进 `state.json`：

```go {linenos=inline}
// pkg/hostpath/nodeserver.go
func (hp *hostPath) NodeStageVolume(ctx context.Context, req *csi.NodeStageVolumeRequest) (*csi.NodeStageVolumeResponse, error) {

	// Check arguments
	if len(req.GetVolumeId()) == 0 {
		return nil, status.Error(codes.InvalidArgument, "Volume ID missing in request")
	}
	stagingTargetPath := req.GetStagingTargetPath()
	if stagingTargetPath == "" {
		return nil, status.Error(codes.InvalidArgument, "Target path missing in request")
	}
	if req.GetVolumeCapability() == nil {
		return nil, status.Error(codes.InvalidArgument, "Volume Capability missing in request")
	}

	// Lock before acting on global state. A production-quality
	// driver might use more fine-grained locking.
	hp.mutex.Lock()
	defer hp.mutex.Unlock()

	vol, err := hp.state.GetVolumeByID(req.VolumeId)
	if err != nil {
		return nil, err
	}

	if hp.config.EnableAttach && !vol.Attached {
		return nil, status.Errorf(codes.Internal, "ControllerPublishVolume must be called on volume '%s' before staging on node",
			vol.VolID)
	}

	if vol.Staged.Has(stagingTargetPath) {
		klog.V(4).Infof("Volume %q is already staged at %q, nothing to do.", req.VolumeId, stagingTargetPath)
		return &csi.NodeStageVolumeResponse{}, nil
	}

	if !vol.Staged.Empty() {
		return nil, status.Errorf(codes.FailedPrecondition, "volume %q is already staged at %v", req.VolumeId, vol.Staged)
	}

	vol.Staged.Add(stagingTargetPath)
	if err := hp.state.UpdateVolume(vol); err != nil {
		return nil, err
	}

	return &csi.NodeStageVolumeResponse{}, nil
}
```

四步：

1. 校验三个必填参数（第 5–14 行）；
2. 全局互斥锁（第 18–19 行），注释自己承认「生产级驱动会用更细的锁」；
3. `EnableAttach` 打开时要求先 `ControllerPublishVolume`（第 26–29 行）。默认部署里这个开关是关的，所以这条检查恒不生效；
4. `Staged` 集合里已经有这个 staging 路径就返回成功（第 31–34 行），已有别的路径则报 `FailedPrecondition`（第 36–38 行），最后把路径加进集合（第 40 行）。

**所以 hostpath 的 `globalmount` 目录始终是空的**，`findmnt` 在它上面查不到任何挂载。它存在的意义只是给 kubelet 一个「staging 成功」的目录标记，以及让驱动有机会记住「这块卷 stage 在哪」。真正的挂载在 `NodePublishVolume` 里一步完成。

驱动重启时这段代码是幂等的：`state.json` 还在，`vol.Staged` 里已经有这个路径，第二次 `NodeStageVolume` 直接返回成功。真正需要重建的是 kubelet 那一侧——ASW 是内存结构，重启后要通过 `MountDevice` 再问一次驱动。**所以「驱动重启不影响已挂载的卷」与「kubelet 重启要重新 stage」这两件事并不矛盾：前者靠 `state.json`，后者靠磁盘上的目录和 `vol_data.json`。**

如果同一个 VolumeHandle 被 stage 到第二个路径（例如 kubelet 换了 `--root-dir`），第 36–38 行会拒绝，报 `volume ... is already staged at [...]`。清理办法是让 kubelet 先 `NodeUnstageVolume` 掉旧路径，或者手工改 `state.json`；排障时在驱动日志里看到 `already staged at [...]`，基本就是这个状态。

## 三、SetUpAt：把 target 路径交给驱动

`MountDevice` 返回后，`GenerateMountVolumeFunc` 接着调 `volumeMounter.SetUp`，进到 `csiMountMgr.SetUpAt`。这段代码比 `MountDevice` 长，因为它要处理 Pod 级信息。

### 3.1 podInfoOnMount 决定 volume_context

`SetUpAt` 在发 RPC 之前往 `volume_context` 里注入 Pod 信息，开关是 `CSIDriver.spec.podInfoOnMount`：

```go {linenos=inline}
// pkg/volume/csi/csi_mounter.go
	// Inject pod information into volume_attributes
	podInfoEnabled, err := c.plugin.podInfoEnabled(string(c.driverName))
	if err != nil {
		return volumetypes.NewTransientOperationFailure(log("mounter.SetUpAt failed to assemble volume attributes: %v", err))
	}
	if podInfoEnabled {
		volAttribs = mergeMap(volAttribs, getPodInfoAttrs(c.pod, c.volumeLifecycleMode))
	}

// pkg/volume/csi/csi_util.go
func getPodInfoAttrs(pod *api.Pod, volumeMode storage.VolumeLifecycleMode) map[string]string {
	attrs := map[string]string{
		"csi.storage.k8s.io/pod.name":            pod.Name,
		"csi.storage.k8s.io/pod.namespace":       pod.Namespace,
		"csi.storage.k8s.io/pod.uid":             string(pod.UID),
		"csi.storage.k8s.io/serviceAccount.name": pod.Spec.ServiceAccountName,
		"csi.storage.k8s.io/ephemeral":           strconv.FormatBool(volumeMode == storage.VolumeLifecycleEphemeral),
	}
	return attrs
}
```

1. `podInfoEnabled` 读 `CSIDriver` 的 `podInfoOnMount`，对象不存在或字段为 false 都返回 false（`csi_plugin.go` 的 `podInfoEnabled`）；
2. 为真时把五个键合并进 `volume_context`（第 8 行），键名固定，值来自 Pod 对象；
3. `ephemeral` 的值由 `volumeLifecycleMode` 决定，持久卷是 `"false"`。

hostpath 的 `CSIDriver` 写了 `podInfoOnMount: true`，所以 `pg-0` 的 `volume_context` 里会出现 `csi.storage.k8s.io/pod.name: pg-0`、`csi.storage.k8s.io/pod.namespace: demo`、`csi.storage.k8s.io/pod.uid: a3f6d2c8-...` 这些键。**nfs 的 `CSIDriver` 没有写 `podInfoOnMount`，字段默认 false，所以它的 `volume_context` 里没有这些键**——同一个 PVC 结构在两份驱动下传给驱动的字段集合不同。

这些键只加在 `NodePublishVolume` 上，`NodeStageVolume` 的 `volume_context` 里没有 Pod 信息。`NodeStage` 是节点级操作，此时可能还没有具体 Pod。

同一段代码里还有另一类注入：如果 Pod 用了 service account token 的卷投影，`SetUpAt` 会调 `podServiceAccountTokenAttrs`，把 token 相关的键按 `CSIDriver.spec.tokenRequests` 的配置放进 `volume_context` 或者 `node_publish_secrets`（取决于 `ServiceAccountTokenInSecrets`）。这类键不改变挂载行为，只是给驱动一个「替 Pod 取凭证」的入口，`pg-0` 用不到。

### 3.2 写 Pod 目录的 vol_data.json 并发 RPC

Pod 级信息也有两份去处：`volume_context` 和 `vol_data.json`。后者在 RPC 之前写：

```go {linenos=inline}
// pkg/volume/csi/csi_mounter.go
	// Save volume info in pod dir
	// persist volume info data for teardown
	nodeName := string(c.plugin.host.GetNodeName())
	volData := map[string]string{
		volDataKey.specVolID:           c.spec.Name(),
		volDataKey.volHandle:           volumeHandle,
		volDataKey.driverName:          string(c.driverName),
		volDataKey.nodeName:            nodeName,
		volDataKey.volumeLifecycleMode: string(c.volumeLifecycleMode),
		volDataKey.attachmentID:        getAttachmentName(volumeHandle, string(c.driverName), nodeName),
	}

	if utilfeature.DefaultFeatureGate.Enabled(features.SELinuxMountReadWriteOncePod) && selinuxLabelMount {
		volData[volDataKey.seLinuxMountContext] = mounterArgs.SELinuxLabel
	}

	err = saveVolumeData(parentDir, volDataFileName, volData)
	if err != nil {
		errorMsg := log("mounter.SetUpAt failed to save volume info data: %v", err)
		klog.Error(errorMsg)
		if removeerr := removeMountDir(c.plugin, dir); removeerr != nil {
			klog.Error(log("mounter.SetUpAt failed to remove mount dir after error [%s]: %v", dir, removeerr))
		}
		return err
	}

	csiRPCError := csi.NodePublishVolume(
		ctx,
		volumeHandle,
		readOnly,
		deviceMountPath,
		dir,
		accessMode,
		publishContext,
		volAttribs,
		nodePublishSecrets,
		fsType,
		mountOptions,
		nodePublishFSGroupArg,
	)
```

1. `attachmentID` 用 `06` 篇那个 `getAttachmentName` 公式现算（第 11 行），不读 VA；
2. 写文件用 `parentDir`（第 18 行），也就是 target 的父目录——`/var/lib/kubelet/pods/<uid>/volumes/kubernetes.io~csi/<pv>/`；
3. 写失败就 `removeMountDir` 清掉 target 目录再返回（第 19–26 行），避免留下半成品；
4. RPC 参数里的 `deviceMountPath` 与 `dir` 分别就是 staging 与 target（第 32–33 行）。

`readOnly` 来自 Pod 的 `volumeMounts[].readOnly`，本例是 false。如果 Pod 以只读方式挂载同一个 PVC，`readonly: true` 会一路传到驱动，hostpath 会在 bind 时加 `ro`。

### 3.3 NodePublishVolume 的请求体

`csi.NodePublishVolume` 组装请求：

```go {linenos=inline}
// pkg/volume/csi/csi_client.go
	req := &csipbv1.NodePublishVolumeRequest{
		VolumeId:       volID,
		TargetPath:     targetPath,
		Readonly:       readOnly,
		PublishContext: publishContext,
		VolumeContext:  volumeContext,
		Secrets:        secrets,
		VolumeCapability: &csipbv1.VolumeCapability{
			AccessMode: &csipbv1.VolumeCapability_AccessMode{
				Mode: accessModeMapper(accessMode),
			},
		},
	}
	if stagingTargetPath != "" {
		req.StagingTargetPath = stagingTargetPath
	}

	if fsType == fsTypeBlockName {
		req.VolumeCapability.AccessType = &csipbv1.VolumeCapability_Block{
			Block: &csipbv1.VolumeCapability_BlockVolume{},
		}
	} else {
		mountVolume := &csipbv1.VolumeCapability_MountVolume{
			FsType:     fsType,
			MountFlags: mountOptions,
		}
		if fsGroup != nil {
			mountVolume.VolumeMountGroup = strconv.FormatInt(*fsGroup, 10 /* base */)
		}
		req.VolumeCapability.AccessType = &csipbv1.VolumeCapability_Mount{
			Mount: mountVolume,
		}
	}

	_, err = nodeClient.NodePublishVolume(ctx, req)
	if err != nil && !isFinalError(err) {
		return volumetypes.NewUncertainProgressError(err.Error())
	}
	return err
}
```

与 `NodeStageVolume` 的差别有三处：

1. 多了 `target_path` 与 `readonly`（第 4–5 行）；
2. `staging_target_path` 是条件设置（第 15–17 行）。驱动没有 `STAGE_UNSTAGE_VOLUME` 时 kubelet 传的是空串，nfs 收到的请求里这个字段就不存在；
3. 错误处理不同：非终态错误包成 `UncertainProgressError`（第 36–38 行）。`isFinalError` 把 `Canceled`、`DeadlineExceeded`、`Unavailable`、`ResourceExhausted`、`Aborted` 五个码视为「操作可能还在进行」，其余视为终态。

第 3 点决定了失败后 kubelet 敢不敢清理目录：`IsOperationFinishedError` 为真才 `removeMountDir`，否则保留现场等下一轮。`MountDevice` 里也有一份同样的判断：`NodeStageVolume` 返回终态错误时 `removeMountDir` 删掉 `globalmount` 与 `vol_data.json`，返回 `UncertainProgressError` 时两者都留着。

三种错误在 kubelet 侧的表现不同：

1. `TransientOperationFailure`：驱动客户端没建起来、VA 没读到、secret 读不到。操作从头再来，驱动没被调用；
2. `UncertainProgressError`：驱动可能已经做了一半。不清理目录，但仍返回错误；
3. 终态错误（例如驱动的 `InvalidArgument`）：确定没做成，清掉 staging 或 target 目录再返回。

## 四、驱动在节点上真正做了什么

到这里 kubelet 的工作结束了，剩下的是驱动。两份驱动在这一步的差别最大：hostpath 的 stage 是记账、publish 是 bind；nfs 的 stage 不存在、publish 是网络挂载。同一个 Pod 定义在两套驱动下的节点路径、挂载类型、权限处理方式全不相同。

### 4.1 hostpath：bind mount 数据目录

bind mount 是把一个已经存在的目录再挂到另一个路径上：两个路径指向同一份数据，不复制、不额外占空间，卸载其中一处也不影响另一处。hostpath 的 `NodePublishVolume` 在 mount 访问模式下只做这一件事：把卷的数据目录 bind 到 target：

```go {linenos=inline}
// pkg/hostpath/nodeserver.go
	} else if req.GetVolumeCapability().GetMount() != nil {
		if vol.VolAccessType != state.MountAccess {
			return nil, status.Error(codes.InvalidArgument, "cannot publish a non-mount volume as mount volume")
		}

		notMnt, err := mount.IsNotMountPoint(mounter, targetPath)
		if err != nil {
			if os.IsNotExist(err) {
				if err = os.Mkdir(targetPath, 0750); err != nil {
					return nil, fmt.Errorf("create target path: %w", err)
				}
				notMnt = true
			} else {
				return nil, fmt.Errorf("check target path: %w", err)
			}
		}

		if !notMnt {
			return &csi.NodePublishVolumeResponse{}, nil
		}

		fsType := req.GetVolumeCapability().GetMount().GetFsType()

		deviceId := ""
		if req.GetPublishContext() != nil {
			deviceId = req.GetPublishContext()[deviceID]
		}

		readOnly := req.GetReadonly()
		volumeId := req.GetVolumeId()
		attrib := req.GetVolumeContext()
		mountFlags := req.GetVolumeCapability().GetMount().GetMountFlags()

		klog.V(4).Infof("target %v\nfstype %v\ndevice %v\nreadonly %v\nvolumeId %v\nattributes %v\nmountflags %v\n",
			targetPath, fsType, deviceId, readOnly, volumeId, attrib, mountFlags)

		options := []string{"bind"}
		if readOnly {
			options = append(options, "ro")
		}
		path := hp.getVolumePath(volumeId)

		if err := mounter.Mount(path, targetPath, "", options); err != nil {
			var errList strings.Builder
			errList.WriteString(err.Error())
			if vol.Ephemeral {
				if rmErr := os.RemoveAll(path); rmErr != nil && !os.IsNotExist(rmErr) {
					errList.WriteString(fmt.Sprintf(" :%s", rmErr.Error()))
				}
			}
			return nil, fmt.Errorf("failed to mount device: %s at %s: %s", path, targetPath, errList.String())
		}
	}
```

关键几步：

1. 目标目录不存在就 `os.Mkdir`（第 10 行），已挂载则直接返回成功（第 19–21 行）——这保证重复调用幂等；
2. 源路径是 `hp.getVolumePath(volumeId)`（第 42 行），实现是 `filepath.Join(hp.config.StateDir, volID)`，`StateDir` 的默认值来自 `--statedir=/csi-data-dir`；
3. `mounter.Mount(path, targetPath, "", []string{"bind"})`（第 44 行），文件系统类型留空、选项只有 `bind`；
4. 失败时若是 ephemeral 卷才删源目录（第 47–51 行），持久卷保留数据。

容器里的 `/csi-data-dir` 是 hostPath 挂进来的 `/var/lib/csi-hostpath-data/`，所以这一步 bind 的源在宿主机上是 `/var/lib/csi-hostpath-data/2b8f6f4e-9d3c-11f0-9a1e-3a7c5d2e1b40`，正是开头 `findmnt` 里 `SOURCE` 方括号中的路径。

`mounter.Mount` 的第三个参数是文件系统类型，这里传空串——bind mount 不需要类型。块设备卷走的是另一条分支：`req.GetVolumeCapability().GetBlock() != nil` 时，驱动先用 `losetup` 把这个卷对应的镜像文件挂成一个 loop 设备（内核把普通文件当块设备用时得到的 `/dev/loopN`），再用 `GetLoopDevice` 取到它，把 loop 设备 bind 到 target。本例的 `volumeMode` 是 `Filesystem`，所以只走 mount 分支。

驱动自己的状态在 `--statedir` 下的 `state.json` 里，`getVolumePath` 拼出来的 `/csi-data-dir/<volumeID>` 既是数据目录也是状态记录的一部分。`NodeStageVolume` 往 `vol.Staged` 里加路径、`NodePublishVolume` 往 `vol.Published` 里加路径，两者都通过 `hp.state.UpdateVolume` 落盘。**这份文件是驱动重启后恢复认知的唯一依据**：kubelet 重启会重建 DSW/ASW，驱动重启则靠它记住「哪些卷已经 stage 过、publish 到哪些 target」。

**bind mount 发生在插件容器里，却对宿主机生效**，原因是部署清单给两个目录都加了 `mountPropagation: Bidirectional`：`/var/lib/kubelet/pods` 与 `/var/lib/kubelet/plugins`。宿主机是 shared、容器是 bidirectional 时，容器里做的挂载会传播回宿主机。

传播只发生在挂载了这两个目录的位置之间：宿主机上做的挂载会同步进容器，容器里做的挂载也会同步回宿主机，范围限于 `/var/lib/kubelet/pods` 与 `/var/lib/kubelet/plugins` 之下。`Bidirectional` 要求宿主机那边的挂载点本身是 shared——kubelet 启动时会把 `/var/lib/kubelet` 设成 shared（`--experimental-mounter-path` 之外还有 systemd 的 `KubeletMountPropagation` 逻辑），否则 CRI 会拒绝创建带 `Bidirectional` 的容器。这也是「驱动容器起不来、报 mount propagation 不是 shared」的常见原因。

### 4.2 nfs：没有 NodeStage，直接挂网络文件系统

nfs 的 `NodeStageVolume` 是一个只有四行的桩：

```go {linenos=inline}
// pkg/nfs/nodeserver.go
// NodeStageVolume stage volume
func (ns *NodeServer) NodeStageVolume(_ context.Context, _ *csi.NodeStageVolumeRequest) (*csi.NodeStageVolumeResponse, error) {
	return nil, status.Error(codes.Unimplemented, "")
}
```

这个桩平时不会被调到：`NodeGetCapabilities` 里没有 `STAGE_UNSTAGE_VOLUME`（`pkg/nfs/nfs.go` 只加了 `GET_VOLUME_STATS`、`SINGLE_NODE_MULTI_WRITER`、`UNKNOWN`），kubelet 在 `MountDevice` 第 2 行就返回了。如果别的东西直接调它，得到的是 `Unimplemented`。

nfs 的 `NodePublishVolume` 因此承担了 hostpath 两个 RPC 的工作：拼源地址、建 target 目录、挂载、改权限全在里面。这也是它为什么先拿 `volumeLocks.TryAcquire(volumeID + "-" + targetPath)`——hostpath 用一把全局互斥锁，nfs 用按卷和 target 的细粒度锁，两种做法在并发 publish 时的表现不同。

真正的挂载在 `NodePublishVolume` 里，源地址由 `volume_context` 现场拼：

```go {linenos=inline}
// pkg/nfs/nodeserver.go
	server = getServerFromSource(server)
	source := fmt.Sprintf("%s:%s", server, baseDir)
	if subDir != "" {
		// replace pv/pvc name namespace metadata in subDir
		subDir = replaceWithMap(subDir, subDirReplaceMap)

		source = strings.TrimRight(source, "/")
		source = fmt.Sprintf("%s/%s", source, subDir)
	}

	if err := validatePath(source); err != nil {
		return nil, status.Errorf(codes.InvalidArgument, "invalid volume source %q: %v", source, err)
	}
```

1. `server` 与 `baseDir` 来自 `volume_context` 的 `server`、`share`（第 2–3 行），本例是 `nfs-server.default.svc.cluster.local` 与 `/`；
2. `subDir` 来自 `volume_context` 的 `subdir`（第 4 行），`CreateVolume` 时写进去的默认值是 PV 名；
3. 拼成 `server:share/subdir`（第 3、8–10 行），`share` 是 `/` 时先 `TrimRight` 再拼，得到 `nfs-server.default.svc.cluster.local:/pvc-7c1e2b3a-...`。

然后调 `mountWithTimeout`：

```go {linenos=inline}
// pkg/nfs/nodeserver.go
	klog.V(2).Infof("NodePublishVolume: volumeID(%v) source(%s) targetPath(%s) mountflags(%v)", volumeID, source, targetPath, mountOptions)
	if err := ns.mountWithTimeout(source, targetPath, mountOptions); err != nil {
		if os.IsPermission(err) {
			return nil, status.Error(codes.PermissionDenied, err.Error())
		}
		if strings.Contains(err.Error(), "invalid argument") {
			return nil, status.Error(codes.InvalidArgument, err.Error())
		}
		return nil, status.Error(codes.Internal, err.Error())
	}

	if mountPermissions > 0 {
		if err := chmodIfPermissionMismatch(targetPath, uint32(mountPermissions)); err != nil {
			return nil, status.Error(codes.Internal, err.Error())
		}
	} else {
		klog.V(2).Infof("skip chmod on targetPath(%s) since mountPermissions is set as 0", targetPath)
	}

	if err := ns.applyUIDGID(targetPath, uid, gid, req.GetReadonly(), req.GetVolumeContext()); err != nil {
		return nil, status.Error(codes.Internal, err.Error())
	}
	klog.V(2).Infof("volume(%s) mount %s on %s succeeded", volumeID, source, targetPath)
	return &csi.NodePublishVolumeResponse{}, nil
}
```

1. `mountWithTimeout` 走 `mountNFSWithTimeout`。传入的 mounter 是 `*mount.Mounter` 时，Linux 上的实现不调用 mount 库，而是直接 `exec` 一条 `mount -t nfs <source> <target> <options>`（`mount_timeout_linux.go` 的 `runNFSMountCommandContext`），用 `context.WithTimeout` 控制，超时是 `mountTimeoutInSec = 110` 秒。直接走命令而不是 mount(2) 的原因很实际：NFS 服务器不响应时 mount 系统调用会卡在内核里，kill 不掉；外部命令超时后可以连进程组一起杀。
2. 挂载失败按 errno 映射成 `PermissionDenied` / `InvalidArgument` / `Internal`（第 4–10 行）；
3. 挂载成功后按 `mountpermissions` 改权限（第 13–19 行），再按 `uid`/`gid` 改属主（第 21–23 行）。这两个参数都来自 StorageClass 的 `parameters`，与 `fsGroup` 是两套独立机制：`mountpermissions` 和 `uid`/`gid` 由驱动在挂载点根目录上设置，`fsGroup` 由 kubelet 递归处理。同一个 Pod 同时写 `securityContext.fsGroup` 和 StorageClass 的 `uid` 时，后者的效果可能被前者覆盖。

因此 nfs 卷在节点上的形态完全不同：target 上是一个真实的 NFS 挂载，staging 目录只有 `globalmount` 这个空目录、没有 `vol_data.json`。`findmnt -T <target>` 会显示 `nfs-server.default.svc.cluster.local:/pvc-...` 与 `nfs4` 类型。

110 秒与 kubelet 侧 `csiTimeout` 的 2 分钟只差 10 秒。如果驱动的超时先到，它返回的是一个明确的错误，kubelet 可以据此清掉 target 目录；如果 kubelet 的上下文先到期，RPC 被取消，驱动来不及回应，kubelet 只能把这次操作记成 uncertain。

### 4.3 容器运行时把 target 再 bind 进容器

两级挂载完成后，target 目录在宿主机上就是挂载点了。kubelet 构造容器配置时，把这个目录作为宿主机路径交给容器运行时，运行时在容器启动前做一次 bind，把宿主机路径挂到容器的 `/var/lib/postgresql/data`。

这一步在 `pkg/kubelet/kubelet_pods.go` 的 `makeMounts` 里完成，它对每个容器各算一次，所以同一个卷挂到两个容器时会生成两条 `kubecontainer.Mount`，源都是同一个 target。它对每个 `volumeMounts[]` 取 `volumeutil.GetPath(vol.Mounter)` 作为 `HostPath`，`volumeMounts[].mountPath` 作为 `ContainerPath`，连同 `ReadOnly`、`Propagation` 一起塞进 `kubecontainer.Mount`，再交给 CRI 的 `CreateContainer`。`vol.Mounter` 就是 `csiMountMgr`，它的 `GetPath()` 正是 target 路径，所以 `HostPath` 与 `NodePublishVolume` 收到的 `target_path` 是同一个字符串。**容器里看到的 `/var/lib/postgresql/data` 是第三次 bind，源是 target 目录，而不是驱动直接挂的那个源。**

三层的对应关系：

```text
驱动层的源        /var/lib/csi-hostpath-data/2b8f6f4e-...
   │  NodePublishVolume 里 bind mount
target 目录       /var/lib/kubelet/pods/<uid>/volumes/kubernetes.io~csi/<pv>/mount
   │  容器运行时 bind mount
容器里的路径      /var/lib/postgresql/data
```

`hostPath` 卷只有第一层；`emptyDir` 只有第二层；CSI 持久卷三层都有。排查「容器里看不到数据」时，可以在容器内 `findmnt -T /var/lib/postgresql/data`，再在宿主机上 `findmnt -T <target>`，逐层比对源路径。

Pod 用了 `subPath` 时多一层：`makeMounts` 把 `hostPath` 拼成 `target/<subPath>`，容器只看到子目录。这时 `findmnt -T` 在容器里看到的仍是同一个设备，但 `SOURCE` 的方括号里会多出子路径。`subPath` 与 CSI 的 `NodePublishVolume` 无关——驱动永远挂整个卷，切子目录是 kubelet 在第三次 bind 时做的。

## 五、fsGroup 与 SELinux：谁改权限

`volume_context` 之外，`SetUpAt` 还处理两件与权限有关的事。

第一件是 fsGroup。两个驱动的 Node 能力里都没有 `VOLUME_MOUNT_GROUP`（hostpath 的 `NodeGetCapabilities` 只有 `STAGE_UNSTAGE_VOLUME`、`GET_VOLUME_STATS`、`SINGLE_NODE_MULTI_WRITER`、`GET_VOLUME_HEALTH`、`GET_STORAGE_HEALTH`，nfs 只有三项），所以 `driverSupportsCSIVolumeMountGroup` 为 false，`fsGroup` 由 kubelet 自己应用：

```go {linenos=inline}
// pkg/volume/csi/csi_mounter.go
	if !driverSupportsCSIVolumeMountGroup && c.supportsFSGroup(fsType, mounterArgs.FsGroup, fsGroupPolicy) {
		// Driver doesn't support applying FSGroup. Kubelet must apply it instead.
		var ownershipChanger volume.VolumeOwnershipChanger
		if mounterArgs.VolumeOwnershipApplicator != nil {
			ownershipChanger = mounterArgs.VolumeOwnershipApplicator
		} else {
			ownershipChanger = volume.NewVolumeOwnership(c, dir, mounterArgs.FsGroup, mounterArgs.FSGroupChangePolicy, util.FSGroupCompleteHook(c.plugin, c.spec))
		}
		// fullPluginName helps to distinguish different driver from csi plugin
		ownershipChanger.AddProgressNotifier(c.pod, mounterArgs.Recorder)
		err = ownershipChanger.ChangePermissions()
		if err != nil {
			// At this point mount operation is successful:
			//   1. Since volume can not be used by the pod because of invalid permissions, we must return error
			//   2. Since mount is successful, we must record volume as mounted in uncertain state, so it can be
			//      cleaned up.
			return volumetypes.NewUncertainProgressError(fmt.Sprintf("applyFSGroup failed for vol %s: %v", c.volumeID, err))
		}
		klog.V(4).Info(log("mounter.SetupAt fsGroup [%d] applied successfully to %s", *mounterArgs.FsGroup, c.volumeID))
	}
```

1. 是否应用取决于 `supportsFSGroup`：它读 `getFSGroupPolicy`，两个驱动都是 `fsGroupPolicy: File`，表示允许 kubelet 递归改属主；
2. `ChangePermissions` 在 target 目录上递归 chown/chmod（第 8–12 行）；
3. 失败返回 `UncertainProgressError`（第 18 行），注释解释了原因：挂载已经成功，但容器用不了，必须记成 uncertain 以便后续清理。

`supportsFSGroup` 还要对 `fsGroupPolicy` 做判断：`None` 表示驱动自己处理、kubelet 不动；`File` 表示 kubelet 可以对文件系统改属主（两个驱动都是这个值）；`ReadWriteOncePod` 只在单 Pod 读写时生效。策略不匹配时这段整段跳过，Pod 里的 `fsGroup` 就只体现在容器的 `supplementalGroups` 上，文件属主不会变。

`pg-0` 没有设置 `securityContext.fsGroup`，所以 `mounterArgs.FsGroup` 是 nil，整段被跳过。要用到它得在 Pod 里显式写：

```yaml {linenos=inline}
# demo/pg-0（节选）
spec:
  securityContext:
    fsGroup: 999
    fsGroupChangePolicy: OnRootMismatch
  volumes:
  - name: data
    persistentVolumeClaim:
      claimName: data-pg-0
```

第 3–5 行是 kubelet 判断是否 chown 的依据；第 4 行的 `OnRootMismatch` 让 kubelet 只在根目录属主不对时才递归，避免每次启动都遍历整个数据目录。

第二件是 SELinux。`SELinuxMountReadWriteOncePod` 在 1.36 已 GA 且锁默认开启（`pkg/features/kube_features.go` 里 `{Version: 1.36, Default: true, PreRelease: GA, LockToDefault: true}`），但它只在 `CSIDriver.spec.seLinuxMount` 为 true 时才把 label 变成挂载选项。hostpath 与 nfs 的 `CSIDriver` 都没写这个字段，所以走的是传统路径：`needSELinuxRelabel` 被设为 true，由 kubelet 在挂载后按 Pod 的 SELinux 选项做 relabel。

这里的取舍是「谁来改 label」：SELinux mount 方案让挂载点一开始就带正确的 context，不用递归扫描文件；传统方案要 kubelet 挂载后逐文件 relabel，大目录会明显变慢。Pod 没写 SELinux 选项时两条路都不走，`selinuxLabelMount` 与 `needSELinuxRelabel` 都是 false。

## 六、在节点上怎么看

把本篇的路径和命令整理成一张表，排查时按它逐层核对：

| 想看什么 | 命令 | 本例应看到 |
| --- | --- | --- |
| staging 目录是否存在 | `sudo ls -l /var/lib/kubelet/plugins/kubernetes.io/csi/hostpath.csi.k8s.io/e24ff496.../` | `globalmount` 目录与 `vol_data.json` |
| staging 上有没有挂载 | `findmnt /var/lib/kubelet/plugins/kubernetes.io/csi/hostpath.csi.k8s.io/e24ff496.../globalmount` | hostpath 无输出（空目录）；nfs 也无输出（无 NodeStage） |
| target 挂的是什么 | `findmnt -T /var/lib/kubelet/pods/a3f6d2c8-.../volumes/kubernetes.io~csi/pvc-7c1e2b3a-.../mount` | hostpath：`/dev/sda1[/var/lib/csi-hostpath-data/2b8f6f4e-...] ext4`；nfs：`server:/pvc-7c1e... nfs4` |
| 所有 CSI 挂载 | `mount \| grep kubernetes.io~csi` | 每个 Pod 每个卷一行，最后一列是 target 路径 |
| Pod 级元数据 | `sudo cat /var/lib/kubelet/pods/a3f6d2c8-.../volumes/kubernetes.io~csi/pvc-7c1e2b3a-.../vol_data.json` | 六个键，含 `nodeName` 与 `attachmentID` |
| 驱动侧的卷状态 | `sudo cat /var/lib/csi-hostpath-data/state.json` | 该卷的 `staged`、`published` 路径列表 |
| 容器内的最终挂载 | `kubectl -n demo exec pg-0 -- findmnt -T /var/lib/postgresql/data` | 源是宿主机 target 路径对应的设备 |

`findmnt` 的 `-T` 参数会向上找到包含该路径的最近挂载点，所以即使 target 目录本身没挂上，它也会显示父目录所在的文件系统——判断「有没有挂上」要看 `TARGET` 是否等于 target 路径本身，而不是看有没有输出。

几个常见的误读：

1. `TARGET` 显示的是父目录（例如 `/var/lib/kubelet`），说明 target 上没有挂载，`NodePublishVolume` 没成功或已经卸载；
2. `SOURCE` 后面带方括号的路径是 bind mount 的特征，方括号里是源目录；普通设备挂载不会有方括号；
3. nfs 的 `FSTYPE` 是 `nfs` 或 `nfs4`，`SOURCE` 是 `server:/path`，不会有方括号；
4. `mount | grep kubernetes.io~csi` 里每行最后一列才是 target，前面可能还有 `/dev/sda1 on ... type ext4` 这样的前缀，直接 `grep -c` 数条数会数错。

`ls` staging 目录时如果只有 `globalmount` 没有 `vol_data.json`，说明 `MountDevice` 在 `saveVolumeData` 之前就返回了——对 nfs 是正常（不支持 NodeStage），对 hostpath 则意味着 `stageUnstageSet` 被误判为 false，值得看一眼驱动日志里的 `STAGE_UNSTAGE_VOLUME capability not set`。

## 七、三个路径错一个会怎样

本篇涉及三个名字（staging、target、VolumeAttachment），任何一处算错或没准备好，表现都不一样。下表的顺序按「离驱动由远到近」排，越靠下越接近真正的挂载动作：

| 现象 | 卡在哪 | 源码分支 |
| --- | --- | --- |
| `MountVolume.MountDevice failed for volume ... : volume ... has GET error for volume attachment ...` | VA 还没建出来 | `WaitForAttach` 里 `VolumeAttachments().Get` 失败 |
| `MountVolume.MountDevice failed ... : volume ... is not attached for volume attachment ...` | VA 建了但 `status.attached` 为 false | `verifyAttachmentStatus` 返回 false |
| `MountVolume.SetUp failed ... : volume "..." must be staged before publishing` | 驱动要求先 stage，但 `NodeStage` 没成功 | hostpath `NodePublishVolume` 里 `vol.Staged.Empty()` 判断 |
| `MountVolume.SetUp failed ... : volume "..." was staged at [...], not "..."` | staging 路径与驱动记住的不一致 | hostpath 里 `vol.Staged.Has(stagingTargetPath)` 判断 |
| `MountVolume.SetUp failed ... : failed to mount device ...` | 驱动在节点上挂载失败 | 驱动的 `mounter.Mount` 返回错误 |
| `unmounted volumes=[data], unattached volumes=[], failed to process volumes=[]` | 挂载一直没成功，超时 | `WaitForAttachAndMount` 的汇总消息 |

前两条是 `06` 篇的产物没到位，第三条是 `NodeStage` 与 `NodePublish` 顺序颠倒，第四条是同一个卷被换过 staging 路径（常见于 kubelet 数据目录被改），后两条才真正进到驱动内部。

区分 stage 与 publish 失败只需要看错误前缀：`MountVolume.MountDevice failed` 来自 `MountDevice`，说明问题在 `NodeStageVolume`；`MountVolume.SetUp failed` 来自 `SetUp`，问题在 `NodePublishVolume`。两者都会包成同一种 `FailedMount` 事件，前缀是唯一线索。如果前缀是 `MountVolume.WaitForAttach failed`，说明还没进驱动，卡在 VA 上；如果前缀是 `MountVolume.NodeAffinity check failed`，说明 PV 的 `nodeAffinity` 与节点标签不匹配，整个 RPC 都没发出去。

第三条和第四条都出自 hostpath `NodePublishVolume` 对 `vol.Staged` 的两处判断：集合为空时拒绝（第三条）；集合里记着另一个 staging 路径时也拒绝（第四条）。第一条 `must be staged` 则来自 `NodeStageVolume` 成功之前就有人发起 publish 的场景，kubelet 正常流程走不到。

## 八、小结

这一段把「卷挂上了」拆成了可验证的几件事：

1. kubelet 用 `sha256(volumeHandle)` 拼出 staging 路径、用 Pod UID 与 PV 名拼出 target 路径，三个名字都是算出来的，不是查出来的；
2. `MountDevice` 写 staging 的 `vol_data.json` 再发 `NodeStageVolume`；驱动不支持 stage 时直接跳过，nfs 就是这条分支，连文件都不写；
3. `SetUpAt` 注入 Pod 信息（取决于 `podInfoOnMount`）、写 Pod 目录的 `vol_data.json`、再发 `NodePublishVolume`；
4. hostpath 在 `NodePublish` 里把数据目录 bind 到 target，nfs 直接在 target 上 `mount -t nfs`；
5. 容器运行时再做第三次 bind，把 target 挂进容器。

到这里，`pg-0` 的容器可以启动了，postgres 会在 `/var/lib/postgresql/data` 里写第一个文件。卷在用起来之后还要回答另外几个问题：容量怎么统计、健康怎么上报、节点挂了怎么办——那是下一篇 [csi 09 卷在用的时候](/posts/csi-09-runtime/) 的内容。
