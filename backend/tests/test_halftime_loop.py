"""
Basketball Halftime Loop — deterministic unit tests (no network, no DB).

Covers the brief's acceptance checks:
  - bucketing rules (holding_true / changed / watching; repeated-evidence gate),
  - shot quality graded by zone+context, INDEPENDENT of makes (0-for-5 open shots must
    not become a "stop calling" item),
  - special situations bucketed by AREA (a sideline inbounds never lands in baseline),
  - pace (PPP both ways, live-ball vs dead-ball turnovers separated),
  - results-based labelling when the defensive set was not logged,
  - the cost meter's math,
  - the breakdown-first gate's truthiness contract,
  - one fixture game end-to-end.

Run:  python -m backend.tests.test_halftime_loop
"""
from types import SimpleNamespace

from backend.services import halftime_loop as hl
from backend.services.llm_metering import UsageMeter, MODEL_PRICING


def P(side="offense", result=None, **extra):
    """A first-half play stub. `extra` becomes extra_data; half defaults to 1."""
    extra.setdefault("half", 1)
    return SimpleNamespace(event_type="play", side=side, result=result, extra_data=extra)


def _plan(*def_calls, confidences=None):
    """Minimal opponent scouting block with the given defensive-plan calls."""
    confidences = confidences or {}
    return {"game_plan": {"defensive_plan": [
        {"call": c, "evidence": "film", "confidence": confidences.get(c, "MEDIUM")}
        for c in def_calls]}}


# ── bucketing ─────────────────────────────────────────────────────────────────
def test_holding_true_needs_repeated_evidence():
    plan = _plan("ICE their pick and roll")
    plays = [P(side="defense", defensive_set="Man", opp_primary_action="Pick and Roll")
             for _ in range(4)]
    b = hl.build_buckets(hl.normalize_plan_items(plan), plays)
    assert any("pick and roll" in i["text"].lower() for i in b["holding_true"]), b
    assert b["holding_true"][0]["sample"] >= hl.BUCKET_MIN
    print("  holding_true: confirmed plan read on repeated evidence ✓")


def test_single_possession_is_watching_not_a_bucket():
    plan = _plan("ICE their pick and roll")
    plays = [P(side="defense", defensive_set="Man", opp_primary_action="Pick and Roll")]
    b = hl.build_buckets(hl.normalize_plan_items(plan), plays)
    assert not b["holding_true"], "one possession must not become a tendency"
    assert any("pick and roll" in w["text"].lower() for w in b["watching"]), b
    print("  watching: a single possession is a weak signal, never a bucket ✓")


def test_changed_flags_unplanned_opponent_shift():
    plan = _plan("ICE their pick and roll")  # plan says nothing about drives
    plays = [P(side="defense", defensive_set="Man", opp_primary_action="Drive")
             for _ in range(4)]
    b = hl.build_buckets(hl.normalize_plan_items(plan), plays)
    assert any("drive" in i["text"].lower() for i in b["changed"]), b
    print("  changed: an unplanned opponent shift surfaces on repeated evidence ✓")


def test_changed_flags_high_confidence_plan_item_not_seen():
    plan = _plan("Deny the post to #5", confidences={"Deny the post to #5": "HIGH"})
    # 4 opponent possessions, none a post-up -> a HIGH item with zero support = changed.
    plays = [P(side="defense", defensive_set="Man", opp_primary_action="Drive")
             for _ in range(4)]
    b = hl.build_buckets(hl.normalize_plan_items(plan), plays)
    assert any("post" in i["text"].lower() for i in b["changed"]), b
    print("  changed: a high-confidence plan read not seen in H1 is flagged ✓")


# ── shot quality: graded on look, never on makes ────────────────────────────────
def test_shot_quality_is_independent_of_makes():
    made = [P(side="offense", shot_zone="corner3_left", shot_result="Made") for _ in range(5)]
    missed = [P(side="offense", shot_zone="corner3_left", shot_result="Missed") for _ in range(5)]
    assert hl.grade_shot_quality(made)["tiers"] == hl.grade_shot_quality(missed)["tiers"]
    assert hl.grade_shot_quality(made)["independent_of_result"] is True
    print("  shot quality: identical grade whether shots fell or not ✓")


