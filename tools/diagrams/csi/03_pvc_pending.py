"""第 03 篇的组件交接图：data-pg-0 创建之后，PV 控制器在 syncUnboundClaim 里的三条路。

输出 static/images/posts/csi/03-pvc-pending.svg
用法：python3 tools/diagrams/csi/03_pvc_pending.py [png]
"""
import os
import sys

sys.path.insert(0, os.path.dirname(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from svglib import Canvas, BLUE, VIOLET, TEAL, GRAY, GREEN, MUTED, LINE  # noqa: E402
from _cards import card, need_h  # noqa: E402

W = 1000


def note(c, x, y, s, anchor="start"):
    c.text(x, y, s, 11.5, MUTED, anchor)


def main(out, shot=None):
    c = Canvas(W, 700)
    c.title("PVC 刚创建时：三个组件，两个注解",
            "StatefulSet 控制器建 PVC，apiserver 加 finalizer，PV 控制器按 volumeBindingMode 决定写不写 storage-provisioner")

    bw = 300
    xs = [20, 355, 690]

    # 第一行：建 PVC
    y1 = 96
    row1 = [
        ("StatefulSet 控制器", ["CreateStatefulPod", "→ createPersistentVolumeClaims", "先建 PVC data-pg-0，再建 Pod pg-0"], BLUE),
        ("kube-apiserver 准入", ["StorageObjectInUseProtection", "admitPVC 追加 finalizer", "kubernetes.io/pvc-protection"], GRAY),
        ("PVC demo/data-pg-0", ["status.phase: Pending", "storageClassName: csi-hostpath-sc", "spec.volumeName 为空"], TEAL),
    ]
    h1 = max(need_h(r) for _, r, _ in row1)
    for x, (head, rows, col) in zip(xs, row1):
        card(c, x, y1, bw, head, rows, col, h=h1)
    mid1 = y1 + h1 / 2
    for i in range(2):
        c.arrow([(xs[i] + bw, mid1), (xs[i + 1] - 4, mid1)])
    note(c, (xs[0] + bw + xs[1]) / 2, mid1 - 8, "POST", "middle")
    note(c, (xs[1] + bw + xs[2]) / 2, mid1 - 8, "存储", "middle")

    # 第二行：PV 控制器
    y2, px, pw = 250, 220, 560
    rows2 = ["触发：claim informer 的 Add/Update 事件，或每 15s 一次 resync",
             "syncClaim → syncUnboundClaim",
             "IsDelayBindingMode 查 StorageClass 的 volumeBindingMode",
             "findBestMatchForClaim(claim, delayBinding) 找现成 PV"]
    h2 = card(c, px, y2, pw, "PV 控制器（kube-controller-manager）", rows2, BLUE)
    cx3 = xs[2] + bw / 2
    c.arrow([(cx3, y1 + h1), (cx3, y2 + h2 / 2), (px + pw + 4, y2 + h2 / 2)])
    note(c, cx3 + 8, y1 + h1 + 30, "watch")

    # 第三行：三个分支
    y3 = 470
    branches = [
        ("WaitForFirstConsumer", ["PVC 上没有 selected-node", "emitEventForUnboundDelayBindingClaim", "只发 Normal 事件，保持 Pending", "不写任何注解"], GRAY, "case 1"),
        ("WaitForFirstConsumer", ["PVC 上已有 selected-node", "provisionClaim → setClaimProvisioner", "写 storage-provisioner 两个注解", "发 ExternalProvisioning 事件"], GREEN, "case 2"),
        ("Immediate", ["同样进 case 2，立刻写注解", "但 PVC 上没有 selected-node", "卷建在哪由 external-provisioner", "和驱动自己决定"], BLUE, "case 2"),
    ]
    h3 = max(need_h(r) for _, r, _, _ in branches)
    for x, (head, rows, col, _) in zip(xs, branches):
        card(c, x, y3, bw, head, rows, col, h=h3)
    bottom2 = y2 + h2
    fork_y = (bottom2 + y3) / 2 + 6
    c.line(px + pw / 2, bottom2, px + pw / 2, fork_y, LINE, 1.6)
    c.line(xs[0] + bw / 2, fork_y, xs[2] + bw / 2, fork_y, LINE, 1.6)
    for x, (_, _, _, lab) in zip(xs, branches):
        cxb = x + bw / 2
        c.arrow([(cxb, fork_y), (cxb, y3 - 4)])
        note(c, cxb + 8, fork_y + 22, lab)
    note(c, px + pw / 2 + 8, bottom2 + 20, "没找到 PV（volume == nil）")

    # 第四行：下游
    y4 = y3 + h3 + 60
    rows4a = ["PreBind 写 selected-node", "PVC Update 事件让它进入 case 2"]
    rows4b = ["shouldProvision 只认 storage-provisioner 注解",
              "WaitForFirstConsumer 的 PVC 还必须带非空 selected-node"]
    h4 = max(need_h(rows4a), need_h(rows4b))
    card(c, xs[0], y4, bw, "kube-scheduler（04 篇）", rows4a, VIOLET, h=h4, dash=True)
    card(c, xs[1], y4, xs[2] + bw - xs[1], "external-provisioner（05 篇）", rows4b, VIOLET, h=h4, dash=True)
    labels = ["等 Pod pg-0 被调度", "watch 注解", "watch 注解"]
    for x, lab in zip(xs, labels):
        c.arrow([(x + bw / 2, y3 + h3), (x + bw / 2, y4 - 4)])
        note(c, x + bw / 2 + 8, y3 + h3 + 32, lab)

    c.h = int(y4 + h4 + 26)
    c.save(out, shot)


if __name__ == "__main__":
    root = os.path.join(os.path.dirname(__file__), "..", "..", "..")
    out = os.path.join(root, "static/images/posts/csi/03-pvc-pending.svg")
    main(out, sys.argv[1] if len(sys.argv) > 1 else None)
