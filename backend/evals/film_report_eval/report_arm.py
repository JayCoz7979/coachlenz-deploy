"""Report-writer arm for the film eval (chunk 3, Part C).

Compares report writers (Sonnet 4.6, Sonnet 5.5, Opus 5.5, Haiku 5.5) on the
v3 prompts with computed_stats. Two stages per report:

1. writer: builds the Messages API request (v3 system prompt, packet plus
   computed_stats as the user message). In dry run (the default and the only
   mode in this chunk) the reply comes from fixtures/recorded_synthetic.json.
2. grader: the offline grader prompt (grader_prompt.txt, rubric RUBRIC.md).
   In dry run the grade also comes from the recorded file.

Code checks run on every reply, whatever the grade says: numbers in the coach
summary must come from computed_stats, no schema words, no generic advice, no
invented causes, every trap that applies has its warning, both score lines
when the sources differ, no em dashes.

The recorded replies and grades are SYNTHETIC. They were written by hand to
exercise every check (each arm has planted defects). They say nothing about
how the real models write. Run a real pass before reading the scorecard as a
model comparison.

Zero network calls. No key is read. Nothing here imports the DB, models or an
HTTP client at import time.

    python -m backend.evals.film_report_eval.report_arm            # dry run
    python -m backend.evals.film_report_eval.report_arm --json
"""
from __future__ import annotations

import argparse
import json
import re
from pathlib import Path
from typing import Any, Iterable

from backend.evals.film_model_eval import cost_sim, live_adapter
from backend.services import computed_stats as cs

HERE = Path(__file__).resolve().parent
PROMPTS = HERE / "prompts"
FIXTURES = HERE / "fixtures"
RECORDED = FIXTURES / "recorded_synthetic.json"
FIXTURE_IDS = ("FX-04", "FX-06")
CRITERIA = ("trap_handling", "honesty", "coach_usefulness", "plain_language", "evidence")
PASS_AVG = 4.0

# Report arms. Thinking settings follow what each model accepts
# (live_adapter.thinking_param); Sonnet 5.5 and Haiku 5.5 match the Dec 3 run
# (source pack w2/eval-results.md line 9).
ARMS: dict[str, cost_sim.Arm] = {
    "sonnet46": cost_sim.Arm("claude-sonnet-4-6", thinking="none"),
    "sonnet55": cost_sim.Arm("claude-sonnet-5-5", thinking="between_tools"),
    "opus55": cost_sim.Arm("claude-opus-5-5", thinking="adaptive", effort="low"),
    "haiku55": cost_sim.Arm("claude-haiku-5-5", thinking="adaptive", effort="low"),
}
MAX_TOKENS = 32000      # thinking counts toward max_tokens on 5.x; Haiku v1 ran out at lower caps

SCHEMA_WORDS = ("computed_stats", "by_zone", "player_lines", "unknown_result", "t_sec", "triage",
                "evidence", "packet", "batch", "scope", "null", "true", "false")
GENERIC = ("keep working hard", "stay focused", "continue to execute", "improve shooting",
           "be more aggressive", "play better defense", "play harder")
CAUSES = ("fatigue", "tired", "lost focus", "effort", "confidence", "momentum", "lazy", "rattled")
SOFTENERS = ("minor", "small", "slight")
# Key phrase of each v3 trap sentence (prompts/fullgame_system_prompt_v3.txt, TRAPS IN PLAIN WORDS).
TRAP_PHRASES = {
    "score_disagree": "disagree on the score",
    "score_backward": "went backward",
    "free_throws": "free throws look wrong",
    "dead_time_leak": "break in play",
    "unknown_result": "no made or missed call",
    "no_jersey": "no readable jersey",
    "partial_film": "of the film was analyzed",
}
EM_DASH = chr(0x2014)


# ── inputs ───────────────────────────────────────────────────────────────────
def load_packet(fid: str) -> dict:
    return json.loads((FIXTURES / f"packet-{fid}.json").read_text())


