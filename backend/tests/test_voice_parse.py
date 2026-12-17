"""Phase 2 — Voice capture Tier-3 parse: unit tests (fast gate, no DB, no network).

Covers the sanitizers (the model can't inject out-of-shape actions or junk jerseys), the
no-API-key fallback (never blocks logging), the happy path with a STUBBED Anthropic client
(so the one call is metered and shaped correctly), and the per-game voice-cost summation.
"""
import json
import types

import pytest

from backend.services import voice_parse as vp
from backend.routers.live_voice import _voice_cost_from_plays, VOICE_FLAG_USD
from backend.services.llm_metering import UsageMeter


# ── sanitizers ────────────────────────────────────────────────────────────────
def test_sanitize_action_keeps_only_valid_kinds():
    assert vp._sanitize_action({"kind": "made", "pts": 3}) == {"kind": "made", "pts": 3}
    assert vp._sanitize_action({"kind": "made", "pts": 9}) == {"kind": "made", "pts": 2}  # clamp
    assert vp._sanitize_action({"kind": "reb", "off": True}) == {"kind": "reb", "off": True}
    assert vp._sanitize_action({"kind": "tip", "possession": "them"}) == {"kind": "tip", "possession": "them"}
    assert vp._sanitize_action({"kind": "nonsense"}) is None
    assert vp._sanitize_action("not a dict") is None


def test_sanitize_foul_shape_and_jersey_cleaning():
    a = vp._sanitize_action({
        "kind": "foul", "foulType": "shooting", "on": "them",
        "shotValue": 3, "madeBasket": True, "player": "number 23",
    })
    assert a == {"kind": "foul", "foulType": "shooting", "on": "them",
                 "shotValue": 3, "madeBasket": True, "player": "23"}
    # an unknown foulType degrades to common, a 3-digit "jersey" is rejected
    b = vp._sanitize_action({"kind": "foul", "foulType": "bogus", "player": "500"})
    assert b == {"kind": "foul", "foulType": "common"}


def test_sanitize_extra_whitelists_fields_and_jerseys():
    e = vp._sanitize_extra({
        "jersey": "00", "assist_jersey": "5", "steal_jersey": "7x", "block_jersey": "6",
        "shot_contested": "open", "shot_spot": "nail", "inbound_side": "left",
        "fast_break": True, "turnover_type": "steal", "evil": "DROP ME", "pts": 999,
    })
    assert e == {"jersey": "0", "assist_jersey": "5", "steal_jersey": "7", "block_jersey": "6",
                 "shot_contested": "open", "shot_spot": "nail", "inbound_side": "left",
                 "fast_break": True, "turnover_type": "steal"}
    assert vp._sanitize_extra({"shot_spot": "midfield", "shot_contested": "nope"}) == {}


# ── no API key: clean no-match, never raises, never meters ──────────────────────
@pytest.mark.asyncio
async def test_no_api_key_returns_clean_no_match(monkeypatch):
    from backend.config import settings
    monkeypatch.setattr(settings, "ANTHROPIC_API_KEY", "")
    meter = UsageMeter()
    r = await vp.parse_voice_llm("13 made two", ["13", "5"], meter)
    assert r["action"] is None
    assert r["confidence"] == 0.0
    assert r["note"]
    assert meter.summary()["total_usd"] == 0.0  # no call was made


@pytest.mark.asyncio
async def test_empty_transcript_is_a_no_match(monkeypatch):
    meter = UsageMeter()
    r = await vp.parse_voice_llm("   ", None, meter)
    assert r["action"] is None and r["confidence"] == 0.0


# ── happy path with a stubbed client: metered + shaped + capped confidence ──────
class _Usage:
    input_tokens = 150
    output_tokens = 40
    cache_creation_input_tokens = 0
    cache_read_input_tokens = 0


