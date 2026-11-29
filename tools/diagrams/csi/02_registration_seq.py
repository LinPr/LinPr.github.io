"""csi 02：驱动注册时序。node-driver-registrar 放下 socket，到 CSINode/Node 写好为止。

运行：
    python3 tools/diagrams/csi/02_registration_seq.py static/images/posts/csi/02-registration-seq.svg /tmp/02.png
"""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
from svglib import BLUE, GRAY, GREEN, INK, MUTED, ORANGE, TEAL, VIOLET, Canvas, tw  # noqa: E402

out = sys.argv[1] if len(sys.argv) > 1 else "/tmp/02-registration-seq.svg"
shot = sys.argv[2] if len(sys.argv) > 2 else None

lanes = [
    ("driver", "hostpath|驱动容器", GREEN),
    ("registrar", "node-driver-|registrar", VIOLET),
    ("watcher", "plugin|watcher", BLUE),
    ("dsw", "DSW / ASW|缓存", BLUE),
    ("rec", "reconciler", BLUE),
    ("opx", "operation|executor", BLUE),
    ("csi", "csi|Registration|Handler", BLUE),
    ("api", "kube-|apiserver", GRAY),
]
W = 1000
M = 20
lane_w = (W - 2 * M) / len(lanes)
X = {k: M + lane_w * (i + 0.5) for i, (k, _, _) in enumerate(lanes)}

# (from, to, 文字, 颜色, 是否虚线返回)
steps = [
    ("registrar", "driver", "1 GetPluginInfo → hostpath.csi.k8s.io", GREEN[0], False),
    ("registrar", "watcher", "2 Listen …/hostpath.csi.k8s.io-reg.sock（fsnotify Create）", VIOLET[0], False),
    ("watcher", "dsw", "3 AddOrUpdatePlugin：新 UUID", BLUE[0], False),
    ("rec", "dsw", "4 每 1s：ASW 里没有这个 UUID", BLUE[0], False),
    ("rec", "opx", "5 RegisterPlugin（goroutinemap 去重 + 退避）", BLUE[0], False),
    ("opx", "registrar", "6 GetInfo → Type=CSIPlugin, Endpoint=…/csi-hostpath/csi.sock", VIOLET[0], False),
    ("opx", "csi", "7 ValidatePlugin：版本 1.0.0", BLUE[0], False),
    ("opx", "dsw", "8 ASW.AddPlugin", BLUE[0], False),
    ("opx", "csi", "9 RegisterPlugin", BLUE[0], False),
    ("csi", "driver", "10 NodeGetInfo → nodeId=node-1, topology", GREEN[0], False),
    ("csi", "api", "11 Node 注解 + 拓扑 label", TEAL[0], False),
    ("csi", "api", "12 CSINode.spec.drivers 追加条目", TEAL[0], False),
    ("opx", "registrar", "13 NotifyRegistrationStatus(PluginRegistered=true)", VIOLET[0], False),
]

c = Canvas(W, 10)
c.title("驱动注册时序：从 reg.sock 出现到 CSINode 写好",
        "编号即先后；kubelet 内部的四个模块是蓝色，跨进程的调用用驱动或 registrar 的颜色标出")

top = 100
head_h = 54
for k, name, col in lanes:
    parts = name.split("|")
    w = min(lane_w - 8, max(tw(p_, 12.5) for p_ in parts) * 1.1 + 20)
    x = X[k] - w / 2
    c.rect(x, top, w, head_h, col, rx=8)
    y0 = top + head_h / 2 + 4.5 - (len(parts) - 1) * 8
    for i, p_ in enumerate(parts):
        c.text(X[k], y0 + i * 16, p_, 12.5, col[0], "middle", True)

# kubelet 分组标记
kx0 = X["watcher"] - lane_w / 2 + 2
kx1 = X["csi"] + lane_w / 2 - 2
c.rect(kx0, top - 10, kx1 - kx0, head_h + 20, BLUE, rx=8, sw=1, dash=True, fill="none")
c.text(kx0 + 8, top - 14, "kubelet 进程", 11.5, BLUE[0])

y = top + head_h + 30
step_h = 40
life_top = top + head_h
life_bot = y + step_h * len(steps) - 10
for k, _, col in lanes:
    c.line(X[k], life_top, X[k], life_bot, "#cbd5e1", 1.2, dash=True)

for a, b, label, col, _ in steps:
    xa, xb = X[a], X[b]
    lw = tw(label, 12) * 1.06
    if a == b:
        continue
    c.arrow([(xa, y), (xb + (-6 if xb > xa else 6), y)], col, sw=1.6)
    left, right = min(xa, xb), max(xa, xb)
    mid = (left + right) / 2
    # 文字放在箭头上方；太长就从较近的端点向外排，保证不越出画布
    tx = mid
    if tx - lw / 2 < M + 4:
        tx = M + 4 + lw / 2
    if tx + lw / 2 > W - M - 4:
        tx = W - M - 4 - lw / 2
    c.rect(tx - lw / 2 - 4, y - 21, lw + 8, 16, ("#ffffff", "#ffffff"), rx=3, sw=0)
    c.text(tx, y - 8, label, 12, INK, "middle")
    y += step_h

y = life_bot + 18
notes = [
    ("任一步失败：", "7 或 9 失败时调 NotifyRegistrationStatus(false)，registrar 收到后 os.Exit(1)，容器重启后从 1 重来。", ORANGE[0]),
    ("退避：", "同一个 socketPath 的 RegisterPlugin 失败后，goroutinemap 按 500ms 起、翻倍、上限 2m2s 退避。", MUTED),
]
for head, body, col in notes:
    c.text(M + 4, y, head, 12, col, bold=True)
    c.text(M + 4 + tw(head, 12) * 1.05 + 4, y, body, 12, MUTED)
    y += 20
c.h = int(y + 10)
c.save(out, shot)
