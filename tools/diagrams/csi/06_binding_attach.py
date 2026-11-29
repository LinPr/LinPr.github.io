"""第 06 篇的组件交接图：绑定的两次交接与一条 VolumeAttachment。

输出 static/images/posts/csi/06-binding-attach.svg
用法：python3 tools/diagrams/csi/06_binding_attach.py [png]
"""
import os
import sys

sys.path.insert(0, os.path.dirname(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from svglib import Canvas, BLUE, VIOLET, TEAL, GRAY, GREEN, ORANGE, MUTED, INK  # noqa: E402
from _cards import card, need_h  # noqa: E402

W = 1000
PAD = 14


def note(c, x, y, s, anchor="start", fill=MUTED):
    c.text(x, y, s, 11.5, fill, anchor)


def obj(c, x, y, w, head, rows, col, h=None, fs=12, hfs=13.5):
    """对象小卡：标题 + key: value 行。"""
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
    c = Canvas(W, 800)
    c.title("绑定与附着：四个字段、一条 VolumeAttachment",
            "PV 控制器写 volumeName 与 bind-completed，调度器写 nodeName，AD 控制器建 VA，external-attacher 写 attached")

    bw = 300
    xs = [20, 355, 690]

    # 第一行：绑定
    y1 = 96
    row1 = [
        ("PV 控制器 bind()", ["bindVolumeToClaim → PV claimRef", "updateVolumePhase → Bound",
                              "bindClaimToVolume → PVC", "updateClaimStatus → Bound"], BLUE),
        ("PVC demo/data-pg-0", ["volumeName: pvc-7c1e2b3a-…", "bind-completed: yes",
                                "bound-by-controller: yes", "selected-node: node-1"], TEAL),
        ("kube-scheduler（PreBind）", ["checkBindings 每秒轮询", "等 volumeName + bind-completed",
                                       "通过后 Bind 写 nodeName", "上限 bindTimeout 600s"], VIOLET),
    ]
    h1 = max(need_h(r) for _, r, _ in row1)
    for x, (head, rows, col) in zip(xs, row1):
        card(c, x, y1, bw, head, rows, col, h=h1)
    mid1 = y1 + h1 / 2
    c.arrow([(xs[0] + bw, mid1), (xs[1] - 4, mid1)])
    c.arrow([(xs[2] - 4, mid1), (xs[1] + bw, mid1)])

    # 第二行：Pod 拿到 nodeName
    y2 = y1 + h1 + 66
    pw = 360
    px = (W - pw) / 2
    h2 = obj(c, px, y2, pw, "Pod demo/pg-0", [("spec.nodeName", "node-1"),
                                              ("volume data", "→ data-pg-0")], TEAL)
    c.arrow([(xs[2] + bw / 2, y1 + h1), (xs[2] + bw / 2, y2 + h2 / 2), (px + pw + 4, y2 + h2 / 2)])
    note(c, xs[2] + bw / 2 + 8, y1 + h1 + 28, "Bind")

    # 第三行：AD 控制器 → VA → external-attacher
    y3 = y2 + h2 + 76
    widths = [300, 300, 300]
    ad_x, va_x, ea_x = 20, 348, 676
    ad_rows = ["podAdd → ProcessPodVolumes", "节点需带 attach-detach 注解",
               "attachDesiredVolumes 三道检查", "Attach() 建 VolumeAttachment"]
    va_rows = [("spec.attacher", "hostpath.csi.k8s.io"),
               ("spec.nodeName", "node-1"),
               ("spec.source", "pvc-7c1e2b3a-…"),
               ("status.attached", "false → true")]
    ea_rows = ["supportsControllerCapabilities", "无 PUBLISH_UNPUBLISH_VOLUME",
               "→ trivial handler", "markAsAttached(ctx, va, nil)"]
    h3a = card(c, ad_x, y3, widths[0], "AD 控制器（attachdetach）", ad_rows, BLUE)
    h3b = obj(c, va_x, y3, widths[1], "VolumeAttachment", va_rows, ORANGE, h=h3a)
    h3c = card(c, ea_x, y3, widths[2], "external-attacher", ea_rows, GREEN, h=h3a)
    mid3 = y3 + h3a / 2
    c.arrow([(ad_x + widths[0], mid3), (va_x - 4, mid3)])
    c.arrow([(va_x + widths[1], mid3), (ea_x - 4, mid3)])

    # Pod → AD 控制器（读 nodeName）
    route_y = y3 - 34
    c.arrow([(px + 40, y2 + h2), (px + 40, route_y), (ad_x + widths[0] / 2, route_y),
             (ad_x + widths[0] / 2, y3 - 4)])
    note(c, px + 48, route_y - 8, "informer：读 spec.nodeName")

    # 第四行：两个产物
    y4 = y3 + h3a + 74
    h4a = obj(c, 20, y4, 420, "node node-1", [("status.volumesAttached", "kubernetes.io/csi/…"),
                                              ("devicePath", "\"\"")], GRAY)
    h4b = obj(c, 520, y4, 460, "kubelet（07、08 篇）", [
        ("getPublishContext", "读 VA.status"),
        ("publish_context", "attachmentMetadata（空）"),
        ("NodeStage / NodePublish", "08 篇"),
    ], VIOLET)
    c.arrow([(ad_x + widths[0] / 2, y3 + h3a), (ad_x + widths[0] / 2, y4 - 4)])
    note(c, ad_x + widths[0] / 2 + 8, y3 + h3a + 30, "nodeStatusUpdater")
    c.arrow([(ea_x + widths[2] / 2, y3 + h3c), (ea_x + widths[2] / 2, y4 - 4)])
    note(c, ea_x + widths[2] / 2 + 8, y3 + h3c + 30, "status 子资源")

    # 图例
    ly = y4 + max(h4a, h4b) + 44
    c.chip(20, ly, "hostpath：attachRequired 默认 true → 有 VA，trivial handler", GREEN)
    c.chip(20, ly + 36, "nfs：attachRequired: false → 无 VA，getPublishContext 直接返回 nil", GRAY)
    c.h = int(ly + 36 + 26 + 18)
    c.save(out, shot)


if __name__ == "__main__":
    root = os.path.join(os.path.dirname(__file__), "..", "..", "..")
    out = os.path.join(root, "static/images/posts/csi/06-binding-attach.svg")
    main(out, sys.argv[1] if len(sys.argv) > 1 else None)
