---
title: 'CSI 前传：从 in-tree 卷插件到 CSI 驱动'
date: 2026-11-28T23:30:00+08:00
draft: false
tags: ["kubernetes", "csi", "存储", "in-tree", "flexvolume", "源码分析"]
categories: ["存储"]
series: ["csi"]
author: "LinPr"
description: "in-tree 卷插件把存储实现编译进 kubelet 与 kube-controller-manager，四个结构性问题最终把它逼出核心。本篇从 pkg/volume 的接口讲起，看 FlexVolume 怎样把实现搬出进程却没有解决接口表达力，CSI 又怎样用 gRPC 重新定义同一组职责，以及 CSIMigration 在两类实现之间搭的那座桥。"
---

[00 篇](/posts/csi-00-overview/)的时间线从 `kubectl apply` 开始，那时驱动已经部署好、kubelet 已经认识它。这些前提本身是十几年演化的结果：卷插件最早编译在 kubelet 里，和 Kubernetes 一起发版。

这一篇回答一个更前置的问题：存储为什么要长成「核心里的适配层、核心外的 sidecar、对岸的 gRPC 服务」这个样子。答案藏在 in-tree 卷插件的四个结构性问题里，FlexVolume 与 CSI 是两次尝试搬家的记录，CSIMigration 是两者的桥。

## 一、in-tree 时代：卷插件是 kubelet 里的一个接口

### 1.1 一个接口，十来个方法

要让 Kubernetes 认识一种存储，早期的做法是在 `pkg/volume` 下新建一个包，实现 `VolumePlugin` 接口，再注册进 kubelet 与 kube-controller-manager 的插件列表。接口定义了插件必须回答的问题：它是谁、接不接某个 volume spec、怎么挂、怎么拆。

```go {linenos=inline}
// pkg/volume/plugins.go
type VolumePlugin interface {
	// Init initializes the plugin.  This will be called exactly once
	// before any New* calls are made - implementations of plugins may
	// depend on this.
	Init(host VolumeHost) error

	// Name returns the plugin's name.  Plugins must use namespaced names
	// such as "example.com/volume" and contain exactly one '/' character.
	// The "kubernetes.io" namespace is reserved for plugins which are
	// bundled with kubernetes.
	GetPluginName() string

	// GetVolumeName returns the name/ID to uniquely identifying the actual
	// backing device, directory, path, etc. referenced by the specified volume
	// spec.
	// ...
	GetVolumeName(spec *Spec) (string, error)

	// CanSupport tests whether the plugin supports a given volume
	// specification from the API.  The spec pointer should be considered
	// const.
	CanSupport(spec *Spec) bool
	// ...
	NewMounter(spec *Spec, podRef *v1.Pod) (Mounter, error)
	NewUnmounter(name string, podUID types.UID) (Unmounter, error)
	// ...
}
```

这段接口交代了四件事：

1. 第 4 行 `Init` 只调用一次，插件从这里拿到 `VolumeHost`——kubelet 提供的宿主机抽象，能拿 API client、能读插件目录、能查节点名。
2. 第 10 行 `GetPluginName` 要求名字带域名，`kubernetes.io/` 前缀留给随 Kubernetes 发布的插件。这一条从第一天起就给第三方留了位置。
3. 第 22 行 `CanSupport` 决定接不接某个 spec。kubelet 拿着卷的 spec 遍历所有插件问一遍，第一个回答 true 的负责后续全部流程。
4. 第 24–27 行 `NewMounter` 与 `NewUnmounter` 返回真正的执行者，`Mounter.SetUp` 对应节点上的挂载，`TearDown` 对应卸载。

接口里没有「建卷」「attach」「扩容」这些动作，它们被拆成了独立的扩展接口。

### 1.2 扩展接口：attach、供给、扩容

一个存储后端除了把目录挂进容器，通常还要在集群外做几件事：在云上建一块盘、把盘接到某台机器、把盘扩到更大。这些能力在 in-tree 时代各自有一个接口，实现了才参与对应流程。

