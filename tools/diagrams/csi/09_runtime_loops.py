"""csi 09：卷挂上之后持续运行的四条链路（统计、健康、卷数上限、节点故障）。

运行：
    python3 tools/diagrams/csi/09_runtime_loops.py static/images/posts/csi/09-runtime-loops.svg /tmp/09.png
"""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
from svglib import BLUE, GREEN, MUTED, ORANGE, RED, TEAL, VIOLET, Canvas, INK  # noqa: E402
import re  # noqa: E402
import svglib  # noqa: E402


def _wrap_words(s, fs, max_w):
    """英文单词、路径、标识符整体换行，中文逐字换行。"""
    lines, cur = [], ""
    for tok in re.findall(r"[A-Za-z0-9_/.:+]+-?|.", s):
        if cur and tok not in "，。；：、）" and svglib.tw(cur + tok, fs) > max_w:
            lines.append(cur.rstrip())
            cur = tok.lstrip()
        else:
            cur += tok
    if cur:
        lines.append(cur)
    return lines


svglib.wrap = _wrap_words

out = sys.argv[1] if len(sys.argv) > 1 else "/tmp/09-runtime-loops.svg"
shot = sys.argv[2] if len(sys.argv) > 2 else None

W = 980
LABEL_W = 108

COL_X = [140, 350, 560, 770]
COL_W = 190
GAP_Y = 30

rows = [
    ("容量统计", ["默认每 1 分钟"], BLUE, False, [
        ("kubelet", "fsResourceAnalyzer 按 VolumeStatsAggPeriod 为每个 Pod 启动一个计算协程", BLUE, False),
        ("metricsCsi", "GetMetrics 先确认驱动声明了统计能力，再调用 RPC，超时 2 分钟", BLUE, False),
        ("CSI Node 插件", "NodeGetVolumeStats 返回 BYTES / INODES 两组 usage", VIOLET, False),
        ("输出", "/stats/summary 的 volume 段，以及按 PVC 去重的 kubelet_volume_stats 指标", GREEN, False),
    ]),
    ("卷健康", ["Alpha gate", "默认关"], TEAL, True, [
        ("volumehealth", "manager 起 5 个 worker，每个 probeInterval 把已挂载的 CSI 卷入队", TEAL, True),
        ("HealthClient", "先确认驱动声明了卷健康 / 存储健康能力，再调用对应 RPC", TEAL, True),
        ("CSI Node 插件", "NodeGetVolumeHealth 返回每条异常的状态、reason 和 message", VIOLET, False),
        ("输出", "Pod 的 volumeStatuses 健康状态；CSINode 的存储健康状态", GREEN, False),
    ]),
    ("卷数上限", ["注册时一次", "+ 可选周期刷新"], BLUE, False, [
        ("kubelet", "插件注册时调用一次；CSIDriver 设置了更新周期时由 csiNodeUpdater 周期刷新", BLUE, False),
        ("CSI Node 插件", "NodeGetInfo 返回 max_volumes_per_node", VIOLET, False),
        ("CSINode", "每个驱动条目的 allocatable.count", GREEN, False),
        ("scheduler", "NodeVolumeLimits 插件：已用 + 新增 > count 时 Unschedulable", ORANGE, False),
    ]),
    ("节点故障", ["node-1 NotReady"], RED, False, [
        ("node-lifecycle", "节点 50 秒没有更新状态，Ready 条件改为 Unknown", BLUE, False),
        ("AD reconciler", "卷仍被节点报告为已挂载时等待；超过 6 分钟或节点带 out-of-service 污点才强制 detach", ORANGE, False),
        ("PodGC", "节点 NotReady 且带 out-of-service 污点时删除 Terminating 的 Pod", ORANGE, False),
        ("external-attacher", "VolumeAttachment 被删除后调用 Controller-UnpublishVolume", VIOLET, True),
    ]),
]

# 先算高度
c = Canvas(W, 10)
y = 96
layout = []
for label, sub, lcol, ldash, boxes in rows:
    probe = Canvas(W, 10)
    hs = [probe.box(0, 0, COL_W, h, b, col) for h, b, col, _ in boxes]
    rh = max(hs)
    layout.append((y, rh))
    y += rh + GAP_Y
H = int(y + 40)

c = Canvas(W, H)
c.title("卷在用期间的四条周期链路",
        "kubelet、kube-controller-manager、scheduler 各自轮询 CSI Node 插件或 API 对象；虚线框 = 需要 feature gate 或外部 sidecar")

for (label, sub, lcol, ldash, boxes), (y0, rh) in zip(rows, layout):
    # 左侧分组标签
    c.rect(24, y0, LABEL_W, rh, lcol, dash=ldash)
    c.text(24 + LABEL_W / 2, y0 + rh / 2 - 4, label, 14, lcol[0], "middle", True)
    sub_rows = sub
    for k, s in enumerate(sub_rows):
        c.text(24 + LABEL_W / 2, y0 + rh / 2 + 16 + k * 16, s.strip(), 11.5, MUTED, "middle")
    for i, (head, body, col, dash) in enumerate(boxes):
        c.box(COL_X[i], y0, COL_W, head, body, col, dash=dash, min_h=rh)
        if i:
            mid = y0 + rh / 2
            c.arrow([(COL_X[i - 1] + COL_W, mid), (COL_X[i] - 3, mid)])

# 底部图例
ly = H - 22
x = 140
for s, col, d in [("kubelet / 控制面", BLUE, False), ("CSI 驱动 / sidecar", VIOLET, False),
                  ("结果对象", GREEN, False), ("可恢复的异常处理", ORANGE, False),
                  ("需开 gate", TEAL, True)]:
    x += c.chip(x, ly - 18, s, col, dash=d) + 12

c.save(out, shot)
print("written", out, "shot", shot)
