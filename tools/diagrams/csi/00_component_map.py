"""csi 00：组件地图。所有组件只和 kube-apiserver 上的对象打交道，驱动只被 sidecar 和 kubelet 通过 gRPC 调用。

运行：
    python3 tools/diagrams/csi/00_component_map.py static/images/posts/csi/00-component-map.svg /tmp/00.png
"""
import os
import re
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
from svglib import BLUE, GRAY, GREEN, INK, MUTED, ORANGE, TEAL, VIOLET, Canvas, tw  # noqa: E402

out = sys.argv[1] if len(sys.argv) > 1 else "/tmp/00-component-map.svg"
shot = sys.argv[2] if len(sys.argv) > 2 else None


def wrap_words(s, fs, max_w):
    """英文单词、路径整体换行，中文逐字换行。"""
    lines, cur = [], ""
    for tok in re.findall(r"[A-Za-z0-9_/.:+\-]+|.", s):
        if cur and tok not in "，。；：、）" and tw(cur + tok, fs) > max_w:
            lines.append(cur.rstrip())
            cur = tok.lstrip()
        else:
            cur += tok
    if cur:
        lines.append(cur)
    return lines


HEAD_FS, BODY_FS, PAD = 13.5, 12, 12


def card_h(w, body):
    rows = wrap_words(body, BODY_FS, (w - 2 * PAD) * 0.93)
    return PAD + HEAD_FS + 8 + len(rows) * BODY_FS * 1.45 + PAD - 2, rows


def card(c, x, y, w, h, head, rows, color, dash=False):
    c.rect(x, y, w, h, color, dash=dash)
    c.text(x + PAD, y + PAD + HEAD_FS - 1, head, HEAD_FS, color[0], bold=True)
    c.lines(x + PAD, y + PAD + HEAD_FS + 19, rows, BODY_FS, MUTED)


def row_of_cards(c, x0, y, total_w, gap, items):
    """一行等宽卡片，高度取最大值。返回 (每张卡片的中心 x 列表, 行高)。"""
    n = len(items)
    w = (total_w - gap * (n - 1)) / n
    hs = [card_h(w, body) for _, body, _, _ in items]
    h = max(hh for hh, _ in hs)
    centers = []
    for i, (head, _, color, dash) in enumerate(items):
        x = x0 + i * (w + gap)
        card(c, x, y, w, h, head, hs[i][1], color, dash)
        centers.append(x + w / 2)
    return centers, h, w


W = 1000
M = 20
c = Canvas(W, 10)  # 高度最后再定
c.title("组件地图：谁读写哪个对象，谁调用驱动",
        "上半部分的组件互相不调用，只读写 kube-apiserver 上的对象；驱动的 gRPC 只被 sidecar 和 kubelet 调用")

# ---------- 控制平面 ----------
y = 84
grp_top = y
c.text(M + 12, y + 20, "控制平面：kube-controller-manager 与 kube-scheduler", 13, INK, bold=True)
y += 32
cp_items = [
    ("StatefulSet 控制器", "按 volumeClaimTemplates 创建 PVC data-pg-0，再创建 Pod pg-0", BLUE, False),
    ("PV 控制器", "WFFC 下先等待；写 storage-provisioner 注解；PV 出现后把 PV 与 PVC 双向绑定", BLUE, False),
    ("kube-scheduler", "VolumeBinding 为 pg-0 选中 node-1，给 PVC 写 selected-node；最后写 spec.nodeName", BLUE, False),
    ("AD 控制器", "按 Pod 所在节点为卷创建 VolumeAttachment，汇总到 node.status.volumesAttached", BLUE, False),
]
cp_cx, cp_h, _ = row_of_cards(c, M + 12, y, W - 2 * M - 24, 14, cp_items)
y += cp_h + 14
c.rect(M, grp_top, W - 2 * M, y - grp_top, (BLUE[0], "#ffffff"), rx=10, dash=False, sw=1)
# 把分组框放到卡片下面：重排 items
grp = c.items.pop()
c.items.insert(c.items.index(next(i for i in c.items if "控制平面：" in i)), grp)