def test_zero_for_five_open_shots_is_not_stop_calling():
    # 5 corner-3s in transition, all MISSED: good looks, must NOT become "stop calling".
    plays = [P(side="offense", shot_zone="corner3_left", ball_entry="Transition",
               shot_result="Missed") for _ in range(5)]
    b = hl.build_buckets([], plays)
    assert any(i.get("kind") == "open_now" for i in b["open_now"]), b
    assert not any(i.get("kind") == "stop_calling" for i in b["open_now"]), \
        "a cold stretch of GOOD looks must never read as stop-calling"
    print("  shot quality: 0-for-5 good looks = keep getting them, not stop calling ✓")


def test_forced_long_twos_do_trigger_stop_calling():
    plays = [P(side="offense", shot_zone="mid_center", shot_result="Made") for _ in range(4)]
    b = hl.build_buckets([], plays)
    assert any(i.get("kind") == "stop_calling" for i in b["open_now"]), b
    print("  shot quality: a pattern of forced long-twos = stop calling (even when made) ✓")


# ── special situations: by AREA, side never captured ────────────────────────────
def test_special_situations_bucketed_by_area():
    plays = [
        P(side="offense", ball_entry="BLOB"),
        P(side="offense", ball_entry="BLOB"),
        P(side="offense", ball_entry="SLOB"),
        P(side="offense", ball_entry="ATO"),
        P(side="defense", ball_entry="SLOB"),
    ]
    ss = hl.build_special_situations(plays)
    assert ss["offense"] == {"BLOB": 2, "SLOB": 1, "ATO": 1}, ss
    assert ss["defense"]["SLOB"] == 1 and ss["defense"]["BLOB"] == 0, ss
    assert ss["sides_captured"] is False, "no voice -> inbound side still a gap"
    print("  special situations: sideline never lands in the baseline count ✓")


# ── Phase 2 voice capture: the three named data gaps CLOSE when voice captured them ──
def test_voice_shot_openness_reaches_shot_quality_and_closes_the_gap():
    plays = [
        P(side="offense", shot_zone="corner3_left", shot_contested="open", shot_spot="left_corner"),
        P(side="offense", shot_zone="mid_center", shot_contested="contested"),
        P(side="offense", shot_zone="paint", shot_contested="heavily_contested"),
    ]
    sq = hl.grade_shot_quality(plays)
    assert sq["openness_captured"] is True
    assert sq["openness"] == {"open": 1, "contested": 1, "heavily_contested": 1}
    assert sq["contested_rate_pct"] == 66.7  # 2 of 3 contested
    assert sq["by_spot"]["left_corner"] == 1
    sheet = hl.build_halftime_sheet(None, plays)
    assert not any("openness" in g.lower() for g in sheet["data_gaps"]), \
        "openness gap must close once voice captured it"
    print("  voice: shot openness/spot reaches the sheet and closes the gap ✓")


def test_voice_inbound_side_reaches_special_situations_and_closes_the_gap():
    plays = [
        P(side="offense", ball_entry="BLOB", inbound_side="baseline"),
        P(side="offense", ball_entry="SLOB", inbound_side="left"),
        P(side="offense", ball_entry="SLOB", inbound_side="right"),
    ]
    ss = hl.build_special_situations(plays)
    assert ss["sides_captured"] is True
    assert ss["inbound_side"] == {"left": 1, "right": 1, "baseline": 1}
    sheet = hl.build_halftime_sheet(None, plays)
    assert not any("inbound side" in g.lower() for g in sheet["data_gaps"]), \
        "inbound-side gap must close once voice captured it"
    print("  voice: inbound SIDE reaches special situations and closes the gap ✓")


