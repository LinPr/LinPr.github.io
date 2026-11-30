---
title: Kubernetes CSI 源码分析
description: 跟着一个 StatefulSet 的一块卷，从 kubectl apply 走到容器里写下第一个字节，再走到扩容、快照、删除与排障，看 apiserver、PV 控制器、调度器、各个 sidecar、kubelet 和 CSI 驱动在每一步怎么交接。
---

一块持久卷从创建到挂进容器，要经过七八个组件：PV 控制器决定要不要等调度，调度器替卷挑节点，external-provisioner 调 `CreateVolume`，attach/detach 控制器和 external-attacher 完成附着，kubelet 的 VolumeManager 驱动 `NodeStageVolume` 与 `NodePublishVolume`。这些组件互相不直接调用，只通过 PVC、PV、`VolumeAttachment`、`CSINode` 上的字段和注解交接。

这个系列用同一个例子 `demo/pg-0` 把整条链路串起来，每篇对着 Kubernetes、各 sidecar 和两份驱动（csi-driver-host-path、csi-driver-nfs）的源码，讲清这一段由谁负责、靠什么触发、出错时表现为什么现象。

开头有一篇前传讲 in-tree 插件为什么被搬出核心；结尾三篇完整通读 hostpath、nfs 与云盘驱动 aws-ebs-csi-driver，看一个 CSI 驱动从 `main` 函数到每个 RPC 是怎么组织的，以及真实块存储的 attach 与 NodeStage 做了什么。
