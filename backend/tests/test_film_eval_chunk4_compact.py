"""Chunk 4 hostile review: compact JSON on messy, truncated and hostile replies.

Pure: no worker import, no DB, no network. The worker's parse is copied out of
worker_ai_detect.py with ast so these tests use the exact production code.
"""
import ast
import json
import os
import random

import pytest

from backend.evals.film_model_eval import harness as h
from backend.services import compact_detect as cd

WORKER = os.path.join(os.path.dirname(__file__), "..", "workers", "worker_ai_detect.py")


def _worker_loads_object():
    """AiDetectWorker._loads_object, compiled from the worker source on its own."""
    tree = ast.parse(open(WORKER, encoding="utf-8").read())
    for cls in (n for n in tree.body if isinstance(n, ast.ClassDef)):
        for fn in cls.body:
            if isinstance(fn, ast.FunctionDef) and fn.name == "_loads_object":
                fn.decorator_list = []
                mod = ast.Module(body=[fn], type_ignores=[])
                ns = {"json": json}
                exec(compile(mod, WORKER, "exec"), ns)
                return ns["_loads_object"]
    raise AssertionError("_loads_object not found")


LOADS = _worker_loads_object()


def _verbose_play(sport, **kw):
    template, _, _ = cd.tables(sport)
    p = dict(template)
    p.update(kw)
    return p


def _decode_verbose(reply, sport):
    out, problems = cd.decode_with_report(reply, sport)
    return out, problems


# ── the decoder never raises and never lets a stray number through ───────────
HOSTILE = [
    None, [], "text", 3, {}, {"p": None}, {"p": "plays"}, {"p": {}}, {"p": [None, 1, "x", []]},
    {"p": [{}]}, {"p": [{"et": 999, "r": -1, "s": 1e9}]}, {"p": [{"pl": "7"}]},
    {"p": [{"pl": [None, 5, {"t": 9, "j": 23}]}]}, {"sr": [{"cr": "yes"}]}, {"p": [], "sr": None},
    {"p": [{"et": "2", "r": 1.0, "sz": "Left Corner 3", "pt": "1", "ko": "false"}]},
    {"p": [{"et": True, "r": False}]}, {"p": [{"et": float("nan")}]},
    {"plays": [{"s": 0, "et": 0, "r": 0, "c": 0.9, "f": 2}]},
    {"p": [{"s": 0, "et": 0}], "plays": [{"side": "offense"}]},
]


@pytest.mark.parametrize("reply", HOSTILE)
@pytest.mark.parametrize("sport", ["basketball", "football"])
def test_decode_never_raises_and_leaves_no_bad_code(reply, sport):
    out, problems = cd.decode_with_report(reply, sport)
    if isinstance(out, dict) and isinstance(out.get("plays"), list) and reply is not out:
        _, _, enums = cd.tables(sport)
        for p in out["plays"]:
            assert isinstance(p, dict)
            for k, table in enums.items():
                v = p.get(k)
                # an enum field ends as a label, a label the model wrote out, or None
                assert v is None or isinstance(v, str), (k, v)


def test_string_and_float_codes_decode():
    out, problems = cd.decode_with_report({"p": [{"s": "0", "et": 0.0, "r": "1", "c": 0.8, "f": 1}]}, "basketball")
    p = out["plays"][0]
    assert (p["side"], p["event_type"], p["result"]) == ("offense", "shot", "Missed")
    assert problems == {}


def test_out_of_range_code_becomes_null_and_is_counted():
    out, problems = cd.decode_with_report({"p": [{"s": 0, "et": 0, "r": 99, "c": 0.8, "f": 1}]}, "basketball")
    assert out["plays"][0]["result"] is None
    assert problems == {"enum_out_of_range": 1}


def test_written_out_label_is_kept_even_outside_table():
    out, _ = cd.decode_with_report({"p": [{"s": 0, "et": 0, "r": "Air Ball", "c": 0.8, "f": 1}]}, "basketball")
    assert out["plays"][0]["result"] == "Air Ball"


def test_compact_plays_under_long_top_key_are_decoded():
    out, problems = cd.decode_with_report({"plays": [{"s": 0, "et": 0, "r": 0, "c": 0.9, "f": 2}]}, "basketball")
    p = out["plays"][0]
    assert p["event_type"] == "shot" and p["result"] == "Made" and p["frame"] == 2
    assert set(cd.BB_TEMPLATE) <= set(p)