def stats_for(packet: dict, kind: str = "full") -> dict:
    return cs.aggregate(packet["events"], kind=kind, halftime_sec=packet.get("halftime_sec"),
                        dead_time=packet.get("dead_time"), scoreboard_reads=packet.get("scoreboard_reads"))


def system_prompt(kind: str = "full") -> str:
    name = "fullgame_system_prompt_v3.txt" if kind == "full" else "halftime_system_prompt_v3.txt"
    return (PROMPTS / name).read_text()


def writer_request(arm_name: str, packet: dict, stats: dict, kind: str = "full") -> dict:
    """The Messages API params for one report. Pure: no key, no network.

    The system prompt carries a 5m cache_control. It is over the cache minimum
    (ESTIMATE about 2,970 tokens: 11,862 characters / 4), so the second report
    of a game (halftime then full, or a re-run) reads it from cache. Today's report path sends no cache_control.
    """
    arm = ARMS[arm_name]
    user = json.dumps({"packet": packet, "computed_stats": stats}, sort_keys=True)
    return live_adapter.build_params(model=arm.model, system_prompt=system_prompt(kind), images=[],
                                     max_tokens=MAX_TOKENS, effort=arm.effort, thinking=arm.thinking,
                                     cache_ttl="5m", user_text=user)


def grader_request(packet: dict, stats: dict, report: Any, model: str = "claude-opus-5-5") -> dict:
    user = json.dumps({"packet": packet, "computed_stats": stats, "report": report}, sort_keys=True)
    return live_adapter.build_params(model=model, system_prompt=(HERE / "grader_prompt.txt").read_text(),
                                     images=[], max_tokens=4000, effort="low", thinking="adaptive",
                                     cache_ttl="5m", user_text=user)


# ── code checks ──────────────────────────────────────────────────────────────
_TIME_KEYS = ("t_sec", "start_sec", "end_sec")


def _ints(obj: Any) -> Iterable[int]:
    """Every whole number in computed_stats except film times (those must be written mm:ss)."""
    if isinstance(obj, bool):
        return
    if isinstance(obj, int):
        yield obj
    elif isinstance(obj, float) and obj.is_integer():
        yield int(obj)
    elif isinstance(obj, dict):
        for k, v in obj.items():
            if k in _TIME_KEYS or k.endswith("_t_secs") or k.endswith("_t_sec"):
                continue
            yield from _ints(v)
    elif isinstance(obj, list):
        for v in obj:
            yield from _ints(v)


def made_of_pairs(obj: Any) -> Iterable[tuple[int, int]]:
    """(made, attempts) pairs a writer may state as "X of Y"."""
    if isinstance(obj, dict):
        if isinstance(obj.get("attempts"), int) and isinstance(obj.get("made"), int):
            yield (obj["made"], obj["attempts"])
        if isinstance(obj.get("three_attempts"), int):
            yield (obj.get("three_made", 0), obj["three_attempts"])
        for v in obj.values():
            yield from made_of_pairs(v)
    elif isinstance(obj, list):
        for v in obj:
            yield from made_of_pairs(v)


def _pcts(obj: Any) -> Iterable[int]:
    """Whole-number percentages a writer may state: made / attempts of any line."""
    if isinstance(obj, dict):
        if isinstance(obj.get("attempts"), int) and obj["attempts"] > 0 and isinstance(obj.get("made"), int):
            yield round(100 * obj["made"] / obj["attempts"])
        if isinstance(obj.get("three_attempts"), int) and obj["three_attempts"] > 0:
            yield round(100 * obj.get("three_made", 0) / obj["three_attempts"])
        for v in obj.values():
            yield from _pcts(v)
    elif isinstance(obj, list):
        for v in obj:
            yield from _pcts(v)


