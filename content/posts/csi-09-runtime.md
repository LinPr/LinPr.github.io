---
title: 'csi 09 卷在用的时候：容量统计、健康检查与节点故障'
date: 2026-11-29T01:30:00+08:00
draft: false
tags: ["kubernetes", "csi", "存储", "kubelet", "健康检查", "attacher", "源码分析"]
categories: ["存储"]
series: ["csi"]
author: "LinPr"
description: "pg-0 跑起来之后，kubelet 仍然每分钟向驱动要一次容量，按周期探测卷健康，调度器盯着 CSINode 上的卷数上限，AD 控制器则在节点失联时数着六分钟。本篇按源码讲清这四条周期链路各自由谁驱动、写进哪个对象，以及 requiresRepublish 怎样让 NodePublish 反复执行。"
---

[csi 08](/posts/csi-08-stage-and-publish/) 结束时，`data-pg-0` 已经在 `node-1` 上完成了 NodeStage 与 NodePublish，postgres 容器开始往 `/var/lib/postgresql/data` 写数据。从这一刻起，卷进入「在用」状态，直到 Pod 被删除。这期间没有任何用户请求，但集群里有四条周期链路一直在跑。

先看其中两条在集群里留下的痕迹。`kubectl get --raw "/api/v1/nodes/node-1/proxy/stats/summary"` 返回的 JSON 里，`pods[].volume[].pvcRef` 指向 `demo/data-pg-0`，`fsStats` 带着 `capacityBytes`、`availableBytes`、`usedBytes` 和 inode 三项；同一个 kubelet 的 `/metrics` 端点则能查到 `kubelet_volume_stats_capacity_bytes{namespace="demo",persistentvolumeclaim="data-pg-0"}`。

这两个数字不是容器运行时给的，而是 kubelet 直接向驱动要的。hostpath 的 `NodeGetVolumeStats` 每次被调用都会以自己的 V(3) 级别打印一行 `Capacity`、`Used`、`Available` 与两组 inode 数，同一行大约每分钟出现一次。本篇要回答四个问题：

1. 谁按什么周期调用 `NodeGetVolumeStats`，结果怎么变成 summary API 与指标；
2. 卷健康在什么条件下才被探测，异常写到哪个对象的哪个字段；
3. 调度器依据的「这个节点最多挂多少卷」是谁写进 `CSINode` 的，什么时候会变；
4. `node-1` 突然失联时，卷要等多久才会被 detach，`node.kubernetes.io/out-of-service` 污点改变了什么。

四条链路互不依赖，共同点是都以 CSI Node 插件或 API 对象为界面，kubelet、kube-controller-manager、kube-scheduler 之间没有直接调用。

{{< figure src="/images/posts/csi/09-runtime-loops.svg" link="/images/posts/csi/09-runtime-loops.svg" caption="卷在用期间的四条周期链路：容量统计与卷健康由 kubelet 驱动，卷数上限由 kubelet 注册时写入、调度器读取，节点故障由 kube-controller-manager 判定（点击查看大图）" >}}

## 一、容量统计：kubelet 每分钟向驱动要一次

### 1.1 fsResourceAnalyzer 与 volumeStatCalculator 的两层循环

`/stats/summary` 与 `kubelet_volume_stats_*` 指标读的是同一份缓存，缓存的填充者叫 `fsResourceAnalyzer`。它只做两件事：按周期扫描一遍 Pod 列表，为每个新出现的 Pod 启动一个计算协程；Pod 消失时停掉对应协程。

```go {linenos=inline}
// pkg/kubelet/server/stats/fs_resource_analyzer.go
// Start eager background caching of volume stats.
func (s *fsResourceAnalyzer) Start(ctx context.Context) {
	logger := klog.FromContext(ctx)
	s.startOnce.Do(func() {
		if s.calcPeriod <= 0 {
			logger.Info("Volume stats collection disabled")
			return
		}
		logger.Info("Starting FS ResourceAnalyzer")
		go wait.Forever(func() { s.updateCachedPodVolumeStats(logger) }, s.calcPeriod)
	})
}

// updateCachedPodVolumeStats calculates and caches the PodVolumeStats for every Pod known to the kubelet.
func (s *fsResourceAnalyzer) updateCachedPodVolumeStats(logger klog.Logger) {
	oldCache := s.cachedVolumeStats.Load().(statCache)
	newCache := make(statCache)

	// Copy existing entries to new map, creating/starting new entries for pods missing from the cache
	for _, pod := range s.statsProvider.GetPods() {
		if value, found := oldCache[pod.GetUID()]; !found {
			newCache[pod.GetUID()] = newVolumeStatCalculator(s.statsProvider, s.calcPeriod, pod, s.eventRecorder, s.actuatedState).StartOnce(logger)
		} else {
			// ...
			newCache[pod.GetUID()] = value
		}
	}

	// Stop entries for pods that have been deleted
	for uid, entry := range oldCache {
		if _, found := newCache[uid]; !found {
			entry.StopOnce()
		}
	}

	// Update the cache reference
	s.cachedVolumeStats.Store(newCache)
}
```

这段代码管三件事——什么时候统计、为谁建协程、删掉的 Pod 怎么回收：

1. 第 5–9 行是收集开关：`calcPeriod` 取自 kubelet 的 `--volume-stats-agg-period`，默认 1 分钟，配成 0 或负数时整段统计直接关闭，`/stats/summary` 的 `volume` 段也就空了。
2. 第 21–23 行给每个新 Pod 建一个 `volumeStatCalculator` 并调用 `StartOnce`；已有的 Pod 直接复用旧实例，不会因为外层循环而重新起协程。
3. 第 30–35 行回收已删除 Pod 的计算协程，`StopOnce` 只关闭停止信号，不打断正在执行的这一轮。

外层只负责认领 Pod，真正的周期在 `volumeStatCalculator` 里，它自己的循环间隔与 `calcPeriod` 是同一个值。

```go {linenos=inline}
// pkg/kubelet/server/stats/volume_stat_calculator.go
func (s *volumeStatCalculator) StartOnce(logger klog.Logger) *volumeStatCalculator {
	s.startO.Do(func() {
		go wait.JitterUntil(func() {
			s.calcAndStoreStats(logger)
		}, s.jitterPeriod, 1.0, true, s.stopChannel)
	})
	return s
}

func (s *volumeStatCalculator) calcAndStoreStats(logger klog.Logger) {
	pod := s.pod.Load()
	if pod == nil {
		return
	}

	// Find all Volumes for the Pod
	volumes, found := s.statsProvider.ListVolumesForPod(pod.UID)
	blockVolumes, bvFound := s.statsProvider.ListBlockVolumesForPod(pod.UID)
	if !found && !bvFound {
		// ...
		return
	}
	// ...

	// Call GetMetrics on each Volume and copy the result to a new VolumeStats.FsStats
	var ephemeralStats []stats.VolumeStats
	var persistentStats []stats.VolumeStats
	for name, v := range metricVolumes {
		metric, err := func() (*volume.Metrics, error) {
			trace := utiltrace.New(fmt.Sprintf("Calculate volume metrics of %v for pod %v/%v", name, pod.Namespace, pod.Name))
			defer trace.LogIfLong(1 * time.Second)
			return v.GetMetrics()
		}()
		if err != nil {
			// Expected for Volumes that don't support Metrics
			if !volume.IsNotSupported(err) {
				logger.V(4).Info("Failed to calculate volume metrics", "pod", klog.KObj(pod), "podUID", pod.UID, "volumeName", name, "err", err)
			}
			continue
		}
		// ...
	}

	// Store the new stats
	s.latest.Store(PodVolumeStats{EphemeralVolumes: ephemeralStats,
		PersistentVolumes: persistentStats})
}
```

