"""Unit tests for the score-timeline board crop (backend/services/scoreboard_crop.py).

Synthetic 1920x1200 frames, no network, no model. Marked unit so the fast CI gate runs them.
"""
import io

import pytest
from PIL import Image, ImageDraw

from backend.services.scoreboard_crop import (
    crop_scoreboard, find_fouls_cut, locate_board, scoreboard_timeline_crop,
)

pytestmark = pytest.mark.unit  # the repo's pytest.ini registers this marker

AMBER = (240, 205, 110)
RED = (235, 30, 40)
DARK = (28, 24, 22)
WHITE = (235, 235, 235)
FLOOR = (196, 160, 118)


def _digit_block(d, x, y, w, h, color):
    """A solid stand-in for a seven-segment digit: enough ink to survive the 4x downscale."""
    d.rectangle((x, y, x + w, y + h), fill=color)


def make_frame(with_fouls_row, bx=1524, by=890, bw=360, bh=215, size=(1920, 1200), lower_amber=False):
    """Wood floor with an NFHS-style board at the lower right: clock on top, red HOME and GUEST
    digits, a white FOULS label strip, and (optionally) red fouls digits under the score."""
    img = Image.new("RGB", size, FLOOR)
    d = ImageDraw.Draw(img)
    d.rectangle((bx, by, bx + bw, by + bh), fill=DARK, outline=WHITE, width=3)
    # amber clock, wide and short, centred at the top
    cx = bx + bw // 2
    for i in range(4):
        _digit_block(d, cx - 66 + i * 34, by + 14, 26, 36, AMBER)
    # red score digits (the band that must survive the cut)
    for x in (bx + 40, bx + 76, bx + bw - 112, bx + bw - 76):
        _digit_block(d, x, by + 66, 28, 48, RED)
    if lower_amber:   # amber PLAYER FOUL digits under the score, almost as big as the clock
        for i in range(3):
            _digit_block(d, cx - 50 + i * 34, by + 100, 26, 36, AMBER)
    if with_fouls_row:
        d.rectangle((bx + 20, by + 130, bx + bw - 20, by + 144), fill=WHITE)      # FOULS label strip
        for x in (bx + 52, bx + bw - 90):
            _digit_block(d, x, by + 150, 20, 34, RED)                             # fouls digits
    else:
        d.rectangle((bx + 20, by + 160, bx + bw - 20, by + 170), fill=DARK)        # nothing under the score
    return img, (bx, by, bx + bw, by + bh)


def test_fouls_row_is_cut_and_score_digits_survive():
    img, (bx, by, _, _) = make_frame(with_fouls_row=True)
    box = locate_board(img)
    assert box is not None
    x0, y0, x1, y1 = box
    assert x0 <= bx + 10 and x1 >= bx + 350 and y0 <= by + 5 and y1 >= by + 200  # whole board inside the box
    board = img.crop(box)
    cut = find_fouls_cut(board)
    assert cut is not None
    score_bottom = (by + 66 + 48) - y0
    fouls_digits_top = (by + 150) - y0
    label_top = (by + 130) - y0
    assert cut >= score_bottom + 3          # never into the score digits
    assert cut <= label_top                 # label strip and fouls digits are gone
    out = scoreboard_timeline_crop(img)
    assert out is not None and out.height == cut and out.height < board.height
    assert fouls_digits_top > out.height


def test_clock_wins_over_amber_digits_lower_on_the_board():
    img, (bx, by, _, _) = make_frame(with_fouls_row=True, lower_amber=True)
    box = locate_board(img)
    assert box is not None and box[1] <= by + 5      # anchored on the clock, not the lower amber digits


def test_board_without_a_fouls_row_is_left_unchanged():
    img, _ = make_frame(with_fouls_row=False)
    box = locate_board(img)
    assert box is not None
    board = img.crop(box)
    assert find_fouls_cut(board) is None
    out = scoreboard_timeline_crop(img)
    assert out is not None and out.size == board.size


def test_frame_with_no_board_returns_none():
    img = Image.new("RGB", (1920, 1200), FLOOR)
    assert locate_board(img) is None
    assert scoreboard_timeline_crop(img) is None


def test_red_jersey_alone_is_not_a_board():
    img = Image.new("RGB", (1920, 1200), FLOOR)
    ImageDraw.Draw(img).rectangle((300, 400, 700, 900), fill=RED)
    assert scoreboard_timeline_crop(img) is None


def test_never_raises_on_odd_input():
    assert scoreboard_timeline_crop(Image.new("RGB", (8, 8), (0, 0, 0))) is None
    assert scoreboard_timeline_crop(Image.new("L", (640, 360), 90)) is None


def _save(tmp_path, img, name="frame.jpg"):
    path = tmp_path / name
    img.save(path, format="JPEG", quality=95)
    return str(path)


def test_crop_scoreboard_returns_jpeg_bytes_at_least_80_percent_of_panel_width(tmp_path):
    img, (bx, by, bx1, by1) = make_frame(with_fouls_row=True)
    data = crop_scoreboard(_save(tmp_path, img))
    assert isinstance(data, (bytes, bytearray)) and len(data) > 0
    crop = Image.open(io.BytesIO(data))
    assert crop.format == "JPEG"
    panel_w = bx1 - bx
    assert crop.width >= 0.8 * panel_w          # a narrow crop that cuts off the score digits fails
    assert crop.height < img.height


def test_crop_scoreboard_none_on_blank_frame(tmp_path):
    assert crop_scoreboard(_save(tmp_path, Image.new("RGB", (1920, 1200), FLOOR))) is None


def test_crop_scoreboard_never_raises_on_bad_path():
    assert crop_scoreboard("/no/such/frame.jpg") is None