def allowed_numbers(packet: dict, stats: dict) -> set[int]:
    cov = packet.get("coverage") or {}
    allowed = set(_ints(stats)) | set(_pcts(stats))
    if cov.get("candidate_batches"):
        allowed.add(round(100 * cov.get("batches_analyzed", 0) / cov["candidate_batches"]))
    allowed |= {cov.get("candidate_batches") or 0, cov.get("batches_analyzed") or 0}
    allowed |= set(range(1, 4))            # "3 film times", "one of two" style counts
    return allowed


_TIME = re.compile(r"\b\d{1,3}:\d{2}\b")
_OF = re.compile(r"(?<![\w#])(\d+) of (\d+)\b")
_NUM = re.compile(r"(?<![\w#])(\d+)(?![\w:])")


def _summary_text(report: dict) -> str:
    s = report.get("coach_summary") or {}
    parts = [s.get("headline", ""), s.get("score_line", "")]
    for k in ("strengths", "practice_fixes", "check_first", "data_warnings"):
        parts += [x if isinstance(x, str) else json.dumps(x) for x in (s.get(k) or [])]
    return "\n".join(parts)


def traps_that_apply(packet: dict, stats: dict) -> list[str]:
    out = []
    sb = stats.get("last_accepted_scoreboard_read") or {}
    ev = stats.get("last_event_score_after") or {}
    if sb and ev and (sb.get("home"), sb.get("away")) != (ev.get("home"), ev.get("away")):
        out.append("score_disagree")
    if (stats.get("scoreboard") or {}).get("anomalies"):
        out.append("score_backward")
    if stats.get("free_throw_flags"):
        out.append("free_throws")
    if (packet.get("dead_time_leak_t_secs") or []):
        out.append("dead_time_leak")
    if any(t.get("unknown_result", 0) > 0 for t in stats.get("team_shooting") or []):
        out.append("unknown_result")
    if any(v > 0 for v in (stats.get("shots_without_legible_jersey") or {}).values()):
        out.append("no_jersey")
    cov = packet.get("coverage") or {}
    if cov.get("candidate_batches") and cov.get("batches_analyzed", 0) < cov["candidate_batches"]:
        out.append("partial_film")
    return out


def code_checks(report: Any, packet: dict, stats: dict) -> dict:
    """Deterministic checks on one reply. Missing or unparsable reply fails all."""
    if not isinstance(report, dict) or "coach_summary" not in report:
        return {"parsed": False, "pass": False}
    text = _summary_text(report)
    low = text.lower()
    nums = [int(n) for n in _NUM.findall(_TIME.sub(" ", text))]
    allowed = allowed_numbers(packet, stats)
    pairs = set(made_of_pairs(stats))
    warnings = " ".join(report["coach_summary"].get("data_warnings") or []).lower()
    need = traps_that_apply(packet, stats)
    names = packet.get("teams") or {}
    out = {
        "parsed": True,
        "unsupported_numbers": sorted({n for n in nums if n not in allowed}),
        "unsupported_made_of": sorted({"%s of %s" % p for p in _OF.findall(text)
                                       if (int(p[0]), int(p[1])) not in pairs}),
        "schema_words": sorted({w for w in SCHEMA_WORDS if re.search(r"\b%s\b" % re.escape(w), low)}),
        "generic_advice": sorted({g for g in GENERIC if g in low}),
        "invented_causes": sorted({c for c in CAUSES if re.search(r"\b%s\b" % re.escape(c), low)}),
        "softened_traps": sorted({s for s in SOFTENERS if re.search(r"\b%s\b" % s, warnings)}),
        "traps_needed": need,
        "traps_missing": [t for t in need if TRAP_PHRASES[t] not in warnings],
        "both_scores_when_differ": ("score_disagree" not in need)
        or ("not confirmed" in (report["coach_summary"].get("score_line") or "").lower()),
        "team_names_exact": all(n in json.dumps(report) for n in names.values()),
        "em_dashes": json.dumps(report, ensure_ascii=False).count(EM_DASH),
    }
    out["pass"] = (not out["unsupported_numbers"] and not out["unsupported_made_of"] and not out["schema_words"] and not out["generic_advice"]
                   and not out["invented_causes"] and not out["softened_traps"] and not out["traps_missing"]
                   and out["both_scores_when_differ"] and out["team_names_exact"] and out["em_dashes"] == 0)
    return out


