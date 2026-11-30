---
title: 'csi 02 驱动注册：kubelet 怎么发现一个节点上的驱动'
date: 2026-11-29T00:20:00+08:00
draft: false
tags: ["kubernetes", "csi", "存储", "kubelet", "node-driver-registrar", "CSINode"]
categories: ["存储"]
series: ["csi"]
author: "LinPr"
description: "驱动 Pod 启动后，node-driver-registrar 在 plugins_registry 目录放一个 socket，kubelet 的 pluginwatcher 看到它，经 reconciler 与 operationexecutor 走到 CSI 的 RegistrationHandler，调用 NodeGetInfo 后把结果写进 CSINode 和 Node。本篇按源码拆这条链，并说明驱动、registrar、kubelet 各自重启时会发生什么。"
---

> 先看时序：图中 1–13 是注册的完整顺序，蓝色是 kubelet 进程内的四个模块，紫色和绿色是跨进程的调用。

{{< figure src="/images/posts/csi/02-registration-seq.svg" link="/images/posts/csi/02-registration-seq.svg" caption="驱动注册时序：registrar 放下 socket 到 CSINode 写好（点击查看大图）" >}}

[上一篇](/posts/csi-01-spec-and-shape/)说明了 CSI 规范只定义 RPC，把 RPC 接到 Kubernetes 上的是 sidecar。node 端最小的 sidecar 是 node-driver-registrar，它只做一件事：告诉 kubelet「这个节点上有一个驱动，socket 在这里」。

没有这一步，后面的挂载全都无从谈起。kubelet 只认可它自己发现并注册过的驱动，遇到不认识的驱动名会直接报错：

```text {linenos=inline}
$ kubectl -n demo describe pod pg-0
Events:
  Warning  FailedMount  kubelet  MountVolume.SetUp failed for volume "pvc-7c1e2b3a-..." :
           rpc error: code = Unknown desc = driver name hostpath.csi.k8s.io not found in the list of registered CSI drivers
```

这条消息只在节点上驱动没注册成功时出现。反过来看注册成功后的状态，是三处写入：

```yaml {linenos=inline}
$ kubectl get csinode node-1 -o yaml
spec:
  drivers:
  - name: hostpath.csi.k8s.io
    nodeID: node-1
    topologyKeys:
    - topology.hostpath.csi/node
$ kubectl get node node-1 -o jsonpath='{.metadata.labels}' | tr ',' '\n' | grep hostpath
"topology.hostpath.csi/node":"node-1"
$ kubectl get node node-1 -o jsonpath='{.metadata.annotations.csi\.volume\.kubernetes\.io/nodeid}'
{"hostpath.csi.k8s.io":"node-1"}
```

本文基于 Kubernetes master 提交 `ce9710e5`（1.38 开发周期），node-driver-registrar 取 `8288101a`，驱动取 csi-driver-host-path 与 csi-driver-nfs 的 master。

## 一、registrar 启动后做什么

上一节最后那段输出里有三个值：`nodeID`、`topologyKeys`、节点 label。它们的来源都是驱动对 `NodeGetInfo` 的回答，而问出这个回答的是 kubelet，不是 registrar。本节先看 registrar 自己做了什么。

### 1.1 从 GetPluginInfo 到监听 socket

registrar 启动时先连驱动、问名字，然后把 socket 建在登记目录里：

```go {linenos=inline}
// node-driver-registrar/cmd/csi-node-driver-registrar/main.go
func main() {
	// ...
	logger.V(1).Info("Attempting to open a gRPC connection", "csiAddress", *csiAddress)
	ctx := klog.NewContext(context.Background(), logger)
	csiConn, err := connection.ConnectWithoutMetrics(ctx, *csiAddress)
	if err != nil {
		logger.Error(err, "Error connecting to CSI driver")
		klog.FlushAndExit(klog.ExitFlushTimeout, 1)
	}

	logger.V(1).Info("Calling CSI driver to discover driver name")
	getNameCtx, cancel := context.WithTimeout(ctx, *operationTimeout)
	defer cancel()

	csiDriverName, err := csirpc.GetDriverName(getNameCtx, csiConn)
	if err != nil {
		logger.Error(err, "Error retreiving CSI driver name")
		klog.FlushAndExit(klog.ExitFlushTimeout, 1)
	}
	logger.V(2).Info("CSI driver name", "csiDriverName", csiDriverName)
	defer closeGrpcConnection(logger, *csiAddress, csiConn)

	// Run forever
	nodeRegister(ctx, csiDriverName, addr)
}
```

这段代码里有四处值得注意：

1. 第 6 行 `ConnectWithoutMetrics` 用 `WithBlock` 连接 unix socket，驱动还没起来时它会一直重试并打日志 `Still connecting`，不会立刻失败。
2. 第 16 行 `GetDriverName` 走的是 csi-lib-utils 的封装，内部调用 `Identity.GetPluginInfo`，名字为空就报错。
3. 第 17–20 行：拿不到名字直接 `FlushAndExit(..., 1)`，容器退出后由 kubelet 重启。这保证了 registrar 不会拿一个空名字去建 socket。
4. 第 22 行连接用完后关闭，第 25 行进入 `nodeRegister` 并永不返回。

`nodeRegister` 做的事是建登记 socket 并对外提供 kubelet 要调的两个 RPC：

