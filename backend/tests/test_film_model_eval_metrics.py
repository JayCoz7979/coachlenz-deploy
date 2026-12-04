"""Film model eval: gold loader and metric functions on hand-built cases."""
import json

import pytest

from backend.evals.film_model_eval import gold as g
from backend.evals.film_model_eval import metrics as m


def _ev(t, et, team="home", val=None, j=None, zone=None):
    return {"t_sec": t, "event_type": et, "team": team, "shot_value": val, "shooter_jersey": j, "court_zone": zone}


GOLD = [_ev(10, "made_fg", val=2), _ev(20, "missed_fg", "away", 3), _ev(30, "made_ft", val=1),
        _ev(31, "missed_ft", val=1), _ev(40, "made_fg", "away", 3), _ev(41, "def_rebound")]


def test_match_is_one_to_one_and_closest_first():
    pairs = m.match_by_time([{"t_sec": 10}, {"t_sec": 11}], [{"t_sec": 10.6}], tol=2.0)
    assert pairs == [(1, 0)]
    assert m.match_by_time([{"t_sec": 10}], [{"t_sec": 12.5}], tol=2.0) == []


def test_basketball_perfect_and_imperfect():
    perfect = m.basketball_metrics(GOLD, GOLD, gold_final={"home": 3, "away": 3},
                                   pred_final={"home": 3, "away": 3})
    assert perfect["shot_recall"] == perfect["shot_precision"] == 1.0
    assert perfect["made_miss_accuracy"] == perfect["value_accuracy"] == perfect["ft_found_rate"] == 1.0
    assert perfect["final_score_exact"] is True and perfect["scoring_play_agreement"] == 1.0
    assert perfect["points_gold"] == {"home": 3, "away": 3, "unattributed": 0}

    pred = [
        {"t_sec": 11.5, "event_type": "made_fg", "made": True, "shot_value": 2},     # within 2.0 s
        {"t_sec": 20, "event_type": "unknown_fg", "made": None, "shot_value": 3},    # no make/miss call
        {"t_sec": 30, "event_type": "made_fg", "made": True, "shot_value": 2},       # FT called a 2
        {"t_sec": 43, "event_type": "made_fg", "made": True, "shot_value": 3},       # 3.0 s late: miss
        {"t_sec": 50, "event_type": "missed_fg", "made": False, "shot_value": 2},    # phantom
    ]
    r = m.basketball_metrics(GOLD, pred, gold_final={"home": 3, "away": 3}, pred_final={"home": 3, "away": 4})
    assert r["shots_matched"] == 3 and r["shot_recall"] == 0.6 and r["shot_precision"] == 0.6
    assert r["made_miss_accuracy"] == round(2 / 3, 4) and r["made_miss_no_call"] == 1
    assert r["value_accuracy"] == round(2 / 3, 4)
    assert r["ft_found"] == 0 and r["ft_found_rate"] == 0.0
    assert r["final_score_exact"] is False and r["final_score_abs_error"] == 1
    assert r["points_pred_from_events"]["unattributed"] == 7


def test_final_score_allows_swapped_sides():
    r = m.final_score_check({"home": 50, "away": 41}, {"home": 41, "away": 50})
    assert r["final_score_exact"] is True and r["final_score_swapped"] is True


def test_event_scoring_changed():
    assert m.event_scoring_changed(GOLD, GOLD) == 0
    assert m.event_scoring_changed(GOLD, GOLD[1:]) == 1