```go {linenos=inline}
// pkg/volume/plugins.go
type ProvisionableVolumePlugin interface {
	VolumePlugin
	// NewProvisioner creates a new volume.Provisioner which knows how to
	// create PersistentVolumes in accordance with the plugin's underlying
	// storage provider
	NewProvisioner(logger klog.Logger, options VolumeOptions) (Provisioner, error)
}

// AttachableVolumePlugin is an extended interface of VolumePlugin and is used for volumes that require attachment
// to a node before mounting.
type AttachableVolumePlugin interface {
	DeviceMountableVolumePlugin
	NewAttacher() (Attacher, error)
	NewDetacher() (Detacher, error)
	// CanAttach tests if provided volume spec is attachable
	CanAttach(spec *Spec) (bool, error)
	VerifyExhaustedResource(spec *Spec) bool
}
```

三个接口的分工是：

1. `ProvisionableVolumePlugin`（第 2–8 行）负责「按 PVC 凭空造一块卷」，调用方是 PV 控制器里的 in-tree provisioner。
2. `AttachableVolumePlugin`（第 12–20 行）负责「把设备接到节点上」，调用方是 AD 控制器。它嵌入了 `DeviceMountableVolumePlugin`，因为云盘接上之后还要格式化并挂到全局目录，这一步后来被 CSI 拆成了 `NodeStageVolume`。
3. `ExpandableVolumePlugin` 与 `NodeExpandableVolumePlugin` 负责扩容，前者在控制面扩后端，后者在节点上扩文件系统。

职责一拆开，就出现了下一节的问题：一个真实的存储后端要同时认领好几个接口。

### 1.3 一个插件要认领多少接口

接口是拆开的，实现是合并的。以 `local` 插件为例，它用一个结构体同时认领四个接口：

```go {linenos=inline}
// pkg/volume/local/local.go
type localVolumePlugin struct {
	host        volume.VolumeHost
	volumeLocks keymutex.KeyMutex
	recorder    record.EventRecorder
}

var _ volume.VolumePlugin = &localVolumePlugin{}
var _ volume.PersistentVolumePlugin = &localVolumePlugin{}
var _ volume.BlockVolumePlugin = &localVolumePlugin{}
var _ volume.NodeExpandableVolumePlugin = &localVolumePlugin{}
// ...
```

这四行断言说明 local 插件能做的事：

1. 所有卷插件的基本职责（`VolumePlugin`）。
2. 只能作为 PV 使用（`PersistentVolumePlugin`，`CanSupport` 里只认 `spec.PersistentVolume.Spec.Local`）。
3. 支持块设备模式（`BlockVolumePlugin`），`NodePublishVolume` 里对应 block 分支。
4. 节点侧可扩容（`NodeExpandableVolumePlugin`），扩的是文件系统。

它没有认领的是 `AttachableVolumePlugin` 和 `ProvisionableVolumePlugin`：local 卷不需要 attach，也没有动态供给。两个缺口决定了 local 卷只能由管理员手工写 PV，这正是 [01 篇 1.3 节](/posts/csi-01-spec-and-shape/)里 local-path-provisioner 存在的理由。

### 1.4 这棵树里还剩什么

in-tree 插件在十几年里被一个个移除。本系列基于的 1.38 开发分支中，`pkg/volume/` 下只剩这些：

| 类别 | 包 |
| --- | --- |
| 节点本地 | `hostpath`、`local`、`emptydir` |
| 网络文件系统 | `nfs` |
| 块设备 | `iscsi`、`fc` |
| 配置注入 | `configmap`、`secret`、`projected`、`downwardapi`、`image`、`git_repo` |
| 第三方扩展 | `flexvolume` |
| CSI 适配层 | `csi`、`csimigration` |

两点值得注意：