```go {linenos=inline}
// node-driver-registrar/cmd/csi-node-driver-registrar/node_register.go
func nodeRegister(ctx context.Context, csiDriverName, httpEndpoint string) {
	// When kubeletRegistrationPath is specified then driver-registrar ONLY acts
	// as gRPC server which replies to registration requests initiated by kubelet's
	// plugins watcher infrastructure. Node labeling is done by kubelet's csi code.
	logger := klog.FromContext(ctx)
	registrar := newRegistrationServer(csiDriverName, *kubeletRegistrationPath, supportedVersions)
	socketPath := buildSocketPath(csiDriverName)
	if err := util.CleanupSocketFile(socketPath); err != nil {
		logger.Error(err, "")
		klog.FlushAndExit(klog.ExitFlushTimeout, 1)
	}
	// ...
	logger.Info("Starting Registration Server", "socketPath", socketPath)
	lis, err := net.Listen("unix", socketPath)
	if err != nil {
		logger.Error(err, "Failed to listen on socket", "socketPath", socketPath)
		klog.FlushAndExit(klog.ExitFlushTimeout, 1)
	}
	// ...
	grpcServer := grpc.NewServer(opts...)

	// Registers kubelet plugin watcher api.
	registerapi.RegisterRegistrationServer(grpcServer, registrar)

	go httpServer(ctx, socketPath, httpEndpoint, csiDriverName)
	go removeRegSocket(logger, csiDriverName)
	// Starts service
	if err := grpcServer.Serve(lis); err != nil {
		logger.Error(err, "Registration Server stopped serving")
		klog.FlushAndExit(klog.ExitFlushTimeout, 1)
	}

	// If gRPC server is gracefully shutdown, cleanup and exit
	os.Exit(0)
}

func buildSocketPath(csiDriverName string) string {
	return fmt.Sprintf("%s/%s-reg.sock", *pluginRegistrationPath, csiDriverName)
}
```

这段代码建立了三个关系：

1. 第 7 行构造的 `registrar` 持有两个值：驱动名，和 `--kubelet-registration-path` 指定的宿主机 socket 路径。后者是 kubelet 真正要连的地方，与登记 socket 不是同一个。
2. 第 8 行算出登记 socket 路径，`--plugin-registration-path` 默认 `/registration`，容器里这个路径挂载到宿主机的 `/var/lib/kubelet/plugins_registry`，所以最终是 `/var/lib/kubelet/plugins_registry/hostpath.csi.k8s.io-reg.sock`。
3. 第 24 行把 Registration service 注册到 gRPC server 上。kubelet 通过这个 socket 调 `GetInfo`，拿到的是第 7 行构造时的 `kubeletRegistrationPath`，而非登记 socket 本身。

**文件名由驱动名拼成，拿不到名字就建不出登记 socket；而 kubelet 认这个驱动，靠的是 socket 上 `GetInfo` 返回的 `Name`，两处都得是这个值**，所以 `GetDriverName` 失败必须让容器退出。

### 1.2 GetInfo 与 NotifyRegistrationStatus

登记 socket 上只有两个 RPC，都定义在 `k8s.io/kubelet/pkg/apis/pluginregistration/v1` 里：

```go {linenos=inline}
// node-driver-registrar/cmd/csi-node-driver-registrar/main.go
// GetInfo is the RPC invoked by plugin watcher
func (e registrationServer) GetInfo(ctx context.Context, req *registerapi.InfoRequest) (*registerapi.PluginInfo, error) {
	logger := klog.FromContext(ctx)
	logger.V(4).Info("Received GetInfo call", "request", req)

	return &registerapi.PluginInfo{
		Type:              registerapi.CSIPlugin,
		Name:              e.driverName,
		Endpoint:          e.endpoint,
		SupportedVersions: e.version,
	}, nil
}

func (e registrationServer) NotifyRegistrationStatus(ctx context.Context, status *registerapi.RegistrationStatus) (*registerapi.RegistrationStatusResponse, error) {
	logger := klog.FromContext(ctx)
	logger.Info("Received NotifyRegistrationStatus call", "status", status)
	if !status.PluginRegistered {
		logger.Error(errors.New(status.Error), "Registration process failed with error, restarting registration container")
		os.Exit(1)
	}

	return &registerapi.RegistrationStatusResponse{}, nil
}
```

两个 RPC 的语义正好相反：

1. `GetInfo` 是被动应答，第 7–12 行返回四个字段。`Type: CSIPlugin` 让 kubelet 把请求路由到 CSI 的 handler；`Endpoint` 是宿主机上的驱动 socket；`SupportedVersions` 固定为 `["1.0.0"]`。
2. `NotifyRegistrationStatus` 是 kubelet 的回执。第 18–21 行：`PluginRegistered` 为 `false` 时直接 `os.Exit(1)`。

`NotifyRegistrationStatus` 的处理方式决定了一条排障经验：**注册失败时容器会重启，日志会从头再打一遍**。所以在 registrar 日志里看到 `Starting Registration Server` 出现多次，说明注册在某一步反复失败，失败原因在它前面的 `Registration process failed with error` 那行。

`SupportedVersions` 固定 `1.0.0` 与 CSI 规范的版本号无关，它是 pluginregistration API 自己的版本，目前只有这一个取值。

## 二、kubelet 侧的发现链条

上一节讲完了驱动这一侧。kubelet 怎么发现那个 socket，是四层结构依次接手：pluginwatcher 监听目录，desiredStateOfWorld 记下待注册项，reconciler 每秒比对，operationexecutor 执行并去重。

### 2.1 pluginwatcher：目录里出现了新文件

kubelet 启动时创建一个 pluginManager，监控目录由 `getPluginsRegistrationDir` 决定，也就是 `<root-dir>/plugins_registry`。watcher 用 fsnotify 监听这个目录，收到 Create 事件后过滤：

```go {linenos=inline}
// pkg/kubelet/pluginmanager/pluginwatcher/plugin_watcher.go
func (w *Watcher) handleCreateEvent(ctx context.Context, event fsnotify.Event) error {
	logger := klog.FromContext(ctx)
	logger.V(6).Info("Handling create event", "event", event)

	fi, err := getStat(event)
	if err != nil {
		return fmt.Errorf("stat file %s failed: %v", event.Name, err)
	}

	if strings.HasPrefix(fi.Name(), ".") {
		logger.V(5).Info("Ignoring file (starts with '.')", "path", fi.Name())
		return nil
	}

	if !fi.IsDir() {
		isSocket, err := util.IsUnixDomainSocket(util.NormalizePath(event.Name))
		if err != nil {
			return fmt.Errorf("failed to determine if file: %s is a unix domain socket: %v", event.Name, err)
		}
		if !isSocket {
			logger.V(5).Info("Ignoring non socket file", "path", fi.Name())
			return nil
		}

		return w.handlePluginRegistration(ctx, event.Name)
	}

	return w.traversePluginDir(ctx, event.Name)
}
```