def test_football_metrics():
    gp = [{"t_sec": 5, "down": 1, "distance": 10, "play_type": "Run", "formation": "Shotgun",
           "personnel": "11", "yards_gained": 4, "scoring": None, "primary_jersey": "22"},
          {"t_sec": 40, "down": 2, "distance": 6, "play_type": "Pass", "formation": "Shotgun",
           "personnel": "11", "yards_gained": 30, "scoring": "TD", "primary_jersey": "8"},
          {"t_sec": 80, "down": None, "distance": None, "play_type": "PAT", "yards_gained": None,
           "scoring": "PAT", "primary_jersey": None}]
    pp = [{"t_sec": 6, "down": 1, "distance": 10, "play_type": "run", "formation": "Pistol",
           "personnel": "11", "yards_gained": 6, "scoring": None, "primary_jersey": "22"},
          {"t_sec": 41, "down": 2, "distance": 7, "play_type": "Pass", "formation": "Shotgun",
           "personnel": "12", "yards_gained": 30, "scoring": "TD", "primary_jersey": None}]
    r = m.football_metrics(gp, pp)
    assert r["play_recall"] == round(2 / 3, 4) and r["play_precision"] == 1.0
    assert r["down_distance_agreement"] == 0.5
    assert r["play_type_agreement"] == 1.0 and r["formation_agreement"] == 0.5
    assert r["personnel_agreement"] == 0.5 and r["result_yards_mae"] == 1.0
    assert r["scoring_plays_matched"] == 1 and r["scoring_plays_gold"] == 2
    assert r["jersey_read_rate"] == 0.5 and r["jersey_accuracy"] == 1.0


def test_scoreboard_metrics_and_changes():
    gold_reads = [{"t_sec": 0, "home": 10, "away": 8, "clock": "5:00"},
                  {"t_sec": 2, "home": 12, "away": 8, "clock": "4:58"}]
    same = m.scoreboard_metrics(gold_reads, gold_reads)
    assert same["digit_agreement"] == 1.0 and same["clock_agreement"] == 1.0
    misread = [{"t_sec": 0, "home": 10, "away": 3, "clock": "05:00"},
               {"t_sec": 2, "home": 12, "away": 8, "clock": "4:57"}]
    r = m.scoreboard_metrics(gold_reads, misread)
    assert r["digit_agreement"] == round(5 / 6, 4)  # "3" vs "8" misses 1 of 6 padded digits and r["clock_agreement"] == 0.5
    swapped = [{"t_sec": 0, "home": 8, "away": 10}, {"t_sec": 2, "home": 8, "away": 12}]
    assert m.scoreboard_metrics(gold_reads, swapped)["swapped"] is True
    assert m.scoring_plays_changed(gold_reads, gold_reads) == 0
    assert m.scoring_plays_changed(gold_reads, misread) == 1   # 3 -> 8 reads as a +5 away


def test_ops_metrics():
    calls = [{"json_valid": True, "stop_reason": "end_turn", "latency_ms": 100, "output_tokens": 130,
              "visible_text_tokens": 100, "window_start": 0, "window_end": 10},
             {"json_valid": False, "stop_reason": "max_tokens", "latency_ms": 300, "output_tokens": 600,
              "visible_text_tokens": 0, "window_start": 10, "window_end": 20}]
    rows = [{"confidence": 0.9}, {"confidence": 0.6}, {"confidence": None}, {"needs_review": True}]
    r = m.ops_metrics(calls, rows, duration_sec=40)
    assert r["json_validity_rate"] == 0.5 and r["truncation_rate"] == 0.5 and r["silent_truncations"] == 1
    assert r["needs_review_rate"] == 0.5
    assert r["coverage_pct"] == 25.0
    assert r["latency_p50_ms"] == 200.0 and r["latency_p95_ms"] == 290.0
    assert r["thinking_tokens"] == 630 and r["thinking_split"] == "ESTIMATE"
    measured = m.ops_metrics([{**calls[0], "thinking_tokens": 30}])
    assert measured["thinking_split"] == "MEASURED" and measured["thinking_tokens"] == 30


def _gold_dict(**over):
    d = {"format": g.FORMAT, "sport": "basketball", "film_id": "f1", "final_score": {"home": 2, "away": 0},
         "period_scores": [{"period": 1, "home": 2, "away": 0}],
         "events": [{"t_sec": 3, "event_type": "made_fg", "team": "home", "court_zone": "Restricted Area"}],
         "scoreboard": [{"t_sec": 0, "home": 0, "away": 0}, {"t_sec": 4, "home": 2, "away": 0}]}
    d.update(over)
    return d


