"""csi 17：pg-0 在 EKS 上从 PVC 到容器可写的时序（aws-ebs-csi-driver）。

运行：
    python3 tools/diagrams/csi/17_ebs_attach_stage.py static/images/posts/csi/17-ebs-attach-stage.svg /tmp/17.png
"""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
from svglib import BLUE, GRAY, GREEN, INK, MUTED, ORANGE, TEAL, VIOLET, Canvas, tw  # noqa: E402

out = sys.argv[1] if len(sys.argv) > 1 else "/tmp/17-ebs-attach-stage.svg"
shot = sys.argv[2] if len(sys.argv) > 2 else None

lanes = [
    ("sched", "kube-|scheduler", BLUE, "控制面"),
    ("prov", "external-|provisioner", VIOLET, "Deployment"),
    ("ctrl", "ebs-plugin|(controller)", GREEN, "Deployment"),
    ("ec2", "EC2 API", GRAY, "AWS"),
    ("ad", "AD 控制器", BLUE, "控制面"),
    ("att", "external-|attacher", VIOLET, "Deployment"),
    ("kubelet", "kubelet", BLUE, "node-1"),
    ("node", "ebs-plugin|(node)", GREEN, "DaemonSet"),
]
W = 1000
M = 20
lane_w = (W - 2 * M) / len(lanes)
X = {k: M + lane_w * (i + 0.5) for i, (k, _, _, _) in enumerate(lanes)}

# 阶段名, [(from, to, 文字, 颜色, 是否返回)]
phases = [
    ("建卷", TEAL, [
        ("sched", "prov", "1 PVC 注解 selected-node=node-1", BLUE[0], False),
        ("prov", "ctrl", "2 CreateVolume（preferred 首项 zone=us-east-1a）", VIOLET[0], False),
        ("ctrl", "ec2", "3 CreateVolume API（gp3, AZ=us-east-1a）", GREEN[0], False),
        ("ec2", "ctrl", "4 vol-0a1b2c3d4e5f67890：creating → available", GRAY[0], True),
        ("ctrl", "prov", "5 VolumeId + accessible_topology（zone=us-east-1a）", GREEN[0], True),
    ]),
    ("附着", VIOLET, [
        ("sched", "ad", "6 PV/PVC 绑定，Pod 绑定到 node-1", BLUE[0], False),
        ("ad", "att", "7 建 VolumeAttachment（nodeName=node-1）", BLUE[0], False),
        ("att", "ctrl", "8 ControllerPublishVolume（node_id=i-0123456789abcdef0）", VIOLET[0], False),
        ("ctrl", "ec2", "9 AttachVolume（Device=/dev/xvdaa）", GREEN[0], False),
        ("ctrl", "ec2", "10 DescribeVolumes 轮询：attaching → attached", GREEN[0], False),
        ("ctrl", "att", "11 publish_context = {devicePath: /dev/xvdaa}", GREEN[0], True),
        ("att", "ad", "12 VA status.attached=true + attachmentMetadata", VIOLET[0], True),
    ]),
    ("节点挂载", GREEN, [
        ("ad", "kubelet", "13 volumesAttached 写入 node-1；kubelet 从 VA 读 publish_context", BLUE[0], False),
        ("kubelet", "node", "14 NodeStageVolume：找设备、mkfs.ext4、挂 globalmount", BLUE[0], False),
        ("kubelet", "node", "15 NodePublishVolume：bind 到 Pod 目录", BLUE[0], False),
        ("node", "kubelet", "16 OK → 容器启动，数据目录可写", GREEN[0], True),
    ]),
]

c = Canvas(W, 10)
c.title("pg-0 在 EKS 上从 PVC 到容器可写",
        "编号即先后；实线是调用，虚线是返回；括号里是请求或响应中的关键字段")

top = 92
head_h = 54
for k, name, col, tag in lanes:
    parts = name.split("|")
    w = min(lane_w - 8, max(tw(p_, 12.5) for p_ in parts) * 1.1 + 20)
    x = X[k] - w / 2
    c.rect(x, top, w, head_h, col, rx=8)
    y0 = top + head_h / 2 + 4.5 - (len(parts) - 1) * 8
    for i, p_ in enumerate(parts):
        c.text(X[k], y0 + i * 16, p_, 12.5, col[0], "middle", True)
    c.text(X[k], top + head_h + 15, tag, 11, MUTED, "middle")

step_h = 38
phase_gap = 34
y = top + head_h + 30
life_top = top + head_h + 20
# 先算总高度，画生命线
total = sum(len(s) for _, _, s in phases) * step_h + len(phases) * phase_gap
life_bot = y + total
for k, _, _, _ in lanes:
    c.line(X[k], life_top, X[k], life_bot, "#cbd5e1", 1.2, dash=True)

for pname, pcol, steps in phases:
    # 阶段分隔条
    c.line(M, y, W - M, y, pcol[0], 1, dash=True)
    cw = tw(pname, 12) + 18
    c.rect(M, y - 10, cw, 20, pcol, rx=10, sw=1)
    c.text(M + cw / 2, y + 4.5, pname, 12, pcol[0], "middle", True)
    y += phase_gap
    for a, b, label, col, ret in steps:
        xa, xb = X[a], X[b]
        lw = tw(label, 12) * 1.06
        c.arrow([(xa, y), (xb + (-6 if xb > xa else 6), y)], col, sw=1.6, dash=ret)
        left, right = min(xa, xb), max(xa, xb)
        tx = (left + right) / 2
        if tx - lw / 2 < M + 4:
            tx = M + 4 + lw / 2
        if tx + lw / 2 > W - M - 4:
            tx = W - M - 4 - lw / 2
        c.rect(tx - lw / 2 - 4, y - 21, lw + 8, 16, ("#ffffff", "#ffffff"), rx=3, sw=0)
        c.text(tx, y - 8, label, 12, INK, "middle")
        y += step_h

y = life_bot + 22
notes = [
    ("对照 hostpath：", "8 由 trivialHandler 直接标记 attached，不调驱动；9–11 不存在；14 只往 state.json 记一条路径。", MUTED),
    ("卡住时：", "10 若 attaching 超过 90 秒，驱动主动 DetachVolume 并返回错误；AD 控制器 2 分钟等不到 attached 就报 FailedAttachVolume。", ORANGE[0]),
]
for head, body, col in notes:
    c.text(M + 4, y, head, 12, col, bold=True)
    c.text(M + 4 + tw(head, 12) * 1.05 + 4, y, body, 12, MUTED)
    y += 20
c.h = int(y + 10)
c.save(out, shot)
