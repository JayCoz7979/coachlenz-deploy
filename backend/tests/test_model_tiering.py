"""Per-stage model tiering (Brief 2): pure checks, no database, no network, no SDK.

Imports only backend.services.model_tiering, vision_tokens, score_reconcile and
the eval pricing table, none of which import backend.models, the db or the
network. Settings are SimpleNamespace stand-ins, so this file runs without the
app's .env.
"""
import ast
import hashlib
import logging
import pathlib
import re
from types import SimpleNamespace

import pytest

from backend.evals.film_model_eval import pricing
from backend.services import model_tiering as mt
from backend.services import score_reconcile, vision_tokens

ROOT = pathlib.Path(__file__).resolve().parents[2]
BACKEND = ROOT / "backend"


def _settings(**over):
    """Today's shipped defaults (config.py), with overrides."""
    base = dict(
        ANTHROPIC_MODEL="claude-sonnet-4-6",
        DETECT_SCOREBOARD_MODEL="claude-sonnet-4-6",
        DETECT_MODEL_ID="claude-sonnet-4-6", VERIFY_MODEL_ID="claude-opus-4-8",
        GRADE_MODEL_ID="claude-opus-4-8", JERSEY_MODEL_ID="claude-sonnet-4-6",
        SCOREBOARD_FAST_MODEL_ID="claude-haiku-4-5", REPORT_MODEL_ID="",
        DETECT_MODEL_NEXT_ENABLED=False, SCOREBOARD_MODEL_NEXT_ENABLED=False,
        VERIFY_MODEL_NEXT_ENABLED=False, REPORT_MODEL_NEXT_ENABLED=False,
        DETECT_MODEL_NEXT_ID="claude-sonnet-5-5", SCOREBOARD_MODEL_NEXT_ID="claude-haiku-5-5",
        VERIFY_MODEL_NEXT_ID="claude-opus-5-5", REPORT_MODEL_NEXT_ID="claude-sonnet-5-5",
        DETECT_EFFORT="low", DETECT_THINKING="adaptive",
        SCOREBOARD_EFFORT="low", SCOREBOARD_THINKING="disabled",
        VERIFY_EFFORT="medium", VERIFY_THINKING="adaptive",
        REPORT_EFFORT="high", REPORT_THINKING="between_tools",
        SCOREBOARD_CROP_HIRES=False, JERSEY_TILE_HIRES=False,
    )
    base.update(over)
    return SimpleNamespace(**base)


OFF = {k: False for k in mt.NEXT_FLAGS}
ON = {k: True for k in mt.NEXT_FLAGS}


# ── allowlist and startup validation ────────────────────────────────────────
def test_allowlist_rejects_unknown_ids_and_fable():
    for bad in ("claude-fable-5-2", "claude-sonnet-9-9", "", "gpt-4o", "claude-3-opus"):
        with pytest.raises(mt.ModelConfigError):
            mt.validate_model_id(bad)
    for good in mt.PRODUCTION_ALLOWLIST:
        assert mt.validate_model_id(good) == good


def test_shipped_defaults_validate_and_a_bad_id_fails_startup():
    assert mt.validate_settings(_settings()) == []
    for name in ("DETECT_MODEL_ID", "VERIFY_MODEL_NEXT_ID", "REPORT_MODEL_ID",
                 "SCOREBOARD_FAST_MODEL_ID"):
        with pytest.raises(mt.ModelConfigError):
            mt.validate_settings(_settings(**{name: "claude-made-up-1"}))
    # Chunk 4 (finding H3): the two settings that existed at 5b14dc8 only warn, so an
    # id production already sends there cannot stop reports or film runs with flags off.
    for name in ("ANTHROPIC_MODEL", "DETECT_SCOREBOARD_MODEL"):
        warnings = mt.validate_settings(_settings(**{name: "claude-made-up-1"}))
        assert len(warnings) == 1 and name in warnings[0]


def test_thinking_modes_each_model_rejects_fail_at_startup():
    # Opus 5.5 is adaptive only (thinking page, read 2026-12-04).
    with pytest.raises(mt.ModelConfigError):
        mt.validate_settings(_settings(VERIFY_THINKING="disabled"))
    # Sonnet 5.5 rejects disabled; Haiku 5.5 rejects between_tools.
    with pytest.raises(mt.ModelConfigError):
        mt.validate_settings(_settings(DETECT_THINKING="disabled"))
    with pytest.raises(mt.ModelConfigError):
        mt.validate_settings(_settings(SCOREBOARD_THINKING="between_tools"))
    # Effort is one of low, medium, high.
    with pytest.raises(mt.ModelConfigError):
        mt.validate_settings(_settings(DETECT_EFFORT="max"))
    # 4.x models ignore thinking and effort (no fields are sent to them).
    mt.validate_thinking("claude-sonnet-4-6", "anything", "anything")