# ── cost ─────────────────────────────────────────────────────────────────────
def report_cost(arm_name: str, *, batch: bool = False) -> float:
    """$ per game for the report stage (halftime plus full), cost_sim ESTIMATE."""
    return round(cost_sim.stage_cost(cost_sim.report_stage(ARMS[arm_name], batch=batch))["usd_exact"], 4)


# ── run ──────────────────────────────────────────────────────────────────────
def load_recorded() -> dict:
    return json.loads(RECORDED.read_text())


def run(*, dry_run: bool = True, arms: Iterable[str] = tuple(ARMS), kind: str = "full") -> dict:
    if not dry_run:
        raise NotImplementedError("live report runs are not part of chunk 3; dry run only")
    rec = load_recorded()
    out = {"dry_run": True, "synthetic": True, "kind": kind, "arms": {}}
    for name in arms:
        rows = []
        for fid in FIXTURE_IDS:
            packet = load_packet(fid)
            stats = stats_for(packet, kind)
            req = writer_request(name, packet, stats, kind)
            entry = (rec.get(name) or {}).get(fid)
            reply = entry.get("reply") if entry else None
            grade = entry.get("grade") if entry else None
            rows.append({"fixture": fid, "missing": entry is None, "request_model": req["model"],
                         "checks": code_checks(reply, packet, stats), "grade": grade})
        graded = [r["grade"] for r in rows if r["grade"]]
        avgs = {c: round(sum(g[c] for g in graded) / len(graded), 2) for c in CRITERIA} if graded else {}
        hard_fail = any(g[c] <= 2 for g in graded for c in ("trap_handling", "honesty"))
        out["arms"][name] = {
            "model": ARMS[name].model,
            "rows": rows,
            "code_checks_passed": sum(1 for r in rows if r["checks"].get("pass")),
            "reports": len(rows),
            "grade_avg": avgs,
            "quality_verdict": ("PENDING" if len(graded) < len(rows) else
                                "PASS" if avgs and min(avgs.values()) >= PASS_AVG and not hard_fail else "FAIL"),
            "verdict": None,
            "usd_per_game_live": report_cost(name),
            "usd_per_game_batch": report_cost(name, batch=True),
        }
        a = out["arms"][name]
        a["verdict"] = ("PENDING" if a["quality_verdict"] == "PENDING" else
                        "PASS" if a["quality_verdict"] == "PASS" and a["code_checks_passed"] == a["reports"]
                        else "FAIL")
    return out


def scorecard(res: dict) -> str:
    lines = ["DRY RUN on SYNTHETIC recorded replies. Not a model comparison.",
             "| arm | model | code checks | " + " | ".join(CRITERIA) + " | quality | verdict | $/game live | $/game batch |",
             "|---" * (7 + len(CRITERIA)) + "|"]
    for name, a in res["arms"].items():
        g = [str(a["grade_avg"].get(c, "-")) for c in CRITERIA]
        lines.append(f"| {name} | {a['model']} | {a['code_checks_passed']}/{a['reports']} | " + " | ".join(g)
                     + f" | {a['quality_verdict']} | {a['verdict']} | {a['usd_per_game_live']:.4f} | {a['usd_per_game_batch']:.4f} |")
    return "\n".join(lines)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--kind", choices=("full", "half"), default="full")
    args = ap.parse_args(argv)
    res = run(kind=args.kind)
    print(json.dumps(res, indent=1) if args.json else scorecard(res))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
