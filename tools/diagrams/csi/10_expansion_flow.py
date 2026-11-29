"""csi 10：data-pg-0 从 5Gi 在线扩到 10Gi，各组件依次写了什么。

输出 static/images/posts/csi/10-expansion-flow.svg
用法：python3 tools/diagrams/csi/10_expansion_flow.py [png]
"""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from svglib import (Canvas, BLUE, VIOLET, GREEN, GRAY, TEAL,
                    INK, MUTED, LINE, BORDER, tw)

W = 1000
STATUS_X, STATUS_W = 16, 222
LANES = [  # (中心 x, 标题, 副标题, 颜色, 虚线)
    (302, "apiserver", "准入 + 存储", GRAY, False),
    (428, "expand 控制器", "in-tree 控制器", BLUE, False),
    (554, "csi-resizer", "sidecar", VIOLET, False),
    (680, "hostpath 驱动", "ControllerServer", VIOLET, True),
    (806, "kubelet", "node-1", BLUE, False),
    (928, "hostpath 驱动", "NodeServer", VIOLET, True),
]
HEAD_W, HEAD_Y, HEAD_H = 120, 96, 50
TOP, STEP = HEAD_Y + HEAD_H + 34, 37

# (类型, 起点泳道, 终点泳道, 标签, PVC 状态 chip)
# 类型：in = 从左侧进入；msg = 调用/写入；ret = 返回值（虚线）；note = 组件内部判断
ROWS = [
    ("in", None, 0, "kubectl patch：requests.storage 5Gi → 10Gi", ("capacity=5Gi", GRAY)),
    ("note", 0, None, "PersistentVolumeClaimResize 准入：SC 的 allowVolumeExpansion=true", None),
    ("msg", 0, 1, "PVC update 事件", None),
    ("note", 1, None, "CSI 卷没有 in-tree expander：只发 ExternalExpanding 事件", None),
    ("msg", 0, 2, "PVC update：spec 10Gi > status.capacity 5Gi", None),
    ("msg", 2, 0, "PATCH PVC：allocatedResources=10Gi，Resizing", ("ControllerResizeInProgress", BLUE)),
    ("msg", 2, 3, "ControllerExpandVolume(required_bytes=10Gi)", None),
    ("ret", 3, 2, "capacity_bytes=10Gi，node_expansion_required=true", None),
    ("msg", 2, 0, "PATCH PV：spec.capacity=10Gi", None),
    ("msg", 2, 0, "PATCH PVC：FileSystemResizePending", ("NodeResizePending", VIOLET)),
    ("msg", 0, 4, "populator 读到 PV 10Gi，ASW 里还是 5Gi", None),
    ("msg", 4, 0, "PATCH PVC：NodeResizeInProgress", ("NodeResizeInProgress", BLUE)),
    ("msg", 4, 5, "NodeExpandVolume(10Gi)", None),
    ("ret", 5, 4, "成功：hostpath 只校验路径类型", None),
    ("msg", 4, 0, "PATCH PVC：capacity=10Gi，删掉 storage 状态", ("capacity=10Gi", GREEN)),
]

# 阶段分隔：(起始行, 结束行, 名称, 颜色)
PHASES = [(0, 3, "提交与准入", GRAY), (4, 9, "控制面扩容", VIOLET), (10, 14, "节点扩容", BLUE)]


def lane_x(i):
    return LANES[i][0]


def main(out, shot=None):
    n = len(ROWS)
    bottom = TOP + (n - 1) * STEP + 30
    H = int(bottom + 66)
    c = Canvas(W, H)
    c.title("data-pg-0 在线扩容：5Gi → 10Gi 的组件接力",
            "左列是每一步之后 PVC 的 allocatedResourceStatuses[storage]；箭头标签是这一步写入或调用的内容")

    # 阶段底色
    lx0 = lane_x(0) - HEAD_W / 2 - 8
    for a, b, name, col in PHASES:
        y0 = TOP + a * STEP - STEP / 2
        y1 = TOP + b * STEP + STEP / 2
        c.rect(lx0, y0, W - 8 - lx0, y1 - y0, (BORDER, "#fbfdff"), rx=6, sw=0.8)
        c.text(W - 14, y0 + 14, name, 11, col[0], "end", bold=True)

    # 泳道标题与生命线
    for x, head, sub, col, dash in LANES:
        for t, f in ((head, 13), (sub, 10)):
            if tw(t, f) > HEAD_W - 16:
                raise SystemExit(f"lane head overflow: {t}")
        c.rect(x - HEAD_W / 2, HEAD_Y, HEAD_W, HEAD_H, col, rx=8, dash=dash, sw=1.3)
        c.text(x, HEAD_Y + 21, head, 13, col[0], "middle", bold=True)
        c.text(x, HEAD_Y + 38, sub, 10, MUTED, "middle")
        c.line(x, HEAD_Y + HEAD_H, x, bottom, color=BORDER, sw=1, dash=True)

    # 状态列
    c.text(STATUS_X, HEAD_Y + 21, "PVC 状态", 13, INK, bold=True)
    c.text(STATUS_X, HEAD_Y + 38, "allocatedResourceStatuses", 10, MUTED)
    c.line(STATUS_X, HEAD_Y + HEAD_H, STATUS_X + STATUS_W - 12, HEAD_Y + HEAD_H, color=LINE)

    for i, (kind, a, b, label, st) in enumerate(ROWS):
        y = TOP + i * STEP
        c.text(lx0 + 4, y + 4, f"{i + 1}", 10.5, MUTED, "start", bold=True)
        if st:
            s, col = st
            c.chip(STATUS_X, y - 13, s, col, fs=11)
        if kind == "in":
            x2 = lane_x(b)
            x1 = lx0 + 20
            c.arrow([(x1, y), (x2 - 4, y)])
            c.text(x1 + 6, y - 6, label, 11, INK)
        elif kind == "note":
            x = lane_x(a)
            w = tw(label, 11) + 22
            c.rect(x - 6, y - 12, w, 22, TEAL, rx=5, sw=1)
            c.text(x + 5, y + 3, label, 11, TEAL[0])
        else:
            x1, x2 = lane_x(a), lane_x(b)
            d = 4 if x2 > x1 else -4
            c.arrow([(x1, y), (x2 - d, y)], dash=(kind == "ret"))
            mid = (x1 + x2) / 2
            lw = tw(label, 11)
            # 标签居中于箭头；超出画布时向左收
            lx = min(mid, W - 14 - lw / 2)
            c.text(lx, y - 6, label, 11, MUTED if kind == "ret" else INK, "middle")

    # 图例
    ly = H - 40
    x = STATUS_X
    for s, col, dash in [("in-tree 组件", BLUE, False), ("sidecar / 驱动", VIOLET, False),
                         ("驱动进程（外部）", VIOLET, True), ("组件内部判断", TEAL, False)]:
        x += c.chip(x, ly, s, col, fs=10.5, dash=dash) + 10
    c.text(W - 14, ly + 17, "实线箭头 = 调用或写入；虚线箭头 = 返回值", 10.5, MUTED, "end")
    c.save(out, shot)


if __name__ == "__main__":
    root = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
    out = os.path.join(root, "static/images/posts/csi/10-expansion-flow.svg")
    main(out, sys.argv[1] if len(sys.argv) > 1 else None)
    print(out)
