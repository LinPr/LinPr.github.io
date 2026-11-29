"""csi 03~05 篇共用的小工具：手工分行的卡片，并检查每行是否超出卡片宽度。"""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from svglib import MUTED, tw  # noqa: E402

PAD = 14


def card(c, x, y, w, head, rows, col, h=None, dash=False, fs=12.5, hfs=14):
    """标题 + 手工分行正文。返回高度；任何一行超宽直接报错。"""
    for s, f in [(head, hfs * 1.08)] + [(r, fs) for r in rows]:
        if tw(s, f) > w - 2 * PAD:
            raise SystemExit(f"text overflow ({tw(s, f):.0f} > {w - 2 * PAD}): {s}")
    need = PAD + hfs + 10 + len(rows) * fs * 1.45 + PAD - 2
    h = h or need
    if h < need:
        raise SystemExit(f"card too short: {head}")
    c.rect(x, y, w, h, col, dash=dash)
    c.text(x + PAD, y + PAD + hfs - 2, head, hfs, col[0], bold=True)
    c.lines(x + PAD, y + PAD + hfs + 18, rows, fs, MUTED)
    return h


def need_h(rows, fs=12.5, hfs=14):
    return PAD + hfs + 10 + len(rows) * fs * 1.45 + PAD - 2