def test_voice_per_player_fouls_reach_the_sheet_and_close_the_gap():
    # Our fouls (committed on defense) carry the committing player via fouled_by_jersey,
    # which voice attribution now populates.
    plays = [
        P(side="defense", fouled_by_jersey="23"),
        P(side="defense", fouled_by_jersey="23"),
        P(side="defense", fouled_by_jersey="5"),
    ]
    fouls = hl.build_fouls(hl._off_plays(plays), hl._def_plays(plays))
    assert fouls["our_player_fouls_captured"] is True
    counts = {f["jersey"]: f["fouls"] for f in fouls["our_player_fouls"]}
    assert counts == {"23": 2, "5": 1}
    sheet = hl.build_halftime_sheet(None, plays)
    assert not any("per-player foul" in g.lower() for g in sheet["data_gaps"]), \
        "per-player foul gap must close once voice captured it"
    print("  voice: per-player foul counts reach the sheet and close the gap ✓")


# ── pace ─────────────────────────────────────────────────────────────────────
def test_pace_ppp_both_ways_and_turnover_split():
    off = [
        P(side="offense", possession_result="2 pts"),
        P(side="offense", possession_result="3 pts"),
        P(side="offense", possession_result="Turnover", turnover_type="Bad Pass"),   # live
        P(side="offense", possession_result="Turnover", turnover_type="Travel"),     # dead
    ]
    deff = [P(side="defense", result="Gave Up 2"), P(side="defense", result="Stop - Missed")]
    pace = hl.build_pace(off, deff)
    assert pace["points"]["ours"] == 5 and pace["ppp_ours"] == round(5 / 4, 2)
    assert pace["points"]["theirs"] == 2 and pace["ppp_theirs_measurable"] is True
    assert pace["turnovers"]["live_ball"] == 1 and pace["turnovers"]["dead_ball"] == 1
    print("  pace: PPP both ways + live-ball vs dead-ball turnovers split ✓")


def test_opponent_ppp_unmeasurable_is_labelled_not_zeroed():
    deff = [P(side="defense", result="Stop - Missed") for _ in range(3)]
    pace = hl.build_pace([P(side="offense", possession_result="2 pts")], deff)
    assert pace["ppp_theirs"] is None and pace["ppp_theirs_measurable"] is False
    print("  pace: opponent PPP reported unavailable, never a false 0 ✓")


# ── results-based labelling ─────────────────────────────────────────────────────
def test_defensive_read_without_set_is_results_based():
    plan = _plan("ICE their pick and roll")
    plays = [P(side="defense", opp_primary_action="Pick and Roll") for _ in range(4)]  # no defensive_set
    b = hl.build_buckets(hl.normalize_plan_items(plan), plays)
    assert b["results_based_defense"] is True
    assert all(i["results_based"] for i in b["holding_true"]), b
    print("  results-based: no logged set -> read labelled results-based ✓")


def test_voice_set_tags_lift_defense_out_of_results_based_labelling():
    """Acceptance #5 (sheet side): when the coach called defensive sets on the possessions
    (voice writes defensive_set), the >=50% guard flips results_based_defense OFF and the
    defensive reads are NOT forced into results-based labelling. 9 of 10 defensive
    possessions carry a set here (the acceptance bar), mirroring the sticky-set logger."""
    plan = _plan("ICE their pick and roll")
    plays = [P(side="defense", defensive_set="Man", opp_primary_action="Pick and Roll") for _ in range(9)]
    plays.append(P(side="defense", opp_primary_action="Pick and Roll"))  # 1 possession with no set
    b = hl.build_buckets(hl.normalize_plan_items(plan), plays)
    assert b["results_based_defense"] is False, "9/10 sets logged must clear the <50% guard"
    assert not any(i["results_based"] for i in b["holding_true"]), b
    print("  results-based: sets called on 9/10 -> real defensive read, not results-based ✓")


