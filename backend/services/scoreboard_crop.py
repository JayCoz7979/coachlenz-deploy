"""Tight basketball-scoreboard crop for the dedicated score-timeline vision pass.

Finds the on-court LED / graphic scoreboard panel in a frame and returns a crop
that stops just above the team-fouls row, so the score-reading model never sees
the foul digits. In our eval the model kept reading the foul count as the score;
cutting the fouls row off at the source is what drove wrong reads to zero.

Pure numpy + Pillow, heuristic, and defensive: it never raises and returns None
whenever a board is not confidently found, so the caller can fall back to the
existing overlay strips with no behaviour change.

Geometry of a standard basketball scoreboard panel, top to bottom:

    [ amber game clock ]            wide, bright amber digits (the anchor)
    [ HOME score ][ AWAY score ]    the tallest red digit row, mid panel
    [ white "FOULS" labels ]        a thin light band
    [ amber / red foul counts ]     smaller digits, lower

We anchor on the amber game clock, confirm a dark panel with red digits beneath
it, locate the tallest (densest) red row as the score, and if a second red row
(the fouls) sits below it we cut the crop in the gap above the fouls, never into
the score digits. No fouls row means the board is returned uncut; no board at all
means None.
"""
from __future__ import annotations

import io
import logging
from typing import Optional, Tuple

logger = logging.getLogger(__name__)

# Detection runs on a copy scaled to roughly this width; results map back to native
# pixels for the final crop so the model still gets full-resolution digits.
_DETECT_W = 320

Box = Tuple[int, int, int, int]  # (left, top, right, bottom) in native pixels


def crop_scoreboard(path: str, *, jpeg_quality: int = 92) -> Optional[bytes]:
    """Return a tight scoreboard crop (fouls row removed) as JPEG bytes, or None.

    Never raises. Returns None whenever a board is not confidently found so the
    caller can fall back to the existing overlay strips.
    """
    try:
        from PIL import Image
        img = Image.open(path).convert("RGB")
        box = _find_board_box(img)
        if box is None:
            return None
        left, top, right, bottom = box
        crop = img.crop((left, top, right, bottom))
        buf = io.BytesIO()
        crop.save(buf, format="JPEG", quality=int(jpeg_quality))
        return buf.getvalue()
    except Exception as e:  # a bad frame must never sink the score pass
        logger.warning("[scoreboard_crop] crop failed for %s: %s", path, e)
        return None


def _runs(flags) -> list:
    """Contiguous True runs in a 1-D boolean array as (start, end_exclusive)."""
    import numpy as np
    flags = np.asarray(flags, dtype=bool)
    if not flags.any():
        return []
    edges = np.flatnonzero(np.diff(np.concatenate(([False], flags, [False])).astype(np.int8)))
    return [(int(edges[i]), int(edges[i + 1])) for i in range(0, len(edges), 2)]


