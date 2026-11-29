"""csi 12：删掉 pg-0 之后，六个组件按什么顺序拆掉挂载、附着和存储。

输出 static/images/posts/csi/12-teardown-flow.svg
用法：python3 tools/diagrams/csi/12_teardown_flow.py [png]
"""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from svglib import (Canvas, BLUE, VIOLET, GREEN, GRAY, TEAL, ORANGE,
                    INK, MUTED, LINE, BORDER, tw)

W = 1000
STATUS_X, STATUS_W = 14, 214
LANES = [  # (中心 x, 标题, 副标题, 颜色, 虚线)
    (296, "kubelet", "node-1", BLUE, False),
    (414, "hostpath 驱动", "NodeServer", VIOLET, True),
    (532, "AD 控制器", "c-m 组件", BLUE, False),
    (650, "attacher", "sidecar", VIOLET, False),
    (768, "PV 控制器", "pv-protection", BLUE, False),
    (890, "provisioner", "sidecar", VIOLET, False),
]
HEAD_W, HEAD_Y, HEAD_H = 120, 96, 50
TOP, STEP = HEAD_Y + HEAD_H + 36, 40

# (类型, 起点泳道, 终点泳道, 标签, 右侧对象状态 chip)
# 类型：in = 从左侧进入；msg = 调用/写入；note = 组件内部判断
ROWS = [
    ("in", None, 0, "kubectl delete pod pg-0", ("pod Terminating", GRAY)),
    ("note", 0, None, "SyncTerminatedPod → WaitForUnmount", None),
    ("msg", 0, 1, "NodeUnpublishVolume(targetPath)", None),
    ("msg", 0, 1, "NodeUnstageVolume(globalmount)", None),
    ("note", 0, None, "node.status.volumesInUse 去掉该卷", ("volumesInUse 更新", GRAY)),
    ("note", 2, None, "ASW 里 MountedByNode=false，可以 detach", None),
    ("msg", 2, 3, "删除 VolumeAttachment", ("VA deleting", ORANGE)),
    ("msg", 3, 1, "ControllerUnpublishVolume(volumeHandle, nodeID)", None),
    ("note", 3, None, "markAsDetached 先去 finalizer", ("VA 消失", GRAY)),
    ("note", 4, None, "PVC 删除后 claim==nil：PV 转 Released", ("PV Released", ORANGE)),
    ("note", 4, None, "pv-protection：phase≠Bound 即放行", None),
    ("note", 5, None, "shouldDelete：Released + Delete 策略", None),
    ("msg", 5, 1, "DeleteVolume(volumeId)", None),
    ("note", 5, None, "删 PV 对象，去掉 provisioner finalizer", ("PV 消失", GREEN)),
]

# 阶段分隔：(起始行, 结束行, 名称, 颜色)
PHASES = [(0, 4, "节点侧：先拆挂载", BLUE),
          (5, 8, "控制面：detach", VIOLET),
          (9, 13, "回收：PV 与后端存储", TEAL)]


def lane_x(i):
    return LANES[i][0]


def main(out, shot=None):
    n = len(ROWS)
    bottom = TOP + (n - 1) * STEP + 30
    H = int(bottom + 70)
    c = Canvas(W, H)
    c.title("pg-0 被删除后：挂载、附着、存储依次拆除",
            "右列是每一步之后对象的状态；箭头标签是这一步调用的 RPC 或写入的字段")

    lx0 = lane_x(0) - HEAD_W / 2 - 6
    for a, b, name, col in PHASES:
        y0 = TOP + a * STEP - STEP / 2
        y1 = TOP + b * STEP + STEP / 2 + (10 if b == n - 1 else -6)
        c.rect(lx0, y0, W - 6 - lx0, y1 - y0, (BORDER, "#fbfdff"), rx=6, sw=0.8)
        c.text(W - 14, y1 - 5, name, 10.5, col[0], "end", bold=True)

    for x, head, sub, col, dash in LANES:
        for t, f in ((head, 12), (sub, 9)):
            if tw(t, f) > HEAD_W - 12:
                raise SystemExit(f"lane head overflow: {t}")
        c.rect(x - HEAD_W / 2, HEAD_Y, HEAD_W, HEAD_H, col, rx=8, dash=dash, sw=1.3)
        c.text(x, HEAD_Y + 21, head, 12, col[0], "middle", bold=True)
        c.text(x, HEAD_Y + 37, sub, 9, MUTED, "middle")
        c.line(x, HEAD_Y + HEAD_H, x, bottom, color=BORDER, sw=1, dash=True)

    c.text(STATUS_X, HEAD_Y + 21, "对象状态", 12, INK, bold=True)
    c.text(STATUS_X, HEAD_Y + 37, "每一步之后", 9.5, MUTED)
    c.line(STATUS_X, HEAD_Y + HEAD_H, STATUS_X + STATUS_W - 8, HEAD_Y + HEAD_H, color=LINE)

    for i, (kind, a, b, label, st) in enumerate(ROWS):
        y = TOP + i * STEP
        c.text(lx0 + 2, y + 4, f"{i + 1}", 10, MUTED, "start", bold=True)
        if st:
            s, col = st
            c.chip(STATUS_X, y - 13, s, col, fs=10.5)
        if kind == "in":
            x1, x2 = lx0 + 18, lane_x(b) - 4
            c.arrow([(x1, y + 8), (x2, y + 8)])
            c.text(x1 + 2, y - 7, label, 10.5, INK)
        elif kind == "note":
            w = tw(label, 10.5) + 20
            x = lane_x(a) - 4
            if x + w > W - 40:
                x = W - 40 - w
            c.rect(x, y - 12, w, 22, TEAL, rx=5, sw=1)
            c.text(x + 10, y + 3, label, 10.5, TEAL[0])
        else:
            x1, x2 = lane_x(a), lane_x(b)
            d = 4 if x2 > x1 else -4
            c.arrow([(x1, y), (x2 - d, y)], dash=(kind != "msg"))
            lw = tw(label, 10.5)
            lx = x1 + 8 if x2 > x1 else x1 - 8 - lw
            lx = min(lx, W - 12 - lw)
            c.text(lx, y - 7, label, 10.5, INK)

    ly = H - 38
    x = STATUS_X
    for s, col, dash in [("in-tree 组件", BLUE, False), ("sidecar", VIOLET, False),
                         ("驱动进程", VIOLET, True), ("组件内部判断", TEAL, False)]:
        x += c.chip(x, ly, s, col, fs=10.5, dash=dash) + 8
    c.text(W - 12, ly + 17, "实线箭头 = 调用或写入；虚线箭头 = 读到的状态变化", 10.5, MUTED, "end")
    c.save(out, shot)


if __name__ == "__main__":
    out = os.path.join(os.path.dirname(__file__), "..", "..", "..",
                       "static", "images", "posts", "csi", "12-teardown-flow.svg")
    shot = sys.argv[1] if len(sys.argv) > 1 else None
    main(os.path.abspath(out), shot)
