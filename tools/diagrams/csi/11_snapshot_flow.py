"""第 11 篇的组件交接图：创建快照 data-pg-0-snap1，再从它恢复出 data-pg-0-restore。

输出 static/images/posts/csi/11-snapshot-flow.svg
用法：python3 tools/diagrams/csi/11_snapshot_flow.py [png]
"""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from svglib import Canvas, BLUE, VIOLET, TEAL, GRAY, GREEN, INK, MUTED, LINE

W, H = 1000, 850
ROW0, STEP, BH = 118, 140, 90
AX, AW = 30, 370      # 左列：创建快照
BX, BW = 600, 370     # 右列：恢复


def row(i):
    return ROW0 + STEP * i


def label(c, x, y, rows, fill=INK):
    for k, s in enumerate(rows):
        c.text(x, y + k * 16, s, 11.5, fill)


def node(c, x, y, w, head, rows, col):
    c.rect(x, y, w, BH, col)
    c.text(x + 14, y + 25, head, 14, col[0], bold=True)
    c.lines(x + 14, y + 47, rows, 12, MUTED)


def main(out, shot=None):
    c = Canvas(W, H)
    c.title("快照与恢复：五个组件靠两类对象交接",
            "左：kubectl apply VolumeSnapshot 之后；右：新 PVC 用 dataSource 指向这个快照。实线是请求，虚线是结果回写")

    c.text(AX, 100, "创建快照 data-pg-0-snap1", 13.5, BLUE[0], bold=True)
    c.text(BX, 100, "从快照恢复 data-pg-0-restore", 13.5, GREEN[0], bold=True)

    a = [
        ("VolumeSnapshot（demo）", ["source.persistentVolumeClaimName: data-pg-0", "volumeSnapshotClassName: csi-hostpath-snapclass"], TEAL),
        ("snapshot-controller", ["集群级 Deployment；syncSnapshot", "→ syncUnreadySnapshot → createSnapshotContent"], BLUE),
        ("VolumeSnapshotContent", ["snapcontent-<VS UID>；source.volumeHandle 取自 PV", "driver、deletionPolicy 取自 class"], TEAL),
        ("csi-snapshotter", ["驱动 Pod 里的 sidecar；syncContent", "→ createSnapshotWrapper → CreateSnapshot RPC"], VIOLET),
        ("hostpath 驱动 CreateSnapshot", ["tar czf <statedir>/<id>.snap -C <卷目录> .", "SizeBytes = VolSize，ReadyToUse = true"], GRAY),
    ]
    for i, (head, body, col) in enumerate(a):
        node(c, AX, row(i), AW, head, body, col)

    down = [
        ["watch VolumeSnapshot"],
        ["Create Content"],
        ["watch Content", "（status 为空）"],
        ["CreateSnapshot", "name: snapshot-<VS UID>"],
    ]
    up = [
        ["updateSnapshotStatus", "复制 status 到 VS"],
        ["watch Content"],
        ["patch /status", "snapshotHandle 等"],
        ["snapshot_id", "size_bytes、ready_to_use"],
    ]
    for i in range(4):
        y1, y2 = row(i) + BH, row(i + 1)
        c.arrow([(AX + 40, y1 + 2), (AX + 40, y2 - 4)])
        label(c, AX + 52, y1 + 22, down[i])
        c.arrow([(AX + 300, y2 - 2), (AX + 300, y1 + 4)], dash=True)
        label(c, AX + 312, y1 + 22, up[i], MUTED)

    b = [
        ("PVC data-pg-0-restore（demo）", ["dataSource: VolumeSnapshot data-pg-0-snap1", "storageClassName: csi-hostpath-sc；requests 10Gi"], TEAL),
        ("external-provisioner", ["prepareProvision → getSnapshotSource", "校验 readyToUse、snapshotHandle、restoreSize ≤ 请求"], VIOLET),
        ("hostpath 驱动 CreateVolume", ["loadFromSnapshot：tar zxvf <id>.snap -C <新卷目录>", "ParentSnapID 记下来源快照"], GRAY),
        ("PV pvc-<restore PVC UID>", ["spec.csi.volumeHandle 是新卷 ID", "PV 控制器绑定后 PVC 变为 Bound"], TEAL),
    ]
    for i, (head, body, col) in enumerate(b):
        node(c, BX, row(i + 1), BW, head, body, col)

    bdown = [
        ["PVC 带 selected-node", "（WaitForFirstConsumer）"],
        ["CreateVolume", "volume_content_source.snapshot"],
        ["返回 content_source 非空", "→ 构造 PV"],
    ]
    for i in range(3):
        y1, y2 = row(i + 1) + BH, row(i + 2)
        c.arrow([(BX + 40, y1 + 2), (BX + 40, y2 - 4)])
        label(c, BX + 52, y1 + 22, bdown[i])

    # 跨列交接：provisioner 读快照对象
    yc = row(2) + 56
    c.arrow([(AX + AW + 2, yc), (BX - 4, yc)], color=GREEN[0], dash=True)
    c.text((AX + AW + BX) / 2, yc - 8, "status.snapshotHandle", 11.5, GREEN[0], "middle")
    c.text((AX + AW + BX) / 2, yc + 18, "→ snapshot_id", 11.5, GREEN[0], "middle")

    yv = row(0) + 48
    c.arrow([(AX + AW + 2, yv), (W - 14, yv), (W - 14, row(2) + 24), (BX + BW + 4, row(2) + 24)],
            color=GREEN[0], dash=True)
    c.text(AX + AW + 16, yv - 8, "status.readyToUse、restoreSize、boundVolumeSnapshotContentName", 11.5, GREEN[0])

    # 图例
    ly = H - 42
    x = AX
    for s, col in [("API 对象", TEAL), ("集群级控制器", BLUE), ("驱动 Pod 内的 sidecar", VIOLET),
                   ("CSI 驱动", GRAY), ("provisioner 读取的快照字段", GREEN)]:
        x += c.chip(x, ly, s, col, fs=12) + 14

    c.save(out, shot)


if __name__ == "__main__":
    root = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
    out = os.path.join(root, "static/images/posts/csi/11-snapshot-flow.svg")
    main(out, sys.argv[1] if len(sys.argv) > 1 else None)