def _find_board_box(img) -> Optional[Box]:
    """Locate the scoreboard panel and return the native-pixel crop box with the
    fouls row removed, or None. Factored out so unit tests can assert geometry
    without decoding JPEG bytes. Never raises on normal image input."""
    import numpy as np
    from PIL import Image

    W, H = img.size
    if W < 80 or H < 80:
        return None

    scale = max(1, round(W / _DETECT_W))
    dw, dh = max(1, W // scale), max(1, H // scale)
    small = img.resize((dw, dh), Image.BILINEAR)
    a = np.asarray(small, dtype=np.int16)
    r, g, b = a[:, :, 0], a[:, :, 1], a[:, :, 2]

    # Colour masks. Amber / yellow LED (game clock): bright, red at least green,
    # low blue. Red LED (score + foul digits): strong red, weak green and blue.
    # Dark panel: the black board housing behind the digits.
    amber = (r >= 150) & (g >= 90) & (b <= 110) & (r - b >= 60) & (r >= g - 10)
    red = (r >= 110) & (g <= 95) & (b <= 95) & (r - g >= 45) & (r - b >= 45)
    dark = (r <= 95) & (g <= 95) & (b <= 95)

    # 1. Find the amber game clock, the anchor band.
    amber_per_row = amber.sum(axis=1)
    if int(amber_per_row.max(initial=0)) < 3:
        return None
    a_thresh = max(3.0, float(amber_per_row.max()) * 0.25)
    bands = _runs(amber_per_row >= a_thresh)

    cand = []
    for (r0, r1) in bands:
        band = amber[r0:r1, :]
        cols = np.flatnonzero(band.any(axis=0))
        if cols.size == 0:
            continue
        c0, c1 = int(cols[0]), int(cols[-1]) + 1
        width, height = c1 - c0, r1 - r0
        # The game clock is a wide, short block of digits, not a tall amber blob.
        if width < height * 1.3:
            continue
        cand.append({"r0": r0, "r1": r1, "c0": c0, "c1": c1,
                     "count": int(band.sum()), "w": width, "h": max(1, height)})
    if not cand:
        return None

    # Topmost band whose amber mass is at least 60% of the biggest, so the smaller,
    # lower PLAYER-FOUL amber digits never steal the anchor from the game clock.
    max_count = max(c["count"] for c in cand)
    strong = [c for c in cand if c["count"] >= 0.60 * max_count]
    clock = min(strong, key=lambda c: c["r0"])

    # 2. Confirm a dark panel with red digits under the clock.
    pad_c = int(0.12 * (clock["c1"] - clock["c0"]))
    bc0 = max(0, clock["c0"] - pad_c)
    bc1 = min(dw, clock["c1"] + pad_c)
    search_top = clock["r0"]
    search_bot = min(dh, clock["r1"] + clock["h"] * 10)

    region_red = red[search_top:search_bot, bc0:bc1]
    region_dark = dark[search_top:search_bot, bc0:bc1]
    if region_red.size == 0:
        return None

    red_per_row = region_red.sum(axis=1)
    if int(red_per_row.max(initial=0)) < 3:
        return None  # a clock but no red digits beneath it is not a score panel
    r_thresh = max(3.0, float(red_per_row.max()) * 0.25)
    red_bands = _runs(red_per_row >= r_thresh)  # offsets within the search window
    if not red_bands:
        return None

    # 3. Score row is the densest red band; a red band just below it is the fouls row
    #    (bounded so a distant red object lower on court is not taken for fouls).
    def _band_count(rb):
        return int(region_red[rb[0]:rb[1], :].sum())

    score_band = max(red_bands, key=_band_count)
    score_top, score_bot = score_band
    score_h = max(1, score_bot - score_top)
    below = [rb for rb in red_bands
             if rb[0] >= score_bot and rb[0] - score_bot <= score_h * 3]
    fouls_band = min(below, key=lambda rb: rb[0]) if below else None

    # Confirm a dark panel over the actual board extent (clock down to the lowest
    # digit row). A lone red jersey on a bright court is not a mostly-dark panel.
    last_bottom = max(score_bot, fouls_band[1] if fouls_band else score_bot)
    if float(region_dark[:last_bottom, :].mean()) < 0.30:
        return None

    # 4. Build the crop box in detection coords, then map to native pixels.
    board_top = max(0, clock["r0"] - clock["h"] // 2)
    if fouls_band is not None:
        # Cut in the gap above the foul digits (and above the white FOULS label),
        # never into the score digits.
        gap = fouls_band[0] - score_bot
        cut = score_bot + max(1, int(gap * 0.35))
        board_bot = min(search_bot, search_top + cut)
    else:
        # No fouls row, so keep the board uncut, down past the score row.
        board_bot = min(search_bot, search_top + score_bot + clock["h"])

    if board_bot - board_top < 6 or bc1 - bc0 < 10:
        return None

    nx0 = max(0, bc0 * scale)
    nx1 = min(W, bc1 * scale)
    ny0 = max(0, board_top * scale)
    ny1 = min(H, board_bot * scale)
    if nx1 - nx0 < 8 or ny1 - ny0 < 8:
        return None
    return (nx0, ny0, nx1, ny1)
