"""Scoreboard crop for the basketball score-timeline step: locate the board, cut the fouls row.

Needs only numpy and Pillow. Never raises: any failure returns None and the caller keeps its
existing strip crops.

  locate_board(img)          -> (x0, y0, x1, y1) box around the physical or overlay LED scoreboard, or None.
                                Anchors on the amber game clock, then requires a dark panel with red digits
                                below it.
  find_fouls_cut(board)      -> row to cut the board crop at (just above the white FOULS label strip), or
                                None when the board has no fouls row under the score digits.
  scoreboard_timeline_crop(img) -> PIL image of the board with the fouls row removed, the board unchanged
                                when it has no fouls row, or None when no board is found.
"""
from collections import deque
import io
import logging
from typing import Optional, Tuple

import numpy as np
from PIL import Image

logger = logging.getLogger(__name__)

_SCALE = 4


def _components(mask, min_px):
    H, W = mask.shape
    lab = np.zeros((H, W), np.int32)
    out, n = [], 0
    for y0, x0 in zip(*np.nonzero(mask)):
        if lab[y0, x0]:
            continue
        n += 1
        q = deque([(y0, x0)]); lab[y0, x0] = n; pts = []
        while q:
            cy, cx = q.popleft(); pts.append((cy, cx))
            for dy in (-2, -1, 0, 1, 2):
                for dx in (-2, -1, 0, 1, 2):
                    ny, nx = cy + dy, cx + dx
                    if 0 <= ny < H and 0 <= nx < W and mask[ny, nx] and not lab[ny, nx]:
                        lab[ny, nx] = n; q.append((ny, nx))
        if len(pts) >= min_px:
            py = [p[0] for p in pts]; px = [p[1] for p in pts]
            out.append((min(px), min(py), max(px) + 1, max(py) + 1))
    return out