1. 云厂商的块存储插件——`aws_ebs`、`gce_pd`、`cinder`、`azure_disk`、`vsphere_volume`——已经不在树里，它们的调用路径改由 CSI 驱动承接。
2. `flexvolume` 还在，它是 CSI 之前那一代「把实现搬出进程」的方案。它解决了什么、没解决什么，是下一节的内容。

## 二、四个结构性问题

上一节描述了形状。这一节说形状为什么维持不下去，四条理由都能落到代码上。

### 2.1 新增一种存储要改 Kubernetes 核心

in-tree 插件的代码在 `k8s.io/kubernetes` 仓库里，跟着 Kubernetes 发版。厂商想让自己的存储可用，要提 PR、过 review、等下一个 minor 版本；想改一个参数、补一个错误码，同样要等。

反过来也成立：一个已经发布的 Kubernetes 版本里带的插件，行为就固定了，厂商不发新版 Kubernetes 就修不了 bug。存储后端迭代以周计，Kubernetes 以半年计，两边的节奏对不上。

这条问题不是理论上的。每个曾经提交过 in-tree 插件的厂商都有自己的 `pkg/volume/<driver>` 目录，代码风格、日志格式、错误处理各不相同，review 成本全部落在 Kubernetes 维护者身上。

### 2.2 依赖与权限跟着二进制走

插件直接 import 厂商 SDK——云厂商的 Go SDK、iSCSI 的用户态库、分布式存储的客户端库。这些依赖编译进 kubelet 与 kube-controller-manager，结果是两个二进制的体积与依赖面被所有厂商共同决定，任何一个 SDK 的 CVE 都要整个 Kubernetes 发补丁。

权限同理。kubelet 本来就需要宿主机的 mount 与设备管理权限，插件越多，能碰到的设备和路径越多。一个第三方存储的 bug 可能让整个节点上的所有 Pod 受影响。

### 2.3 每加一种能力，所有插件都要改

接口按能力拆分，新增一种能力就要新增接口，并逐个插件实现。扩容是最好的例子：`NodeExpandableVolumePlugin` 出现之后，每个支持扩容的 in-tree 插件都要补 `NodeExpand`，漏掉的插件在 PVC 扩容时会静默失败。

快照更难。in-tree 时代根本没有「打快照」的接口，有能力做快照的厂商只能自己写 controller，用自定义资源管理快照。这带来的结论有点反直觉：**在 in-tree 模型下，一种存储支持什么能力，取决于它被编译进哪个 Kubernetes 版本**，而不是取决于存储本身。

快照后来是怎么补上的，恰好说明了这种耦合的代价。`VolumeSnapshot`、`VolumeSnapshotContent` 这些对象没有进 `core/v1`，而是以 CRD 的形式放在 external-snapshotter 仓库里，配套的 `snapshot-controller` 也不在 kube-controller-manager 中。同一个时期进入核心的扩容走的是另一条路：`ExpandableVolumePlugin` 加进接口，所有插件逐个实现。两相对照，扩容是「核心改一次、所有插件改一次」，快照是「核心不改、另起一套」。CSI 的 `CreateSnapshot` 就是后者沉淀下来的形态。

### 2.4 能力协商没有地方表达

CSI 里的 capability（01 篇 2.1 节）解决的是「驱动告诉调用方我会什么」。in-tree 插件没有这个机制：插件会不会扩容、支不支持块设备，只能靠调用方做类型断言，或者查一张编译期写死的表。

kubelet 启动时遍历所有插件，用 `AttachableVolumePlugin`、`ProvisionableVolumePlugin` 这类接口逐个断言，把结果填进 `Plugins` 结构体里的几个列表。表在二进制里，运行中改不了，驱动也无法在运行时改变自己的声明。

这四条合起来指向同一个结论：**存储实现与 Kubernetes 核心耦合，能力与版本耦合**。要解开耦合，只能把实现搬出核心。

## 三、FlexVolume：把实现搬出进程的第一次尝试

### 3.1 一次调用就是 fork 一个可执行文件

FlexVolume 的思路直白：让厂商把驱动写成可执行文件放进宿主机目录，kubelet 需要时 fork 它，传 JSON 参数，从 stdout 读 JSON 结果。

