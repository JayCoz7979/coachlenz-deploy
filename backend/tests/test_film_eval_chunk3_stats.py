"""Chunk 3: computed_stats (report_computed_stats) and the addendum fixes.

All offline. No network, no DB, no API key beyond the CI dummy.

- computed_stats matches the Dec 3 wave 2 aggregator on FX-04 and FX-06
  (full and half) with NO FX-04 patch: the decoy shots are dropped because the
  scoreboard clock says the film was dead, not because a fixture id is named.
- Flag off: the basketball report request is byte-identical to chunk 2
  (golden hashes captured from the chunk 2 tree, b8f5384).
- Flag on: the request gains only the COMPUTED STATS block.
- score_reconcile recheck threshold (a three then a layup, 5 points, passes).
- _scoreboard_fallback_model is explicit and never follows detect_model_next.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
from pathlib import Path

import pytest

try:
    from backend.services import computed_stats as cs
except ImportError:      # the chunk 2 tree, when the golden script captures hashes there
    cs = None

FIX = Path(__file__).resolve().parents[1] / "evals" / "film_report_eval" / "fixtures"

# Captured with capture_reports() against the chunk 2 tree (b8f5384).
GOLDEN_REPORTS = {
    "opponent": "ae10a7929905962f8ff8926ea0ed6d9538107aaa51a1d24acf9098ee95b9731f",
    "self_scout": "c107410971d905657f30c148c38e71f056e487b8d01d01f39fac2e754b236c7d",
}

TS = {"offense_plays": 40, "defense_plays": 30, "total_plays": 70,
      "scouting": {"game_plan_priorities": [{"adjustment": "Hedge the high ball screen"}]},
      "shot_zones": {"paint": {"attempts": 20, "made": 11}}}


class _Msg:
    content = [type("B", (), {"type": "text", "text": "[]"})()]


def capture_reports(computed=None):
    """Hash of every _create_report_message call for a basketball report."""
    from backend.services import report_writer as rw
    seen = []

    async def fake(**kw):
        seen.append(kw)
        return _Msg()

    orig = rw._create_report_message
    rw._create_report_message = fake
    try:
        out, raw = {}, {}
        for rt in ("opponent", "self_scout"):
            seen.clear()
            kw = {} if computed is None else {"computed_stats": computed}
            asyncio.run(rw.generate_prose_sections(sport="basketball", tendency_summary=TS,
                                                   report_type=rt, report_next=False, **kw))
            raw[rt] = [dict(c) for c in seen]
            out[rt] = hashlib.sha256(json.dumps(seen, sort_keys=True, default=str).encode()).hexdigest()
        return out, raw
    finally:
        rw._create_report_message = orig


def capture():          # used by the golden script (same shape as the chunk 3 request test)
    return capture_reports()[0]


def _packet(fid):
    return json.loads((FIX / f"packet-{fid}.json").read_text())


def _strip(d):
    if isinstance(d, dict):
        return {k: _strip(v) for k, v in d.items() if k not in ("dead_time", "runs_source", "format")}
    if isinstance(d, list):
        return [_strip(x) for x in d]
    return d


# ── computed_stats vs wave 2 ─────────────────────────────────────────────────
@pytest.mark.parametrize("fid", ["FX-04", "FX-06"])
@pytest.mark.parametrize("kind", ["full", "half"])
def test_matches_wave2_without_fx04_patch(fid, kind):
    p = _packet(fid)
    expected = json.loads((FIX / "wave2_expected.json").read_text())[fid][kind]
    got = cs.aggregate(p["events"], kind=kind, halftime_sec=p["halftime_sec"],
                       dead_time=p["dead_time"], scoreboard_reads=p["scoreboard_reads"])
    assert _strip(got) == _strip(expected)


def test_fx04_decoys_dropped_from_clock_not_fixture_id():
    p = _packet("FX-04")
    p["fixture_id"] = "renamed"            # nothing keys off the id any more
    got = cs.aggregate(p["events"], kind="full", halftime_sec=p["halftime_sec"],
                       dead_time=p["dead_time"], scoreboard_reads=p["scoreboard_reads"])
    dropped = got["excluded"]["dead_time_event_t_secs"]
    for t in (120.0, 1500.0, 5300.0):
        assert t in dropped
    assert got["dead_time"]["inferred"], "decoys must come from inferred windows"
    code = Path(cs.__file__).read_text().split('"""', 2)[2]     # skip the module docstring
    assert "FX04_DEAD" not in code and "fixture_id" not in code


def test_fx06_restart_read_does_not_drop_real_plays():
    p = _packet("FX-06")
    got = cs.aggregate(p["events"], kind="full", halftime_sec=p["halftime_sec"],
                       dead_time=p["dead_time"], scoreboard_reads=p["scoreboard_reads"])
    assert got["excluded"]["dead_time_events"] == 0


def test_no_reads_no_inferred_windows():
    assert cs.infer_dead_time([]) == []
    got = cs.aggregate([], kind="full")
    assert got["dead_time"]["inferred"] == []