过滤规则只有三条：

1. 第 11–14 行忽略以 `.` 开头的文件，不看内容。目录里想放辅助文件又不想被注册，加个点号前缀即可。
2. 第 16–27 行：普通文件不是 unix domain socket 就忽略，是 socket 才交给 `handlePluginRegistration`。这段判断解释了为什么 registrar 必须 `net.Listen("unix", ...)`，建一个普通文件不会被识别。
3. 第 29 行：目录则递归遍历。kubelet 启动时目录里可能已经有 socket，这条路径让它们不必等到变化才被看到。

`handlePluginRegistration` 最终调到 `dsw.AddOrUpdatePlugin`，把 socket 路径记进 desiredStateOfWorld，同时生成一个新的 UUID：

```go {linenos=inline}
// pkg/kubelet/pluginmanager/cache/desired_state_of_world.go
func (dsw *desiredStateOfWorld) AddOrUpdatePlugin(ctx context.Context, socketPath string) error {
	dsw.Lock()
	defer dsw.Unlock()

	logger := klog.FromContext(ctx)

	if socketPath == "" {
		return fmt.Errorf("socket path is empty")
	}
	if _, ok := dsw.socketFileToInfo[socketPath]; ok {
		logger.V(2).Info("Plugin exists in desired state cache, timestamp will be updated", "path", socketPath)
	}

	// Update the PluginInfo object.
	// Note that we only update the timestamp and UUID in the desired state of world, not the actual state of world
	// because in the reconciler, we need to check if the plugin in the actual state of world is the same
	// version as the plugin in the desired state of world
	dsw.socketFileToInfo[socketPath] = PluginInfo{
		SocketPath: socketPath,
		Timestamp:  time.Now(),
		UUID:       uuid.NewUUID(),
	}
	return nil
}
```

关键在第 19–23 行：每次收到事件都覆盖写一条新记录，**UUID 每次都换**。注释说明了原因：reconciler 靠 UUID 判断 `actualStateOfWorld`（下文 ASW，记录已经注册成功的驱动）里那条，和 `desiredStateOfWorld`（下文 DSW，记录该注册的驱动）里这条是不是同一份。

同一条 socket 路径被重复上报是常态：registrar 重启会重新 `listen`，kubelet 重启会重新遍历目录，两者都会让 DSW 收到同一路径的新事件。UUID 变化会让 reconciler 先注销再注册（2.2 节），所以重复上报的代价是多一次注册，不是多条 CSINode 记录。

### 2.2 reconciler 与 operationexecutor：一次注册怎么落地

DSW 只是个记录。真正比对和调用发生在 reconciler，它每秒跑一次：

```go {linenos=inline}
// pkg/kubelet/pluginmanager/reconciler/reconciler.go
func (rc *reconciler) reconcile(ctx context.Context) {
	logger := klog.FromContext(ctx)
	// Unregisterations are triggered before registrations

	// Ensure plugins that should be unregistered are unregistered.
	for _, registeredPlugin := range rc.actualStateOfWorld.GetRegisteredPlugins() {
		unregisterPlugin := false
		if !rc.desiredStateOfWorld.PluginExists(registeredPlugin.SocketPath) {
			unregisterPlugin = true
		} else {
			// We also need to unregister the plugins that exist in both actual state of world
			// and desired state of world cache, but the timestamps don't match.
			// ...
			for _, dswPlugin := range rc.desiredStateOfWorld.GetPluginsToRegister() {
				if dswPlugin.SocketPath == registeredPlugin.SocketPath && dswPlugin.UUID != registeredPlugin.UUID {
					logger.V(5).Info("An updated version of plugin has been found, unregistering the plugin first before reregistering", "plugin", registeredPlugin)
					unregisterPlugin = true
					break
				}
			}
		}

		if unregisterPlugin {
			logger.V(5).Info("Starting operationExecutor.UnregisterPlugin", "plugin", registeredPlugin)
			err := rc.operationExecutor.UnregisterPlugin(ctx, registeredPlugin, rc.actualStateOfWorld)
			// ...
		}
	}

	// Ensure plugins that should be registered are registered
	for _, pluginToRegister := range rc.desiredStateOfWorld.GetPluginsToRegister() {
		if !rc.actualStateOfWorld.PluginExistsWithCorrectUUID(pluginToRegister) {
			logger.V(5).Info("Starting operationExecutor.RegisterPlugin", "plugin", pluginToRegister)
			err := rc.operationExecutor.RegisterPlugin(ctx, pluginToRegister.SocketPath, pluginToRegister.UUID, rc.getHandlers(), rc.actualStateOfWorld)
			// ...
		}
	}
}
```

这一轮循环分成两段，顺序不能换：

1. 第 7–22 行先处理注销。条件有两种：DSW 里没有这个 socket（文件被删了），或者 DSW 里有同一个路径但 UUID 不同（同一个路径被重新上报）。第二种对应 registrar 重启：新进程重新 `listen`，DSW 拿到新 UUID，旧注册先被拆掉。
2. 第 31–38 行再处理注册，条件是 `PluginExistsWithCorrectUUID` 为 `false`，即 ASW 里没有这份 UUID 的记录。
3. 两段都用 `operationExecutor` 执行。它内部是 `goroutinemap`，同一 socket 上同时在跑的操作只会有一个。

