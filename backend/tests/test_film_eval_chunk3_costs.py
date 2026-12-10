"""Chunk 3 cost math (ESTIMATE). Offline, no network."""
from __future__ import annotations

import pytest

from backend.evals.film_model_eval import chunk3_costs as c3
from backend.evals.film_model_eval import cost_sim, pricing


def test_verbose_baseline_is_cost_sim():
    assert c3.verbose_out_tokens() == cost_sim.detect_output_tokens()
    assert 1650 <= c3.verbose_out_tokens() <= 1750       # about 1,707 (addendum 3)


@pytest.mark.parametrize("sport", ["basketball", "football"])
def test_compact_bounds_are_ordered_and_lossless(sport):
    s = c3.compact_savings(sport)
    b = s["bounds"]
    assert b["sparse"]["ratio"] < b["typical"]["ratio"] < b["dense"]["ratio"] < 1
    assert s["typical_vs_pretty_printed_ratio"] < b["typical"]["ratio"]
    assert s["addendum_tokens"] > 500


def test_compact_lowers_detect_cost_in_every_mode():
    for r in c3.compact_usd_per_game("basketball") + c3.compact_usd_per_game("football"):
        assert r["saved_usd"] > 0


def test_ttl_breakeven_matches_the_multipliers():
    t = c3.ttl_compare()
    assert t["write_multiplier_5m"] == 1.25 and t["write_multiplier_1h"] == 2.0 and t["read_multiplier"] == 0.1
    # 5m at 30% hits: 1h needs about 58% hits to cost the same
    assert t["breakeven_1h_hit_rate"]["0.3"] == pytest.approx((2 - 0.7 * 1.25 - 0.3 * 0.1) / 1.9, abs=1e-3)
    by = {(r["hit_rate"], r["ttl"]): r["detect_usd"] for r in t["rows"]}
    for h in c3.HIT_RATES:
        assert by[(h, "1h")] >= by[(h, "5m")]          # same hit rate: 1h never cheaper


def test_jersey_prompt_correction_is_375_tokens_per_call():
    for (label, arm), row in zip(c3.JERSEY_ARMS, c3.jersey_arm_rows()):
        a = cost_sim.stage_cost(cost_sim.jersey_stage(arm))
        b = cost_sim.stage_cost(c3.jersey_stage_fixed(arm))
        tf = pricing.tokenizer_factor(arm.model, arm.tokenizer_factor)
        extra = 375 * cost_sim.WORKER_CONSTANTS["MAX_JERSEY_PLAYS"] * tf
        assert b["input_tokens"] - a["input_tokens"] == pytest.approx(extra, abs=1)


def test_full_table_shape_and_direction():
    rows = c3.full_table()
    assert len(rows) == 8
    assert {(r["sport"], r["scoreboard"], r["mode"]) for r in rows} == {
        (s, sb, m) for s in ("basketball", "football") for sb in (False, True) for m in ("live", "batch")}
    for r in rows:
        assert r["flags_on_usd"] < r["today_usd"]
        assert ("jersey" in r["today_stages"]) == (r["sport"] == "football")
        assert ("timeline" in r["today_stages"]) == r["scoreboard"]