def test_verbose_reply_is_the_same_object():
    reply = {"plays": [_verbose_play("basketball", result="Made")], "score_reads": []}
    out, problems = cd.decode_with_report(reply, "basketball")
    assert out is reply and problems == {}


def test_both_top_keys_uses_compact_and_counts():
    out, problems = cd.decode_with_report({"p": [{"s": 1, "et": 1, "c": 0.7, "f": 3}],
                                            "plays": [{"side": "offense"}]}, "basketball")
    assert [p["event_type"] for p in out["plays"]] == ["turnover"]
    assert problems["both_top_keys"] == 1


def test_non_list_and_non_object_plays():
    out, problems = cd.decode_with_report({"p": "none"}, "basketball")
    assert out["plays"] == [] and problems == {"plays_not_list": 1}
    out, problems = cd.decode_with_report({"p": [3, {"s": 0, "et": 0, "c": 0.5, "f": 1}]}, "basketball")
    assert len(out["plays"]) == 1 and problems == {"play_not_object": 1}


def test_bool_spellings():
    out, _ = cd.decode_with_report({"p": [{"s": 0, "et": 0, "c": 0.5, "f": 1, "pt": "1", "ko": "false", "m": 1}],
                                    "sr": [{"f": 1, "h": 2, "a": 0, "cr": 1, "c": 0.9}]}, "basketball")
    p = out["plays"][0]
    assert p["paint_touch"] is True and p["kick_out"] is False and p["motion"] is True
    assert out["score_reads"][0]["clock_running"] is True


def test_no_short_key_is_another_fields_long_key():
    for sport in ("basketball", "football"):
        _, short, _ = cd.tables(sport)
        assert len(set(short.values())) == len(short), sport
        assert not (set(short.values()) & set(short)), sport


# ── truncation: every cut of a real compact reply ───────────────────────────
def _compact_reply(sport, n=4, seed=3):
    rnd = random.Random(seed)
    template, _, enums = cd.tables(sport)
    plays = []
    for i in range(n):
        p = dict(template)
        for k, table in enums.items():
            if rnd.random() < 0.5:
                p[k] = rnd.choice(table)
        p["frame"] = i + 1
        plays.append(p)
    verbose = {"plays": plays}
    if sport == "basketball":
        verbose["score_reads"] = [{"frame": 1, "home": 10, "away": 8, "clock_running": True, "conf": 0.9}]
    return verbose, json.dumps(cd.encode(verbose, sport), separators=(",", ":"))


@pytest.mark.parametrize("sport", ["basketball", "football"])
def test_truncated_compact_reply_is_never_half_decoded(sport):
    """The worker parses all or nothing: a cut reply gives {} (no plays, logged as a
    max_tokens truncation), never a partial play with wrong fields."""
    verbose, text = _compact_reply(sport)
    for cut in range(0, len(text)):
        val, ok = LOADS(text[:cut])
        assert ok is False and val == {}
        out, problems = cd.decode_with_report(val, sport)
        assert out == {} and problems == {}
    val, ok = LOADS(text)
    assert ok and cd.decode(val, sport) == verbose


def test_fenced_and_prose_replies_match_worker():
    """harness.worker_parse is the worker's parse: fences are fine, a sentence before
    the JSON is not (the old harness parse accepted it and overstated validity)."""
    body = '{"p": []}'
    cases = [body, "```json\n" + body + "\n```", "Here you go:\n" + body, body + "\nDone.", "```\n" + body + "```",
             "", "[]", '{"p": [', "```json```"]
    for t in cases:
        val, ok = LOADS(t)
        assert (h.worker_parse(t) is not None) == ok, t
        if ok:
            assert h.worker_parse(t) == val


# ── harness compact arm ──────────────────────────────────────────────────────
def _arm(compact):
    st = {"model": "claude-sonnet-4-6", "thinking": "none", "max_tokens": 8192, "frames_per_call": 5,
          "prompt": "DETECTION_PROMPT_BASKETBALL"}
    if compact:
        st["compact_json"] = True
    return {"name": "a", "stages": {"detect": st}}


def test_compact_arm_has_its_own_recorded_variant():
    assert h._variant(_arm(True)["stages"]["detect"]) != h._variant(_arm(False)["stages"]["detect"])


