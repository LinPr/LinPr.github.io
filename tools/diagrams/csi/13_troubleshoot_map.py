"""csi 13：从 kubectl 看到的现象，一步步倒推到产生这条消息的函数。

输出 static/images/posts/csi/13-troubleshoot-map.svg
用法：python3 tools/diagrams/csi/13_troubleshoot_map.py [png]
"""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from svglib import Canvas, BLUE, VIOLET, TEAL, GREEN, ORANGE, GRAY, INK, MUTED, LINE, tw, wrap

W = 1000
COLS = [  # (x, w, 标题, 副标题, 颜色)
    (14, 236, "现象", "kubectl get / describe", GRAY),
    (258, 208, "先看哪个对象", "字段或事件", BLUE),
    (474, 236, "哪个组件", "函数", VIOLET),
    (718, 268, "消息出自哪里", "源码里的字符串", TEAL),
]
HEAD_Y, HEAD_H = 90, 46
PAD = 10
FS = 9.8

ROWS = [
    ("PVC Pending\n事件 WaitForFirstConsumer",
     "StorageClass.volumeBindingMode\nPVC 上没有 selected-node",
     "PV 控制器\nemitEventForUnboundDelayBindingClaim",
     "\"waiting for first consumer to be\ncreated before binding\""),
    ("PVC Pending\n事件 ExternalProvisioning",
     "PVC 注解 volume.kubernetes.io/\nstorage-provisioner",
     "PV 控制器\nprovisionClaim",
     "\"Waiting for a volume to be created\neither by the external provisioner …\""),
    ("PVC Pending\n事件 ProvisioningFailed",
     "PVC 事件文本；PV 是否出现",
     "external-provisioner\nprovisioner.Provision 的返回值",
     "lib 把 err.Error() 原样写进事件，\n即 \"rpc error: code = … desc = …\""),
    ("Pod Pending\n事件 FailedScheduling",
     "节点列表；FailedScheduling\n的 message",
     "kube-scheduler\nVolumeBinding.Filter",
     "\"node(s) didn't find available\npersistent volumes to bind\""),
    ("Pod ContainerCreating\n事件 FailedAttachVolume",
     "VolumeAttachment.status\nattached / attachError",
     "AD 控制器 reconciler\nreportMultiAttachError",
     "\"Waiting for detach for volume …\nVolume is already used by pod(s) pg-0\""),
    ("Pod ContainerCreating\n事件 FailedMount",
     "CSINode.spec.drivers\n节点 label 与 kubelet 的插件目录",
     "kubelet\ncsi_client.newCsiDriverClient",
     "\"driver name hostpath.csi.k8s.io not\nfound in the list of registered CSI\ndrivers\""),
    ("PVC 扩容卡住\nFileSystemResizePending",
     "PVC.status 的\nallocatedResourceStatuses\n与 PV.spec.capacity",
     "csi-resizer\nexpand_and_recover.go",
     "\"Unable to expand … because CSI driver\nonly supports offline expansion\""),
    ("PVC 一直 Terminating",
     "PVC.finalizers\n与引用它的 Pod",
     "pvc-protection\nprocessPVC",
     "\"Keeping PVC because it is being\nused\"（日志）"),
    ("PV 一直 Terminating",
     "PV.finalizers\n与 VolumeAttachment",
     "external-provisioner\ncanDeleteVolume",
     "\"persistentvolume … is still attached\nto node …, waiting for detach\""),
]


def cell_lines(text, w, fs=FS):
    out = text.split("\n")
    for s in out:
        if tw(s, fs) > w - 2 * PAD:
            raise SystemExit(f"cell overflow ({tw(s, fs):.0f} > {w - 2 * PAD}): {s}")
    return out


def main(out, shot=None):
    heights = []
    for row in ROWS:
        n = max(len(cell_lines(row[i], COLS[i][1])) for i in range(4))
        heights.append(max(46, n * FS * 1.5 + 2 * PAD + 6))
    top = HEAD_Y + HEAD_H + 10
    H = int(top + sum(heights) + 58)
    c = Canvas(W, H)
    c.title("从现象倒推：一条存储故障消息经过谁",
            "每一行是一类现象，从左往右依次是你要打开的下一个对象、组件和产生这条消息的代码")

    for x, w, head, sub, col in COLS:
        c.rect(x, HEAD_Y, w, HEAD_H, col, rx=7, sw=1.2)
        c.text(x + PAD, HEAD_Y + 20, head, 12, col[0], bold=True)
        c.text(x + PAD, HEAD_Y + 35, sub, 9, MUTED)

    y = top
    for i, row in enumerate(ROWS):
        h = heights[i]
        if i % 2 == 0:
            c.rect(14, y, W - 28, h, (LINE, "#f8fafc"), rx=4, sw=0.6)
        for j, (x, w, _head, _sub, col) in enumerate(COLS):
            rows = cell_lines(row[j], w)
            fs = FS if j != 0 else FS + 0.6
            if j == 0:
                c.text(x + PAD, y + PAD + 11, rows[0], fs, INK, bold=True)
                c.lines(x + PAD, y + PAD + 11 + fs * 1.6, rows[1:], FS, MUTED)
            elif j == 3:
                for k, s in enumerate(rows):
                    c.text(x + PAD, y + PAD + 11 + k * FS * 1.5, s, FS, col[0])
            else:
                c.text(x + PAD, y + PAD + 11, rows[0], fs, INK)
                c.lines(x + PAD, y + PAD + 11 + fs * 1.6, rows[1:], FS, MUTED)
            if j < 3:
                c.line(x + w, y + 6, x + w, y + h - 6, color=LINE, sw=0.8)
        y += h

    c.line(14, top, W - 14, top, color=LINE, sw=1)
    c.text(14, H - 30, "前四行发生在 Pod 跑起来之前，后五行发生在跑起来之后或删除阶段；"
                       "事件在 kubectl describe 里按 reason 找，日志按右列字符串找。", 10, MUTED)
    c.text(W - 14, H - 30, "「…」省略的是 runtime 拼进去的对象名或字段值", 10, MUTED, "end")
    c.save(out, shot)


if __name__ == "__main__":
    out = os.path.join(os.path.dirname(__file__), "..", "..", "..",
                       "static", "images", "posts", "csi", "13-troubleshoot-map.svg")
    shot = sys.argv[1] if len(sys.argv) > 1 else None
    main(os.path.abspath(out), shot)
