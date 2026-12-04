"""Waste-only film-analysis cost cuts and the cost meter.

Covers the Opus price the meter must use, Haiku for scoreboard reads, frames sent
to Sonnet at a long edge of 1568 or less, no 2x upscale on the score-crop path,
and the Batch API flag defaulting off.
"""
import asyncio
import base64
import io
import pathlib
from types import SimpleNamespace

from backend.config import settings
from backend.services.vision_tokens import (
    SONNET_MAX_LONG_EDGE, count_image_tokens, fitted_size, vision_scale_filter,
)
from backend.workers import worker_ai_detect as w


def test_opus_meter_uses_actual_4_8_rates_not_the_retired_triple():
    # Opus 4.8 is $5/$25. The retired Opus 4 rate of $15/$75 is 3x high.
    p = w.MODEL_PRICING["claude-opus-4-8"]
    assert (p["in"], p["out"], p["cache_w"], p["cache_r"]) == (5.0, 25.0, 6.25, 0.50)
    assert p["in"] * 3 == 15.0 and p["out"] * 3 == 75.0

    worker = w.AiDetectWorker()
    worker._usage = {"claude-opus-4-8": {
        "in": 1_000_000, "out": 1_000_000, "cache_w": 0, "cache_r": 0, "calls": 1,
    }}
    # $5 + $25, not $15 + $75.
    assert worker._cost_summary()["total_usd"] == 30.0


def test_scoreboard_defaults_to_sonnet_until_the_haiku_flag_is_on():
    assert settings.DETECT_SCOREBOARD_HAIKU is False
    assert settings.DETECT_SCOREBOARD_MODEL == "claude-sonnet-4-6"
    p = w.MODEL_PRICING[w.HAIKU_SCOREBOARD_MODEL]
    assert w.HAIKU_SCOREBOARD_MODEL == "claude-haiku-4-5"
    assert (p["in"], p["out"]) == (1.0, 5.0)
    worker = w.AiDetectWorker()
    worker._scoreboard_haiku = False
    assert worker._scoreboard_model() == w.DETECT_MODEL
    worker._scoreboard_haiku = True
    assert worker._scoreboard_model() == w.HAIKU_SCOREBOARD_MODEL
    probe = __import__("inspect").getsource(w.AiDetectWorker._probe_scoreboard)
    timeline = __import__("inspect").getsource(w.AiDetectWorker._build_score_timeline)
    assert "_scoreboard_call" in probe
    assert "_scoreboard_call" in timeline
    assert "zoomed crops" not in probe
    worker_src = pathlib.Path(w.__file__).read_text()
    assert "zoomed crop" not in worker_src.lower()


def test_batch_api_flag_defaults_off_and_discounts_only_batch_tokens():
    assert settings.DETECT_USE_BATCH_API is False
    worker = w.AiDetectWorker()
    worker._usage = {"claude-sonnet-4-6": {
        "in": 2_000_000, "out": 0, "cache_w": 0, "cache_r": 0, "calls": 2,
        "batch_in": 1_000_000, "batch_out": 0, "batch_cache_w": 0, "batch_cache_r": 0,
    }}
    # 1M live at $3 + 1M batch at $1.50.
    assert worker._cost_summary()["total_usd"] == 4.5


def test_sonnet_frames_are_fitted_to_a_long_edge_of_1568_or_less():
    assert SONNET_MAX_LONG_EDGE == 1568
    for size in ((1920, 1080), (1600, 900), (1080, 1920), (3840, 2160), (1568, 1568)):
        fw, fh = fitted_size(*size)
        assert max(fw, fh) <= 1568
        assert count_image_tokens(fw, fh) <= 1568
    # A small frame is not upscaled.
    assert fitted_size(100, 50) == (100, 50)
    scale = vision_scale_filter()
    assert "1568" in scale
    assert "1600" not in scale
    assert "force_original_aspect_ratio=decrease" in scale
    extract = __import__("inspect").getsource(w.AiDetectWorker._extract_window)
    assert "vision_scale_filter" in extract
    assert "scale=1600" not in extract


