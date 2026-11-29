"""第 05 篇的组件交接图：selected-node 到 CreateVolume 再到 PV。

输出 static/images/posts/csi/05-provisioner-flow.svg
用法：python3 tools/diagrams/csi/05_provisioner_flow.py [png]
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
    c = Canvas(W, 940)
    c.title("external-provisioner：从 selected-node 到一块 PV",
            "左边是 sidecar 内部的五步，右边是每一步读写的 API 对象；宿主机的路径只是驱动的事，sidecar 不关心")

    lx, lw = 20, 470
    rx, rw = 560, 420

    # 顶部输入
    inputs = [
        ("PVC demo/data-pg-0", ["selected-node: node-1", "storage-provisioner:", "hostpath.csi.k8s.io"], TEAL),
        ("StorageClass csi-hostpath-sc", ["provisioner、parameters: kind=fast", "reclaimPolicy: Delete"], TEAL),
        ("CSINode node-1", ["topologyKeys: topology.hostpath.csi/node", "驱动注册在 node-1"], TEAL),
    ]
    ih = max(need_h(r) for _, r, _ in inputs)
    iw = 330
    for i, (head, rows, col) in enumerate(inputs):
        card(c, lx + i * 0, 96 + i * (ih + 12), iw, head, rows, col)
    note(c, lx + iw + 12, 96 + ih, "informer 缓存")
    note(c, lx + iw + 12, 96 + ih + 18, "（sidecar 只读）")

    # 中间主链
    steps = [
        ("shouldProvision", ["PVC 没绑定 + 注解是自己的驱动名",
                             "WaitForFirstConsumer 还要求 selected-node 非空"], BLUE, False),
        ("prepareProvision", ["makeVolumeName → pvc-<uid>",
                              "capacity_range、volume_capabilities",
                              "GenerateAccessibilityRequirements"], BLUE, False),
        ("CreateVolume（gRPC）", ["要求幂等：同名同参数必须返回同一块卷",
                                  "hostpath 用 state.json 查，nfs 用目录"], VIOLET, False),
        ("构造 PV 对象", ["spec.csi.volumeHandle、nodeAffinity",
                          "claimRef、reclaimPolicy、provisioned-by"], GREEN, False),
        ("StoreVolume", ["POST PersistentVolume",
                          "失败按错误码决定重试方式"], GREEN, False),
    ]
    y = 96 + 3 * (ih + 12) + 10
    pos = []
    for head, rows, col, dash in steps:
        h = card(c, lx, y, lw, head, rows, col, dash=dash)
        pos.append((y, h))
        y += h + 34
    for i in range(len(pos) - 1):
        y1, h1 = pos[i]
        y2, _ = pos[i + 1]
        c.arrow([(lx + lw / 2, y1 + h1), (lx + lw / 2, y2 - 4)])

    # 右列：对应产物
    right = [
        ("不满足就返回 false", ["调度器继续等；PVC 停在 Pending",
                                "provisioner 不进这一步"], GRAY),
        ("CreateVolumeRequest", ["name: pvc-7c1e2b3a-...",
                                 "capacity_range.required_bytes: 5368709120",
                                 "parameters: kind=fast（前缀键已剥离）",
                                 "accessibility_requirements.requisite"], TEAL),
        ("CreateVolumeResponse", ["volume_id: 8f1c...（驱动的编码）",
                                  "capacity_bytes: 5368709120",
                                  "accessible_topology: 本节点"], TEAL),
        ("PersistentVolume", ["pvc-7c1e2b3a-...",
                              "nodeAffinity In [node-1]", "claimRef → data-pg-0"], TEAL),
        ("PV 控制器接手（06 篇）", ["watch 到新 PV，claimRef 指向 data-pg-0", "给 PVC 写 volumeName 与 bind-completed"], GRAY),
    ]
    ry = pos[0][0]
    rpos = []
    for head, rows, col in right:
        h = card(c, rx, ry, rw, head, rows, col, dash=True)
        rpos.append((ry, h))
        ry += h + 30
    for i in range(len(rpos)):
        yl, hl = pos[i]
        yr, hr = rpos[i]
        c.arrow([(lx + lw, yl + hl / 2), (rx - 4, yr + hr / 2)], dash=True)

    # 失败回执
    fy = pos[4][0] + pos[4][1] + 26
    card(c, lx, fy, lw, "错误码 → 重试语义（checkError）",
         ["ResourceExhausted + 可重排 → 删 selected-node",
          "Canceled/DeadlineExceeded/Unavailable/Aborted → 后台重试",
          "其余 → 结束本轮，等下次事件"], ORANGE)
    c.arrow([(lx + lw / 2, pos[4][0] + pos[4][1]), (lx + lw / 2, fy - 4)], color=ORANGE[0], dash=True)

    c.h = int(max(fy + need_h(["a", "b", "c"]), rpos[-1][0] + rpos[-1][1]) + 28)
    c.save(out, shot)


if __name__ == "__main__":
    root = os.path.join(os.path.dirname(__file__), "..", "..", "..")
    out = os.path.join(root, "static/images/posts/csi/05-provisioner-flow.svg")
    main(out, sys.argv[1] if len(sys.argv) > 1 else None)