def test_no_budget_tokens_and_no_enabled_mode_anywhere():
    for model in ("claude-sonnet-5-5", "claude-opus-5-5", "claude-haiku-5-5"):
        assert "enabled" not in mt.THINKING_OK[model]
    src = (BACKEND / "services" / "model_tiering.py").read_text()
    code = "\n".join(l for l in src.splitlines() if not l.lstrip().startswith("#"))
    assert '"budget_tokens"' not in code and "'budget_tokens'" not in code


# ── flags off is today, flags on is the next model ─────────────────────────
def test_flags_off_returns_todays_ids_exactly():
    run = mt.resolve_run_models(_settings(), OFF)
    assert run["detect"] == run["jersey"] == "claude-sonnet-4-6"
    assert run["verify"] == run["grade"] == "claude-opus-4-8"
    assert run["scoreboard_fast"] == "claude-haiku-4-5"
    assert run["scoreboard_sonnet"] == "claude-sonnet-4-6"
    assert run["scoreboard_next"] is None
    assert run["report"] == "claude-sonnet-4-6"
    assert run["flags"] == OFF
    assert {k: run[k] for k in mt.TODAY} == mt.TODAY


def test_each_flag_moves_only_its_own_stages():
    s = _settings()
    run = mt.resolve_run_models(s, {**OFF, mt.FLAG_DETECT: True})
    assert run["detect"] == run["jersey"] == "claude-sonnet-5-5"
    assert run["verify"] == "claude-opus-4-8" and run["scoreboard_next"] is None
    # The Sonnet scoreboard fallback stays today's Sonnet whatever detection uses.
    assert run["scoreboard_sonnet"] == "claude-sonnet-4-6"
    run = mt.resolve_run_models(s, {**OFF, mt.FLAG_SCOREBOARD: True})
    assert run["scoreboard_next"] == "claude-haiku-5-5" and run["detect"] == "claude-sonnet-4-6"
    run = mt.resolve_run_models(s, {**OFF, mt.FLAG_VERIFY: True})
    assert run["verify"] == run["grade"] == "claude-opus-5-5" and run["detect"] == "claude-sonnet-4-6"
    run = mt.resolve_run_models(s, {**OFF, mt.FLAG_REPORT: True})
    assert run["report"] == "claude-sonnet-5-5" and run["detect"] == "claude-sonnet-4-6"
    assert mt.report_model(s, report_next=False) == "claude-sonnet-4-6"


def test_env_flags_default_off_and_turn_on_order():
    assert mt.env_flags(_settings()) == OFF
    assert mt.NEXT_FLAGS == ("scoreboard_model_next", "detect_model_next",
                             "verify_model_next", "report_model_next")


def test_flag_keys_registered_in_feature_flags_with_env_defaults():
    # Read as source: feature_flags imports the db at import time.
    src = (BACKEND / "services" / "feature_flags.py").read_text()
    for key in mt.NEXT_FLAGS:
        m = re.search(r'"%s"\s*:\s*\{(.*?)\}' % key, src, re.S)
        assert m, key
        assert '"Analysis cost"' in m.group(1)
        assert '"%s"' % mt.FLAG_ENV[key] in m.group(1)
    cfg = (BACKEND / "config.py").read_text()
    for env in mt.FLAG_ENV.values():
        assert re.search(r"^\s*%s:\s*bool\s*=\s*False\b" % env, cfg, re.M), env


def test_today_matches_worker_module_constants():
    # ast, not import: the worker imports the db at import time.
    tree = ast.parse((BACKEND / "workers" / "worker_ai_detect.py").read_text())
    consts = {}
    for node in tree.body:
        if isinstance(node, ast.Assign) and len(node.targets) == 1 \
                and isinstance(node.targets[0], ast.Name) and isinstance(node.value, ast.Constant):
            consts[node.targets[0].id] = node.value.value
    assert consts["DETECT_MODEL"] == mt.TODAY["detect"] == mt.TODAY["jersey"]
    assert consts["VERIFY_MODEL"] == mt.TODAY["verify"]
    assert consts["GRADE_MODEL"] == mt.TODAY["grade"]
    assert consts["HAIKU_SCOREBOARD_MODEL"] == mt.TODAY["scoreboard_fast"]