`goroutinemap` 的另一个作用是失败退避。`RegisterPlugin` 失败后，下一次尝试要等一段指数增长的时间：`initialDurationBeforeRetry` 是 500ms，每次翻倍，上限 `maxDurationBeforeRetry` 是 2 分 2 秒。所以驱动配错时，日志里注册失败的间隔会越来越长，从每秒一次变成几分钟一次。看到这个模式就知道是注册在失败重试，而不是 kubelet 没发现 socket。

### 2.3 operationexecutor 调用两端

reconciler 只负责决策。真正连着 registrar 和 CSI handler 的是 operationexecutor 里生成的函数：

```go {linenos=inline}
// pkg/kubelet/pluginmanager/operationexecutor/operation_generator.go
	registerPluginFunc := func() error {
		logger := klog.FromContext(ctx)

		client, conn, err := dial(ctx, socketPath, dialTimeoutDuration)
		if err != nil {
			return fmt.Errorf("RegisterPlugin error -- dial failed at socket %s, err: %v", socketPath, err)
		}
		defer conn.Close()

		// Create separate context from parent context
		ctxWithTimeout, cancel := context.WithTimeout(ctx, time.Second)
		defer cancel()

		infoResp, err := client.GetInfo(ctxWithTimeout, &registerapi.InfoRequest{})
		if err != nil {
			return fmt.Errorf("RegisterPlugin error -- failed to get plugin info using RPC GetInfo at socket %s, err: %v", socketPath, err)
		}

		handler, ok := pluginHandlers[infoResp.Type]
		if !ok {
			// ...
			return fmt.Errorf("RegisterPlugin error -- no handler registered for plugin type: %s at socket %s", infoResp.Type, socketPath)
		}

		if infoResp.Endpoint == "" {
			infoResp.Endpoint = socketPath
		}
		if err := handler.ValidatePlugin(ctx, infoResp.Name, infoResp.Endpoint, infoResp.SupportedVersions); err != nil {
			// ...
			return fmt.Errorf("RegisterPlugin error -- pluginHandler.ValidatePluginFunc failed")
		}
		// We add the plugin to the actual state of world cache before calling a plugin consumer's Register handle
		// so that if we receive a delete event during Register Plugin, we can process it as a DeRegister call.
		err = actualStateOfWorldUpdater.AddPlugin(ctx, cache.PluginInfo{
			SocketPath: socketPath,
			UUID:       pluginUUID,
			Handler:    handler,
			Name:       infoResp.Name,
			Endpoint:   infoResp.Endpoint,
		})
		if err != nil {
			logger.Error(err, "RegisterPlugin error -- failed to add plugin", "path", socketPath)
		}
		if err := handler.RegisterPlugin(ctx, infoResp.Name, infoResp.Endpoint, infoResp.SupportedVersions, nil); err != nil {
			actualStateOfWorldUpdater.RemovePlugin(socketPath)
			return og.notifyPlugin(ctx, client, false, fmt.Sprintf("RegisterPlugin error -- plugin registration failed with err: %v", err))
		}

		// Notify is called after register to guarantee that even if notify throws an error Register will always be called after validate
		if err := og.notifyPlugin(ctx, client, true, ""); err != nil {
			actualStateOfWorldUpdater.RemovePlugin(socketPath)
			handler.DeRegisterPlugin(ctx, infoResp.Name, infoResp.Endpoint)
			return fmt.Errorf("RegisterPlugin error -- failed to send registration status at socket %s, err: %v", socketPath, err)
		}
		return nil
	}
```

九个步骤，每一步失败都有不同的后果：

1. 第 5–8 行拨号，超时 `dialTimeoutDuration` 是 10 秒。socket 还在但进程死了会在这里失败。
2. 第 12–15 行给 `GetInfo` 单独设 1 秒超时。这个超时很短，因为 registrar 只是返回内存里的值，不需要访问驱动。
3. 第 20–24 行按 `infoResp.Type` 查 handler。kubelet 注册过的 handler 只有键 `CSIPlugin` 一项（`kubelet.go:2010` 的 `AddHandler`），类型不匹配说明对端不是 CSI registrar。
4. 第 26–28 行：`Endpoint` 为空时用登记 socket 本身顶上，保证后面 handler 至少有一个可连的地址。
5. 第 29–32 行 `ValidatePlugin` 只校验版本，不碰驱动。
6. 第 35–44 行先写 ASW 再调 handler。注释说明了顺序的理由：注册过程中如果收到删除事件，ASW 里已经有记录，删除才能被处理成一次注销而不是被忽略。
7. 第 45–48 行调 `handler.RegisterPlugin`，这一步才真正连驱动。失败时把刚写进 ASW 的记录删掉再返回错误。
8. 第 50–55 行回执 `NotifyRegistrationStatus(true)`。失败的话不仅回滚 ASW，还要调 `DeRegisterPlugin` 把 handler 那边的状态也拆掉。
9. 第 56 行全部成功才返回 `nil`，goroutinemap 清掉这个 socket 的重试计数。

**第 6 步与第 7 步之间的顺序是整个注册流程唯一需要的状态机**：ASW 先有记录，handler 后完成注册，中间任何一步失败都要回滚已做的部分。

## 三、CSI handler：ValidatePlugin 与 RegisterPlugin

上一节的第 5、7 步调的都是 `pkg/volume/csi` 里的 `RegistrationHandler`。本节看这两步具体做了什么，以及为什么 `NodeGetInfo` 在这里被调用。

### 3.1 ValidatePlugin 只查版本

`ValidatePlugin` 比名字听起来简单，它不连驱动：

```go {linenos=inline}
// pkg/volume/csi/csi_plugin.go
func (h *RegistrationHandler) ValidatePlugin(ctx context.Context, pluginName string, endpoint string, versions []string) error {
	klog.Info(log("Trying to validate a new CSI Driver with name: %s endpoint: %s versions: %s",
		pluginName, endpoint, strings.Join(versions, ",")))

	_, err := h.validateVersions("ValidatePlugin", pluginName, endpoint, versions)
	if err != nil {
		return fmt.Errorf("validation failed for CSI Driver %s at endpoint %s: %v", pluginName, endpoint, err)
	}

	return err
}
```