1. 第 3–8 行用 `wait.JitterUntil` 以 `jitterPeriod` 为周期重复执行，抖动系数 1.0 意味着下一次的间隔在 1 到 2 倍之间随机；节点上所有 Pod 的采样时刻因此被打散，不会同时向驱动发同一批请求。
2. 第 17–23 行拿到这个 Pod 已挂载的卷列表，列表为空时直接返回，不再调用任何驱动。
3. 第 29–41 行对每个卷调用 `GetMetrics`，失败时只记一条 V(4) 日志就跳过该卷，不会让一个坏卷拖垮整个 Pod 的统计。
4. 第 45–47 行把结果整体写回 `latest`，读侧拿到的永远是一份完整快照。

`GetMetrics` 是 `volume.MetricsProvider` 接口的方法，CSI 卷的实现是 `metricsCsi`。

### 1.2 metricsCsi.GetMetrics：先确认能力，再发 RPC

```go {linenos=inline}
// pkg/volume/csi/csi_metrics.go
func (mc *metricsCsi) GetMetrics() (*volume.Metrics, error) {
	startTime := time.Now()
	defer servermetrics.CollectVolumeStatCalDuration(string(mc.csiClientGetter.driverName), startTime)
	currentTime := metav1.Now()
	ctx, cancel := context.WithTimeout(context.Background(), csiTimeout)
	defer cancel()
	// Get CSI client
	csiClient, err := mc.csiClientGetter.Get()
	if err != nil {
		// Treat the absence of the CSI driver as a transient error
		// See https://github.com/kubernetes/kubernetes/issues/120268
		return nil, volumetypes.NewTransientOperationFailure(err.Error())
	}
	// Check whether "GET_VOLUME_STATS" is set
	volumeStatsSet, err := csiClient.NodeSupportsVolumeStats(ctx)
	if err != nil {
		return nil, err
	}

	// if plugin doesnot support volume status, return.
	if !volumeStatsSet {
		return nil, volume.NewNotSupportedErrorWithDriverName(
			string(mc.csiClientGetter.driverName))
	}
	// Get Volumestatus
	metrics, err := csiClient.NodeGetVolumeStats(ctx, mc.volumeID, mc.targetPath)
	if err != nil {
		return nil, err
	}
	if metrics == nil {
		return nil, fmt.Errorf("csi.NodeGetVolumeStats returned nil metrics for volume %s", mc.volumeID)
	}
	//set recorded time
	metrics.Time = currentTime
	return metrics, nil
}
```

这段代码决定了三条行为：

1. 第 9–14 行先取客户端。驱动 socket 暂时不存在时返回 `TransientOperationFailure`，上层按可重试处理，而不是把它当成「不支持统计」。
2. 第 15–25 行每次都重新确认驱动是否声明了 `GET_VOLUME_STATS`。没声明时返回 `NotSupported`，外层 `calcAndStoreStats` 对这个错误不记日志，避免每分钟刷一行噪音。
3. 第 26–36 行发起 RPC，`ctx` 的超时是 `csiTimeout`，即 2 分钟；`targetPath` 是 NodePublish 的目标目录，也就是容器看到的那个挂载点。

驱动返回的是一次 `NodeGetVolumeStatsResponse`，里面是一组 `VolumeUsage`。kubelet 按 `Unit` 字段分拣：`VolumeUsage_BYTES` 那一条填容量、可用、已用三项，`VolumeUsage_INODES` 那一条填 inode 三项，两组互不覆盖；单位不认识时只记一条 `unknown unit in VolumeUsage` 的错误日志，其余组照常返回。所以驱动多报一组单位不会让整次调用失败，而少报 `BYTES` 会让这六个数字全为 0。

### 1.3 从缓存到 summary 与指标

`stats.VolumeStats` 被写进 `latest` 之后有两处消费方。summary API 直接读 `GetPodVolumeStats` 的返回值；Prometheus 指标走另一个收集器，每次 `/metrics` 被抓取时执行一遍。

指标侧的收集器是 `volumeStatsCollector`，它在每次 `/metrics` 被抓取时执行一遍 `CollectWithStability`：读所有 Pod 的统计，构造三条标签，然后逐个写 gauge。它做的唯一取舍是按 PVC 去重——用 `sets.Set` 记下已经写过的 `PVCReference`，同一个 PVC 被两个 Pod 同时挂载时只吐一组指标，否则 Prometheus 会因为标签完全相同的样本出现两次而拒绝整次抓取。

六个 gauge 的名字是 `kubelet_volume_stats_capacity_bytes`、`kubelet_volume_stats_available_bytes`、`kubelet_volume_stats_used_bytes`、`kubelet_volume_stats_inodes`、`kubelet_volume_stats_inodes_free`、`kubelet_volume_stats_inodes_used`，标签只有 `namespace` 与 `persistentvolumeclaim`，稳定性级别是 ALPHA。指标的采集频率由 Prometheus 的抓取间隔决定，与 kubelet 每 1 分钟的采样不是同一件事；抓得比采样快，看到的就是同一份缓存重复出现。

### 1.4 两份驱动各自怎么算这几个数

kubelet 只认 `VolumeUsage` 这一层抽象，两个 `Unit` 之外的信息一概不看。hostpath 与 nfs 在这一层的实现差别，决定了集群里看到的数字究竟是什么。

