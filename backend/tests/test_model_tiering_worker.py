"""Per-stage model tiering in the detect worker and the report writer (Brief 2).

No network: every client here is a fake that records the kwargs it was given.
Needs the app's packages (sqlalchemy, anthropic, pydantic_settings), like
test_analysis_cost_cuts.py, whose style it follows. CI uses the dummy key
test-anthropic-key.
"""
import asyncio
import base64
import io
from types import SimpleNamespace

from backend.config import settings
from backend.services import model_tiering as mt
from backend.workers import worker_ai_detect as w

OFF = {k: False for k in mt.NEXT_FLAGS}
ON = {k: True for k in mt.NEXT_FLAGS}


def _usage(in_tok=10, out_tok=5):
    return SimpleNamespace(input_tokens=in_tok, output_tokens=out_tok,
                           cache_creation_input_tokens=0, cache_read_input_tokens=0)


class _Recorder:
    """messages.create fake: records kwargs, answers from ``reply(kwargs)``."""

    def __init__(self, reply):
        self.calls = []
        self._reply = reply
        self.messages = self

    async def create(self, **kwargs):
        self.calls.append(kwargs)
        return SimpleNamespace(usage=_usage(), stop_reason="end_turn",
                               content=[SimpleNamespace(type="text", text=self._reply(kwargs))])


def _worker(flags=None):
    worker = w.AiDetectWorker()
    worker._usage = {}
    worker._team_context = ""
    if flags is not None:
        worker._run_models = mt.resolve_run_models(settings, flags)
    return worker


def test_shipped_settings_keep_todays_models_and_flags_off():
    assert settings.DETECT_MODEL_NEXT_ENABLED is False
    assert settings.SCOREBOARD_MODEL_NEXT_ENABLED is False
    assert settings.VERIFY_MODEL_NEXT_ENABLED is False
    assert settings.REPORT_MODEL_NEXT_ENABLED is False
    assert settings.SCOREBOARD_CROP_HIRES is False and settings.JERSEY_TILE_HIRES is False
    assert settings.REPORT_MODEL_ID == ""
    run = mt.resolve_run_models(settings, mt.env_flags(settings))
    assert {k: run[k] for k in mt.TODAY} == mt.TODAY
    assert run["report"] == settings.ANTHROPIC_MODEL


def test_flags_off_worker_uses_todays_ids_and_request_shape():
    for worker in (_worker(), _worker(OFF)):   # never set, or read as all off
        assert worker._model("detect") == w.DETECT_MODEL
        assert worker._model("jersey") == w.DETECT_MODEL
        assert worker._model("verify") == w.VERIFY_MODEL
        assert worker._model("grade") == w.GRADE_MODEL
        worker._scoreboard_haiku = False
        assert worker._scoreboard_model() == w.DETECT_MODEL
        kw = worker._request_kwargs(w.DETECT_MODEL, w.DETECT_MAX_TOKENS, [{"type": "text", "text": "x"}],
                                    [{"type": "text", "text": "sys"}], "detect")
        assert set(kw) == {"model", "max_tokens", "messages", "system"}
        assert kw["max_tokens"] == w.DETECT_MAX_TOKENS
        req = worker._fast_detect_request([], "basketball", "detect-0000")
        assert set(req["params"]) == {"model", "max_tokens", "system", "messages"}
        assert req["params"]["model"] == w.DETECT_MODEL
        assert req["params"]["max_tokens"] == w.DETECT_MAX_TOKENS


def test_flags_on_live_requests_carry_thinking_and_effort_in_extra_body():
    worker = _worker(ON)
    assert worker._model("detect") == worker._model("jersey") == "claude-sonnet-5-5"
    assert worker._model("verify") == worker._model("grade") == "claude-opus-5-5"
    assert worker._scoreboard_model() == "claude-haiku-5-5"
    client = _Recorder(lambda kw: '{"plays": []}')

    async def _run():
        await worker._vision_json_checked(client, worker._model("detect"), [{"type": "text", "text": "f"}],
                                          max_tokens=w.DETECT_MAX_TOKENS, stage="detect")
        await worker._vision_json_checked(client, worker._model("verify"), [{"type": "text", "text": "v"}],
                                          max_tokens=1024, stage="verify")

    asyncio.run(_run())
    det, ver = client.calls
    assert det["model"] == "claude-sonnet-5-5"
    assert det["extra_body"] == {"thinking": {"type": "adaptive"}, "output_config": {"effort": "low"}}
    assert det["max_tokens"] == mt.max_tokens_for("claude-sonnet-5-5", w.DETECT_MAX_TOKENS, "adaptive")
    assert ver["model"] == "claude-opus-5-5"
    assert ver["extra_body"] == {"thinking": {"type": "adaptive"}, "output_config": {"effort": "medium"}}
    for kw in client.calls:
        assert "budget_tokens" not in str(kw)


def test_flags_on_batch_params_carry_the_fields_inline():
    worker = _worker({**OFF, mt.FLAG_DETECT: True})
    req = worker._fast_detect_request([], "basketball", "detect-0000")
    p = req["params"]
    assert p["model"] == "claude-sonnet-5-5"
    assert p["thinking"] == {"type": "adaptive"}
    assert p["output_config"] == {"effort": "low"}
    assert "extra_body" not in p