```go {linenos=inline}
// pkg/volume/flexvolume/driver-call.go
func (dc *DriverCall) Run() (*DriverStatus, error) {
	if dc.plugin.isUnsupported(dc.Command) {
		return nil, errors.New(StatusNotSupported)
	}
	execPath := dc.plugin.getExecutable()

	cmd := dc.plugin.runner.Command(execPath, dc.args...)

	timeout := false
	if dc.Timeout > 0 {
		timer := time.AfterFunc(dc.Timeout, func() {
			timeout = true
			cmd.Stop()
		})
		defer timer.Stop()
	}

	output, execErr := cmd.CombinedOutput()
	// ...
```

这段代码说明一次调用是怎么发生的：

1. 第 2–4 行先查这个命令驱动是否已经声明不支持。不支持列表在第一次调用 `init` 时探测出来并缓存，后续调用直接短路。
2. 第 5–7 行拼出可执行文件路径并起进程，参数是命令名加一串 JSON 字符串。
3. 第 10–16 行是可选的超时控制，超时就 `Stop` 进程。
4. 第 18 行读合并后的输出，驱动必须在 stdout 打出约定格式的 JSON，`status` 字段决定成功、失败还是不支持。

驱动文件的默认位置是 `/usr/libexec/kubernetes/kubelet-plugins/volume/exec/<vendor>~<driver>/<driver>`，kubelet 的 `--volume-plugin-dir` 改的就是这个前缀。`~` 用来在同一个目录下区分厂商。

### 3.2 命令清单是固定的

FlexVolume 的「协议」是一串命令名：`init`、`getvolumename`、`isattached`、`attach`、`waitforattach`、`mountdevice`、`mount`、`unmount`、`unmountdevice`、`detach`、`expandvolume`……每一种能力对应一个命令。

这和 in-tree 的接口扩展是同一个问题，只是从编译期挪到了进程间：加一种能力就要加一个命令，kubelet 与驱动要同时升级，老驱动遇到新命令只能回一句「不支持」。

### 3.3 它解决了什么、没解决什么

FlexVolume 解决了两件事：驱动不再编译进 kubelet，厂商可以自己发版；kubelet 侧把 `AttachableVolumePlugin`、`ProvisionableVolumePlugin` 等方法转发给外部进程，让第三方驱动也能参与 attach 与动态供给。

没解决的是接口本身的表达力：

1. 参数是 JSON 字符串，字段靠文档约定，没有 schema，也没有版本协商。驱动读错一个字段，只能等运行时出错。
2. 错误只有一个字符串，调用方无法区分「重试有用」和「重试没用」。CSIGlobalMountReconstruction 之类的行为差异在这里无从表达。
3. 没有能力协商，只能靠 `init` 时自报一份能力，或者遇到命令现探测。
4. 驱动仍是宿主机上的二进制，部署时要往每台节点的目录里放文件，升级要逐节点替换。

这些缺口正是 CSI 要填的：把接口定义成带类型的协议，把能力定义成可查询的对象。

### 3.4 三种形态放在一起

| 维度 | in-tree 插件 | FlexVolume | CSI |
| --- | --- | --- | --- |
| 代码在哪 | Kubernetes 仓库，随核心发版 | 宿主机目录下的可执行文件 | 独立进程，厂商自己的镜像 |
| 接口类型 | Go 接口，编译期检查 | JSON 字符串 + 命令名 | protobuf 定义，编译期生成 |
| 能力声明 | 类型断言、编译期列表 | `init` 时自报 | `GetPluginCapabilities` 等 RPC |
| 错误语义 | Go error | stdout 里的字符串 | gRPC status code |
| 部署成本 | 升级集群 | 逐节点放文件 | 一个 DaemonSet |
| 谁发起建卷 | kube-controller-manager | kubelet 转发 | external-provisioner |