# ── request shape ───────────────────────────────────────────────────────────
@pytest.mark.parametrize("model", ["claude-sonnet-4-6", "claude-opus-4-8", "claude-haiku-4-5"])
@pytest.mark.parametrize("stage", ["detect", "jersey", "scoreboard", "verify", "grade", "report"])
def test_4x_requests_get_no_new_fields_and_todays_max_tokens(model, stage):
    assert mt.request_fields(model, stage, _settings(), 1234) == ({}, 1234)


def test_5x_request_shapes_per_stage():
    s = _settings()
    assert mt.request_fields("claude-sonnet-5-5", "detect", s, 8000) == (
        {"thinking": {"type": "adaptive"}, "output_config": {"effort": "low"}}, 18992)
    assert mt.request_fields("claude-haiku-5-5", "scoreboard", s, 600) == (
        {"thinking": {"type": "disabled"}, "output_config": {"effort": "low"}}, 810)
    assert mt.request_fields("claude-opus-5-5", "verify", s, 1000) == (
        {"thinking": {"type": "adaptive"}, "output_config": {"effort": "medium"}}, 9542)
    # Report: 16000 * 1.35 = 21600, capped at 21000 (non-streaming limit 21,333).
    assert mt.request_fields("claude-sonnet-5-5", "report", s, 16000) == (
        {"thinking": {"type": "between_tools"}, "output_config": {"effort": "high"}}, 21000)


def test_max_tokens_math():
    # ceil(base * 1.35) + 8192 when adaptive, capped at 21000.
    assert mt.max_tokens_for("claude-sonnet-4-6", 777, "adaptive") == 777
    assert mt.max_tokens_for("claude-haiku-5-5", 100, "disabled") == 135
    assert mt.max_tokens_for("claude-sonnet-5-5", 100, "adaptive") == 135 + 8192
    assert mt.max_tokens_for("claude-sonnet-5-5", 100_000, "adaptive") == mt.MAX_TOKENS_CAP < 21_333


# ── image tiers ─────────────────────────────────────────────────────────────
def test_vision_tier_map_matches_the_pricing_table():
    for model in list(mt.PRODUCTION_ALLOWLIST) + ["claude-fable-5-2"]:
        assert vision_tokens.model_tier(model) == pricing.image_tier(model), model
    for tier in (vision_tokens.STANDARD_TIER, vision_tokens.HIGH_RES_TIER):
        lim = pricing.TIER_LIMITS[tier]
        assert vision_tokens.tier_limits(tier) == (lim["max_edge"], lim["max_tokens"])


def test_send_tier_is_standard_unless_opted_in_on_a_high_res_model():
    for model in mt.PRODUCTION_ALLOWLIST:
        assert vision_tokens.send_tier(model, hires_opt_in=False) == vision_tokens.STANDARD_TIER
    assert vision_tokens.send_tier("claude-sonnet-4-6", hires_opt_in=True) == vision_tokens.STANDARD_TIER
    assert vision_tokens.send_tier("claude-haiku-5-5", hires_opt_in=True) == vision_tokens.HIGH_RES_TIER


# ── scoreboard reconciliation re-read check ────────────────────────────────
def _r(t, h, a, conf=1.0):
    return {"t": t, "home": h, "away": a, "conf": conf}


def test_slice_fails_reconciliation():
    f = score_reconcile.slice_fails_reconciliation
    assert f([]) is False and f([_r(0, 10, 8)]) is False
    assert f([_r(0, 10, 8), _r(5, 12, 8), _r(9, 12, 11)]) is False   # +2, +3: fine
    assert f([_r(0, 10, 8), _r(5, 10, 7)]) is True                    # total went down
    assert f([_r(0, 10, 8), _r(5, 20, 8)]) is True                    # +10 in 5 s
    assert f([_r(0, 10, 8), _r(25, 14, 8)]) is False                  # +4 over 25 s
    assert f([_r(0, 10, 8), _r(5, 1, 0, conf=0.2)]) is False          # shaky read dropped


# ── meter ───────────────────────────────────────────────────────────────────
@pytest.mark.parametrize("model", mt.PRODUCTION_ALLOWLIST)
def test_meter_rates_come_from_the_pricing_table(model):
    r = pricing.get_price(model).rates
    assert mt.meter_rates(model) == {"in": r.input, "out": r.output,
                                     "cache_w": r.cache_write_5m, "cache_r": r.cache_read}