```go {linenos=inline}
// pkg/hostpath/nodeserver.go
func (hp *hostPath) NodeGetVolumeStats(ctx context.Context, in *csi.NodeGetVolumeStatsRequest) (*csi.NodeGetVolumeStatsResponse, error) {
	if len(in.GetVolumeId()) == 0 {
		return nil, status.Error(codes.InvalidArgument, "Volume ID not provided")
	}
	if len(in.GetVolumePath()) == 0 {
		return nil, status.Error(codes.InvalidArgument, "Volume Path not provided")
	}

	// Lock before acting on global state. A production-quality
	// driver might use more fine-grained locking.
	hp.mutex.Lock()
	defer hp.mutex.Unlock()

	if _, err := hp.state.GetVolumeByID(in.GetVolumeId()); err != nil {
		return nil, err
	}

	if _, err := os.Stat(in.GetVolumePath()); err != nil {
		return nil, status.Errorf(codes.NotFound, "Could not get file information from %s: %+v", in.GetVolumePath(), err)
	}

	available, capacity, used, inodes, inodesFree, inodesUsed, err := getPVStats(in.GetVolumePath())
	if err != nil {
		return nil, fmt.Errorf("get volume stats failed: %w", err)
	}

	klog.V(3).Infof("Capacity: %+v Used: %+v Available: %+v Inodes: %+v Free inodes: %+v Used inodes: %+v", capacity, used, available, inodes, inodesFree, inodesUsed)
	return &csi.NodeGetVolumeStatsResponse{
		Usage: []*csi.VolumeUsage{
			{
				Available: available,
				Used:      used,
				Total:     capacity,
				Unit:      csi.VolumeUsage_BYTES,
			}, {
				Available: inodesFree,
				Used:      inodesUsed,
				Total:     inodes,
				Unit:      csi.VolumeUsage_INODES,
			},
		},
	}, nil
}
```

1. 第 12–13 行先拿全局锁，因为 `hp.state` 是所有卷共享的 `state.json`。
2. 第 15–17 行确认卷 ID 在状态里，第 19–21 行确认目标路径存在，任一步失败都返回 `NotFound` 而不是零值，kubelet 因此会跳过这个卷而不是记下一组 0。
3. 第 23–26 行调用 `getPVStats`，实现只有一句 `fs.Info(volumePath)`，读的是该路径所在文件系统的 `statfs`；hostpath 的卷只是宿主机上的一个目录，所以这里的容量是整块盘的大小，与 PVC 申请的 5Gi 没有关系。
4. 第 29–43 行把六个数字按两种单位分两组返回，与 1.2 节 kubelet 的分拣逻辑一一对应。

nfs 的实现多了一层缓存，其余结构相同：进入函数后先按 `VolumeId` 查 `volStatsCache`，命中就直接把上一次的 `NodeGetVolumeStatsResponse` 原样返回并把日志打到 V(6)，未命中才 `statfs`，算完再用 `volStatsCache.Set` 存回去。缓存 TTL 来自启动参数 `--vol-stats-cache-expire-in-minutes`，默认 10 分钟。

两份驱动的差别可以归到一行的原因上：hostpath 的数字来自本机目录，读一次很便宜；nfs 的数字来自网络文件系统，每个节点每分钟都读一次 `statfs` 没有意义，于是用 10 分钟缓存换掉一部分调用。

| 关注点 | hostpath | nfs |
| --- | --- | --- |
| 数据来源 | `fs.Info` 读本地目录所在文件系统 | `NewMetricsStatFS` 读 NFS 挂载点，结果缓存 10 分钟（`--vol-stats-cache-expire-in-minutes`） |
| 容量含义 | 宿主机整块盘，与 PVC 申请值无关 | NFS 服务端 `share` 所在文件系统 |
| 卷健康 | 声明 `GET_VOLUME_HEALTH` 与 `GET_STORAGE_HEALTH`，读状态目录里的标记文件 | 未声明，两个 RPC 都没有实现 |
| 卷数上限 | `NodeGetInfo` 返回 `max_volumes_per_node`，由 `--maxvolumespernode` / `--attach-limit` 决定 | `NodeGetInfo` 只返回 `NodeId`，`allocatable.count` 为空 |

这张表里的后两行是下面两节的主题。

## 二、卷健康：驱动报异常，kubelet 落字段

### 2.1 探测由 volumehealth manager 驱动，受 alpha gate 控制

容量统计是默认开着的，卷健康不是。kubelet 只在 `CSIVolumeHealth` gate 打开时才构造这个管理器。

这个 gate 在 `pkg/features/kube_features.go` 里只有一条版本化定义：`{Version: version.MustParse("1.21"), Default: false, PreRelease: featuregate.Alpha}`。从 1.21 引入至今一直是 alpha、默认关闭，没有 beta 记录，注释写的用途是「让 kubelet 检测 CSI 卷状态并把异常卷的事件发给使用它的 Pod」。要看到本节的效果，kubelet 必须以 `--feature-gates=CSIVolumeHealth=true` 启动。

管理器本身由一个入队协程和一组 worker 组成：

```go {linenos=inline}
// pkg/kubelet/volumemanager/volumehealth/manager.go
func (m *manager) Run(ctx context.Context) {
	registerHealthMetrics()
	logger := klog.FromContext(ctx)
	logger.Info("Starting CSI volume health manager", "probeInterval", m.probeInterval, "workers", m.workers)

	var wg sync.WaitGroup
	for range m.workers {
		wg.Go(func() { wait.UntilWithContext(ctx, m.runWorker, time.Second) })
	}
	wg.Go(func() { wait.UntilWithContext(ctx, m.enqueueVolumes, m.probeInterval) })
	wg.Go(func() { wait.UntilWithContext(ctx, m.probeStorageHealth, m.probeInterval) })

	<-ctx.Done()
	logger.Info("Shutting down CSI volume health manager")
	// In-flight probes see the cancelled context; ShutDown unblocks idle workers.
	m.queue.ShutDown()
	wg.Wait()
}

func (m *manager) enqueueVolumes(ctx context.Context) {
	volumes := make(map[volumeKey]volumeToProbe)
	for _, vol := range m.listVolumes() {
		if vol.Pod == nil || vol.OuterVolumeName == "" || vol.CSIVolumeHandle == "" {
			continue
		}
		key := volumeKey{
			podUID:          vol.Pod.UID,
			outerVolumeName: vol.OuterVolumeName,
		}
		volumes[key] = volumeToProbe{
			volumeKey:    key,
			driverName:   vol.DriverName,
			volumeHandle: vol.CSIVolumeHandle,
			stagingPath:  vol.StagingPath,
			publishPath:  vol.PublishPath,
		}
	}
	// Replace the snapshot so removed volumes are forgotten and pending keys
	// always use the latest probe parameters.
	m.saveVolumeSnapshot(volumes)
	for key := range volumes {
		m.queue.Add(key)
	}
}
```

1. 第 8–10 行起 `DefaultWorkers`（5）个 worker，用 `wait.UntilWithContext` 每秒检查一次队列。
2. 第 11–12 行是两条独立的周期任务：`enqueueVolumes` 按 `probeInterval` 把待探测的卷入队，`probeStorageHealth` 按同样周期探测整个存储后端。
3. 第 23–38 行的入队源是 `cache.GetVolumesToReportHealth` 的返回值，只包含已挂载过的 CSI 卷；没有 PV handle 的临时卷被跳过。
4. 第 39–44 行用「整份替换」而不是增量更新，卷被卸载后自动从待探测集合里消失。

