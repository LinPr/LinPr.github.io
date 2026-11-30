"""csi 00 篇 1.2 节：演示部署（hostpath 单 Pod）与生产部署（nfs 的 Deployment + DaemonSet）对照。

用法：python3 tools/diagrams/csi/00_deploy_forms.py <out.svg> [shot.png]
"""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from svglib import Canvas, GRAY, GREEN, VIOLET, TEAL, ORANGE, INK, MUTED, tw  # noqa: E402

W = 1000
M = 36            # 左右边距
GAP = 24          # 两个节点框之间
NODE_W = (W - 2 * M - GAP) / 2
CHIP_H = 26
CHIP_GAP = 8


def chips_rows(items, max_w, fs=12.5):
    """把 (文字, 颜色) 列表排成多行，返回 [[(x_off, s, col, w)], ...]。"""
    rows, cur, x = [], [], 0
    for s, col in items:
        w = tw(s, fs) + 20
        if cur and x + w > max_w:
            rows.append(cur)
            cur, x = [], 0
        cur.append((x, s, col, w))
        x += w + CHIP_GAP
    if cur:
        rows.append(cur)
    return rows


def pod(c, x, y, w, head, sub, items, color=GRAY):
    """一个 Pod 框：标题、副标题、容器胶囊。返回高度。"""
    pad = 14
    rows = chips_rows(items, w - 2 * pad)
    h = pad + 18 + 18 + len(rows) * (CHIP_H + CHIP_GAP) + pad - CHIP_GAP + 4
    c.rect(x, y, w, h, color, rx=8, fill="#ffffff")
    c.text(x + pad, y + pad + 12, head, 13.5, INK, bold=True)
    c.text(x + pad, y + pad + 31, sub, 11.5, MUTED)
    cy = y + pad + 44
    for row in rows:
        for xo, s, col, cw in row:
            c.chip(x + pad + xo, cy, s, col)
        cy += CHIP_H + CHIP_GAP
    return h


def node_frame(c, x, y, w, h, name, note=None):
    c.rect(x, y, w, h, GRAY, rx=10, fill="#f8fafc", dash=False)
    c.text(x + 14, y + 22, name, 14, GRAY[0], bold=True)
    if note:
        c.text(x + w - 14, y + 22, note, 11.5, MUTED, "end")


def main(out, shot=None):
    c = Canvas(W, 10)
    c.title("驱动跑在哪台机器上：演示部署与生产部署",
            "绿色是驱动本体，紫色是替 Kubernetes 调驱动的 sidecar，青色是节点侧的注册与探针容器")

    host_items = [("hostpath", GREEN), ("node-driver-registrar", TEAL), ("liveness-probe", TEAL),
                  ("csi-attacher", VIOLET), ("csi-provisioner", VIOLET),
                  ("csi-resizer", VIOLET), ("csi-snapshotter", VIOLET)]
    ctrl_items = [("nfs", GREEN), ("liveness-probe", TEAL), ("csi-provisioner", VIOLET), ("csi-resizer", VIOLET),
                  ("csi-snapshotter", VIOLET)]
    node_items = [("nfs", GREEN), ("node-driver-registrar", TEAL), ("liveness-probe", TEAL)]

    inner = NODE_W - 28
    y = 92

    # ---- 上半：演示部署 ----
    c.text(M, y, "演示：csi-driver-host-path 的 deploy/kubernetes-latest（StatefulSet，replicas: 1）",
           13.5, ORANGE[0], bold=True)
    y += 14
    x1, x2 = M, M + NODE_W + GAP
    # 先算 Pod 高度
    tmp = Canvas(W, 10)
    ph = pod(tmp, 0, 0, inner, "", "", host_items)
    fh = 40 + ph + 14
    node_frame(c, x1, y, NODE_W, fh, "node-1")
    pod(c, x1 + 14, y + 36, inner, "Pod csi-hostpathplugin-0",
        "七个容器全在这一个 Pod 里，共享 /csi/csi.sock", host_items)
    node_frame(c, x2, y, NODE_W, fh, "node-2")
    empty = ["这台机器上没有驱动的任何容器：",
             "1. 没有 hostpathplugin 进程，也没有 csi.sock",
             "2. 没有 registrar 向本机 kubelet 报到",
             "3. CSINode node-2 存在，但 drivers 为空",
             "4. 调度器若选中这里，建卷会卡住（1.4 节）"]
    ey = y + 60
    for s in empty:
        c.text(x2 + 22, ey, s, 12.5, MUTED)
        ey += 22
    y += fh + 34

    # ---- 下半：生产部署 ----
    c.text(M, y, "生产：csi-driver-nfs（controller 用 Deployment，node 用 DaemonSet）",
           13.5, GREEN[0], bold=True)
    y += 14
    ch = pod(tmp, 0, 0, inner, "", "", ctrl_items)
    nh = pod(tmp, 0, 0, inner, "", "", node_items)
    fh1 = 40 + ch + 12 + nh + 14
    node_frame(c, x1, y, NODE_W, fh1, "node-1")
    pod(c, x1 + 14, y + 36, inner, "Deployment csi-nfs-controller 的 Pod",
        "全集群一份，落在哪台都行；只调存储后端，不碰本机挂载", ctrl_items)
    pod(c, x1 + 14, y + 36 + ch + 12, inner, "DaemonSet csi-nfs-node 的 Pod",
        "每台机器一份；只被本机 kubelet 调，负责挂载", node_items)
    node_frame(c, x2, y, NODE_W, fh1, "node-2")
    pod(c, x2 + 14, y + 36, inner, "DaemonSet csi-nfs-node 的 Pod",
        "每台机器一份；只被本机 kubelet 调，负责挂载", node_items)
    c.text(x2 + 22, y + 36 + nh + 36, "两台机器都有驱动进程和 registrar，", 12.5, MUTED)
    c.text(x2 + 22, y + 36 + nh + 58, "CSINode 都会登记 nfs.csi.k8s.io。", 12.5, MUTED)
    y += fh1 + 24

    c.h = int(y)
    c.save(out, shot)


if __name__ == "__main__":
    main(sys.argv[1] if len(sys.argv) > 1 else "/tmp/00-deploy-forms.svg",
         sys.argv[2] if len(sys.argv) > 2 else None)
