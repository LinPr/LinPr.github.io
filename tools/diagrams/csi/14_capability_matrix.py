"""csi 14：Controller/Node 能力声明会改变哪些组件的行为。

输出 static/images/posts/csi/14-capability-matrix.svg
用法：python3 tools/diagrams/csi/14_capability_matrix.py [png]
"""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from svglib import (Canvas, BLUE, VIOLET, GREEN, TEAL, GRAY,
                    INK, MUTED, LINE, BORDER, tw)

W = 980
LABEL_X, LABEL_W = 16, 276
COLS = [  # (中心 x, 标题, 颜色, 虚线)
    (326, "csi-sanity", TEAL, False),
    (418, "provisioner", VIOLET, True),
    (510, "attacher", VIOLET, True),
    (602, "AD 控制器", BLUE, False),
    (694, "kubelet", BLUE, False),
    (786, "resizer", VIOLET, True),
    (878, "snapshotter", VIOLET, True),
]
COL_W = 88
HEAD_Y, HEAD_H = 96, 40
ROWS = [  # (能力, [说明行], {列序号: [标记行]})
    ("CREATE_DELETE_VOLUME",
     ["没有它：CreateVolume 返回", "Unimplemented，PVC 停在 Pending"],
     {0: ["跳过 Create/", "Delete 用例"], 1: ["不创建 PV"]}),
    ("PUBLISH_UNPUBLISH_VOLUME",
     ["没有它：不建 VolumeAttachment", "attacher 改用 trivialHandler"],
     {0: ["多跑", "Publish 用例"], 2: ["trivial", "Handler"], 3: ["不建 VA"],
      1: ["删除前看 VA"]}),
    ("STAGE_UNSTAGE_VOLUME",
     ["没有它：跳过两级挂载，", "直接 NodePublish 到 target"],
     {0: ["用给", "stagingdir"], 4: ["调 Stage/", "Unstage"]}),
    ("EXPAND_VOLUME",
     ["没有它：resizer 的", "ControllerExpandVolume 失败"],
     {0: ["跑 Expand", "用例"], 5: ["调 Controller", "Expand"], 4: ["调 Node", "Expand"]}),
    ("CREATE_DELETE_SNAPSHOT",
     ["没有它：snapshotter 无法建", "VolumeSnapshotContent"],
     {0: ["跑快照用例"], 6: ["调 Create/", "Delete", "Snapshot"]}),
    ("GET_VOLUME_STATS",
     ["没有它：kubelet 不采集", "用量，sanity 跳过断言"],
     {0: ["断言 usage"], 4: ["周期采集"]}),
    ("CLONE_VOLUME",
     ["没有它：dataSource 指向", "PVC 的请求被拒绝"],
     {0: ["跑克隆用例"], 1: ["填 Content", "Source"]}),
]


def main(out, shot=None):
    row_h = 64
    top = HEAD_Y + HEAD_H + 8
    bottom = top + len(ROWS) * row_h
    H = int(bottom + 100)
    c = Canvas(W, H)
    c.title("能力声明决定谁来找你",
            "每行是驱动在 GetPluginCapabilities / ControllerGetCapabilities / NodeGetCapabilities 里声明的一项能力")

    c.rect(LABEL_X, HEAD_Y, LABEL_W, HEAD_H, GRAY, rx=7, sw=1.1)
    c.text(LABEL_X + 14, HEAD_Y + 18, "能力", 12, GRAY[0], bold=True)
    c.text(LABEL_X + 14, HEAD_Y + 32, "没声明会发生什么", 9, MUTED)
    for x, head, col, dash in COLS:
        if tw(head, 11) > COL_W - 10:
            raise SystemExit(f"col head overflow: {head}")
        c.rect(x - COL_W / 2 + 2, HEAD_Y, COL_W - 4, HEAD_H, col, rx=7, sw=1, dash=dash)
        c.text(x, HEAD_Y + 25, head, 11, col[0], "middle", bold=True)

    for r, (cap, effect, marks) in enumerate(ROWS):
        y = top + r * row_h
        if r % 2 == 0:
            c.rect(LABEL_X, y, W - 2 * LABEL_X, row_h - 4, (LINE, "#f8fafc"), rx=5, sw=0.6)
        if tw(cap, 12) > LABEL_W - 24:
            raise SystemExit(f"cap overflow: {cap}")
        c.text(LABEL_X + 14, y + 20, cap, 12, INK, bold=True)
        for k, s in enumerate(effect):
            if tw(s, 9.6) > LABEL_W - 24:
                raise SystemExit(f"effect overflow ({tw(s, 9.6):.0f}): {s}")
            c.text(LABEL_X + 14, y + 36 + k * 13.6, s, 9.6, MUTED)
        for i, (x, _h, col, _d) in enumerate(COLS):
            rows = marks.get(i)
            if rows is None:
                c.text(x, y + 30, "—", 13, BORDER, "middle")
                continue
            c.rect(x - COL_W / 2 + 4, y + 7, COL_W - 8, row_h - 18, col, rx=5, sw=1)
            for s in rows:
                if tw(s, 9) > COL_W - 18:
                    raise SystemExit(f"mark overflow ({tw(s, 9):.0f}): {s}")
            start = y + 7 + (row_h - 18) / 2 - (len(rows) - 1) * 6.2 + 3.4
            for k, s in enumerate(rows):
                c.text(x, start + k * 12.4, s, 9, col[0], "middle")

    by = bottom + 16
    c.text(LABEL_X, by + 4, "csi-sanity 的服务也按能力开门：", 10.5, INK, bold=True)
    x = LABEL_X + 176
    for s, col in [("Controller：按 ControllerGetCapabilities 跳过", BLUE),
                   ("Node：按 NodeGetCapabilities 跳过", VIOLET),
                   ("Identity：总是跑", GREEN)]:
        x += c.chip(x, by - 12, s, col, fs=10) + 8
    c.text(LABEL_X, by + 32,
           "虚线方框 = sidecar，实线 = in-tree 组件。hostpath 默认声明 STAGE_UNSTAGE_VOLUME，nfs 没有；"
           "hostpath 只有带 --enable-attach 才声明 PUBLISH_UNPUBLISH_VOLUME。", 9.8, MUTED)
    c.save(out, shot)


if __name__ == "__main__":
    out = os.path.join(os.path.dirname(__file__), "..", "..", "..",
                       "static", "images", "posts", "csi", "14-capability-matrix.svg")
    shot = sys.argv[1] if len(sys.argv) > 1 else None
    main(os.path.abspath(out), shot)