三列其实就是同一件事的三种耦合方式：绑在二进制里、绑在宿主机上、绑在协议里。只有第三种能同时做到「厂商自己发版」和「调用方有类型可依」。

## 四、CSI：用 gRPC 重新定义同一组职责

### 4.1 三组服务对应 in-tree 的四个接口

CSI 没有发明新的存储语义，它把 in-tree 的接口一一映射成 RPC，并补上 in-tree 时代缺失的部分：

| in-tree 接口 | CSI RPC | 谁发起（CSI 之后） |
| --- | --- | --- |
| `Provisioner.Provision` | `CreateVolume` / `DeleteVolume` | external-provisioner |
| `Attacher.Attach` | `ControllerPublishVolume` / `ControllerUnpublishVolume` | external-attacher（通过 VolumeAttachment） |
| `DeviceMounter.MountDevice` | `NodeStageVolume` / `NodeUnstageVolume` | kubelet |
| `Mounter.SetUp` | `NodePublishVolume` / `NodeUnpublishVolume` | kubelet |
| `NodeExpandableVolumePlugin` | `NodeExpandVolume` | kubelet |
| `ExpandableVolumePlugin` | `ControllerExpandVolume` | external-resizer |
| 无（in-tree 时代没有快照接口） | `CreateSnapshot` / `DeleteSnapshot` | external-snapshotter |

表格第三列是这次搬家的关键。`Provision` 与 `Attach` 原先由 kube-controller-manager 里的控制器直接执行，CSI 之后改由 sidecar 执行——控制面进程碰不到驱动的 unix socket（01 篇 3.1 节），只能把意图写成对象，让驱动旁边的进程去读。

### 4.2 kubelet 里的 CSI 插件只是一个适配层

CSI 之后，`pkg/volume` 下多了一个 `csi` 包。它本身仍然是一个 in-tree 插件，认领的接口和 native 插件一样：

```go {linenos=inline}
// pkg/volume/csi/csi_plugin.go
var _ volume.VolumePlugin = &csiPlugin{}

// ...
var _ volume.AttachableVolumePlugin = &csiPlugin{}

var _ volume.DeviceMountableVolumePlugin = &csiPlugin{}

var _ volume.BlockVolumePlugin = &csiPlugin{}
// ...
```

这个包不实现任何存储逻辑，只做三件事：

1. `CanSupport` 判断卷是不是 CSI 类型，是就接管。
2. `NewMounter` 返回的 Mounter 在 `SetUpAt` 时按节点能力调 `NodeStageVolume`、`NodePublishVolume`（08 篇拆过这条路径）。
3. `NewAttacher` 返回的 Attacher 并不真的去接设备，它只创建 VolumeAttachment 对象，等 external-attacher 处理（00 篇 4.2 节）。

第一件事的判断条件很短，正好说明了「适配层」的边界：

```go {linenos=inline}
// pkg/volume/csi/csi_plugin.go
func (p *csiPlugin) CanSupport(spec *volume.Spec) bool {
	// TODO (vladimirvivien) CanSupport should also take into account
	// the availability/registration of specified Driver in the volume source
	if spec == nil {
		return false
	}
	return (spec.PersistentVolume != nil && spec.PersistentVolume.Spec.CSI != nil) ||
		(spec.Volume != nil && spec.Volume.CSI != nil)
}
```

两条判断对应两种卷来源：

1. 第 8 行前半段：PV 的 `spec.csi` 非空，这是普通 PVC 绑定出来的卷，pv/pvc 那一套全流程都走。
2. 第 8 行后半段：Pod 里直接写的 `csi:` 内联卷（ephemeral），没有 PV，由 kubelet 在 Pod 生命周期内创建销毁。

两条之外一律返回 false，交给别的 in-tree 插件。**适配层不认识任何具体驱动**，驱动名、能力、拓扑全在运行时从 `CSINode`、`CSIDriver` 和 gRPC 查询里拿。