`probeInterval` 的取值在 kubelet 构造 VolumeManager 时传入，用的就是 `VolumeStatsAggPeriod`，与容量统计同一个开关：`--volume-stats-agg-period` 配成负数时，两条链路同时停掉。

worker 拿到一个卷之后的动作是「查能力、调 RPC、写状态」：

```go {linenos=inline}
// pkg/kubelet/volumemanager/volumehealth/manager.go
func (m *manager) probeVolumeHealth(ctx context.Context, vol volumeToProbe) {
	logger := klog.FromContext(ctx)

	client := m.clientFactory(vol.driverName)
	supported, err := client.NodeSupportsVolumeHealth(ctx)
	if err != nil {
		logger.V(4).Info("Failed to check volume health capability",
			"driver", vol.driverName, "err", err)
		return
	}
	if !supported {
		return
	}

	start := time.Now()
	conditions, err := client.NodeGetVolumeHealth(ctx, vol.volumeHandle, vol.stagingPath, vol.publishPath)
	if err != nil {
		logger.V(4).Info("NodeGetVolumeHealth failed; leaving previous conditions unchanged",
			"driver", vol.driverName, "volume", vol.outerVolumeName, "duration", time.Since(start), "err", err)
		return
	}

	if len(conditions) == 0 {
		conditions = []v1.VolumeHealthCondition{{
			Status:  v1.VolumeHealthHealthy,
			Reason:  CSIVolumeHealthy,
			Message: "Volume is healthy",
		}}
	}

	// Dedup / PATCH suppression lives in status_manager.SetPodVolumeHealth.
	if m.statusUpdater != nil {
		m.statusUpdater.SetPodVolumeHealth(logger, vol.podUID, vol.outerVolumeName, conditions)
	} else {
		logger.V(2).Info("unable to update health of", "volume", vol.outerVolumeName, "pod", vol.podUID)
	}
}
```

1. 第 5–14 行先确认驱动声明 `GET_VOLUME_HEALTH`（`NodeServiceCapability_RPC_GET_VOLUME_HEALTH`，枚举值 7）；没声明就直接返回，不会拿 `Unimplemented` 去打扰状态管理器。
2. 第 17–21 行的关键在错误分支：RPC 失败时**保持上一次的健康结论不变**，而不是把卷标成异常。探测失败与卷坏了是两件事，混在一起会让一次网络抖动变成大量健康告警。
3. 第 24–30 行把空结果解释为健康。CSI 规范里「没有条目」表示没有异常，kubelet 在这里补一条 `Healthy`，让「健康」成为一个明确的字段值而不是「缺失」。
4. 第 33–37 行把结果交给状态管理器，去重与 PATCH 抑制都在那边做。

### 2.2 三个去向：Pod 状态、CSINode 与 PVC

探测结果落到哪里，取决于探测的是「单卷」还是「整个后端」。单卷的结果进 Pod 的 `status.volumeStatuses`，后端的结果进 `CSINode`，两者由不同的 updater 写。

```go {linenos=inline}
// pkg/kubelet/status/status_manager.go
func (m *manager) SetPodVolumeHealth(logger klog.Logger, podUID types.UID, volumeName string, conditions []v1.VolumeHealthCondition) bool {
	// ...
	entryIndex := -1
	var existingConditions []v1.VolumeHealthCondition
	for i := range oldStatus.status.VolumeStatuses {
		volumeStatus := &oldStatus.status.VolumeStatuses[i]
		if volumeStatus.Name == volumeName {
			entryIndex = i
			if volumeStatus.HealthStatus != nil {
				existingConditions = volumeStatus.HealthStatus.HealthConditions
			}
			break
		}
	}

	// PATCH only when the (status, reason) set differs; message-only changes are suppressed.
	if volumeutil.VolumeHealthConditionSetsEqual(existingConditions, conditions) {
		logger.V(4).Info("Volume health unchanged",
			"pod", klog.KObj(pod),
			"volumeName", volumeName)
		return false
	}

	// Make sure we're not updating the cached version.
	status := *oldStatus.status.DeepCopy()
	healthStatus := &v1.VolumeHealthStatus{
		HealthConditions:   append([]v1.VolumeHealthCondition(nil), conditions...),
		LastTransitionTime: metav1.Now(),
	}
	if entryIndex >= 0 {
		status.VolumeStatuses[entryIndex].HealthStatus = healthStatus
	} else {
		status.VolumeStatuses = append(status.VolumeStatuses, v1.PodVolumeStatus{
			Name:         volumeName,
			HealthStatus: healthStatus,
		})
	}

	changed, notif := m.updateStatusInternal(logger, pod, status, false, false)
	notification = notif
	return changed
}
```

1. 第 4–15 行先在已有的 `volumeStatuses` 里按卷名找条目，同时取出旧的 `HealthConditions` 备用。
2. 第 17–23 行的抑制条件只看 `(status, reason)` 这一组键的集合，`VolumeHealthConditionSetsEqual` 把两侧构造成 `map[{status, reason}]` 再比较，所以只有 message 变化时不写 API。驱动如果每分钟返回一条带时间戳的 message，不会让 Pod 对象每 2 分钟翻一个 resourceVersion。
3. 第 25–38 行构造新的 `VolumeHealthStatus`，`LastTransitionTime` 取当前时间；条目不存在时追加，存在时原位替换。
4. 第 40–42 行交给 `updateStatusInternal`，走的是和其他容器状态相同的 PATCH 路径。

后端健康走另一条路。`probeStorageHealth` 对每个已注册驱动调 `NodeGetStorageHealth`（能力 `GET_STORAGE_HEALTH`，枚举值 8），结果通过 `UpdateCSINodeStorageHealth` 写进 `CSINode` 的 `status.storageHealth`；同一轮里还会更新一个 gauge 指标 `csi_node_storage_health_status`，标签是驱动名与条件。PVC 的 `status.healthStatus` 字段在同一个 gate 下存在，注释写的是「controller-reported」，由控制器侧写入，kubelet 只负责 Pod 这一侧。

| 对象 | 字段 | 写入者 | 内容 |
| --- | --- | --- | --- |
| Pod | `status.volumeStatuses[].healthStatus` | kubelet `SetPodVolumeHealth` | 每个卷最多 16 条 `(status, reason)` 条件，含 `lastTransitionTime` |
| CSINode | `status.storageHealth` | kubelet `UpdateCSINodeStorageHealth` | 每个驱动一条后端健康记录 |
| PVC | `status.healthStatus` | 控制器侧 | 卷在集群视角下的健康结论 |

### 2.3 驱动侧：hostpath 读标记文件，nfs 没有这个能力

