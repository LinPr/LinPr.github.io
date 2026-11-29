"""第 08 篇的路径图：staging、target 与两份 vol_data.json 怎么算出来。

输出 static/images/posts/csi/08-stage-publish.svg
用法：python3 tools/diagrams/csi/08_stage_publish.py [png]
"""
import os
import sys

sys.path.insert(0, os.path.dirname(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from svglib import Canvas, BLUE, VIOLET, TEAL, GRAY, GREEN, ORANGE, MUTED, INK, LINE  # noqa: E402
from _cards import card, need_h, PAD  # noqa: E402

W = 1000


def note(c, x, y, s, anchor="start"):
    c.text(x, y, s, 11.5, MUTED, anchor)


def pathcard(c, x, y, w, head, rows, col, fs=11):
    h = PAD + 13.5 + 10 + len(rows) * fs * 1.4 + PAD - 4
    c.rect(x, y, w, h, col, rx=6)
    c.text(x + PAD, y + PAD + 11.5, head, 13.5, col[0], bold=True)
    yy = y + PAD + 13.5 + 16
    for r in rows:
        c.text(x + PAD, yy, r, fs, INK)
        yy += fs * 1.4
    return h


def main(out, shot=None):
    c = Canvas(W, 800)
    c.title("两级挂载的三个名字都由 kubelet 算出来",
            "staging 用 sha256(volumeHandle)，target 用 Pod UID 与 PV 名；驱动只按拿到的路径动作，不自己拼")

    # 第一行：输入
    y1 = 96
    w1 = [300, 300, 300]
    xs1 = [20, 355, 690]
    r1 = [
        ("PersistentVolume", ["volumeHandle:", "2b8f6f4e-9d3c-11f0-9a1e-", "  3a7c5d2e1b40",
                              "driver: hostpath.csi.k8s.io",
                              "accessModes: [ReadWriteOnce]"], TEAL),
        ("Pod demo/pg-0", ["UID:", "a3f6d2c8-1b4e-4f7a-9c05-", "  6d8e2b1f4a77",
                           "volumeMounts: data", "  → /var/lib/postgresql/data"], TEAL),
        ("CSIDriver hostpath.csi.k8s.io", ["podInfoOnMount: true", "fsGroupPolicy: File",
                                           "节点能力：STAGE_UNSTAGE_VOLUME"], TEAL),
    ]
    h1 = max(need_h(r) for _, r, _ in r1)
    for x, w, (head, rows, col) in zip(xs1, w1, r1):
        card(c, x, y1, w, head, rows, col, h=h1)

    # 第二行：算式
    y2 = y1 + h1 + 66
    f1 = ["<pluginDir>/kubernetes.io/csi/",
          "<driver>/",
          "sha256(volumeHandle)/globalmount",
          "",
          "sha256(\"2b8f6f4e-...1b40\")",
          "= e24ff4965f34d992...1a33"]
    f2 = ["<podDir>/pods/<podUID>/volumes/",
          "kubernetes.io~csi/",
          "<pv name>/mount",
          "",
          "EscapeQualifiedName 把 / 换成 ~",
          "PV 名 = pvc-7c1e2b3a-..."]

    hf1 = card(c, 20, y2, 460, "makeDeviceMountPath(spec)", f1, BLUE)
    hf2 = card(c, 520, y2, 460, "getTargetPath(uid, specVolumeID, host)", f2, BLUE)
    c.arrow([(170, y1 + h1), (170, y2 - 4)])
    note(c, 178, y1 + h1 + 26, "MountDevice")
    c.arrow([(600, y1 + h1), (600, y2 - 4)])
    note(c, 608, y1 + h1 + 26, "SetUpAt")

    # 第三行：真实路径
    y3 = y2 + max(hf1, hf2) + 56
    p1 = ["/var/lib/kubelet/plugins/kubernetes.io/csi/",
          "hostpath.csi.k8s.io/",
          "e24ff4965f34d9923c9f87817f8ff495",
          "5f2cb5d0a77b1ccab5f9fc2bc1051a33/globalmount"]
    p2 = ["/var/lib/kubelet/pods/",
          "a3f6d2c8-1b4e-4f7a-9c05-6d8e2b1f4a77/",
          "volumes/kubernetes.io~csi/",
          "pvc-7c1e2b3a-5d4f-4e8a-9b6c-2f1d0e9a8b7c/mount"]
    hp1 = pathcard(c, 20, y3, 460, "staging 路径（NodeStage 的入参）", p1, VIOLET)
    hp2 = pathcard(c, 520, y3, 460, "target 路径（NodePublish 的入参）", p2, VIOLET)
    c.arrow([(250, y2 + hf1), (250, y3 - 4)])
    c.arrow([(750, y2 + hf2), (750, y3 - 4)])

    # 第四行：vol_data.json
    y4 = y3 + max(hp1, hp2) + 52
    v1 = ["<staging 父目录>/vol_data.json", "volumeHandle / driverName /", "specVolID / volumeLifecycleMode"]
    v2 = ["<target 父目录>/vol_data.json", "多 nodeName 与 attachmentID"]
    hv1 = pathcard(c, 20, y4, 460, "MountDevice 写", v1, ORANGE)
    hv2 = pathcard(c, 520, y4, 460, "SetUpAt 写", v2, ORANGE)
    c.arrow([(150, y3 + hp1), (150, y4 - 4)])
    c.arrow([(650, y3 + hp2), (650, y4 - 4)])

    # 第五行：驱动动作
    y5 = y4 + max(hv1, hv2) + 56
    d1 = ["NodeStageVolume：只把 staging 路径", "记进 state.json，不挂载",
          "NodePublishVolume：bind <dataDir>/<id>", "到 target（挂载传播 Bidirectional）"]
    d2 = ["NodeStageVolume：Unimplemented，kubelet", "在 MountDevice 里就跳过",
          "NodePublishVolume：exec mount -t nfs", "server:/<subDir> 挂到 target，超时 110s"]
    hd1 = card(c, 20, y5, 460, "hostpath.csi.k8s.io", d1, GREEN)
    hd2 = card(c, 520, y5, 460, "nfs.csi.k8s.io", d2, GRAY)

    c.h = int(y5 + max(hd1, hd2) + 30)
    c.save(out, shot)


if __name__ == "__main__":
    root = os.path.join(os.path.dirname(__file__), "..", "..", "..")
    out = os.path.join(root, "static/images/posts/csi/08-stage-publish.svg")
    main(out, sys.argv[1] if len(sys.argv) > 1 else None)