适配层自身还要被 kubelet 发现，这一环走的是另一套机制：registrar 在 `/var/lib/kubelet/plugins_registry/` 下放一个 socket，kubelet 的 pluginwatcher 扫到这个文件后回调 CSI 插件的 `RegisterPlugin`。也就是说，连「有一个 CSI 驱动可用」这件事，kubelet 也是当插件注册事件处理的，02 篇整篇讲的就是这段。

**in-tree 插件没有消失，它缩小成了一个翻译层**：对内实现 kubelet 的接口，对外把调用翻译成 gRPC。这也是为什么 `pkg/volume/csi` 至今还在核心代码里——kubelet 需要一个进程内的入口，而 kubelet 不会去 watch 一个 socket 目录并自己实现协议。

### 4.3 sidecar：跟驱动装在同一个 Pod 里的四个小程序

4.2 节只解决了 kubelet 这一侧：kubelet 连上驱动，把挂载翻译成 RPC。但这块卷在进入 kubelet 之前，还有三个人要在控制面做事——建卷、把卷接到节点、把卷扩到更大，再加一个打快照。in-tree 时代这些动作写在 kube-controller-manager 里，CSI 之后变成了**跟驱动容器装在同一个 Pod 里的独立容器**，社区叫它们 sidecar。

sidecar 长什么样，看一份部署最直接：

```yaml {linenos=inline}
# csi-driver-host-path/deploy/kubernetes-1.35/hostpath/csi-hostpath-plugin.yaml（节选）
      serviceAccountName: csi-hostpathplugin-sa
      containers:
        - name: hostpath
          image: registry.k8s.io/sig-storage/hostpathplugin:v1.18.0
          args:
            - "--drivername=hostpath.csi.k8s.io"
            - "--v=5"
            - "--endpoint=$(CSI_ENDPOINT)"
            - "--nodeid=$(KUBE_NODE_NAME)"
          # ...
        - name: node-driver-registrar
          image: registry.k8s.io/sig-storage/csi-node-driver-registrar:v2.18.0
          # ...
        - name: liveness-probe
          volumeMounts:
            - mountPath: /csi
              name: socket-dir
          image: registry.k8s.io/sig-storage/livenessprobe:v2.20.0
          # ...
        - name: csi-attacher
          image: registry.k8s.io/sig-storage/csi-attacher:v4.13.0
          # ...
        - name: csi-provisioner
          image: registry.k8s.io/sig-storage/csi-provisioner:v6.4.0
          # ...
        - name: csi-resizer
          image: registry.k8s.io/sig-storage/csi-resizer:v2.3.0
          # ...
        - name: csi-snapshotter
          image: registry.k8s.io/sig-storage/csi-snapshotter:v8.7.0
          # ...
```

这段节选说明这个 Pod 里一共有七个容器，按职责分四类：

1. 第 4–11 行是驱动本体 `hostpath`，只实现 Identity、Controller、Node 三组 gRPC service，不认识任何 Kubernetes API 对象。
2. 第 12–17 行是 `node-driver-registrar` 与 `liveness-probe`，前者负责向 kubelet 注册（02 篇），后者定期调 `Probe`。
3. 第 18–20 行是 `csi-attacher`，盯着 `VolumeAttachment`，看到新对象就调 `ControllerPublishVolume`。
4. 第 21–19 行往后的三个是 `csi-provisioner`（盯着 PVC，调 `CreateVolume` 并写回 PV）、`csi-resizer`（盯着 PVC 容量变化，调 `ControllerExpandVolume`）与 `csi-snapshotter`（盯着 `VolumeSnapshotContent`，调 `CreateSnapshot`）。

第 1 行末尾的 `csi-hostpathplugin-sa` 是这四个 sidecar 共用的身份；它们都要读写集群里的对象，没有一个能在没有 RBAC 的情况下工作。各容器之间不通过网络通信，只共享 Pod 里的 `/csi` 卷，转发到同一个 `/csi/csi.sock`。