# ---------- apiserver ----------
gap_arrow = 46
api_top = y + gap_arrow
api_pad = 14
objs1 = [("StatefulSet pg", GRAY), ("Pod pg-0", GRAY), ("StorageClass csi-hostpath-sc", GRAY),
         ("PVC data-pg-0", GREEN), ("PV pvc-7c1e2b3a-…", GREEN)]
objs2 = [("VolumeAttachment csi-…", ORANGE), ("CSINode node-1", TEAL), ("Node node-1", TEAL),
         ("CSIDriver hostpath.csi.k8s.io", TEAL), ("VolumeSnapshot", VIOLET)]
api_h = 32 + 26 + 10 + 26 + api_pad
c.rect(M, api_top, W - 2 * M, api_h, GRAY, rx=10, sw=1.4)
c.text(M + 14, api_top + 22, "kube-apiserver", 14, GRAY[0], bold=True)
c.text(M + 14 + tw("kube-apiserver", 14) * 1.05 + 10, api_top + 22,
       "唯一的交接面：所有组件 watch 这里的对象，写回字段、注解和 status", 12, MUTED)


def chip_row(objs, yy):
    ws = [tw(s, 12.5) * 1.12 + 22 for s, _ in objs]
    gap = (W - 2 * M - 28 - sum(ws)) / (len(objs) - 1)
    assert gap > 8, gap
    x = M + 14
    for (s, col), w in zip(objs, ws):
        c.rect(x, yy, w, 26, col, rx=13, sw=1)
        c.text(x + w / 2, yy + 17.5, s, 12.5, col[0], "middle")
        x += w + gap


chip_row(objs1, api_top + 34)
chip_row(objs2, api_top + 34 + 36)
api_bot = api_top + api_h

# 控制平面 -> apiserver 的箭头（双向：watch 与写回）
for cx in cp_cx:
    c.arrow([(cx - 8, grp_top + 32 + cp_h + 14), (cx - 8, api_top - 2)])
    c.arrow([(cx + 8, api_top), (cx + 8, grp_top + 32 + cp_h + 16)])
c.text(cp_cx[0] + 16, api_top - gap_arrow / 2 + 4, "watch ↑ / 写回 ↓", 11.5, MUTED)

# ---------- 下半部分：驱动 controller 端、node-1 ----------
y = api_bot + gap_arrow
low_top = y
col_gap = 18
left_w = (W - 2 * M - col_gap) * 0.54
right_w = W - 2 * M - col_gap - left_w
lx, rx = M, M + left_w + col_gap
inner = 12

c.text(lx + inner, y + 20, "驱动 controller 端 Pod", 13, INK, bold=True)
c.text(lx + inner + tw("驱动 controller 端 Pod", 13) + 10, y + 20,
       "hostpath：StatefulSet；nfs：Deployment", 11.5, MUTED)
c.text(rx + inner, y + 20, "node-1", 13, INK, bold=True)
c.text(rx + inner + tw("node-1", 13) + 10, y + 20, "kubelet 与 node 端的驱动 Pod", 11.5, MUTED)
y += 32