hostpath 的 `NodeGetVolumeHealth` 不查任何硬件，只读状态目录里的标记文件。`getVolumeHealthEntries` 按 scope 找 `<volID>.node.health`，找不到就退回通用的 `<volID>.health`，读到的 JSON 里三个字段直接映射成 CSI 的 `VolumeHealth_VolumeHealthEntry`：`Status`、`Reason`、`Message`。状态字符串解析失败时按 `DEGRADED` 上报，损坏的标记不会让卷看起来是健康的。

标记文件由仓库里的 `cmd/healthctl` 写，可以在宿主机上手工制造一次异常：

```bash {linenos=inline}
# 在 hostpath 驱动的状态目录里给 data-pg-0 的卷写一条 node 侧 DEGRADED 标记
healthctl -statedir /csi-data-dir mark-volume-unhealthy pvc-7c1e2b3a-5d4f-4e8a-9b6c-2f1d0e9a8b7c \
  --scope node --status DEGRADED --reason IOError --message "backend disk failing"
```

写完后的效果取决于两件事：kubelet 是否开了 `CSIVolumeHealth`，以及下一轮 probe 是否到达。gate 关闭时标记文件写了也没人读，这一点与 `kubectl` 侧的其它标记性注解不同。

nfs 的 Node 服务没有声明 `GET_VOLUME_HEALTH` 与 `GET_STORAGE_HEALTH`，四个能力里只有 `GET_VOLUME_STATS` 与 `SINGLE_NODE_MULTI_WRITER`。kubelet 在 `NodeSupportsVolumeHealth` 一步就返回 false，`probeVolumeHealth` 直接退出，既不调 RPC 也不写字段。共享的 NFS 目录没有「单卷故障」这个概念，健康只能落在服务端整体上，驱动没有可报的粒度。

健康回答的是「这块卷好不好用」，接下来的问题换成了数量：一台节点最多能挂多少块卷，这个上限记在哪个对象上，又由谁在什么时候改。

## 三、卷数上限：CSINode 上那个 count 是谁写的

### 3.1 注册时写入，之后再改需要显式打开

调度器判断「这台机器还能挂几块 CSI 卷」时读的是 `CSINode.spec.drivers[].allocatable.count`。这个字段由 kubelet 在驱动注册时写入，来源是驱动 `NodeGetInfo` 返回的 `max_volumes_per_node`。

hostpath 的 `NodeGetInfo` 把它做成可配置项：`--maxvolumespernode` 给一个基数，`--attach-limit` 大于 0 时覆盖它，等于 -1 时随机取 1 到 10。nfs 的 `NodeGetInfo` 只填 `NodeId`，于是 `allocatable.count` 根本不会被创建，`getVolumeLimits` 返回空 map，调度器对这一驱动不做数量限制。

注册时写一次之后，这个值默认不会变。要让它跟着驱动实际情况变化，需要在 `CSIDriver` 上设置更新周期：

```yaml {linenos=inline}
apiVersion: storage.k8s.io/v1
kind: CSIDriver
metadata:
  name: hostpath.csi.k8s.io
spec:
  # ...
  attachRequired: false
  # 每 30 秒重新向驱动要一次 max_volumes_per_node
  nodeAllocatableUpdatePeriodSeconds: 30
```

1. 第 9 行就是更新周期，取值不小于 10 秒：`validateNodeAllocatableUpdatePeriodSeconds` 在小于 10 时返回 `must be greater than or equal to 10 seconds`。
2. 这一行同时打开了两种刷新：按周期的刷新，以及 attach 返回 `ResourceExhausted` 时的即时刷新。不设这个字段时两种刷新都不会发生，`allocatable.count` 保持注册时的静态值。
3. 这个字段本身受 `MutableCSINodeAllocatableCount` gate 控制，该 gate 在 1.36 进入 GA 并锁定。

周期刷新的执行者是 kubelet 里的 `csiNodeUpdater`，它监听 `CSIDriver` 变化，为每个设了周期的驱动起一个 ticker：

```go {linenos=inline}
// pkg/volume/csi/csi_node_updater.go
// runPeriodicUpdate runs the periodic update loop for a driver.
func (u *csiNodeUpdater) runPeriodicUpdate(driverName string, period time.Duration, stopCh <-chan struct{}) {
	ticker := time.NewTicker(period)
	defer ticker.Stop()
	klog.V(7).InfoS("Starting periodic updates for driver", "driver", driverName, "period", period)
	for {
		select {
		case <-ticker.C:
			if err := updateCSIDriver(driverName); err != nil {
				klog.ErrorS(err, "Failed to update CSIDriver", "driver", driverName)
			}
		case <-stopCh:
			klog.V(4).InfoS("Stopping periodic updates for driver", "driver", driverName, "period", period)
			return
		}
	}
}

// getNodeAllocatableUpdatePeriod returns the NodeAllocatableUpdatePeriodSeconds value from the CSIDriver
func getNodeAllocatableUpdatePeriod(driver *v1.CSIDriver) time.Duration {
	if driver == nil || driver.Spec.NodeAllocatableUpdatePeriodSeconds == nil {
		return 0
	}
	return time.Duration(*driver.Spec.NodeAllocatableUpdatePeriodSeconds) * time.Second
}
```

1. 第 4–6 行按周期建 ticker，第 9–15 行每一拍调一次 `updateCSIDriver`。
2. `updateCSIDriver` 的内容是重新调 `NodeGetInfo`，把新的 `max_volumes_per_node` 交给 `nodeinfomanager` 更新 `CSINode`；驱动上报 `nodeInfoFromController` 时这一步直接跳过，改由 external-attacher 通过 `ControllerGetNodeInfo` 更新。
3. 第 20–25 行是「不设就不刷新」的实现：字段为 nil 时返回 0，`syncDriverUpdater` 见到 0 会调 `unregisterDriver` 停掉已有的 ticker。

### 3.2 ResourceExhausted：一次挂载失败触发一次即时刷新

kubelet 在挂载卷之前会检查数量上限。超出时它不只报错，还会先确认这次失败是不是驱动报的 `ResourceExhausted`，如果是就立刻刷新一次 `allocatable.count`，让调度器下次看到真实的余量。