def test_gold_loader_accepts_and_defaults_shot_value():
    out = g.validate_gold(_gold_dict())
    assert out["events"][0]["shot_value"] == 2


def test_gold_loader_lists_every_problem():
    bad = _gold_dict(events=[{"t_sec": "x", "event_type": "dunk", "team": "home"},
                             {"t_sec": 5, "event_type": "made_ft", "team": "home", "shot_value": 3}],
                     scoreboard=[{"t_sec": 0, "home": 5, "away": 0}, {"t_sec": 2, "home": 3, "away": 0}])
    with pytest.raises(g.GoldError) as e:
        g.validate_gold(bad)
    msg = str(e.value)
    assert "t_sec must be a number" in msg and "event_type must be one of" in msg
    assert "a free throw has shot_value 1" in msg and "score went down" in msg


def test_gold_loader_flags_events_that_do_not_sum_to_final():
    bad = _gold_dict(final_score={"home": 5, "away": 0},
                     period_scores=[{"period": 1, "home": 5, "away": 0}],
                     scoreboard=[{"t_sec": 0, "home": 0, "away": 0}, {"t_sec": 4, "home": 5, "away": 0}])
    with pytest.raises(g.GoldError) as e:
        g.validate_gold(bad)
    assert "final_score" in str(e.value)


def test_gold_csv_folder_round_trip(tmp_path):
    g.write_templates(str(tmp_path))
    (tmp_path / "meta.json").write_text(json.dumps({k: v for k, v in _gold_dict().items()
                                                    if k not in ("events", "scoreboard")}))
    with open(tmp_path / "basketball_events.csv", "a") as fh:
        fh.write("3,1,7:12,made_fg,home,,12,Restricted Area,\n")
    with open(tmp_path / "scoreboard.csv", "a") as fh:
        fh.write("0,1,0,0,7:15,true\n4,1,2,0,7:11,true\n")
    out = g.load_gold(str(tmp_path))
    assert out["events"][0]["shooter_jersey"] == "12" and out["events"][0]["clock"] == "7:12"
    assert len(out["scoreboard"]) == 2


def test_detection_json_normalizers():
    win = {"plays": [
        {"frame": 2, "event_type": "shot", "result": "Made", "shot_type": "3-Pointer", "shot_zone": "Top of Key 3"},
        {"frame": 3, "event_type": "shot", "result": None, "shot_zone": "Free Throw Line"},
        {"frame": 4, "event_type": "rebound", "side": "offense"},
        {"frame": 5, "event_type": "assist"}],
        "score_reads": []}
    rows = g.basketball_from_detection(win, t0=100, frame_dt=2)
    assert [r["event_type"] for r in rows] == ["made_fg", "unknown_ft", "off_rebound"]
    assert rows[0]["t_sec"] == 102 and rows[0]["shot_value"] == 3 and rows[1]["shot_value"] == 1
    fb = g.football_from_detection({"plays": [{"frame": 1, "result": "Touchdown, 12 yd run", "st_unit": None,
                                               "play_type": "Run"}]}, t0=0, frame_dt=3)
    assert fb[0]["scoring"] == "TD"
    sb = g.scoreboard_from_timeline({"reads": [{"frame": 1, "home": "7", "away": 3}, {"frame": 2, "home": None}]},
                                    t0=0, frame_dt=1)
    assert sb == [{"t_sec": 0, "home": 7, "away": 3, "clock": None, "clock_running": None, "conf": None}]


def test_gold_cli_validate_and_templates(tmp_path, capsys):
    good = tmp_path / "g.json"
    good.write_text(json.dumps(_gold_dict()))
    assert g.main(["validate", str(good)]) == 0
    assert "OK basketball f1" in capsys.readouterr().out
    bad = tmp_path / "b.json"
    bad.write_text(json.dumps(_gold_dict(final_score={"home": 9, "away": 0})))
    assert g.main(["validate", str(bad)]) == 1
    assert "final_score" in capsys.readouterr().err
    assert g.main(["templates", str(tmp_path / "t")]) == 0
    assert (tmp_path / "t" / "scoreboard.csv").read_text().startswith("t_sec,period,home,away")