每个 sidecar 都是「watch 一种对象、调一个 RPC、把结果写回对象」这三步，所以它们也叫 external-* 控制器。它们必须是独立容器的原因有三个，缺一不可：

1. 必须能连上驱动的 socket。socket 在驱动 Pod 里，只有同一个 Pod 的容器才共享这个文件系统。
2. 必须有 watch 权限。sidecar 需要自己的 ServiceAccount 和 RBAC，才能读 PVC、写 PV、改 `VolumeAttachment`。
3. 必须能自己发版。sidecar 与驱动一起升级，接口变更不用等 Kubernetes 发新版本。

这也解释了一个看起来多余的事实：in-tree 的 provisioner 明明在 kube-controller-manager 里运行得好好的，CSI 之后却要为**每一个驱动**再部署一份。代价 01 篇 3.2 节算过——容器数随驱动数量线性增长，版本组合变多。这是把耦合从「编译期」换成「部署期」的必然结果：**Kubernetes 只保留 API 对象这个交接面，谁来执行交给驱动自己带。**

### 4.4 为什么是 gRPC

FlexVolume 已经证明了「进程间调用」可行，CSI 却换成了 gRPC，理由不是时髦，而是三个具体需求：

1. 强类型。接口写在 `csi.proto` 里，请求与响应字段在两端生成类型，字段写错在编译期就报错，不需要运行时对齐 JSON 字符串。
2. 错误可分。`codes.ResourceExhausted`、`codes.Aborted`、`codes.InvalidArgument` 这些状态码让调用方能区分「退避重试」「换个节点」「别试了」（09 篇列过这张表）。FlexVolume 只有一个字符串，sidecar 只能靠字符串匹配猜。
3. 跨语言与流。驱动可以用 Go、C++、Rust 写；`NodeGetVolumeStats` 与卷健康这类接口需要流式返回，protobuf 直接支持。

前两条是本系列反复出现的两个主题：能力要靠协议表达，错误要能被机器判断。这也是读完前传后最容易带到后续篇目里的两个视角。

## 五、迁移：两套实现共存的那几年

### 5.1 CSIMigration 的形状

把 in-tree 插件直接删掉会破坏已有 PV。迁移的做法相反：保留 in-tree 插件，让它把调用翻译成 CSI，等所有 PV 都迁移完再摘掉。

```go {linenos=inline}
// pkg/volume/csimigration/plugin_manager.go
func (pm PluginManager) IsMigrationCompleteForPlugin(pluginName string) bool {
	// CSIMigration feature and plugin specific InTreePluginUnregister feature flags should
	// be enabled for plugin specific migration completion to be take effect
	if !pm.IsMigrationEnabledForPlugin(pluginName) {
		return false
	}

	switch pluginName {
	case csilibplugins.AWSEBSInTreePluginName:
	// ...
```

这个方法说明迁移是按插件粒度开关的：

1. 第 4–6 行先看迁移是否启用，也就是 `CSIMigration` 与插件级开关（曾经是 `CSIMigrationAWS` 这一类）是否都打开。
2. 第 8 行起按插件名判断是否已经完成迁移，对应 `InTreePluginAWSEBSUnregister` 一类开关。
3. 两个条件都满足时，in-tree 插件不再注册，这类 PV 全部交给 CSI 驱动处理。

### 5.2 为什么 PV 对象不能改

迁移的前提是「PV 对象长什么样不变」。一块 `awsElasticBlockStore` 的 PV 还躺在 etcd 里，kubelet 看到它仍然走 in-tree 插件的 `CanSupport`，插件内部把 `vol-xxxx` 翻译成 CSI 的 volume handle，再调驱动。

这样升级集群不需要改任何已有对象，回滚也不需要。代价是两套代码要共存很久，这也是 `pkg/volume` 里至今还留着 `iscsi`、`fc`、`nfs` 的原因——它们的 PV 还存在于真实集群里，插件不能提前删。