```go {linenos=inline}
// pkg/volume/csi/csi_plugin.go
func (p *csiPlugin) VerifyExhaustedResource(spec *volume.Spec) bool {
	if spec == nil || spec.PersistentVolume == nil || spec.PersistentVolume.Spec.CSI == nil {
		klog.ErrorS(nil, "Invalid volume spec for CSI")
		return false
	}

	pluginName := spec.PersistentVolume.Spec.CSI.Driver

	driver, err := p.getCSIDriver(pluginName)
	if err != nil {
		klog.ErrorS(err, "Failed to retrieve CSIDriver", "pluginName", pluginName)
		return false
	}

	period := getNodeAllocatableUpdatePeriod(driver)
	if period == 0 {
		return false
	}

	volumeHandle := spec.PersistentVolume.Spec.CSI.VolumeHandle
	attachmentName := getAttachmentName(volumeHandle, pluginName, string(p.host.GetNodeName()))
	kubeClient := p.host.GetKubeClient()

	ctx, cancel := context.WithTimeout(context.Background(), csiTimeout)
	defer cancel()

	attachment, err := kubeClient.StorageV1().VolumeAttachments().Get(ctx, attachmentName, meta.GetOptions{})
	if err != nil {
		klog.ErrorS(err, "Failed to get volume attachment", "attachmentName", attachmentName)
		return false
	}

	if isResourceExhaustError(attachment) {
		klog.V(4).InfoS("Detected ResourceExhausted error for volume", "pluginName", pluginName, "volumeHandle", volumeHandle)
		if err := updateCSIDriver(pluginName); err != nil {
			klog.ErrorS(err, "Failed to update CSIDriver", "pluginName", pluginName)
		}
		return true
	}
	return false
}

func isResourceExhaustError(attachment *storage.VolumeAttachment) bool {
	if attachment == nil || attachment.Status.AttachError == nil {
		return false
	}
	return attachment.Status.AttachError.ErrorCode != nil &&
		*attachment.Status.AttachError.ErrorCode == int32(codes.ResourceExhausted)
}
```

1. 第 16–19 行是前置条件：驱动没设更新周期就直接返回 false，即时刷新与周期刷新共用同一个开关。
2. 第 21–32 行按 `volumeHandle + driver + nodeName` 拼出 `VolumeAttachment` 名并读出来，读不到时返回 false 而不是 panic。
3. 第 34–40 行检查 `status.attachError.errorCode` 是否为 `ResourceExhausted`（gRPC 8），是则调一次 `updateCSIDriver` 并返回 true。返回值 true 让调用方把这次失败包装成 `VolumeAttachLimitExceededError`，kubelet 用它触发 Pod 的终止与重调度。

### 3.3 调度器的 NodeVolumeLimits：读 count，比数量

```go {linenos=inline}
// pkg/scheduler/framework/plugins/nodevolumelimits/csi.go
	for volumeUniqueName, driverName := range volumeAttachments {
		// Avoid double-counting volumes already used by existing pods
		if _, exists := attachedVolumes[volumeUniqueName]; !exists {
			attachedVolumeCount[driverName]++
		}
	}

	// Count the new volumes count per driver
	newVolumeCount := map[string]int{}
	for _, driverName := range newVolumes {
		newVolumeCount[driverName]++
	}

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

1. 第 2–7 行把 `VolumeAttachment` 里属于这个节点、但还没被现有 Pod 使用的卷也算进已用量；刚 attach 完、Pod 还没起来的卷因此不会被漏算。
2. 第 15–26 行按驱动比较「已用 + 本次新增」与 `allocatable.count`，超出时返回 `Unschedulable`，消息是 `node(s) exceed max volume count`。
3. `getVolumeLimits` 的取值方式是遍历 `csiNode.Spec.Drivers`，只认 `Allocatable != nil && Allocatable.Count != nil` 的条目，这正是 3.1 节 nfs 没有写入的字段。

这里返回的是 `Unschedulable` 而不是 `UnschedulableAndUnresolvable`：某个节点卷数满了，换一个节点或等一个卷释放就能解决，抢占也可能有用。

前三节处理的都是节点正常在线的情况：统计、健康、上限都建立在一个会响应 RPC 的 kubelet 之上。节点整台失联时，这些周期全部中断，接手的是 kube-controller-manager 里的 node-lifecycle、attach/detach 控制器与 PodGC。

## 四、节点故障：从失联到强制 detach 的六分钟

### 4.1 失联之后先发生什么

假如 `node-1` 在 `01:40` 断电，kubelet 不再上报 `NodeStatus`。kube-controller-manager 里的 node-lifecycle 控制器看着每个节点的 `Ready` 条件，超过 `NodeMonitorGracePeriod`（默认 50 秒）没更新，就把条件改成 `Unknown`，并加上两个 NoExecute 污点：`node.kubernetes.io/unreachable` 与 `node.kubernetes.io/not-ready`。

Pod 默认对这两个污点有 300 秒容忍（`DefaultTolerationSeconds` 准入插件注入，可用 `--default-not-ready-toleration-seconds` 与 `--default-unreachable-toleration-seconds` 调整）。300 秒之后，`pg-0` 被 taint manager 删除。此时 kubelet 已经不在了，没有任何人执行 `NodeUnpublishVolume`，节点上的 bind mount 仍在，数据目录也仍在。

从控制面看，`pg-0` 这个对象消失了，但它用过的卷还挂在 `node-1` 上。这个「对象已删、卷未卸」的状态就是下面那段代码要处理的情形。

### 4.2 AD 控制器为什么等六分钟

attach/detach 控制器自己也维护一份 `actualStateOfWorld`，记录「哪块卷附着到了哪个节点」，与 `07` 篇 kubelet 里那份同名但无关。reconciler 每次循环先处理 detach。对每个仍在其中的「卷 + 节点」组合，它做四步判断：

```go {linenos=inline}
// pkg/controller/volume/attachdetach/reconciler/reconciler.go
			// Set the detach request time
			elapsedTime, err := rc.actualStateOfWorld.SetDetachRequestTime(logger, attachedVolume.VolumeName, attachedVolume.NodeName)
			if err != nil {
				logger.Error(err, "Cannot trigger detach because it fails to set detach request time with error")
				continue
			}
			// Check whether the umount drain timer expired
			maxWaitForUnmountDurationExpired := elapsedTime > rc.maxWaitForUnmountDuration

			isHealthy, err := rc.nodeIsHealthy(attachedVolume.NodeName)
			if err != nil {
				logger.V(5).Info("Failed to get health of node",
					"node", klog.KRef("", string(attachedVolume.NodeName)),
					"err", err)
			}

			// Force detach volumes from unhealthy nodes after maxWaitForUnmountDuration if force detach is enabled
			// Ensure that the timeout condition checks this correctly so that the correct metric is updated below
			forceDetachTimeoutExpired := maxWaitForUnmountDurationExpired && !rc.disableForceDetachOnTimeout
			if maxWaitForUnmountDurationExpired && rc.disableForceDetachOnTimeout {
				logger.V(5).Info("Drain timeout expired for volume but disableForceDetachOnTimeout was set", "node", klog.KRef("", string(attachedVolume.NodeName)), "volumeName", attachedVolume.VolumeName)
			}
			forceDetach := !isHealthy && forceDetachTimeoutExpired

			hasOutOfServiceTaint, err := rc.hasOutOfServiceTaint(attachedVolume.NodeName)
			if err != nil {
				logger.V(5).Info("Failed to get taint specs for node",
					"node", klog.KRef("", string(attachedVolume.NodeName)),
					"err", err)
			}

			// Check whether volume is still mounted. Skip detach if it is still mounted unless we have
			// decided to force detach or the node has `node.kubernetes.io/out-of-service` taint.
			if attachedVolume.MountedByNode && !forceDetach && !hasOutOfServiceTaint {
				logger.V(5).Info("Cannot detach volume because it is still mounted", "node", klog.KRef("", string(attachedVolume.NodeName)), "volumeName", attachedVolume.VolumeName)
				continue
			}