# ── metering ─────────────────────────────────────────────────────────────────
def test_usage_meter_cost_math():
    m = UsageMeter()
    usage = SimpleNamespace(input_tokens=1000, output_tokens=500,
                            cache_creation_input_tokens=0, cache_read_input_tokens=0)
    m.track("claude-sonnet-4-6", usage)
    s = m.summary()
    p = MODEL_PRICING["claude-sonnet-4-6"]
    expected = round((1000 * p["in"] + 500 * p["out"]) / 1_000_000, 4)
    assert s["total_usd"] == expected and s["calls"] == 1, s
    # An unknown model falls back to Sonnet pricing, never $0.
    m2 = UsageMeter(); m2.track("some-future-model", usage)
    assert m2.summary()["total_usd"] == expected
    print("  metering: cost math + unknown-model fallback ✓")


# ── gate truthiness (contract, no live DB) ──────────────────────────────────────
class _FakeResult:
    def __init__(self, v): self._v = v
    def scalar(self): return self._v


class _FakeDB:
    def __init__(self, v): self._v = v
    async def execute(self, _q): return _FakeResult(self._v)


def test_gate_truthiness():
    import asyncio
    assert asyncio.run(hl.has_paid_breakdown(_FakeDB(0), "org", "game")) is False
    assert asyncio.run(hl.has_paid_breakdown(_FakeDB(2), "org", "game")) is True
    print("  gate: no billable breakdown -> False; one -> True ✓")


# ── one fixture game end-to-end (deterministic sheet) ────────────────────────────
def test_fixture_game_end_to_end():
    scouting = _plan("ICE their pick and roll", "Deny #5 in the post",
                     confidences={"Deny #5 in the post": "HIGH"})
    plays = []
    # Opponent keeps running PnR (plan holds), never posts up (#5 abandoned -> changed),
    # and starts attacking off the drive (unplanned shift -> changed).
    plays += [P(side="defense", defensive_set="Man", opp_primary_action="Pick and Roll") for _ in range(4)]
    plays += [P(side="defense", defensive_set="Man", opp_primary_action="Drive") for _ in range(3)]
    # Our offense: good corner-3 looks in transition (open_now), some forced long-twos.
    plays += [P(side="offense", shot_zone="corner3_left", ball_entry="Transition", shot_result="Missed") for _ in range(4)]
    plays += [P(side="offense", shot_zone="mid_center", shot_result="Made") for _ in range(3)]
    plays += [P(side="offense", possession_result="Turnover", turnover_type="Bad Pass")]
    plays += [P(side="offense", ball_entry="BLOB"), P(side="offense", ball_entry="SLOB")]
    plays += [P(side="offense", late_game=True, possession_result="2 pts")]

    sheet = hl.build_halftime_sheet(scouting, plays, opponent="Jefferson")
    assert sheet["sport"] == "basketball" and sheet["opponent"] == "Jefferson"
    assert sheet["plan_source"] == hl.PLAN_SOURCE_ALL and sheet["has_pregame_plan"] is True
    assert sheet["possessions"]["theirs"] == 7
    b = sheet["buckets"]
    assert any("pick and roll" in i["text"].lower() for i in b["holding_true"])
    assert b["changed"], "expected at least one changed item (drive shift and/or abandoned post)"
    assert any(i.get("kind") == "open_now" for i in b["open_now"])
    assert all(len(b[k]) <= hl.MAX_PER_BUCKET for k in ("holding_true", "changed", "open_now"))
    assert sheet["shot_quality"]["ours"]["independent_of_result"] is True
    assert sheet["special_situations"]["offense"]["BLOB"] == 1
    assert sheet["data_gaps"], "data gaps must be surfaced, never hidden"
    # Fallback phrasing (no network) is deterministic and complete.
    ph = hl._fallback_phrasing(sheet)
    assert "holding_true" in ph and "late_game_file" in ph and len(ph["late_game_file"]) <= 4
    print("  fixture game: full sheet computed end-to-end, buckets capped, gaps surfaced ✓")


def run():
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn()
    print("\nALL HALFTIME-LOOP ASSERTIONS PASSED")


if __name__ == "__main__":
    run()
