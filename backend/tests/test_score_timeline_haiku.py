"""Wiring tests for the basketball score-timeline Haiku path (no network, no DB).

Proves, with a fake Anthropic client that records each request:
  * the Haiku price row is present and correct,
  * _vision_json forwards extra_body (and omits it when None),
  * flag on + a board crop -> Haiku, thinking-off/effort-low extra_body, 1 image/frame,
  * flag off -> Sonnet, no extra_body, 2 overlay strips/frame (today's behaviour),
  * football -> Sonnet + 2 strips even with the flag on (basketball-only change),
  * flag on + no board found -> Haiku but falls back to the 2 overlay strips,
  * the score_timeline log detail carries model and board_crop.
"""
import types

import pytest
from PIL import Image

import backend.workers.worker_ai_detect as w

pytestmark = pytest.mark.unit

HAIKU = "claude-haiku-5-5"
SONNET = "claude-sonnet-4-6"
EXPECT_EXTRA = {"thinking": {"type": "disabled"}, "output_config": {"effort": "low"}}


# --- fake Anthropic client ---------------------------------------------------
class _FakeResp:
    def __init__(self, text='{"reads": []}'):
        self.usage = types.SimpleNamespace(
            input_tokens=10, output_tokens=5,
            cache_creation_input_tokens=0, cache_read_input_tokens=0)
        self.stop_reason = "end_turn"
        self.content = [types.SimpleNamespace(type="text", text=text)]


class _FakeMessages:
    def __init__(self, calls):
        self._calls = calls

    async def create(self, **kwargs):
        self._calls.append(kwargs)
        return _FakeResp()


class _FakeClient:
    def __init__(self, calls):
        self.messages = _FakeMessages(calls)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False


def _worker():
    obj = w.AiDetectWorker.__new__(w.AiDetectWorker)
    obj._bb_score_reads = []
    obj._usage = {}
    return obj


def _frames(tmp_path, n=2):
    paths = []
    for i in range(n):
        p = tmp_path / f"frame_{i}.jpg"
        Image.new("RGB", (320, 180), (40, 40, 40)).save(str(p), format="JPEG")
        paths.append(str(p))
    return paths


def _count_images(call):
    content = call["messages"][0]["content"]
    return sum(1 for b in content if isinstance(b, dict) and b.get("type") == "image")


async def _run_timeline(tmp_path, monkeypatch, *, prompt, haiku_enabled, board_bytes):
    """Drive _build_score_timeline with everything external faked, returning the
    recorded create() calls and the captured log detail."""
    paths = _frames(tmp_path)
    calls = []

    import anthropic
    monkeypatch.setattr(anthropic, "AsyncAnthropic", lambda *a, **k: _FakeClient(calls))
    monkeypatch.setattr("backend.services.score_reconcile.plan_timeline_batches",
                        lambda fp, cad, bsz, mx: ([[(paths[0], 0.0), (paths[1], 5.0)]], len(fp)))
    monkeypatch.setattr("backend.services.scoreboard_crop.crop_scoreboard",
                        lambda *a, **k: board_bytes)
    monkeypatch.setattr(w.settings, "DETECT_SCORE_TIMELINE_HAIKU_ENABLED", haiku_enabled, raising=False)
    monkeypatch.setattr(w.settings, "DETECT_SCORE_TIMELINE_MODEL_ID", HAIKU, raising=False)

    captured = {}

    async def _log(**kwargs):
        captured.update(kwargs)

    monkeypatch.setattr(w, "log_agent_action", _log)

    worker = _worker()
    await worker._build_score_timeline(paths, "game", "org", "job", prompt=prompt)
    return calls, captured


# --- tests -------------------------------------------------------------------
def test_haiku_price_row_is_correct():
    assert w.MODEL_PRICING[HAIKU] == {"in": 0.10, "out": 0.50, "cache_w": 0.125, "cache_r": 0.01}


async def test_vision_json_forwards_extra_body():
    calls = []
    worker = _worker()
    await worker._vision_json(_FakeClient(calls), HAIKU, [{"type": "text", "text": "x"}],
                              max_tokens=600, extra_body=EXPECT_EXTRA)
    assert calls[0]["model"] == HAIKU
    assert calls[0]["extra_body"] == EXPECT_EXTRA


async def test_vision_json_omits_extra_body_when_none():
    calls = []
    worker = _worker()
    await worker._vision_json(_FakeClient(calls), SONNET, [{"type": "text", "text": "x"}])
    assert "extra_body" not in calls[0]


async def test_flag_on_basketball_uses_haiku_one_image_per_frame(tmp_path, monkeypatch):
    calls, captured = await _run_timeline(
        tmp_path, monkeypatch, prompt=w.SCORE_TIMELINE_PROMPT_BB,
        haiku_enabled=True, board_bytes=b"FAKEJPEGBYTES")
    assert len(calls) == 1
    assert calls[0]["model"] == HAIKU
    assert calls[0]["extra_body"] == EXPECT_EXTRA
    assert _count_images(calls[0]) == 2          # one board crop per frame
    assert captured["detail"]["model"] == HAIKU
    assert captured["detail"]["board_crop"] == 2


async def test_flag_off_uses_sonnet_two_strips(tmp_path, monkeypatch):
    calls, captured = await _run_timeline(
        tmp_path, monkeypatch, prompt=w.SCORE_TIMELINE_PROMPT_BB,
        haiku_enabled=False, board_bytes=b"FAKEJPEGBYTES")
    assert calls[0]["model"] == SONNET
    assert "extra_body" not in calls[0]
    assert _count_images(calls[0]) == 4          # two overlay strips per frame
    assert captured["detail"]["model"] == SONNET
    assert captured["detail"]["board_crop"] == 0


async def test_football_unchanged_even_with_flag_on(tmp_path, monkeypatch):
    calls, _ = await _run_timeline(
        tmp_path, monkeypatch, prompt=w.SCORE_TIMELINE_PROMPT_FB,
        haiku_enabled=True, board_bytes=b"FAKEJPEGBYTES")
    assert calls[0]["model"] == SONNET
    assert "extra_body" not in calls[0]
    assert _count_images(calls[0]) == 4


async def test_flag_on_no_board_falls_back_to_strips(tmp_path, monkeypatch):
    calls, captured = await _run_timeline(
        tmp_path, monkeypatch, prompt=w.SCORE_TIMELINE_PROMPT_BB,
        haiku_enabled=True, board_bytes=None)
    # Still Haiku with the extra_body, but the images are the fallback strips.
    assert calls[0]["model"] == HAIKU
    assert calls[0]["extra_body"] == EXPECT_EXTRA
    assert _count_images(calls[0]) == 4
    assert captured["detail"]["board_crop"] == 0