```

1. 第 2–7 行记录「第一次想 detach 的时刻」，`SetDetachRequestTime` 只在首次调用时写入，之后每次返回从那一刻起算的时长。计时的起点是「这个卷不再被需要、但节点仍报已挂载」第一次被观察到的时刻，对 `pg-0` 来说就是它从 desiredStateOfWorld 消失之后，而不是节点失联的时刻；卷重新变成所需状态时 `ResetDetachRequestTime` 会把它清零。
2. 第 9 行取出阈值，`ReconcilerMaxWaitForUnmountDuration` 在 `DefaultTimerConfig` 里写死为 6 分钟；kube-controller-manager 的 `--disable-force-detach-on-timeout` 可以把整段强制逻辑关掉。
3. 第 18–24 行是强制 detach 的完整条件：**超时、节点不健康、没关开关，三者同时成立**。节点 `Ready` 为 `Unknown` 时 `IsNodeReady` 返回 false，`isHealthy` 也就是 false。
4. 第 33–38 行是最后一道闸门：卷仍被节点报告为已挂载时跳过，除非已经决定强制 detach，或者节点带 `node.kubernetes.io/out-of-service` 污点。

通过闸门之后，控制器先调 `RemoveVolumeFromReportAsAttached` 把卷从 `node.status.volumesInUse` 里摘掉，再调 `UpdateNodeStatusForNode` 落盘，然后带着 `verifySafeToDetach := !forceDetachTimeoutExpired && !hasOutOfServiceTaint` 调用 `DetachVolume`。attach/detach 控制器里的 `csi_attacher.Detach` 做的事是删除对应的 `VolumeAttachment` 对象，剩下的由 external-attacher 完成：它看到对象消失，调驱动的 `ControllerUnpublishVolume`，成功后移除自己加在 `VolumeAttachment` 上的 finalizer，对象才真正消失。

正常路径与强制路径的区别只在一件事：强制 detach 跳过了「等节点确认卸载」这一步。代价是如果 `node-1` 其实还活着、只是网络分区，卷会在两边同时被使用。这就是为什么强制 detach 要等 6 分钟、还要节点不健康。

### 4.3 out-of-service 污点与 PodGC

维护场景下等待 6 分钟没有意义，运维已经知道节点不会再回来。`node.kubernetes.io/out-of-service` 污点就是给这种情形准备的：AD 控制器读到它就不再等待，`hasOutOfServiceTaint` 让第 35 行的闸门直接放行，`verifySafeToDetach` 也变成 false。

PodGC 里还有一段配套逻辑，处理卡在 `Terminating` 的 Pod。`gcTerminating` 遍历所有带 `deletionTimestamp` 的 Pod（`isPodTerminating` 的实现就是判断这一条），用 nodeLister 取到它所在的节点，只有「节点 `Ready` 不是 true」且「节点带 `node.kubernetes.io/out-of-service` 污点」两个条件同时成立时才收进待删列表。命中后交给 `markFailedAndDeletePod`：它先把 Pod 的 phase 改成 `Failed`（这个 Pod 可能因为 kubelet 不在而永远停在 `Running`），再以 `gracePeriodSeconds=0` 删除。之后的处理与 4.2 节相同——Pod 从 AD 的 desiredStateOfWorld 消失，卷进入 detach 流程，只是这次不用等 6 分钟。

StatefulSet 在这一段里会卡住。它的控制循环看到 `pg-0` 带 `deletionTimestamp` 就返回「等待 Pod Terminate」，并且因为默认的 `OrderedReady` 策略，`pg-1` 不会被创建。这就是「节点宕机后 StatefulSet 卡在 Terminating」的来源：不是 StatefulSet 自己的问题，而是它必须等前一个 Pod 真正消失。

把时间线连起来，`data-pg-0` 在 `node-1` 失联后经历的过程如下：

| 时刻 | 触发者 | 发生了什么 | 卷的状态 |
| --- | --- | --- | --- |
| T0 | `node-1` 断电 | kubelet 停止上报 | 仍挂载在节点上 |
| T0+50s | node-lifecycle | `Ready` 变 `Unknown`，加 unreachable / not-ready 污点 | 不变 |
| T0+350s | taint manager | `pg-0` 因不容忍污点被删除 | `node.status.volumesInUse` 仍含该卷 |
| T0+350s | AD reconciler | 记录 detach 请求时刻，发现卷仍被报为已挂载，跳过 | 不变 |
| T0+11m50s | AD reconciler | 距 detach 请求满 6 分钟且节点不健康，强制 detach | 删除 `VolumeAttachment` |
| 之后 | external-attacher | 调 `ControllerUnpublishVolume`，去 finalizer | 控制面视为已 detach |

表里最后一行的「控制面视为已 detach」是关键限定：此时 `node-1` 上的 bind mount 与 staging 目录都还在，主机恢复后需要人工清理，这也是强制 detach 风险所在。改用 out-of-service 污点则把 6 分钟这一步省掉，从 T0+350s 直接进入 detach。

节点故障是这四条链路里唯一会主动改变挂载状态的：它把卷从节点上「解绑」，即使主机侧的目录还在。还剩一种情况没讲：卷一切正常，kubelet 却主动再执行一次 `NodePublishVolume`。

## 五、requiresRepublish：让 NodePublish 反复执行

### 5.1 一个默认关闭的开关

CSI 规范里 `NodePublishVolume` 是幂等的「确保已挂载」，kubelet 默认只在卷第一次挂载时调它。有些驱动需要周期性重放这个调用，典型场景是把会过期的凭证写进挂载点：`CSIDriver.spec.tokenRequests` 申请的服务账号令牌写在 `volume_context` 里，kubelet 每取一次就写一份新的，而令牌会过期。`requiresRepublish` 就是为这类驱动准备的。

该字段在 `CSIDriver` 上默认 false（`SetDefaults_CSIDriver` 里显式赋值），CSI 插件把它翻译成 `RequiresRemount`：

```go {linenos=inline}
// pkg/volume/csi/csi_plugin.go
func (p *csiPlugin) RequiresRemount(spec *volume.Spec) bool {
	if p.csiDriverLister == nil {
		return false
	}
	driverName, err := GetCSIDriverName(spec)
	if err != nil {
		klog.V(5).Info(log("Failed to mark %q as republish required, err: %v", spec.Name(), err))
		return false
	}
	csiDriver, err := p.getCSIDriver(driverName)
	if err != nil {
		klog.V(5).Info(log("Failed to mark %q as republish required, err: %v", spec.Name(), err))
		return false
	}
	return *csiDriver.Spec.RequiresRepublish
}
```

1. 第 3–5 行在 `CSIDriver` informer 未就绪时返回 false，宁可少一次 republish 也不阻塞挂载。
2. 第 6–15 行按卷所属驱动取 `CSIDriver`，任何一步失败都返回 false。
3. 第 16 行直接返回字段值；这里是解引用，不判 nil 是因为 `SetDefaults_CSIDriver` 已经保证写入默认值。

### 5.2 标记与重放：一次 remount 的走查

标记动作发生在 desiredStateOfWorld 的填充过程里。populator 处理完一个 Pod 的卷之后，若这次处理成功且序号未变，就对该 Pod 调用 `MarkRemountRequired`。它的循环体只做三件事：遍历 `asw.attachedVolumes`，跳过这个 Pod 没挂载的卷；按卷用 `FindPluginBySpec` 找插件，找不到只记一条 `MarkRemountRequired failed to FindPluginBySpec for volume` 就继续；插件 `RequiresRemount` 为 true 时把 `podObj.remountRequired` 置 true 并写回 map。没有这个开关的驱动（比如 nfs）在这里什么都不做。

置位之后，ASW 的 `PodExistsInVolume` 会把它变成一个特定错误。这个函数先处理「挂载状态不确定」——那种情况连是否挂上都不知道，直接返回 `false`，不进入重放；再检查 `podObj.remountRequired`，为 true 时返回 `remountRequiredError`，同时把 `volMounted` 报成 true，因为卷确实挂着，只是需要再执行一次 `SetUp`。reconciler 里 `!volMounted || cache.IsRemountRequiredError(err)` 这个分支因此被命中，随后 `mountAttachedVolumes` 以 `isRemount=true` 调 `MountVolume`，经 `GenerateMountVolumeFunc` 传成 `MounterArgs.IsRemount`，一直传到 `csi_mounter.SetUpAt`，最终是一次新的 `NodePublishVolume`。

一轮完整的重放可以按字段走一遍：

| 步骤 | 谁 | 读/写什么 | 结果 |
| --- | --- | --- | --- |
| 1 | pod worker | 按 `SyncFrequency` 重新同步 `pg-0` | 触发 `WaitForAttachAndMount` |
| 2 | volume manager | 调 `ReprocessPod`，populator 重新处理该 Pod | 卷重新进入处理流程 |
| 3 | populator | `RequiresRemount` 返回 true，调 `MarkRemountRequired` | ASW 里 `remountRequired=true` |
| 4 | reconciler | `PodExistsInVolume` 返回 `remountRequiredError` | 走 remount 分支 |
| 5 | operation executor | `MountVolume(..., isRemount=true)` | `mounterArgs.IsRemount=true` |
| 6 | csi_mounter | `SetUpAt` 调 `NodePublishVolume` | 挂载点内容被刷新 |

第 1 步的周期值得单独说明：`pod worker` 是 kubelet 为每个 Pod 单独起的同步协程，循环执行 `SyncPod`；它在每次同步结束时按 `resyncInterval` 重新入队，这个值取自 kubelet 的 `--sync-frequency`，默认 1 分钟，并带 0.5 的抖动。`requiresRepublish` 的驱动因此平均每分钟收到一次 `NodePublishVolume`，而不是更密的节奏；需要更密的刷新就得同时调小 `--sync-frequency`，代价是所有 Pod 的同步都变密。

`csi_mounter.SetUpAt` 在 remount 时有一处专门的保护：`NodePublishVolume` 返回错误时不删除挂载目录。

```go {linenos=inline}
// pkg/volume/csi/csi_mounter.go
	if csiRPCError != nil {
		// If operation finished with error then we can remove the mount directory.
		// Skip on remount (e.g. CSIDriver.spec.requiresRepublish=true): the volume
		// was already published and the pod is observing the existing bind mount,
		// so removing the mount dir here would leave the pod with stale contents
		// that a subsequent successful republish cannot repair (#121271).
		if volumetypes.IsOperationFinishedError(csiRPCError) && !mounterArgs.ReconstructedVolume && !mounterArgs.IsRemount {
			if removeMountDirErr := removeMountDir(c.plugin, dir); removeMountDirErr != nil {
				klog.Error(log("mounter.SetupAt failed to remove mount dir after a NodePublish() error [%s]: %v", dir, removeMountDirErr))
			}
		}
		return csiRPCError
	}
