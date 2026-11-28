---
title: Kubernetes CSI 源码分析
description: 跟着 csi-driver-host-path 与 csi-driver-nfs 两份驱动的源码，把 CSI 的三个 service、能力协商、状态存储、幂等与错误码、挂载流程逐个拆开，看清哪些是规范强制的、哪些是实现自由。
---

CSI 驱动不 watch Kubernetes 对象，它只是一个被动的 gRPC 服务端：sidecar 把 PVC、VolumeAttachment 这些对象的变化翻译成 RPC 调用，kubelet 在挂载时也直接连上来。这个系列读两份驱动——Kubernetes CSI 组织维护的示例驱动 csi-driver-host-path，和在生产里广泛使用的 csi-driver-nfs——每一篇先看规范要求什么，再看两份实现各自怎么做，最后说差别说明了什么。一份把接口几乎全实现，一份只保留文件存储真正需要的那些，对照着读才能分清哪些是规范强制的、哪些是实现自由。