def locate_board(img: Image.Image) -> Optional[Tuple[int, int, int, int]]:
    try:
        small = img.convert("RGB").resize((max(1, img.width // _SCALE), max(1, img.height // _SCALE)), Image.BILINEAR)
        a = np.asarray(small).astype(np.int16)
        r, g, b = a[..., 0], a[..., 1], a[..., 2]
        amb = (r > 190) & (g > 140) & (r > b + 70) & (g > b + 40) & (r >= g)
        red = (r > 100) & (r > g + 40) & (r > b + 30)
        dark = a.sum(axis=2) < 150
        H, W = amb.shape
        amb_d = np.zeros_like(amb)
        for sh in range(-7, 8):                     # merge the clock digits sideways only
            amb_d |= np.roll(amb, sh, axis=1)
        cands = []
        for x0, y0, x1, y1 in _components(amb_d, 20):
            yy, xx = np.nonzero(amb[y0:y1, x0:x1])
            if len(yy) * _SCALE * _SCALE < 300:      # too little amber to be a clock (full-resolution pixels)
                continue
            n = len(yy)
            x0, x1 = x0 + int(xx.min()), x0 + int(xx.max()) + 1
            y0, y1 = y0 + int(yy.min()), y0 + int(yy.max()) + 1
            w, h = x1 - x0, y1 - y0
            if not (1.8 <= w / max(h, 1) <= 7 and h >= 5):      # a clock is wide and short
                continue
            px0, px1 = max(0, x0 - int(w * 0.9)), min(W, x1 + int(w * 0.9))
            py1 = min(H, y1 + int(h * 4.2))
            if py1 <= y1:
                continue
            below_dark = float(dark[y1:py1, px0:px1].mean())
            below_red = int(red[y1:py1, px0:px1].sum())
            if below_dark < 0.35 or below_red < 25:
                continue
            cands.append((n, x0, y0, x1, y1, py1))
        if not cands:
            return None
        # the clock is the biggest amber block; the PLAYER FOUL / MATCH digits under it are smaller.
        # Take the topmost block that is at least 60% as big as the biggest.
        biggest = max(c[0] for c in cands)
        n, x0, y0, x1, y1, py1 = min((c for c in cands if c[0] >= 0.6 * biggest), key=lambda c: c[2])
        cw, ch = x1 - x0, y1 - y0
        bx0, bx1 = max(0, x0 - int(cw * 1.75)), min(W, x1 + int(cw * 1.75))
        by0, by1 = max(0, y0 - int(ch * 0.8)), min(H, py1 + int(ch * 0.8))
        return (bx0 * _SCALE, by0 * _SCALE, bx1 * _SCALE, by1 * _SCALE)
    except Exception:
        return None


def _bands(rows, minpix=4, minlen=6):
    out, inb, s = [], False, 0
    for y, v in enumerate(rows):
        if v >= minpix and not inb:
            s, inb = y, True
        if v < minpix and inb:
            if y - s >= minlen:
                out.append((s, y - 1))
            inb = False
    if inb and len(rows) - s >= minlen:
        out.append((s, len(rows) - 1))
    return out


def find_fouls_cut(board: Image.Image) -> Optional[int]:
    try:
        a = np.asarray(board.convert("RGB")).astype(int)
        H, W = a.shape[:2]
        r, g, b = a[..., 0], a[..., 1], a[..., 2]
        dark = (r + g + b) < 150
        cols = np.where(dark[int(H * 0.06):int(H * 0.8)].mean(axis=0) > 0.6)[0]
        if len(cols) < 20:
            return None
        x0, x1 = int(cols.min()), int(cols.max())
        sub = a[:, x0:x1 + 1]
        rs, gs, bs = sub[..., 0], sub[..., 1], sub[..., 2]
        red = (rs > 110) & (rs > gs + 50) & (rs > bs + 40)
        prof = red.sum(axis=1)
        segs = []
        for (s0, s1) in _bands(prof):
            seg = prof[s0:s1 + 1]
            if s1 - s0 > 0.22 * H and len(seg) > 20:            # score band fused to fouls band by a thin link
                lo, hi = int(len(seg) * 0.45), int(len(seg) * 0.85)
                v = lo + int(np.argmin(seg[lo:hi]))
                if seg[v] < 0.35 * min(seg[:v].max(), seg[v + 1:].max()):
                    segs += [(s0, s0 + v - 1), (s0 + v + 1, s1)]
                    continue
            segs.append((s0, s1))
        cand = [s for s in segs if 0.25 * H <= s[0] <= 0.65 * H]
        if not cand:
            return None
        score = max(cand, key=lambda s: s[1] - s[0])             # the score digits
        below = [s for s in segs if score[1] < s[0] < score[1] + 0.25 * H]
        if not below:
            return None                                          # no fouls row: leave the crop alone
        fouls = below[0]
        if fouls[0] - score[1] < 2:
            return None
        wht = (rs > 150) & (gs > 150) & (bs > 140)
        wp = wht.sum(axis=1)
        thr = 0.18 * (x1 - x0 + 1)
        cut = (score[1] + fouls[0]) // 2
        for y in range(score[1] + 1, fouls[0]):                  # start AFTER the score digits end
            if wp[y] >= thr and wp[y - 1] < thr:                 # first strong white row = the FOULS label
                cut = y - 2
                break
        return int(max(cut, score[1] + 3))                       # never cut into the score digits
    except Exception:
        return None


def scoreboard_timeline_crop(img: Image.Image) -> Optional[Image.Image]:
    box = locate_board(img)
    if box is None:
        return None
    board = img.convert("RGB").crop(box)
    cut = find_fouls_cut(board)
    if cut is None or cut < 8:
        return board
    return board.crop((0, 0, board.width, cut))

def crop_scoreboard(path: str, *, jpeg_quality: int = 92) -> Optional[bytes]:
    """Return the scoreboard crop (fouls row removed) as JPEG bytes, or None.

    This is the entry point the score-timeline worker calls. Never raises: None tells the
    caller to fall back to the existing overlay strips.
    """
    try:
        img = Image.open(path).convert("RGB")
        crop = scoreboard_timeline_crop(img)
        if crop is None:
            return None
        buf = io.BytesIO()
        crop.save(buf, format="JPEG", quality=int(jpeg_quality))
        return buf.getvalue()
    except Exception as e:  # a bad frame must never sink the score pass
        logger.warning("[scoreboard_crop] crop failed for %s: %s", path, e)
        return None