校验逻辑都在 `validateVersions` 里，规则有四条：

1. 版本列表为空直接失败，错误文本是 `Plugin returned an empty list for supported versions`。
2. 用 `utilversion.HighestSupportedVersion` 取最高版本。0.x 的 pluginregistration 版本从 Kubernetes 1.17 起不再支持，2.x 及以上被忽略。
3. 同名驱动已注册时，新驱动的版本必须严格更高，否则报 `Another driver with the same name is already registered with a higher supported version`。
4. 通过后返回最高版本，`RegisterPlugin` 会把它记在 `Driver` 结构里。

第 3 条是这一层最实用的约束：同一个驱动名在一台节点上不能有两个版本共存，滚动升级时旧 Pod 必须先退出。

### 3.2 RegisterPlugin 连驱动取 NodeGetInfo

`RegisterPlugin` 是注册流程里唯一会连驱动的一步：

```go {linenos=inline}
// pkg/volume/csi/csi_plugin.go
func (h *RegistrationHandler) RegisterPlugin(ctx context.Context, pluginName string, endpoint string, versions []string, pluginClientTimeout *time.Duration) error {
	klog.Info(log("Register new plugin with name: %s at endpoint: %s", pluginName, endpoint))

	highestSupportedVersion, err := h.validateVersions("RegisterPlugin", pluginName, endpoint, versions)
	if err != nil {
		return err
	}

	var timeout time.Duration
	if pluginClientTimeout == nil {
		timeout = csiTimeout
	} else {
		timeout = *pluginClientTimeout
	}

	newCtx, cancel := context.WithTimeout(ctx, timeout)
	defer cancel()

	if pluginName == "" {
		return errors.New("driver name is empty")
	}
	unlock := lockDriver(pluginName)
	defer unlock()
	csi := newCsiDriverClientForEndpoint(csiDriverName(pluginName), endpoint)

	// Choose the flow before storing the driver, so that node info updates see the right flow.
	nodeInfoFromController, err := h.nodeInfoFromController(newCtx, csi, pluginName)
	if err != nil {
		// ...
		return err
	}

	// Storing endpoint of newly registered CSI driver into the map, where CSI driver name will be the key
	// all other CSI components will be able to get the actual socket of CSI drivers by its name.
	driver := Driver{
		endpoint:                endpoint,
		highestSupportedVersion: highestSupportedVersion,
		nodeInfoFromController:  nodeInfoFromController,
	}
	csiDrivers.Set(pluginName, driver)

	err = h.installDriver(newCtx, csi, pluginName, nodeInfoFromController)
	if err != nil {
		// ...
		return err
	}

	if csiNodeUpdaterVar != nil {
		csiNodeUpdaterVar.syncDriverUpdater(pluginName)
	}

	return nil
}

// installDriver gets the node information of a newly registered CSI driver and records it in
// the cluster.
func (h *RegistrationHandler) installDriver(ctx context.Context, csi *csiDriverClient, pluginName string, nodeInfoFromController bool) error {
	driverNodeID, maxVolumePerNode, accessibleTopology, err := csi.NodeGetInfo(ctx, nodeInfoFromController)
	if err != nil {
		return fmt.Errorf("NodeGetInfo failed: %w", err)
	}
	// ...
	return nim.InstallCSIDriver(pluginName, driverNodeID, maxVolumePerNode, accessibleTopology)
}
```

这段代码的顺序是有讲究的：

1. 第 5 行重新校验一次版本。`ValidatePlugin` 和 `RegisterPlugin` 之间可能有另一个驱动抢先注册，这次校验是防这个竞态。
2. 第 23 行加驱动级锁 `lockDriver`，同一个驱动名的注册和注销串行执行。锁在第 24 行释放，覆盖整段注册。
3. 第 25 行 `newCsiDriverClientForEndpoint` 用 `endpoint` 建连。注意这里用的是 registrar 报告的宿主机路径，不是登记 socket。
4. 第 28 行先确定走哪条 flow，再写 `csiDrivers`。顺序的理由在注释里：后续的 node info 更新要看到正确的 flow。
5. 第 36–41 行把驱动记进全局 map。从这一刻起，kubelet 的 mounter、attacher、metrics 都能按名字找到这个驱动的 socket。
6. 第 43 行才调 `installDriver`，它在第 59 行调用 `NodeGetInfo`。失败时第 44–47 行省略的错误分支会调 `unregisterDriver`，把第 41 行写进去的记录删掉。
7. 第 49–51 行通知 `csiNodeUpdater`。它在插件初始化时创建（gate `MutableCSINodeAllocatableCount`，1.36 起 GA 并锁定），`syncDriverUpdater` 只为「不是 `nodeInfoFromController` flow、且 CSIDriver 写了 `nodeAllocatableUpdatePeriodSeconds`」的驱动启动周期刷新 `allocatable.count` 的协程。

`NodeGetInfo` 的返回值被直接送进 `nim.InstallCSIDriver`（第 64 行），`nim` 是 nodeinfomanager，下一节的主角。

第 28 行的 `nodeInfoFromController` 是 1.38 新增的 alpha 路径，默认不开。三个条件全部成立时才走这条 flow：

1. gate `CSIControllerGetNodeInfo` 打开（Alpha，默认关，KEP 6011）。
2. 驱动声明了 node 能力 `NODE_INFO_FROM_CONTROLLER`。
3. `attachRequired` 不为 `false` —— 这条路径的服务对象是 external-attacher，不需要 attach 的驱动用不上。

走这条 flow 时拓扑和卷数上限来自 controller 端的 `ControllerGetNodeInfo`，node 端只提供 nodeID，`installDriver` 调的是 `nim.InstallCSIDriverRegistration`。

### 3.3 nodeinfomanager 写 CSINode 与 Node

`InstallCSIDriver` 一次调用写两个对象：