def test_todays_meter_rates_are_unchanged():
    assert mt.meter_rates("claude-sonnet-4-6") == {"in": 3.0, "out": 15.0, "cache_w": 3.75, "cache_r": 0.30}
    assert mt.meter_rates("claude-opus-4-8") == {"in": 5.0, "out": 25.0, "cache_w": 6.25, "cache_r": 0.50}
    assert mt.meter_rates("claude-haiku-4-5") == {"in": 1.0, "out": 5.0, "cache_w": 1.25, "cache_r": 0.10}


def test_haiku_55_long_prompt_tier_and_batch_discount():
    short = mt.meter_rates("claude-haiku-5-5", prompt_tokens=100_000)
    long_ = mt.meter_rates("claude-haiku-5-5", prompt_tokens=100_001)
    assert long_["in"] > short["in"] and long_["out"] > short["out"]
    assert mt.has_long_prompt_tier("claude-haiku-5-5") and mt.long_prompt_threshold("claude-haiku-5-5") == 100_000
    assert not mt.has_long_prompt_tier("claude-sonnet-5-5")
    assert pricing.BATCH_DISCOUNT == 0.5


def test_unknown_model_logs_and_prices_at_the_most_expensive_rate(caplog):
    worst = max((mt.meter_rates(m) for m in mt.PRODUCTION_ALLOWLIST), key=lambda r: (r["out"], r["in"]))
    with caplog.at_level(logging.ERROR, logger=mt.logger.name):
        got = mt.meter_rates("claude-not-a-model")
    assert got == worst
    assert worst["out"] >= mt.meter_rates("claude-sonnet-4-6")["out"]
    assert any("unknown model" in rec.message for rec in caplog.records)


def test_model_tiering_imports_no_db_sdk_or_network():
    tree = ast.parse((BACKEND / "services" / "model_tiering.py").read_text())
    mods = set()
    for n in ast.walk(tree):
        if isinstance(n, ast.Import):
            mods |= {a.name for a in n.names}
        elif isinstance(n, ast.ImportFrom):
            mods.add(n.module or "")
    banned = ("backend.models", "sqlalchemy", "anthropic", "httpx", "requests", "backend.config")
    assert not [m for m in mods if m.startswith(banned)], mods


# ── refund and credits untouched ────────────────────────────────────────────
def _fn_src(path, name):
    src = path.read_text()
    for n in ast.walk(ast.parse(src)):
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name == name:
            return ast.get_source_segment(src, n)
    raise AssertionError(f"{name} not found in {path}")


def _sha(s):
    return hashlib.sha256(s.encode()).hexdigest()


# Hashes of the code at the base this work sits on. A change to any of these
# fails here on purpose: refund and credits pricing are out of scope. The
# "STRIPE_PRICE settings" hash was re-pinned when main (#304) was merged into
# this branch: that merge only adds STRIPE_PRICE_LIVE_TRACKER to config.py;
# the refund/credits code itself (the other four entries) is byte-for-byte
# unchanged, which this test still proves.
REFUND_AND_CREDITS = {
    "credits.py": "ba1cec3bc5c968cb30f600d36c7f0a145cbdd035b856efe4662d01f57f2d05fa",
    "migration 070": "998233810f39f74e609780379db318b54b6cd916517bfd53cfacc76a57e66553",
    "refund_for_job": "0e40651d4a6b4e356b5744cfeefa69b0693eaa9f01422ea10e8bbd50ac4a125c",
    "refund_decision": "a2f41ef4c81a2fbf424bb342acb79a922e87132a9b862ec609ca3d3ed90c5f26",
    "STRIPE_PRICE settings": "9c24ab628d2697a7995fc81314acc154d24f0a3f01d7fb1a891a87b55d569446",
}


def test_refund_path_credits_pricing_and_stripe_prices_are_untouched():
    credits = BACKEND / "services" / "credits.py"
    cfg = (BACKEND / "config.py").read_text()
    got = {
        "credits.py": _sha(credits.read_text()),
        "migration 070": _sha((BACKEND / "migrations" / "070_credit_refund_ref_unique.sql").read_text()),
        "refund_for_job": _sha(_fn_src(credits, "refund_for_job")),
        "refund_decision": _sha(_fn_src(BACKEND / "workers" / "worker_ai_detect.py", "refund_decision")),
        "STRIPE_PRICE settings": _sha("\n".join(l.strip() for l in cfg.splitlines() if "STRIPE_PRICE" in l)),
    }
    assert got == REFUND_AND_CREDITS
