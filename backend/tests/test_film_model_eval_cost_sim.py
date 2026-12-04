"""Film model eval: PR #317 regression to the cent, and repricing behavior."""
import os

import pytest

from backend.evals.film_model_eval import cost_sim as cs

WORKER = os.path.join(os.path.dirname(__file__), "..", "workers", "worker_ai_detect.py")


def test_pr317_table_reproduced_to_the_cent():
    assert cs.pr317_table() == cs.PR317_EXPECTED
    assert cs.PR317_EXPECTED["basketball_175_nosb"] == 8.85
    assert cs.PR317_EXPECTED["basketball_250_sb"] == 19.60
    assert cs.PR317_EXPECTED["football_150_sb"] == 17.84
    assert cs.PR317_EXPECTED["basketball_175_sb_haiku_timeline"] == 12.32


def test_frozen_constants_match_worker_source():
    # read with ast, never import (the worker imports the DB)
    got = cs.read_worker_constants(WORKER)
    for k, v in cs.WORKER_CONSTANTS.items():
        assert got.get(k) == v, k


def test_default_cap_and_detect_output():
    assert cs.default_cap_calls() == 175
    assert cs.detect_output_tokens() == 1707


def test_malcolm_projection_recheck():
    p = cs.malcolm_projection()
    assert p == {"bb_nosb_live": 8.10, "bb_nosb_batch": 4.05, "bb_sb_live": 9.71, "bb_sb_batch": 4.86,
                 "bb_fill_sb_live": 13.81, "bb_fill_sb_batch": 6.90, "fb_nosb_live": 10.09,
                 "fb_nosb_batch": 6.63, "fb_sb_live": 11.49, "fb_sb_batch": 7.33}


def test_every_candidate_row_is_estimate_and_batch_is_cheaper():
    rows = cs.table_rows()
    assert rows and all(r["label"] == cs.ESTIMATE for r in rows)
    live = {(r["config"], r["sport"], r["scoreboard"]): r["total_usd"] for r in rows if r["mode"] == "live"}
    for r in rows:
        if r["mode"] == "batch":
            assert r["total_usd"] < live[(r["config"], r["sport"], r["scoreboard"])]


def test_factors_and_overrides():
    a = cs.Arm("claude-sonnet-5-5", effort="low")
    s = cs.detect_stage("basketball", 10, False, a)
    assert s.factors() == (1.35, 1.3)
    s2 = cs.detect_stage("basketball", 10, False, cs.Arm("claude-sonnet-5-5", effort="low",
                                                          thinking="between_tools"))
    assert s2.factors() == (1.35, 1.0)
    s3 = cs.detect_stage("basketball", 10, False, cs.Arm("claude-sonnet-5-5", tokenizer_factor=1.1,
                                                          thinking_factor=1.05))
    assert s3.factors() == (1.1, 1.05)
    assert cs.stage_cost(s3)["usd"] < cs.stage_cost(s)["usd"]


def test_unfitted_high_res_frames_cost_more():
    fit = cs.stage_cost(cs.detect_stage("basketball", 100, False, cs.Arm("claude-sonnet-5-5"), frame_width=1920))
    raw = cs.stage_cost(cs.detect_stage("basketball", 100, False, cs.Arm("claude-sonnet-5-5", prefit=None),
                                        frame_width=1920))
    assert raw["image_tokens_per_call"] == 5 * 2691 and fit["image_tokens_per_call"] == 5 * 1560
    assert raw["usd"] > fit["usd"]


def test_cache_hit_rate_and_measured_label():
    hot = cs.stage_cost(cs.detect_stage("basketball", 100, False, cs.Arm("claude-sonnet-4-6", thinking="none")))
    cold = cs.stage_cost(cs.detect_stage("basketball", 100, False, cs.Arm("claude-sonnet-4-6", thinking="none"),
                                         cache_hit_rate=0.0))
    assert cold["usd"] > hot["usd"]
    m = cs.stage_cost(cs.Stage(name="detect", model="claude-sonnet-5-5", calls=1,
                               measured={"input_tokens": 1_000_000, "output_tokens": 0}))
    assert m["label"] == cs.MEASURED and m["usd"] == 2.0


def test_first_box_plan_baseline_first_then_cheapest():
    p = cs.first_box_plan()
    assert p["under_cap"] and p["total_usd"] < 30
    assert p["arms"][0]["arm"] == "baseline-sonnet46"          # review fix D2
    arms = p["arms"][1:]
    assert not any(r["arm"].startswith("baseline") for r in arms)
    assert [r["usd"] for r in arms] == sorted(r["usd"] for r in arms)
    assert p["total_usd"] + p["left_out"]["det-opus55-low"] > 30


def test_first_box_yaml_matches_plan_order_and_batches():
    pytest.importorskip("yaml")
    from backend.evals.film_model_eval import harness
    cfg = harness.load_config(os.path.join(os.path.dirname(cs.__file__), "configs",
                                           "first_box_basketball.yaml"))
    assert [a["name"] for a in cfg["arms"]] == [r["arm"] for r in cs.first_box_plan()["arms"]]
    assert cfg["arms"][0].get("baseline") is True and cfg["batch"] is True


# ── review fix D3: effort is priced ─────────────────────────────────────────
def test_effort_is_priced_low_below_medium_below_high():
    usd = {}
    for eff in ("low", "medium", "high"):
        st = cs.detect_stage("basketball", 100, True, cs.Arm("claude-sonnet-5-5", effort=eff))
        usd[eff] = cs.stage_cost(st)["usd_exact"]
        assert st.factors()[1] == cs.EFFORT_THINKING_FACTOR[eff]
    assert usd["low"] < usd["medium"] < usd["high"]
    for eff in ("low", "medium", "high"):
        st = cs.detect_stage("basketball", 10, False, cs.Arm("claude-sonnet-5-5", effort=eff,
                                                              thinking="between_tools"))
        assert st.factors()[1] == cs.EFFORT_TEXT_FACTOR[eff]


def test_no_effort_prices_at_the_api_default():
    # Effort page: default high for Sonnet 5.5, medium for Opus 5.5 and Haiku 5.5.
    assert cs.effective_effort("claude-sonnet-5-5", None) == "high"
    assert cs.effective_effort("claude-opus-5-5", None) == "medium"
    assert cs.effective_effort("claude-haiku-5-5", None) == "medium"
    assert cs.effective_effort("claude-sonnet-4-6", "low") is None       # 4.x takes no effort
    assert cs.effort_factor("claude-sonnet-4-6", "adaptive", "high") == 1.0
    with pytest.raises(ValueError):
        cs.effective_effort("claude-sonnet-5-5", "max")


def test_effort_moves_the_plan_and_low_numbers_hold():
    rows = {r["arm"]: r["usd"] for r in cs.first_box_plan()["arms"]}
    assert rows["det-sonnet55-medium"] > rows["det-sonnet55-low"]
    assert rows["det-sonnet55-low"] == 4.79 and rows["det-sonnet55-low-bt"] == 4.18