```go {linenos=inline}
// pkg/volume/csi/nodeinfomanager/nodeinfomanager.go
func (nim *nodeInfoManager) InstallCSIDriver(driverName string, driverNodeID string, maxAttachLimit int64, topology map[string]string) error {
	if driverNodeID == "" {
		return fmt.Errorf("error adding CSI driver node info: driverNodeID must not be empty")
	}

	nodeUpdateFuncs := []nodeUpdateFunc{
		updateNodeIDInNode(driverName, driverNodeID),
		updateTopologyLabels(topology),
	}

	err := nim.updateNode(nodeUpdateFuncs...)
	if err != nil {
		return fmt.Errorf("error updating Node object with CSI driver node info: %v", err)
	}

	err = nim.updateCSINode(driverName, driverNodeID, maxAttachLimit, topology, true /* registering */)
	if err != nil {
		return fmt.Errorf("error updating CSINode object with CSI driver node info: %v", err)
	}

	return nil
}
```

三个动作对应开篇看到的三处写入：

1. 第 3–5 行要求 nodeID 非空。驱动返回空 nodeID 时整个注册失败，因为后续 attach 和拓扑都依赖这个值。
2. 第 7–10 行构造两个 Node 更新函数：一个往 `csi.volume.kubernetes.io/nodeid` 注解里加一条 `{驱动名: nodeID}`，另一个把拓扑列表写成节点 label。
3. 第 12 行提交 Node 更新，失败就把整个注册判为失败。
4. 第 17 行再更新 CSINode，`registering` 为 `true` 表示添加而不是删除。

拓扑 label 的冲突会直接失败。`updateTopologyLabels` 发现某个 key 在节点上已有不同值时返回 `detected topology value collision`，因为一个节点不可能同时属于两个 zone。

CSINode 那一步的逻辑更细，它要保持幂等：

```go {linenos=inline}
// pkg/volume/csi/nodeinfomanager/nodeinfomanager.go
func (nim *nodeInfoManager) installDriverToCSINode(
	nodeInfo *storagev1.CSINode,
	driverName string,
	driverNodeID string,
	maxAttachLimit int64,
	topology map[string]string,
	nodeInfoModified bool) error {

	csiKubeClient := nim.volumeHost.GetKubeClient()
	// ...
	topologyKeys := sets.KeySet[string, string](topology)

	specModified := true
	// Clone driver list, omitting the driver that matches the given driverName
	newDriverSpecs := []storagev1.CSINodeDriver{}
	for _, driverInfoSpec := range nodeInfo.Spec.Drivers {
		if driverInfoSpec.Name == driverName {
			if driverInfoSpec.NodeID == driverNodeID &&
				sets.New[string](driverInfoSpec.TopologyKeys...).Equal(topologyKeys) &&
				keepAllocatableCount(driverInfoSpec, maxAttachLimit) {
				specModified = false
			}
		} else {
			// Omit driverInfoSpec matching given driverName
			newDriverSpecs = append(newDriverSpecs, driverInfoSpec)
		}
	}
	// ...
	if !specModified && !annotationModified && !nodeInfoModified {
		return nil
	}

	// Append new driver
	driverSpec := storagev1.CSINodeDriver{
		Name:         driverName,
		NodeID:       driverNodeID,
		TopologyKeys: sets.List[string](topologyKeys),
	}

	if maxAttachLimit > 0 {
		if maxAttachLimit > math.MaxInt32 {
			klog.Warningf("Exceeded max supported attach limit value, truncating it to %d", math.MaxInt32)
			maxAttachLimit = math.MaxInt32
		}
		m := int32(maxAttachLimit)
		driverSpec.Allocatable = &storagev1.VolumeNodeResources{Count: &m}
	} else if maxAttachLimit != 0 {
		klog.Errorf("Invalid attach limit value %d cannot be added to CSINode object for %q", maxAttachLimit, driverName)
	}

	newDriverSpecs = append(newDriverSpecs, driverSpec)
	nodeInfo.Spec.Drivers = newDriverSpecs

	_, err := csiKubeClient.StorageV1().CSINodes().Update(context.TODO(), nodeInfo, metav1.UpdateOptions{})
	return err
}
```

这段代码避免了每次 kubelet 重启都产生一次 CSINode 写入：

1. 第 17–28 行遍历现有条目。遇到同名驱动时不保留旧条目，只判断三个值是否都没变：`nodeID`、`topologyKeys` 集合、`allocatable.count`（由 `keepAllocatableCount` 比较）。
2. 第 30–32 行：三者都没变、也没有迁移注解变化、Node 对象也没变，直接返回，不调 `Update`。
3. 第 35–39 行构造新条目。`topologyKeys` 从拓扑 map 的键集合取，排序后写入，所以多次注册得到同样的顺序。
4. 第 41–50 行处理 `maxVolumesPerNode`：大于 0 时写进 `allocatable.count`，超过 int32 上限时截断；小于 0 时只打日志，不写入。hostpath 的 `--attach-limit` 默认 0，所以本例 CSINode 里没有 `allocatable` 字段。
5. 第 52–56 行用整个 `Drivers` 列表覆盖写，同名条目总在末尾 —— 这是唯一能改 CSINode 条目顺序的路径，实际影响很小。

### 3.4 两个驱动的注册差异

3.3 节的代码对任何驱动都一样，差异来自 `NodeGetInfo` 的返回值。两个例子在这一点上完全不同：

| 返回值 | hostpath（默认参数） | nfs | 影响 |
| --- | --- | --- | --- |
| `node_id` | `$(KUBE_NODE_NAME)` | `$(NODE_ID)` | 都等于节点名 |
| `max_volumes_per_node` | `0`（未设 `--maxvolumespernode` 和 `--attach-limit`） | `0` | CSINode 条目里都没有 `allocatable` |
| `accessible_topology` | `topology.hostpath.csi/node: node-1` | 不返回 | hostpath 有 topologyKeys 和节点 label，nfs 都没有 |

