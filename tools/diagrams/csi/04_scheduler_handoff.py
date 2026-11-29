"""第 04 篇的组件交接图：调度器为 pg-0 选出 node-1，在 PreBind 写 selected-node 并等待存储组件完成。

输出 static/images/posts/csi/04-scheduler-handoff.svg
用法：python3 tools/diagrams/csi/04_scheduler_handoff.py [png]
"""
import os
import sys

sys.path.insert(0, os.path.dirname(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from svglib import Canvas, BLUE, VIOLET, TEAL, GRAY, GREEN, ORANGE, MUTED, LINE  # noqa: E402
from _cards import card, need_h  # noqa: E402

W = 1000


def note(c, x, y, s, anchor="start"):
    c.text(x, y, s, 11.5, MUTED, anchor)


def main(out, shot=None):
    c = Canvas(W, 900)
    c.title("调度器替卷选节点：读存储对象，在 PreBind 交棒",
            "调度周期只在内存里决定 node-1；绑定周期写 selected-node，再每秒检查一次 PVC，直到存储组件把卷建好并绑定")

    # 第一行：调度器读取的对象
    y0 = 92
    chips = [("StorageClass", TEAL), ("CSIDriver", TEAL), ("CSINode", TEAL),
             ("CSIStorageCapacity", TEAL), ("Node labels", TEAL), ("PV / PVC", TEAL)]
    gap = 12
    widths = [c_w for c_w in (len(s) * 7.6 + 30 for s, _ in chips)]
    total = sum(widths) + gap * (len(chips) - 1)
    x = (W - total) / 2
    for (s, col), w in zip(chips, widths):
        c.rect(x, y0, w, 30, col, rx=6)
        c.text(x + w / 2, y0 + 20, s, 12.5, col[0], "middle", bold=True)
        x += w + gap
    note(c, W / 2, y0 + 50, "informer 缓存（只读）", "middle")

    lx, lw = 20, 440
    rx, rw = 540, 440

    # 左列：调度器
    y = y0 + 76
    left = [
        ("PreFilter", ["data-pg-0 未绑定、WaitForFirstConsumer", "→ 放进 unboundClaimsDelayBinding",
                       "VolumeZone 跳过它，VolumeRestrictions Skip"], BLUE, False),
        ("Filter（node-1、node-2 并行）", ["checkVolumeProvisions：allowedTopologies",
                                         "hasEnoughCapacity：CSIStorageCapacity",
                                         "NodeVolumeLimits：CSINode allocatable.count"], BLUE, False),
        ("Reserve", ["AssumePodVolumes：PVC 副本加 selected-node", "只写进 pvcCache，不发 API 请求"], BLUE, False),
        ("PreBind ①  bindAPIUpdate", ["Update PVC：selected-node: node-1", "这是第一次写 apiserver"], GREEN, False),
        ("PreBind ②  轮询 checkBindings", ["每 1s 读一次 GetAPIObj，最长 600s",
                                         "selected-node 被删 → 报错重来",
                                         "bind-completed 出现 → 返回 true"], ORANGE, False),
        ("Bind", ["写 Pod 的 spec.nodeName = node-1"], GREEN, False),
    ]
    lpos = []
    gap_y = 30
    for i, (head, rows, col, dash) in enumerate(left):
        h = card(c, lx, y, lw, head, rows, col, dash=dash)
        lpos.append((y, h))
        y += h + gap_y
    for i in range(len(lpos) - 1):
        y1, h1 = lpos[i]
        y2, _ = lpos[i + 1]
        c.arrow([(lx + lw / 2, y1 + h1), (lx + lw / 2, y2 - 4)])

    # 调度周期 / 绑定周期 分界
    sep_y = (lpos[2][0] + lpos[2][1] + lpos[3][0]) / 2
    c.line(lx - 8, sep_y, W - 20, sep_y, LINE, 1, dash=True)
    note(c, rx, sep_y - 6, "上方：调度周期（同步）  下方：绑定周期（goroutine）")

    # 输入对象 → PreFilter
    c.arrow([(lx + lw / 2, y0 + 58), (lx + lw / 2, lpos[0][0] - 4)])

    # 右列：存储组件
    right = [
        ("PV 控制器（03 篇）", ["收到 PVC Update，selected-node 已在", "写 storage-provisioner 注解"], BLUE, True),
        ("external-provisioner（05 篇）", ["node-1 上的实例认领 data-pg-0", "CreateVolume → 创建 PV",
                                          "失败且可重排：删 selected-node"], VIOLET, True),
        ("PV 控制器（06 篇）", ["bind：PVC 写 volumeName", "和 pv.kubernetes.io/bind-completed"], BLUE, True),
    ]
    ry = lpos[3][0]
    rpos = []
    for head, rows, col, dash in right:
        h = card(c, rx, ry, rw, head, rows, col, dash=dash)
        rpos.append((ry, h))
        ry += h + 34
    for i in range(len(rpos) - 1):
        y1, h1 = rpos[i]
        y2, _ = rpos[i + 1]
        c.arrow([(rx + rw / 2, y1 + h1), (rx + rw / 2, y2 - 4)])

    # PreBind① → PV 控制器
    ya = lpos[3][0] + lpos[3][1] / 2
    c.arrow([(lx + lw, ya), (rx - 4, rpos[0][0] + rpos[0][1] / 2)])
    note(c, (lx + lw + rx) / 2, ya - 8, "PVC Update", "middle")

    # PV 控制器(06) → 轮询（虚线回指）
    yb = rpos[2][0] + rpos[2][1] / 2
    yp = lpos[4][0] + lpos[4][1] - 16
    c.arrow([(rx, yb), (rx - 40, yb), (rx - 40, yp), (lx + lw + 4, yp)], dash=True)

    # provisioner 失败 → 轮询（橙色虚线）
    yc = rpos[1][0] + rpos[1][1] - 18
    yq = lpos[4][0] + 22
    c.arrow([(rx, yc), (rx - 20, yc), (rx - 20, yq), (lx + lw + 4, yq)], color=ORANGE[0], dash=True)

    gy = rpos[2][0] - 12
    note(c, rx + rw / 2 + 10, gy, "灰色虚线：checkBindings 读到绑定完成")
    c.text(rx + rw / 2 - 10, gy, "橙色虚线：删 selected-node → 报错", 11.5, ORANGE[0], "end")
    c.h = int(max(lpos[-1][0] + lpos[-1][1], rpos[-1][0] + rpos[-1][1]) + 26)
    c.save(out, shot)


if __name__ == "__main__":
    root = os.path.join(os.path.dirname(__file__), "..", "..", "..")
    out = os.path.join(root, "static/images/posts/csi/04-scheduler-handoff.svg")
    main(out, sys.argv[1] if len(sys.argv) > 1 else None)