def test_free_throw_inside_inferred_window_is_kept():
    reads = [{"t_sec": 0, "clock": "8:00", "period": 1}, {"t_sec": 300, "clock": "5:00", "period": 1},
             {"t_sec": 600, "clock": "5:00", "period": 1}]
    ev = [{"t_sec": 400.0, "type": "free_throw", "team": "home", "jersey": "3", "shot_zone": None,
           "points_attempted": 1, "result": "made", "result_evidence": "visual", "confidence": "high"},
          {"t_sec": 410.0, "type": "shot", "team": "home", "jersey": "3", "shot_zone": "paint",
           "points_attempted": 2, "result": "made", "result_evidence": "visual", "confidence": "high"}]
    got = cs.aggregate(ev, kind="full", scoreboard_reads=reads)
    assert got["excluded"]["dead_time_event_t_secs"] == [410.0]
    assert got["event_counts"]["free_throws_after_cleaning"] == 1


# ── saved events ─────────────────────────────────────────────────────────────
class _Row:
    def __init__(self, **kw):
        self.__dict__.update(kw)


def test_event_from_saved_maps_fields():
    r = _Row(time_seconds=95, event_type="shot", side="defense", result="Made", player="#24",
             extra_data={"shot_zone": "Corner Three", "points": 3, "confidence": 0.9,
                         "result_source": "scoreboard"})
    e = cs.event_from_saved(r)
    assert e == {"t_sec": 95.0, "type": "shot", "team": "away", "jersey": "24", "jersey_legible": True,
                 "shot_zone": "three", "points_attempted": 3, "result": "made",
                 "result_evidence": "scoreboard", "confidence": "high"}
    ft = cs.event_from_saved({"time_seconds": 10, "event_type": "shot", "side": "offense",
                              "result": "Missed", "extra_data": {"shot_type": "Free Throw",
                                                                 "confidence": 0.3}})
    assert ft["type"] == "free_throw" and ft["team"] == "home" and ft["confidence"] == "low"
    assert cs.event_from_saved({"event_type": "shot"}) is None


def test_from_saved_events_ignores_non_shots():
    rows = [{"time_seconds": 5, "event_type": "game_meta", "extra_data": {}},
            {"time_seconds": 50, "event_type": "shot", "side": "offense", "result": "Made",
             "player": "4", "extra_data": {"shot_zone": "paint", "points": 2}}]
    got = cs.from_saved_events(rows)
    assert got["event_counts"]["events_in_scope"] == 1
    assert got["runs_source"] == "made_shot_points"


# ── report_writer wiring ─────────────────────────────────────────────────────
def test_report_flag_off_byte_identical_to_chunk2():
    assert capture_reports()[0] == GOLDEN_REPORTS


def test_report_flag_on_adds_only_the_block():
    stats = cs.from_saved_events([{"time_seconds": 50, "event_type": "shot", "side": "offense",
                                   "result": "Made", "player": "4",
                                   "extra_data": {"shot_zone": "paint", "points": 2}}])
    _, off = capture_reports()
    _, on = capture_reports(stats)
    block = cs.prompt_block(stats)
    p_off, p_on = off["opponent"][0]["prompt"], on["opponent"][0]["prompt"]
    assert p_on.replace(block, "", 1) == p_off
    assert "COMPUTED STATS" in p_on and "never recount" in p_on
    assert {k: v for k, v in on["opponent"][0].items() if k != "prompt"} == \
           {k: v for k, v in off["opponent"][0].items() if k != "prompt"}


def test_flag_registered_off():
    from backend.services import feature_flags
    from backend.config import settings
    assert cs.FLAG in feature_flags.FLAGS
    assert feature_flags.FLAGS[cs.FLAG]["category"] == "Analysis cost"
    assert settings.REPORT_COMPUTED_STATS is False


def test_worker_passes_computed_stats_only_behind_flag():
    src = (Path(__file__).resolve().parents[1] / "workers" / "worker_reports.py").read_text()
    assert "is_enabled(db, computed_stats_mod.FLAG)" in src
    assert 'extra["computed_stats"] = computed_stats_mod.from_saved_events(events)' in src
    assert "**extra" in src


# ── addendum: score recheck threshold ────────────────────────────────────────
def _reads(*pairs):
    return [{"t": t, "home": h, "away": 10, "clock": "5:00", "conf": 0.95}
            for t, h in pairs]


def test_score_recheck_threshold():
    from backend.services import score_reconcile as sr
    assert sr.RECHECK_MAX_RISE == 6
    # a three then a layup: +5 in 15 s is real basketball, no recheck
    assert not sr.slice_fails_reconciliation(_reads((0, 20), (15, 25)))
    # a three each way inside the gap: +6 still passes
    assert not sr.slice_fails_reconciliation(_reads((0, 20), (18, 26)))
    # +7 in 10 s cannot happen, so the slice is re-read
    assert sr.slice_fails_reconciliation(_reads((0, 20), (10, 27)))
    # a big rise over a long gap is normal play
    assert not sr.slice_fails_reconciliation(_reads((0, 20), (60, 30)))


# ── addendum: scoreboard fallback model ──────────────────────────────────────
def test_scoreboard_fallback_model_is_explicit():
    from backend.workers import worker_ai_detect as w
    from backend.config import settings
    fn = w.AiDetectWorker._scoreboard_fallback_model
    assert "detect_model_next" in (fn.__doc__ or "")

    class _Fake:
        pass
    f = _Fake()
    f.__dict__.update({"_run_models": {"detect": "claude-sonnet-5-5"}})
    expected = (getattr(settings, "DETECT_SCOREBOARD_MODEL", "") or "").strip() or w.DETECT_MODEL
    assert fn(f) == expected                      # detect_model_next on does not move it
    from backend.services import model_tiering
    assert model_tiering.resolve_run_models(settings, {})["scoreboard_sonnet"] == expected