第三行决定了 00 篇提到的拓扑差异。hostpath 的 `--enable-topology` 默认 `true`，所以 `NodeGetInfo` 一定带拓扑；nfs 的 `NodeGetInfo` 只返回 `NodeId`，代码里没有拓扑字段。

结果是两份 CSINode 长得不同：

```yaml {linenos=inline}
# node-1 上装着 hostpath 时
spec:
  drivers:
  - name: hostpath.csi.k8s.io
    nodeID: node-1
    topologyKeys:
    - topology.hostpath.csi/node
---
# node-1 上装着 nfs 时
spec:
  drivers:
  - name: nfs.csi.k8s.io
    nodeID: node-1
```

nfs 不声明 `VOLUME_ACCESSIBILITY_CONSTRAINTS`，external-provisioner 的 `supportsTopology()` 为 `false`（判断在 `pkg/controller/topology.go:103`），整段拓扑检查都不执行，所以 nfs 的卷建在哪里都能挂。这是设计意图而不是缺陷：NFS 服务器对所有节点可达。

同一个 hostpath 驱动还有一套每节点部署的形态（`deploy/kubernetes-distributed`）：node 端是 DaemonSet，每个节点各注册一次，写入的 nodeID 和拓扑与本节点一致。它与 `kubernetes-latest` 的区别不在注册这一步，而在 CSIDriver 写了 `attachRequired: false`、`storageCapacity: true`，于是没有 VolumeAttachment，容量改由 `CSIStorageCapacity` 上报。本系列按单 Pod 注册在 node-1 讲。

## 四、重启与故障

前面三节是一条顺利的注册路径。本节看不顺利的三种情况和探针。

### 4.1 三种重启

`pg-0` 运行期间，注册相关的三个进程都可能重启，后果各不相同：

| 重启对象 | DSW 变化 | ASW 变化 | kubelet 的动作 | 对已挂载卷的影响 |
| --- | --- | --- | --- | --- |
| 驱动容器 | 无 | 无 | 不重新注册 | 已挂载的卷仍然可用；新的 RPC 仍按旧路径发起，多数情况能重新连上，连不上就失败一次 |
| registrar | 同一路径新 UUID | 旧 UUID 被移除 | 先注销再注册 | 已挂载的卷不受影响 |
| kubelet | DSW 清空后重新遍历目录 | ASW 清空 | 全部重新注册 | 启动后 `reconstruct` 现有卷，期间 Pod 短暂 `ContainerCreating` |

第一种情况最容易被忽略。registrar 只监视驱动 socket 是否可连，驱动进程重启后 socket 文件被重新创建、路径不变，registrar 的 `GetInfo` 仍然正常返回，kubelet 因此收不到任何信号。此时 `csiDrivers` 里的 endpoint 还是原路径，kubelet 调 `NodeStageVolume` 会重新连上去，多数情况下能恢复。

第二种情况对应 2.1 节的 UUID 机制。registrar 重启时 1.1 节代码第 9 行的 `CleanupSocketFile` 删掉旧 socket，再 `Listen` 建新的；fsnotify 收到的是 Remove 加 Create，DSW 里同一路径换成了新 UUID，reconciler 先调 `UnregisterPlugin` 再调 `RegisterPlugin`。

`UnregisterPlugin` 会调 `handler.DeRegisterPlugin`，它做两件事：

1. 从 `csiDrivers` 里删掉这个驱动，此后 mounter 找不到 socket。
2. 调 `nim.UninstallCSIDriver`，删掉 CSINode 里的条目和 Node 上的 nodeid 注解。

如果重注册失败，CSINode 条目会消失，调度器不再认为这个节点上有该驱动。这正是 13 篇里 `CSINode` 条目突然消失的常见原因。

第三种情况 kubelet 重启时，`traversePluginDir` 会为目录里已有 socket 合成 Create 事件，ASW 是空的，所以注册是全新的。已经挂载的卷不经过注册也能工作 —— kubelet 启动后从磁盘重建状态，卷的挂载信息记录在 `vol_data.json` 里（08 篇）。

### 4.2 一次失败的注册

4.1 节的表格讲的是进程重启，没有覆盖注册本身失败。本节用一个具体故障走一遍：在 nfs 的 DaemonSet 里把 `NODE_ID` 那段的 `fieldPath` 写错，驱动拿到的 nodeid 是空字符串，其余一切正常。

故障从驱动的 `NodeGetInfo` 开始，每一步的取值如下：

| 步 | 组件 | 输入 | 输出 / 副作用 |
| --- | --- | --- | --- |
| 1 | 驱动 | `NodeGetInfoRequest{}` | `NodeGetInfoResponse{NodeId: "", MaxVolumesPerNode: 0}` |
| 2 | `installDriver` | 上一步的响应 | 原样传给 `nim.InstallCSIDriver`（第 64 行） |
| 3 | nodeinfomanager | `driverNodeID` 为 `""` | 返回 `error adding CSI driver node info: driverNodeID must not be empty`，不写 Node、不写 CSINode |
| 4 | `RegistrationHandler` | 上一步的错误 | `RegisterPlugin` 返回错误，`csiDrivers` 里被写进去的条目由 `unregisterDriver` 删除 |
| 5 | operation exec | 注册失败 | `RemovePlugin(socketPath)` 回滚 ASW，`notifyPlugin(ctx, client, false, ...)` 通知 registrar |
| 6 | registrar | `PluginRegistered: false` | 打日志 `Registration process failed with error, restarting registration container`，`os.Exit(1)` |
| 7 | kubelet | 容器退出 | 按重启策略重建容器，新容器重新 `listen`，fsnotify 产生新 UUID |
| 8 | reconciler | 新 UUID，ASW 里没有 | 再调一次 `RegisterPlugin`，goroutinemap 记下这次失败并开始退避 |

