"""Unit tests for backend.services.scoreboard_crop (no network, no DB).

Synthetic scoreboard frames exercise the board detector:
  * the fouls row is cut off while the score row is kept,
  * smaller amber foul digits lower down do not steal the game-clock anchor,
  * a board with no fouls row is returned uncut,
  * a frame with no board returns None,
  * a lone red jersey on a bright court is not mistaken for a board.
"""
import io

import pytest
from PIL import Image, ImageDraw

from backend.services import scoreboard_crop as sc

pytestmark = pytest.mark.unit

# Native-pixel layout of the synthetic board, shared by the tests below.
W, H = 640, 360
PANEL = (220, 55, 420, 185)       # dark housing
CLOCK = (240, 65, 400, 95)        # wide short amber game clock (the anchor)
SCORE = (240, 110, 400, 150)      # tallest red digit row (home/away score)
FOULS_LABEL = (250, 153, 390, 160)  # thin white "FOULS" band
FOULS = (255, 163, 385, 180)      # smaller red foul-count row

AMBER = (255, 190, 20)
RED = (220, 30, 30)
WHITE = (240, 240, 240)
DARK = (10, 10, 10)
COURT = (120, 180, 120)


def _base(bg=COURT):
    return Image.new("RGB", (W, H), bg), None


def _board_frame(*, fouls=True, lower_amber=False):
    img = Image.new("RGB", (W, H), COURT)
    d = ImageDraw.Draw(img)
    d.rectangle(PANEL, fill=DARK)
    d.rectangle(CLOCK, fill=AMBER)
    d.rectangle(SCORE, fill=RED)
    if fouls:
        d.rectangle(FOULS_LABEL, fill=WHITE)
        d.rectangle(FOULS, fill=RED)
    if lower_amber:
        # Smaller amber block lower down (PLAYER FOUL digits): narrower than the clock.
        d.rectangle((255, 163, 360, 178), fill=AMBER)
    return img


def _to_path(tmp_path, img, name="f.jpg"):
    p = tmp_path / name
    img.save(str(p), format="JPEG", quality=95)
    return str(p)


def test_fouls_row_is_cut_and_score_kept():
    box = sc._find_board_box(_board_frame(fouls=True))
    assert box is not None
    _, top, _, bottom = box
    # The crop stops in the gap above the fouls digits and below the score digits.
    assert SCORE[3] <= bottom <= FOULS[1], (SCORE[3], bottom, FOULS[1])
    # And it is anchored on the game clock, not lower down.
    assert top <= CLOCK[1] + 10


def test_lower_amber_does_not_steal_the_anchor():
    box = sc._find_board_box(_board_frame(fouls=True, lower_amber=True))
    assert box is not None
    _, top, _, bottom = box
    # Anchored at the clock near the top, far above the smaller lower amber block.
    assert top <= CLOCK[1] + 10
    assert bottom <= FOULS[1]


def test_no_fouls_row_is_returned_uncut():
    box = sc._find_board_box(_board_frame(fouls=False))
    assert box is not None
    _, _, _, bottom = box
    # With no fouls row to cut, the score row is fully retained.
    assert bottom >= SCORE[3]


def test_blank_frame_gives_none():
    img = Image.new("RGB", (W, H), (30, 30, 30))
    assert sc._find_board_box(img) is None


def test_red_jersey_alone_is_not_a_board():
    img = Image.new("RGB", (W, H), COURT)
    d = ImageDraw.Draw(img)
    d.rectangle((280, 120, 360, 240), fill=RED)  # a big red jersey, no amber, no panel
    assert sc._find_board_box(img) is None


def test_crop_scoreboard_returns_jpeg_bytes(tmp_path):
    path = _to_path(tmp_path, _board_frame(fouls=True))
    data = sc.crop_scoreboard(path)
    assert isinstance(data, (bytes, bytearray)) and len(data) > 0
    # The bytes decode as a valid, smaller-than-frame JPEG.
    crop = Image.open(io.BytesIO(data))
    assert crop.format == "JPEG"
    assert crop.height < H


def test_crop_scoreboard_none_on_blank(tmp_path):
    path = _to_path(tmp_path, Image.new("RGB", (W, H), (30, 30, 30)))
    assert sc.crop_scoreboard(path) is None


def test_crop_scoreboard_never_raises_on_bad_path():
    assert sc.crop_scoreboard("/no/such/frame.jpg") is None
