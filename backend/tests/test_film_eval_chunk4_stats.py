"""Chunk 4 hostile review: infer_dead_time on bad reads, and the computed_stats copy check."""
from backend.services import computed_stats as cs


def _r(t, period, clock):
    return {"t_sec": t, "period": period, "clock": clock}


def test_misread_zero_mid_period_does_not_drop_the_rest_of_the_period():
    reads = [_r(0, 1, "8:00"), _r(200, 1, "0:00"), _r(400, 1, "5:10"), _r(600, 1, "3:00"),
             _r(900, 1, "0:00"), _r(1000, 2, "8:00")]
    win = cs.infer_dead_time(reads)
    zero = [w for w in win if w["reason"].endswith("0:00")]
    # the misread at 200 s is its own one-read run; the real end of period 1 runs to period 2
    assert {"start_sec": 200, "end_sec": 200} == {k: zero[0][k] for k in ("start_sec", "end_sec")}
    assert zero[1]["start_sec"] == 900 and zero[1]["end_sec"] == 1000 and zero[1]["end_open"]
    assert not cs._in(500, win)            # live play between the two 0:00 reads is kept


def test_reads_without_period_never_span_the_game():
    reads = [_r(0, None, "8:00"), _r(480, None, "0:00"), _r(600, None, "8:00"), _r(1080, None, "0:00"),
             _r(1200, None, "8:00"), _r(1700, None, "0:00")]
    win = cs.infer_dead_time(reads)
    assert not cs._in(800, win) and not cs._in(1400, win)
    assert max(w["end_sec"] - w["start_sec"] for w in win) <= 120


def test_bad_clock_values_are_ignored():
    for bad in ("nan", "inf", "-1:00", "-5", "", "12:", "x"):
        assert cs._clock_s(bad) is None, bad
    assert cs.infer_dead_time([_r(0, 1, "nan"), _r(10, 1, "inf")]) == []


def test_copy_check_flags_a_line_not_in_stats():
    stats = {"home": {"fg": {"made": 5, "attempts": 12}, "ft": {"made": 3, "attempts": 4}}}
    ok = {"summary": "We shot 5 of 12 from the field and 3-for-4 at the line."}
    assert cs.copy_check(ok, stats) == {"pairs_checked": 2, "mismatch_count": 0, "mismatches": []}
    bad = ["We shot 6 of 12.", {"x": "Free throws 3/4, threes 2 of 9"}]
    r = cs.copy_check(bad, stats)
    assert r["mismatch_count"] == 2 and "6 of 12" in r["mismatches"]


def test_copy_check_ignores_times_scores_and_never_raises():
    stats = {"fg": {"made": 1, "attempts": 2}}
    assert cs.copy_check("At 12:30 the score was 44-40. 1 of 2.", stats)["mismatch_count"] == 0
    for junk in (None, 3, [], {}, [None, {"a": [1, "2 of 9"]}]):
        cs.copy_check(junk, {})