def test_frames_sent_to_sonnet_have_long_edge_at_most_1568(tmp_path):
    from PIL import Image

    path = tmp_path / "wide.jpg"
    Image.new("RGB", (2000, 1200), (12, 40, 80)).save(path, quality=90)
    worker = w.AiDetectWorker()
    worker._has_scoreboard = True
    blocks = worker._frame_blocks(str(path), 1)
    images = [b for b in blocks if b["type"] == "image"]
    assert len(images) == 3  # full frame + lower crop + upper crop
    for block in images:
        raw = base64.b64decode(block["source"]["data"])
        im = Image.open(io.BytesIO(raw))
        assert max(im.size) <= 1568


def test_score_crops_are_not_upscaled_2x(tmp_path):
    """The score-crop path used to resize each strip by 2x. A 400px-wide frame
    would have produced an 800px-wide crop. It must not."""
    from PIL import Image

    path = tmp_path / "frame.jpg"
    Image.new("RGB", (400, 200), (200, 10, 10)).save(path, quality=90)
    worker = w.AiDetectWorker()
    blocks = worker._overlay_crop_blocks(str(path), 1)
    images = [b for b in blocks if b["type"] == "image"]
    assert len(images) == 2
    for block in images:
        raw = base64.b64decode(block["source"]["data"])
        im = Image.open(io.BytesIO(raw))
        assert im.size[0] <= 400
        assert im.size[1] <= 200
        assert max(im.size) <= 1568
    src = __import__("inspect").getsource(w.AiDetectWorker._overlay_crops)
    assert "* 2" not in src
    assert "zoomed 2x" not in src


def _usage(in_tok=1_000_000, out_tok=0):
    return SimpleNamespace(
        input_tokens=in_tok, output_tokens=out_tok,
        cache_creation_input_tokens=0, cache_read_input_tokens=0,
    )


def _succeeded(custom_id, text, model="claude-sonnet-4-6"):
    message = SimpleNamespace(
        model=model,
        usage=_usage(),
        stop_reason="end_turn",
        content=[SimpleNamespace(type="text", text=text)],
    )
    return SimpleNamespace(custom_id=custom_id, result=SimpleNamespace(type="succeeded", message=message))


class _Decoder:
    def __init__(self, items):
        self._items = list(items)

    def __aiter__(self):
        return self

    async def __anext__(self):
        if not self._items:
            raise StopAsyncIteration
        return self._items.pop(0)


class _Batches:
    def __init__(self, items):
        self.items = items
        self.created = []
        self.cancelled = []

    async def create(self, requests):
        self.created.append(list(requests))
        return SimpleNamespace(id="batch_test", processing_status="ended", results_url="http://example.test/r")

    async def retrieve(self, batch_id):
        return SimpleNamespace(id=batch_id, processing_status="ended", results_url="http://example.test/r")

    async def results(self, batch_id):
        return _Decoder(self.items)

    async def cancel(self, batch_id):
        self.cancelled.append(batch_id)


class _Client:
    def __init__(self, items):
        self.beta = SimpleNamespace(messages=SimpleNamespace(batches=_Batches(items)))


def test_batch_path_parses_results_and_prices_them_at_half(tmp_path):
    from PIL import Image

    path = tmp_path / "f.jpg"
    Image.new("RGB", (80, 48), (30, 30, 30)).save(path, quality=80)
    worker = w.AiDetectWorker()
    worker._has_scoreboard = False
    worker._usage = {}
    worker._team_context = ""
    batch = [(str(path), 12.0)]
    item = _succeeded("detect-0000", '{"plays": [{"frame": 1, "confidence": 0.9, "event_type": "shot"}]}')

    async def _run():
        # Already ended, so the collector does not sleep or touch the network.
        results = await worker._collect_message_batch(
            _Client([item]), [{"custom_id": "detect-0000", "params": {"model": w.DETECT_MODEL}}])
        assert "detect-0000" in results
        assert results["detect-0000"].result.type == "succeeded"

    asyncio.run(_run())
    parsed = worker._record_vision_response(w.DETECT_MODEL, item.result.message, batch=True)
    assert parsed["plays"][0]["event_type"] == "shot"
    summary = worker._cost_summary()
    # 1M input tokens at half of Sonnet's $3.
    assert summary["total_usd"] == 1.5
    req = worker._fast_detect_request(batch, "basketball", "detect-0000")
    assert req["params"]["model"] == w.DETECT_MODEL
    assert req["params"]["max_tokens"] == w.DETECT_MAX_TOKENS


