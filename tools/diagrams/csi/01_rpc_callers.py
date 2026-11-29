"""csi 01：CSI 三个 service 的 RPC 分别由哪个组件调用，组件各自跑在哪里。

运行：
    python3 tools/diagrams/csi/01_rpc_callers.py static/images/posts/csi/01-rpc-callers.svg /tmp/01.png
"""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
from svglib import BLUE, BORDER, GREEN, INK, MUTED, TEAL, VIOLET, Canvas, tw  # noqa: E402

out = sys.argv[1] if len(sys.argv) > 1 else "/tmp/01-rpc-callers.svg"
shot = sys.argv[2] if len(sys.argv) > 2 else None

# (调用方, 运行位置, 颜色, 虚线, Identity, Controller, Node)
rows = [
    ("external-provisioner", "controller 端", VIOLET, False,
     ["GetPluginInfo", "GetPluginCapabilities"],
     ["ControllerGetCapabilities", "CreateVolume", "DeleteVolume", "GetCapacity"],
     ["NodeGetInfo *"]),
    ("external-attacher", "controller 端", VIOLET, False,
     ["GetPluginInfo", "GetPluginCapabilities"],
     ["ControllerGetCapabilities", "ControllerPublishVolume", "ControllerUnpublishVolume", "ListVolumes"], []),
    ("external-resizer", "controller 端", VIOLET, False,
     ["GetPluginInfo", "GetPluginCapabilities"],
     ["ControllerGetCapabilities", "ControllerExpandVolume", "ControllerModifyVolume"], []),
    ("external-snapshotter", "controller 端", VIOLET, False,
     ["GetPluginInfo", "GetPluginCapabilities"],
     ["ControllerGetCapabilities", "CreateSnapshot", "DeleteSnapshot", "ListSnapshots"], []),
    ("node-driver-registrar", "每个节点", VIOLET, False,
     ["GetPluginInfo"], [], []),
    ("livenessprobe", "两端都有", VIOLET, False,
     ["GetPluginInfo", "Probe"], [], []),
    ("kubelet", "每个节点", BLUE, False,
     [], [],
     ["NodeGetInfo", "NodeGetCapabilities", "NodeStageVolume", "NodeUnstageVolume", "NodePublishVolume",
      "NodeUnpublishVolume", "NodeExpandVolume", "NodeGetVolumeStats", "NodeGetVolumeHealth"]),
]

W = 1000
M = 20
LABEL_W = 188
cols = [("Identity service", TEAL), ("Controller service", GREEN), ("Node service", BLUE)]
col_w = [196, 290, W - 2 * M - LABEL_W - 200 - 300 - 3 * 10]
FS = 12
CH = 22  # chip 高度
c = Canvas(W, 10)
c.title("CSI 的 RPC 由谁调用",
        "行是调用方，列是驱动实现的 service；驱动从不主动调用任何组件，也不访问 kube-apiserver")

y = 84
x = M + LABEL_W + 10
col_x = []
for (name, col), w in zip(cols, col_w):
    c.rect(x, y, w, 30, col, rx=6)
    c.text(x + w / 2, y + 20, name, 13.5, col[0], "middle", True)
    col_x.append(x)
    x += w + 10
y += 40


def layout(items, w):
    """把 chip 在宽度 w 内按行排布，返回 [(dx, dy, text, cw)] 和总高度。"""
    res, dx, dy = [], 0, 0
    for s in items:
        cw = tw(s, FS) * 1.02 + 14
        if dx and dx + cw > w - 16:
            dx, dy = 0, dy + CH + 6
        res.append((dx, dy, s, cw))
        dx += cw + 6
    return res, (dy + CH if items else CH)


for name, where, color, dash, ident, ctrl, node in rows:
    lays = [layout(lst, w) for lst, w in zip((ident, ctrl, node), col_w)]
    h = max(max(hh for _, hh in lays) + 20, 48)
    c.rect(M, y, LABEL_W, h, color, rx=6, dash=dash)
    c.text(M + 12, y + h / 2 - 2, name, 13, color[0], bold=True)
    c.text(M + 12, y + h / 2 + 15, where, 11.5, MUTED)
    for (lay, _), cx, w, (_, ccol) in zip(lays, col_x, col_w, cols):
        c.rect(cx, y, w, h, ("#e2e8f0", "#ffffff"), rx=6, sw=1)
        for dx, dy, s, cw in lay:
            xx, yy = cx + 8 + dx, y + 10 + dy
            c.rect(xx, yy, cw, CH, ccol, rx=11, sw=1)
            c.text(xx + cw / 2, yy + 15.5, s, FS, ccol[0], "middle")
        if not lay:
            c.text(cx + w / 2, y + h / 2 + 4, "—", 13, BORDER, "middle")
    y += h + 8

y += 6
notes = [
    "* external-provisioner 以 --node-deployment 方式部署在每个节点上时，才调用 NodeGetInfo 取本节点的拓扑。",
    "1. GetPluginInfo 返回驱动名，所有 sidecar 启动时都先调它，用名字去匹配 StorageClass.provisioner、PV.spec.csi.driver 等字段。",
    "2. ValidateVolumeCapabilities、ControllerGetVolume、GetSnapshot、ControllerGet/ListVolumeHealth 在这几个组件里没有调用方，csi-sanity 会测其中一部分。",
    "3. kubelet 的 NodeGetVolumeHealth 只在 CSIVolumeHealth gate（Alpha，默认关）打开时调用。",
]
for s in notes:
    c.text(M + 4, y + 12, s, 12, MUTED)
    y += 20
c.h = int(y + 12)
c.save(out, shot)
