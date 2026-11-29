"""第 07 篇的组件交接图：kubelet VolumeManager 的 DSW / ASW 与操作派发。

输出 static/images/posts/csi/07-volume-manager.svg
用法：python3 tools/diagrams/csi/07_volume_manager.py [png]
"""
import os
import sys

sys.path.insert(0, os.path.dirname(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from svglib import Canvas, BLUE, VIOLET, TEAL, GRAY, GREEN, ORANGE, MUTED, INK, LINE  # noqa: E402
from _cards import card, need_h  # noqa: E402

W = 1000
PAD = 14


def note(c, x, y, s, anchor="start"):
    c.text(x, y, s, 11.5, MUTED, anchor)


def obj(c, x, y, w, head, rows, col, h=None, fs=12, hfs=13.5):
    need = PAD + hfs + 10 + len(rows) * fs * 1.45 + PAD - 4
    h = h or need
    c.rect(x, y, w, h, col, rx=6)
    c.text(x + PAD, y + PAD + hfs - 2, head, hfs, col[0], bold=True)
    yy = y + PAD + hfs + 16
    for k, v in rows:
        c.text(x + PAD, yy, k, fs, INK)
        c.text(x + w - PAD, yy, v, fs, MUTED, "end")
        yy += fs * 1.5
    return h


def main(out, shot=None):
    c = Canvas(W, 760)
    c.title("kubelet 的 VolumeManager：两份状态表与一次 mount",
            "populator 填 desiredStateOfWorld，reconciler 每 100ms 比对 actualStateOfWorld，操作完成后回写 ASW")

    # 第一行：Pod → DSWP → DSW
    y1 = 96
    w1 = [300, 300, 300]
    xs1 = [20, 355, 690]
    r1 = [
        ("podManager", ["GetPods()：spec.nodeName 为本节点", "ListWatch + 字段选择器"], TEAL),
        ("DSWP（populatorLoop，100ms）", ["findAndAddNewPods", "createVolumeSpec：PVC 必须 Bound",
                                          "AddPodToVolume"], VIOLET),
        ("desiredStateOfWorld", ["volumesToMount[volumeName]", "podsToMount[podName]",
                                 "pluginIsAttachable / reportedInUse"], VIOLET),
    ]
    h1 = max(need_h(r) for _, r, _ in r1)
    for x, w, (head, rows, col) in zip(xs1, w1, r1):
        card(c, x, y1, w, head, rows, col, h=h1)
    mid1 = y1 + h1 / 2
    for i in range(2):
        c.arrow([(xs1[i] + w1[i], mid1), (xs1[i + 1] - 4, mid1)])

    # 第二行：reconciler · operationexecutor · ASW
    y2 = y1 + h1 + 92
    r2 = [
        ("reconciler（100ms）", ["PodExistsInVolume 决定分支", "不在 ASW → waitForVolumeAttach",
                                 "在 ASW 未挂 → mountAttachedVolumes"], BLUE),
        ("operationexecutor", ["nestedpendingoperations 排队", "同一卷同一时刻一个操作",
                               "失败后 500ms→2m2s 退避"], ORANGE),
        ("actualStateOfWorld", ["attachedVolumes[volumeName]", "devicePath / deviceMountState",
                                "mountedPods[podName]"], GREEN),
    ]
    w2 = [300, 300, 300]
    xs2 = [20, 355, 690]
    h2 = max(need_h(r) for _, r, _ in r2)
    for x, w, (head, rows, col) in zip(xs2, w2, r2):
        card(c, x, y2, w, head, rows, col, h=h2)

    # DSW → reconciler
    c.arrow([(960, y1 + h1), (960, y2 - 4)], LINE)
    note(c, 952, y1 + h1 + 28, "GetVolumesToMount", "end")

    # reconciler ↔ operationexecutor
    mid2 = y2 + h2 / 2
    c.arrow([(xs2[0] + w2[0], mid2), (xs2[1] - 4, mid2)])
    # operationexecutor → ASW（走下方）
    low = y2 + h2 + 26
    c.arrow([(xs2[1] + w2[1] / 2, y2 + h2), (xs2[1] + w2[1] / 2, low), (xs2[2] + 60, low), (xs2[2] + 60, y2 + h2 + 4)])
    note(c, xs2[1] + w2[1] / 2 + 10, low - 8, "MarkVolumeAsMounted")

    # 第三行：volume_mount 四步
    y3 = y2 + h2 + 86
    steps = [
        ("WaitForAttach", ["csi_attacher.WaitForAttach", "按 csi-<sha256> 读 VA", "status.attached 必须 true"]),
        ("MountDevice", ["NodeStageVolume", "写 staging 路径", "与 vol_data.json"]),
        ("SetUp", ["NodePublishVolume", "写 target 路径", "bind 到 Pod 目录"]),
        ("MarkVolumeAsMounted", ["写 ASW", "volumeMountStateForPod", "= VolumeMounted"]),
    ]
    sw = 220
    gap = (W - 40 - 4 * sw) / 3
    h3 = max(need_h(r) for _, r in steps)
    for i, (head, rows) in enumerate(steps):
        x = 20 + i * (sw + gap)
        card(c, x, y3, sw, head, rows, BLUE if i < 3 else GREEN, h=h3, fs=11.5, hfs=13)
        if i:
            c.arrow([(x - gap + 2, y3 + h3 / 2), (x - 6, y3 + h3 / 2)])
    c.arrow([(xs2[1] + w2[1] / 2, y2 + h2), (xs2[1] + w2[1] / 2, y3 - 4)])
    note(c, xs2[1] + w2[1] / 2 - 8, y2 + h2 + 60, "volume_mount", "end")

    # 第四行：Node 的两个字段
    y4 = y3 + h3 + 66
    h4 = obj(c, 20, y4, 460, "Node node-1", [
        ("status.volumesInUse", "kubelet（10s 周期）"),
        ("status.volumesAttached", "AD 控制器"),
    ], TEAL)
    h4b = card(c, 520, y4, W - 540,
               "VerifyControllerAttachedVolume",
               ["可附着卷：等 volumesInUse 含本卷（reportedInUse）",
                "再读 volumesAttached 取 devicePath，写入 ASW",
                "不可附着卷（nfs）：直接 MarkVolumeAsAttached"],
               GRAY, h=max(h4, need_h(["可附着卷：等 volumesInUse 含本卷（reportedInUse）", "再读 volumesAttached 取 devicePath，写入 ASW", "不可附着卷（nfs）：直接 MarkVolumeAsAttached"])))
    c.arrow([(460 + 20, y4 + h4 / 2), (520 - 4, y4 + h4 / 2)])

    # ASW 回流到 reconciler（上方环线）
    top = y2 - 56
    c.arrow([(710, y2), (710, top), (xs2[0] + w2[0] / 2, top), (xs2[0] + w2[0] / 2, y2 - 4)])
    note(c, xs2[0] + w2[0] / 2 + 10, top - 8, "reconciler 下一轮读 ASW")

    c.h = int(y4 + max(h4, h4b) + 34)
    c.save(out, shot)


if __name__ == "__main__":
    root = os.path.join(os.path.dirname(__file__), "..", "..", "..")
    out = os.path.join(root, "static/images/posts/csi/07-volume-manager.svg")
    main(out, sys.argv[1] if len(sys.argv) > 1 else None)