def _stub_client(monkeypatch, payload: dict):
    from backend.services import report_writer
    msg = types.SimpleNamespace(usage=_Usage(), _text=json.dumps(payload))

    class _Messages:
        async def create(self, **kw):
            return msg

    monkeypatch.setattr(report_writer, "client", types.SimpleNamespace(messages=_Messages()))
    monkeypatch.setattr(report_writer, "_first_text", lambda m: m._text)
    monkeypatch.setattr(report_writer, "MODEL", "claude-sonnet-4-6", raising=False)
    from backend.config import settings
    monkeypatch.setattr(settings, "ANTHROPIC_API_KEY", "test-key")


@pytest.mark.asyncio
async def test_llm_parse_is_sanitized_metered_and_capped(monkeypatch):
    _stub_client(monkeypatch, {
        "action": {"kind": "made", "pts": 3},
        "confidence": 0.99,  # the model is over-confident; Tier-3 must cap below auto-confirm
        "extra": {"jersey": "23", "shot_contested": "contested", "assist_jersey": "5", "junk": 1},
    })
    meter = UsageMeter()
    r = await vp.parse_voice_llm("twenty three buried a tough one off a feed from five", None, meter)
    assert r["action"] == {"kind": "made", "pts": 3}
    assert r["extra"] == {"jersey": "23", "shot_contested": "contested", "assist_jersey": "5"}
    assert 0 < r["confidence"] <= 0.75, "a Tier-3 parse must never auto-confirm"
    assert meter.summary()["total_usd"] > 0  # the one call was metered


@pytest.mark.asyncio
async def test_llm_fenced_json_is_recovered(monkeypatch):
    from backend.services import report_writer
    fenced = "```json\n" + json.dumps({"action": {"kind": "turnover"}, "confidence": 0.6,
                                       "extra": {"turnover_type": "bad_pass"}}) + "\n```"
    msg = types.SimpleNamespace(usage=_Usage(), _text=fenced)

    class _Messages:
        async def create(self, **kw):
            return msg
    monkeypatch.setattr(report_writer, "client", types.SimpleNamespace(messages=_Messages()))
    monkeypatch.setattr(report_writer, "_first_text", lambda m: m._text)
    from backend.config import settings
    monkeypatch.setattr(settings, "ANTHROPIC_API_KEY", "test-key")
    r = await vp.parse_voice_llm("they threw it away", None, UsageMeter())
    assert r["action"] == {"kind": "turnover"}
    assert r["extra"]["turnover_type"] == "bad_pass"


@pytest.mark.asyncio
async def test_llm_garbage_response_degrades_to_manual_tap(monkeypatch):
    _stub_client(monkeypatch, {})  # no action key
    r = await vp.parse_voice_llm("mumble mumble", None, UsageMeter())
    assert r["action"] is None and r["note"]


# ── per-game voice cost summation ───────────────────────────────────────────────
def _ev(extra):
    return types.SimpleNamespace(extra_data=extra)


def test_voice_cost_sums_only_voice_logged_plays():
    rows = [
        _ev({"voice_logged": True, "voice_stt_seconds": 1.4, "voice_parse_tokens": 190, "voice_parse_usd": 0.0}),
        _ev({"voice_logged": True, "voice_stt_seconds": 2.1, "voice_parse_tokens": 0, "voice_parse_usd": 0.004}),
        _ev({"poss_event": {"kind": "made"}}),  # a tap play — ignored
        _ev(None),
    ]
    c = _voice_cost_from_plays(rows)
    assert c["voice_plays"] == 2
    assert c["stt_seconds"] == 3.5
    assert c["parse_tokens"] == 190
    assert c["parse_usd"] == 0.004
    assert c["flagged"] is False


def test_voice_cost_flags_a_game_over_one_dollar():
    rows = [_ev({"voice_logged": True, "voice_parse_usd": VOICE_FLAG_USD + 0.5})]
    c = _voice_cost_from_plays(rows)
    assert c["flagged"] is True
    assert c["flag_usd"] == VOICE_FLAG_USD


def test_voice_cost_tolerates_bad_values():
    rows = [_ev({"voice_logged": True, "voice_stt_seconds": "oops", "voice_parse_tokens": None, "voice_parse_usd": "x"})]
    c = _voice_cost_from_plays(rows)
    assert c["voice_plays"] == 1 and c["parse_usd"] == 0.0 and c["stt_seconds"] == 0.0