side_items = [
    ("external-provisioner", "看到 selected-node 后调 CreateVolume，创建 PV", VIOLET, False),
    ("external-attacher", "处理 VolumeAttachment，调 ControllerPublishVolume，写 status.attached", VIOLET, False),
    ("external-resizer", "PVC 请求变大时调 ControllerExpandVolume", VIOLET, True),
    ("external-snapshotter", "VolumeSnapshotContent 出现时调 CreateSnapshot", VIOLET, True),
]
sw_ = (left_w - 2 * inner - 12) / 2
hs = [card_h(sw_, b) for _, b, _, _ in side_items]
sh = max(h for h, _ in hs)
side_cx = []
for i, (head, _, col, dash) in enumerate(side_items):
    xx = lx + inner + (i % 2) * (sw_ + 12)
    yy = y + (i // 2) * (sh + 12)
    card(c, xx, yy, sw_, sh, head, hs[i][1], col, dash)
    side_cx.append((xx + sw_ / 2, yy))
y_side_end = y + 2 * sh + 12

# node 侧先算高度，两边驱动卡片对齐到同一行
nw = right_w - 2 * inner
k_h, k_rows = card_h(nw, "DSW/ASW + reconciler：等 VolumeAttachment 变 attached，再调 NodeStageVolume、NodePublishVolume")
p_h, p_rows = card_h(nw, "watch plugins_registry/，GetInfo 后调 NodeGetInfo，写 CSINode 与 Node 注解")
r_h, r_rows = card_h(nw, "在 plugins_registry/ 放 hostpath.csi.k8s.io-reg.sock，应答 GetInfo")
pm_y = y + k_h + 12
reg_y = pm_y + p_h + 12
drv_y = max(y_side_end, reg_y + r_h) + 44
drv_h, drv_rows = card_h(left_w - 2 * inner, "Identity + Controller service，监听 unix:///csi/csi.sock")
card(c, lx + inner, drv_y, left_w - 2 * inner, drv_h, "CSI 驱动（controller 端）", drv_rows, GREEN)

# node 侧
card(c, rx + inner, y, nw, k_h, "kubelet VolumeManager", k_rows, BLUE)
card(c, rx + inner, pm_y, nw, p_h, "kubelet pluginmanager", p_rows, BLUE)
card(c, rx + inner, reg_y, nw, r_h, "node-driver-registrar", r_rows, VIOLET)
ndrv_y = drv_y
nd_h, nd_rows = card_h(nw, "Identity + Node service，同一个 csi.sock")
card(c, rx + inner, ndrv_y, nw, nd_h, "CSI 驱动（node 端）", nd_rows, GREEN)

low_bot = max(drv_y + drv_h, ndrv_y + nd_h) + 14
c.rect(lx, low_top, left_w, low_bot - low_top, (VIOLET[0], "#ffffff"), rx=10, sw=1)
c.rect(rx, low_top, right_w, low_bot - low_top, (BLUE[0], "#ffffff"), rx=10, sw=1)
# 分组框放到最底层（标题文字之前）
for _ in range(2):
    g = c.items.pop()
    idx = c.items.index(next(i for i in c.items if "驱动 controller 端 Pod" in i))
    c.items.insert(idx, g)

# sidecar -> apiserver
for cx, yy in side_cx[:2]:
    c.arrow([(cx, low_top), (cx, api_bot + 2)])
    c.arrow([(cx + 14, api_bot), (cx + 14, low_top - 2)])
c.text(side_cx[1][0] + 24, api_bot + gap_arrow / 2 + 4, "四个 sidecar 都 watch 并写回", 11.5, MUTED)
kx = rx + inner + nw / 2
c.arrow([(kx, low_top), (kx, api_bot + 2)])
c.arrow([(kx + 14, api_bot), (kx + 14, low_top - 2)])

# sidecar -> 驱动：gRPC
for cx, yy in side_cx[2:]:
    c.arrow([(cx, yy + sh), (cx, drv_y - 2)], GREEN[0])
c.text(lx + inner, drv_y - 12, "gRPC：/csi/csi.sock", 11.5, GREEN[0])

# kubelet / registrar -> 驱动 node 端
kxl = rx + inner + 26
c.arrow([(kxl, reg_y + r_h), (kxl, ndrv_y - 2)], GREEN[0])
c.text(kxl + 10, reg_y + r_h + 18, "gRPC：registrar 调 GetPluginInfo；", 11.5, GREEN[0])
c.text(kxl + 10, reg_y + r_h + 34, "kubelet 调 NodeGetInfo、NodeStage/Publish", 11.5, GREEN[0])

H = int(low_bot + 22)
c.h = H
c.save(out, shot)