```

1. 第 8 行的条件多了 `!mounterArgs.IsRemount`：首次挂载失败时清掉半成品目录是对的，重放失败时清目录会让容器看到空目录，而后续成功的重放也补不回来——容器已经绑定了那个路径。
2. 第 3–7 行的注释记录了这条规则对应的上游问题（#121271），重放与首次挂载在同一段代码里走不同分支，是这个问题修复后的结果。

## 六、小结

卷挂上之后，kubelet 与驱动之间的往来并没有停：

1. 容量统计每分钟一次，`fsResourceAnalyzer` 为每个 Pod 起一个协程，`metricsCsi` 在确认能力后调 `NodeGetVolumeStats`，结果同时供给 summary API 和六个 `kubelet_volume_stats_*` 指标。
2. 卷健康由 `CSIVolumeHealth` 这个 alpha gate 控制，`volumehealth` manager 按同一周期探测，单卷结果写进 Pod 的 `volumeStatuses`，后端结果写进 `CSINode`，探测失败时保留上一次的结论。
3. 卷数上限在注册时由 `NodeGetInfo` 写进 `CSINode.allocatable.count`，之后的刷新要么依赖 `nodeAllocatableUpdatePeriodSeconds`，要么由一次 `ResourceExhausted` 触发，调度器的 `NodeVolumeLimits` 只读这个字段。
4. 节点失联后，AD 控制器要等到「超时 6 分钟、节点不健康、卷仍被报为已挂载」三条同时成立才强制 detach，`node.kubernetes.io/out-of-service` 污点跳过这段等待，PodGC 负责清掉卡住的 Pod。
5. `requiresRepublish` 让 kubelet 每次 Pod 同步都重放一次 `NodePublishVolume`，周期实际由 `--sync-frequency` 决定。

这五条链路处理的是「不变」：容量、健康、数量、挂载都维持现状。当用户或控制器开始改变卷本身，交接就换了一套对象。[下一篇](/posts/csi-10-expansion/)从一次 `kubectl patch` 开始，把 `data-pg-0` 从 5Gi 扩到 10Gi，看 apiserver 的准入、external-resizer 的 `ControllerExpandVolume` 与 kubelet 的 `NodeExpandVolume` 怎样靠 `allocatedResourceStatuses` 排队。