八步之后的结果可以对着一一验证。CSINode 里没有这个驱动的条目，节点上没有 `topology.*` label，也没有 nodeid 注解 —— 三处写入都排在第 3 步之后，而第 3 步已经失败，所以一处都没发生。日志上有两处痕迹：kubelet 的 `RegisterPlugin error -- plugin registration failed with err: ... driverNodeID must not be empty`，registrar 的 `Registration process failed with error`；`kubectl get pod` 里则是不断增长的 `RESTARTS`。

**这个故障的表现是「Pod 反复重启但 CSINode 干净」**。原因是 nodeinfomanager 的两次写入都排在 nodeID 校验之后，失败的注册不会在 CSINode 里留下半条记录。

改回 `fieldPath: spec.nodeName` 之后，容器重启一次就注册成功。CSINode 的写入是幂等的（3.3 节），重试不会留下重复条目。

### 4.3 两个探针的分工

4.1 节的第一种情况说明 registrar 感知不到驱动重启，kubelet 也不会重新注册。补上这一点的是 livenessprobe，它直接探驱动：

```go {linenos=inline}
// livenessprobe/cmd/livenessprobe/main.go
func (h *healthProbe) checkProbe(w http.ResponseWriter, req *http.Request) {
	ctx, cancel := context.WithTimeout(req.Context(), *probeTimeout)
	logger := klog.FromContext(ctx)
	defer cancel()

	conn, err := connlib.Connect(ctx, *csiAddress, h.metricsManager, connlib.WithTimeout(*probeTimeout))
	if err != nil {
		w.WriteHeader(http.StatusInternalServerError)
		w.Write([]byte(err.Error()))
		logger.Error(err, "Failed to establish connection to CSI driver")
		return
	}
	defer conn.Close()

	logger.V(5).Info("Sending probe request to CSI driver", "driver", h.driverName)
	ready, err := rpc.Probe(ctx, conn)
	if err != nil {
		w.WriteHeader(http.StatusInternalServerError)
		w.Write([]byte(err.Error()))
		logger.Error(err, "Health check failed")
		return
	}

	if !ready {
		w.WriteHeader(http.StatusInternalServerError)
		w.Write([]byte("driver responded but is not ready"))
		logger.Error(nil, "Driver responded but is not ready")
		return
	}

	w.WriteHeader(http.StatusOK)
	w.Write([]byte(`ok`))
	logger.V(5).Info("Health check succeeded")
}
```

三种失败对应三种不同的 HTTP 状态和正文：

1. 第 7–13 行：连不上 socket，返回 500 加 dial 错误。驱动进程死了会走到这里。
2. 第 17–23 行：连上了但 `Probe` 报错，返回 500 加 gRPC 错误。
3. 第 25–30 行：`Probe` 成功但 `ready` 为 `false`，返回 500 加 `driver responded but is not ready`。

两个探针的职责不同：registrar 自己也起了一个 HTTP 服务（1.1 节代码第 26 行的 `httpServer`），它的 `/healthz` 检查登记 socket 能否应答 `GetInfo`；livenessprobe 的 `/healthz` 检查驱动能否应答 `Probe`。port 约定上有一个容易看错的地方：

1. hostpath 的 registrar 用 `--http-endpoint=:9809`，livenessprobe 用 `--health-port=9898`，监听 `0.0.0.0:9898`。
2. 同一份清单里，驱动容器也声明了 `containerPort: 9898`、名字是 `healthz`，并把这个端口的 `/healthz` 当作自己的 livenessProbe。
3. 驱动进程本身并不监听 9898 —— `hostpathplugin` 的 `main.go` 里没有任何 HTTP 服务，只起了 gRPC。9898 上的 `/healthz` 由同 Pod 的 livenessprobe 容器提供。

**两个容器的探针打的是同一个 HTTP 服务**，靠的是 Pod 内共享网络命名空间。这也是 livenessprobe 必须与驱动同 Pod 部署的原因：它既是驱动健康的唯一上报者，又替驱动接住 kubelet 的探针。nfs 的 `--http-endpoint=localhost:29653` 是同一机制，只是绑在 localhost 上。

livenessprobe 启动时也调 `GetDriverName`，拿不到就直接退出。这一点与 registrar 相同，区别是它连接时用 `WithTimeout(0)`，注释说明目的是「让探针永不在启动阶段崩溃」—— 驱动没起来时 http server 不启动，kubelet 的探针收到 connection refused，效果相同但不会让容器反复重启。

## 五、小结

本篇从 registrar 放下一个 socket 讲到 CSINode 写好，结论有六点：

1. registrar 只做两件事：问出驱动名，把 `<驱动名>-reg.sock` 建在 `plugins_registry` 里。它不写 CSINode，也不读拓扑。
2. kubelet 用 fsnotify 监听该目录，按「忽略点号开头、只认 unix socket、目录递归」三条规则筛选，把路径和每次新生成的 UUID 记进 DSW。
3. reconciler 每秒比对 DSW 与 ASW，先注销 UUID 变化的，再注册缺失的；operationexecutor 用 goroutinemap 保证同 socket 单飞，失败按 500ms 起、上限 2m2s 退避。
4. `ValidatePlugin` 只查版本，同一驱动名不能降级注册；`RegisterPlugin` 才连驱动调 `NodeGetInfo`。
5. nodeinfomanager 把 nodeID 写进 Node 注解、把拓扑写成节点 label、把 nodeID/拓扑键/卷数上限写进 CSINode，三者都没变时跳过写入。
6. 驱动、registrar、kubelet 三种重启的后果不同；registrar 重启会让 kubelet 先注销再注册，注销会删掉 CSINode 条目。

到这一步，`pg-0` 还没被创建，但 node-1 上的准备工作已经做完：CSINode 里有驱动条目，节点上有拓扑 label。[下一篇](/posts/csi-03-pv-controller/)从 StatefulSet 控制器建出 `data-pg-0` 开始，看这个 PVC 为什么一直 `Pending`，以及 PV 控制器在 WaitForFirstConsumer 下做了什么、没做什么。