def test_reconciliation_fallback_fires_once_and_only_once():
    worker = _worker({**OFF, mt.FLAG_SCOREBOARD: True})
    batch = [("f1.jpg", 10.0), ("f2.jpg", 14.0)]
    # Total 18 then 30 in 4 s: a misread digit.
    bad = '{"reads": [{"frame": 1, "home": 10, "away": 8}, {"frame": 2, "home": 22, "away": 8}]}'
    good = '{"reads": [{"frame": 1, "home": 10, "away": 8}, {"frame": 2, "home": 12, "away": 8}]}'
    client = _Recorder(lambda kw: bad)   # even the Sonnet re-read is bad: no second retry

    async def _run(b):
        return await worker._scoreboard_call(client, [{"type": "text", "text": "crops"}],
                                             max_tokens=600, system=None, batch=b)

    asyncio.run(_run(batch))
    assert [c["model"] for c in client.calls] == ["claude-haiku-5-5", w.DETECT_MODEL]
    assert "extra_body" in client.calls[0] and "extra_body" not in client.calls[1]

    client.calls.clear()
    client._reply = lambda kw: good
    asyncio.run(_run(batch))
    assert [c["model"] for c in client.calls] == ["claude-haiku-5-5"]   # clean read: no re-read


def test_flags_off_haiku_scoreboard_never_rereads_on_reconciliation():
    worker = _worker(OFF)
    worker._scoreboard_haiku = True
    bad = '{"reads": [{"frame": 1, "home": 10, "away": 8}, {"frame": 2, "home": 22, "away": 8}]}'
    client = _Recorder(lambda kw: bad)
    asyncio.run(worker._scoreboard_call(client, [{"type": "text", "text": "c"}], max_tokens=600,
                                        system=None, batch=[("a", 1.0), ("b", 2.0)]))
    assert [c["model"] for c in client.calls] == [w.HAIKU_SCOREBOARD_MODEL]


def _jpeg_size(block):
    from PIL import Image
    return Image.open(io.BytesIO(base64.b64decode(block["source"]["data"]))).size


def test_jersey_tiles_and_score_crops_unchanged_under_defaults(tmp_path):
    from PIL import Image

    path = tmp_path / "frame.jpg"
    Image.new("RGB", (3000, 1700), (20, 60, 20)).save(path, quality=90)
    today = [_jpeg_size(b) for b in _worker(OFF)._player_crop_blocks(str(path), "p", fit_for=w.DETECT_MODEL)
             if b["type"] == "image"]
    grade = [_jpeg_size(b) for b in _worker(ON)._player_crop_blocks(str(path), "p") if b["type"] == "image"]
    assert today == grade                     # grade pass: never resized
    nxt = [_jpeg_size(b) for b in _worker(ON)._player_crop_blocks(str(path), "p", fit_for="claude-sonnet-5-5")
           if b["type"] == "image"]
    for size in nxt:                          # high-res model, opt-in off: standard tier
        assert max(size) <= 1568

    small = tmp_path / "small.jpg"
    Image.new("RGB", (400, 200), (200, 10, 10)).save(small, quality=90)
    for worker in (_worker(OFF), _worker(ON)):     # SCOREBOARD_CROP_HIRES off
        crops = [_jpeg_size(b) for b in worker._overlay_crop_blocks(str(small), 1) if b["type"] == "image"]
        assert len(crops) == 2
        for wd, ht in crops:
            assert wd <= 400 and ht <= 200


def test_meter_uses_api_token_counts_and_the_new_prices():
    worker = _worker(ON)
    resp = SimpleNamespace(usage=SimpleNamespace(input_tokens=1_000_000, output_tokens=1_000_000,
                                                 cache_creation_input_tokens=0, cache_read_input_tokens=0),
                           stop_reason="end_turn", content=[SimpleNamespace(type="text", text="{}")])
    worker._record_vision_checked("claude-sonnet-5-5", resp)
    r = mt.meter_rates("claude-sonnet-5-5")
    assert worker._cost_summary()["total_usd"] == round(r["in"] + r["out"], 4)
    assert w.MODEL_PRICING["claude-sonnet-4-6"] == {"in": 3.0, "out": 15.0, "cache_w": 3.75, "cache_r": 0.30}


def test_report_writer_flag_off_is_todays_request_and_flag_on_adds_fields():
    from backend.services import report_writer as rw

    client = _Recorder(lambda kw: '[{"heading": "H", "insight_type": "tendency", "body": "b"}]')
    old = rw.client
    rw.client = client
    try:
        asyncio.run(rw._create_report_message(system="s", prompt="p", max_tokens=16000, report_next=False))
        asyncio.run(rw._create_report_message(system="s", prompt="p", max_tokens=16000, report_next=True))
    finally:
        rw.client = old
    today, nxt = client.calls
    assert today == {"model": rw.MODEL, "max_tokens": 16000, "system": "s",
                     "messages": [{"role": "user", "content": "p"}]}
    assert nxt["model"] == "claude-sonnet-5-5"
    assert nxt["extra_body"] == {"thinking": {"type": "between_tools"}, "output_config": {"effort": "high"}}
    assert nxt["max_tokens"] == 21000