对写驱动的人，这条历史有一个实际含义：**迁移路径上的 bug 往往表现为「对象是对的，但两端理解不同」**，比如 PV 里的 volume handle 和驱动里的 ID 格式不一致。13 篇排障里那类 `volume not found` 的错误，一大半源头在这里。

### 5.3 一次迁移在节点上的样子

把两套实现的差别落到一次挂载上，会更清楚。假设同一个集群里有两块 5Gi 的卷，一块来自已经移除的 in-tree 云盘插件，一块来自 CSI 驱动，kubelet 在节点上处理的顺序是同一套：

| 步骤 | in-tree 云盘 PV | CSI PV |
| --- | --- | --- |
| kubelet 选插件 | `CanSupport` 看 `spec.AWSElasticBlockStore` | `CanSupport` 看 `spec.CSI`，命中 `pkg/volume/csi` |
| 等 attach | AD 控制器调插件的 `Attacher.Attach`，插件内部调云 SDK | AD 控制器建 VolumeAttachment，attacher sidecar 调 `ControllerPublishVolume` |
| 挂到全局目录 | `MountDevice`，插件调 `formatAndMount` | `NodeStageVolume`，由驱动自己决定挂到 `globalmount` 还是只记账 |
| 挂进 Pod | `SetUpAt`，插件 bind mount | `NodePublishVolume`，由驱动 bind mount |
| 卸载 | `TearDownAt` → `UnmountDevice` | `NodeUnpublishVolume` → `NodeUnstageVolume` |

第 2 行是两条路径分得最开的地方。in-tree 插件在 kube-controller-manager 进程里执行云 SDK 调用，失败信息只能写进事件；CSI 把这一步拆成「写对象」和「消费对象」两半，中间隔着 apiserver，于是可以重试、可以看 `status.attachError`、可以在节点故障时由 AD 控制器兜底。

第 3 行是两条路径最像的地方。in-tree 的 `MountDevice` 与 CSI 的 `NodeStageVolume` 是同一个设计，只是 CSI 之后这个动作是否发生由能力的 `STAGE_UNSTAGE_VOLUME` 决定——这就是 08 篇里 hostpath 两级挂载、nfs 一级挂载的来源。

## 六、读完这一篇，系列里的位置

回顾这一篇的三个结论：

1. in-tree 插件把存储实现与 Kubernetes 核心、把存储能力与 Kubernetes 版本绑在一起，四个结构性问题都来自这个绑定。
2. FlexVolume 把实现搬出了进程，但没有解决接口表达力，错误、能力、参数仍然靠约定。
3. CSI 用 gRPC 重新定义职责，把发起方交给 sidecar，kubelet 侧只留一个适配层；CSIMigration 在两类实现之间搭桥。

对应到读源码：`pkg/volume` 里除 `csi`、`csimigration` 之外的包是 in-tree 时代的遗存，`pkg/volume/csi` 是适配层，真正的驱动在 `csi-driver-*` 仓库里。

后续篇目与这一篇的对应关系，可以按下面的顺序读：

| 想弄清的问题 | 读哪一篇 | 本篇留下的伏笔 |
| --- | --- | --- |
| 适配层对外说什么、对内做什么 | 01 | 4.2 节的三个转发动作 |
| kubelet 怎么知道有驱动可用 | 02 | 4.2 节末尾的 pluginwatcher |
| 对象怎么在组件之间交接 | 00、03–06 | 4.1 节表格的第三列 |
| 节点上两级挂载怎么落地 | 07、08 | 5.3 节表格的第 3、4 行 |
| 能力声明改变了什么 | 01、09 | 2.4 节的「能力协商」 |
| 迁移与排障 | 13 | 5.2 节末尾的 volume handle 问题 |

[01 篇 1.3 节](/posts/csi-01-spec-and-shape/)给了三条判据，用来区分一块存储是否在 CSI 之内。[下一篇](/posts/csi-01-spec-and-shape/)从 CSI 规范本身讲起：三组服务各有哪些 RPC、谁在调、`CSIDriver` 的字段怎么改变 kubelet 与调度器的行为。