def test_call_row_decodes_compact_and_scores_with_worker_parse():
    win = [{"t_sec": 10.0, "sha256": "x"}, {"t_sec": 11.0, "sha256": "y"}]
    man = {"frames": win, "sport": "basketball"}
    st = _arm(True)["stages"]["detect"]
    msg = {"content": [{"type": "text", "text": '{"p": [{"s": 0, "et": 0, "r": 0, "c": 0.9, "f": 1, "pl": []}]}'}],
           "stop_reason": "end_turn", "usage": {}}
    call, _, parsed = h._call_row(_arm(True), "detect", 0, win, st, msg, 1, batch=False, man=man,
                                  sport="basketball")
    assert call["json_valid"] and parsed["plays"][0]["result"] == "Made"
    prose = {"content": [{"type": "text", "text": "Sure: {\"p\": []}"}], "stop_reason": "end_turn", "usage": {}}
    call, _, parsed = h._call_row(_arm(True), "detect", 0, win, st, prose, 1, batch=False, man=man,
                                  sport="basketball")
    assert parsed is None and not call["json_valid"] and call["json_valid_lenient_only"]


def test_compact_json_only_on_detect(tmp_path):
    bad = {"sport": "basketball", "arms": [{"name": "x", "stages": {"timeline": {
        "model": "claude-haiku-4-5", "max_tokens": 600, "compact_json": True}}}]}
    p = tmp_path / "c.json"
    p.write_text(json.dumps(bad))
    with pytest.raises(h.HarnessError):
        h.load_config(str(p))


def test_compact_config_loads_and_plans():
    cfg = h.load_config(os.path.join(os.path.dirname(h.__file__), "configs", "compact_basketball.yaml"))
    assert [a["name"] for a in cfg["arms"]][0] == "baseline-sonnet46"
    assert sum(1 for a in cfg["arms"] if a["stages"]["detect"].get("compact_json")) == 2


def test_compact_config_arms_match_the_priced_plan():
    from backend.evals.film_model_eval import chunk3_costs
    plan = chunk3_costs.compact_box_plan()
    cfg = h.load_config(os.path.join(os.path.dirname(h.__file__), "configs", "compact_basketball.yaml"))
    assert [a["name"] for a in cfg["arms"]] == [r["arm"] for r in plan["arms"]]
    assert [r["usd"] for r in plan["arms"]] == [5.53, 3.91, 4.18, 2.72]   # the numbers in RUNBOOK (c4)
    assert plan["total_usd"] == 16.34 and plan["under_cap"]


def test_compact_arms_are_scored_against_their_verbose_twin():
    cfg = h.load_config(os.path.join(os.path.dirname(h.__file__), "configs", "compact_basketball.yaml"))
    twins = {a["name"]: a.get("compare_to") for a in cfg["arms"]}
    assert twins["det-sonnet46-compact"] == "baseline-sonnet46"
    assert twins["det-sonnet55-low-bt-compact"] == "det-sonnet55-low-bt"


def test_compare_to_must_name_another_arm(tmp_path):
    bad = {"sport": "basketball", "arms": [{"name": "x", "compare_to": "nope", "stages": {"detect": {
        "model": "claude-sonnet-4-6", "max_tokens": 8192}}}]}
    p = tmp_path / "c.json"
    p.write_text(json.dumps(bad))
    with pytest.raises(h.HarnessError):
        h.load_config(str(p))


def test_compact_bars_repair_rate_and_lenient_only():
    clean = [{"stage": "detect", "compact_repairs": {}, "json_valid_lenient_only": False}] * 199
    one_bad = clean + [{"stage": "detect", "compact_repairs": {"enum_out_of_range": 1},
                        "json_valid_lenient_only": False}]
    assert [b["status"] for b in h.compact_bars(one_bad)] == ["PASS", "PASS"]       # 199 of 200
    two_bad = one_bad[:-2] + one_bad[-1:] * 3                                       # 197 of 200
    assert h.compact_bars(two_bad)[0]["status"] == "FAIL"
    lenient = clean + [{"stage": "detect", "compact_repairs": {}, "json_valid_lenient_only": True}]
    assert h.compact_bars(lenient)[1]["status"] == "FAIL"
    assert h.compact_bars([])[0]["status"] == "PENDING"