def test_code_derived_cost_drops_on_the_haiku_timeline_not_on_a_fake_upscale_saving():
    """The 2x crop and the 1600px extract bill the same tokens as the fitted frame.
    With the scoreboard flag off, the timeline stays on Sonnet. Haiku is cheaper
    only when that flag is on. Batch mode halves detection plus the timeline.
    """
    from backend.services.analysis_cogs import frame_geometry, game_cost

    old = frame_geometry(width=1600, scoreboard=True, upscale_crops=True)
    new = frame_geometry(width=1568, scoreboard=True, upscale_crops=False)
    assert old["total"] == new["total"]

    before = game_cost(sport="basketball", scoreboard=True, legacy_images=True)
    after = game_cost(sport="basketball", scoreboard=True, legacy_images=False)
    # Default scoreboard reads stay on Sonnet, so the timeline price does not move.
    assert before["timeline"]["model"] == w.DETECT_MODEL
    assert after["timeline"]["model"] == w.DETECT_MODEL
    assert after["detect"]["usd"] == before["detect"]["usd"]
    assert after["timeline"]["usd"] == before["timeline"]["usd"]
    haiku = game_cost(sport="basketball", scoreboard=True, haiku_scoreboard=True)
    assert haiku["timeline"]["model"] == w.HAIKU_SCOREBOARD_MODEL
    assert haiku["total_usd"] < after["total_usd"]

    batched = game_cost(sport="basketball", scoreboard=True, batch=True)
    # Detection and the timeline are on the batch rate, so the total is half the
    # live bill (within a cent of rounding).
    live = after["detect"]["usd"] + after["timeline"]["usd"]
    assert abs(batched["total_usd"] - live / 2) < 0.02


def test_original_frame_bytes_are_kept_when_no_resize_is_needed(tmp_path):
    from PIL import Image

    path = tmp_path / "small.jpg"
    Image.new("RGB", (100, 50), (8, 8, 8)).save(path, quality=85)
    original = path.read_bytes()
    worker = w.AiDetectWorker()
    worker._has_scoreboard = False
    blocks = worker._frame_blocks(str(path), 1)
    sent = base64.b64decode(blocks[0]["source"]["data"])
    assert sent == original


def test_one_bad_frame_does_not_drop_the_window(tmp_path):
    from PIL import Image

    good = tmp_path / "a.jpg"
    other = tmp_path / "c.jpg"
    Image.new("RGB", (40, 30), (1, 2, 3)).save(good)
    Image.new("RGB", (40, 30), (4, 5, 6)).save(other)
    missing = tmp_path / "missing.jpg"
    worker = w.AiDetectWorker()
    worker._has_scoreboard = False
    content = worker._frame_content([
        (str(good), 1.0),
        (str(missing), 2.0),
        (str(other), 3.0),
    ])
    texts = [b["text"] for b in content if b["type"] == "text"]
    images = [b for b in content if b["type"] == "image"]
    assert texts == ["Frame 1 (timestamp 1s):", "Frame 3 (timestamp 3s):"]
    assert len(images) == 2


def test_unparseable_haiku_scoreboard_read_falls_back_to_sonnet():
    calls = []

    class _Messages:
        async def create(self, **kwargs):
            calls.append(kwargs["model"])
            text = "not json" if kwargs["model"] == w.HAIKU_SCOREBOARD_MODEL else '{"scoreboard": false}'
            return SimpleNamespace(
                usage=_usage(in_tok=10, out_tok=5),
                stop_reason="end_turn",
                content=[SimpleNamespace(type="text", text=text)],
            )

    class _Client:
        messages = _Messages()

    worker = w.AiDetectWorker()
    worker._usage = {}
    worker._scoreboard_haiku = True

    async def _run():
        return await worker._scoreboard_call(
            _Client(), [{"type": "text", "text": "crops"}], max_tokens=50, system=None)

    parsed = asyncio.run(_run())
    assert calls == [w.HAIKU_SCOREBOARD_MODEL, w.DETECT_MODEL]
    assert parsed == {"scoreboard": False}
