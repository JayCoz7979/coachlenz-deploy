"""Pure metric functions for the film model eval.

Inputs are the normalized rows from gold.py (gold and predictions share one
shape). Nothing here reads files, imports models, or touches the network.

Matching: an event or play counts as found when a prediction of the same kind
sits within ``tol`` seconds (default 2.0). Pairs are taken closest first and
each row is used once, so one prediction cannot satisfy two gold rows.

Team labels: the score prompts say home and away may be swapped as long as
they stay consistent (worker_ai_detect.py SCORE_TIMELINE_PROMPT_BB/FB), so
score metrics try both assignments and keep the better one, and report which
was used.
"""
from __future__ import annotations

import math
from typing import Callable, Iterable, Optional

from .gold import BB_MADE_TYPES

DEFAULT_TOL_SEC = 2.0
NEEDS_REVIEW_THRESHOLD = 0.65   # backend/services/agent_log.py ESCALATION_THRESHOLD
DEFAULT_CONFIDENCE = 0.8        # worker_ai_detect.py line 1428: missing confidence reads as 0.8


def _rate(num: float, den: float) -> Optional[float]:
    return round(num / den, 4) if den else None


def match_by_time(gold: list[dict], pred: list[dict], tol: float = DEFAULT_TOL_SEC,
                  same: Optional[Callable[[dict, dict], bool]] = None) -> list[tuple[int, int]]:
    """Greedy one-to-one match, closest pairs first. Returns (gold_i, pred_j)."""
    cands = []
    for i, g in enumerate(gold):
        for j, p in enumerate(pred):
            dt = abs(float(g["t_sec"]) - float(p["t_sec"]))
            if dt <= tol + 1e-9 and (same is None or same(g, p)):
                cands.append((dt, i, j))
    cands.sort()
    used_g, used_p, pairs = set(), set(), []
    for _, i, j in cands:
        if i in used_g or j in used_p:
            continue
        used_g.add(i)
        used_p.add(j)
        pairs.append((i, j))
    return sorted(pairs)


def _is_shot(e: dict) -> bool:
    return e.get("event_type", "").endswith(("_fg", "_ft"))


def _made(e: dict) -> Optional[bool]:
    if "made" in e:
        return e["made"]
    et = e.get("event_type", "")
    return True if et in BB_MADE_TYPES else False if et.startswith("missed_") else None


def _best_swap(gh: int, ga: int, ph: int, pa: int) -> tuple[bool, int]:
    straight = abs(gh - ph) + abs(ga - pa)
    swapped = abs(gh - pa) + abs(ga - ph)
    return (swapped < straight), min(straight, swapped)


# ── Basketball ──────────────────────────────────────────────────────────────
def basketball_metrics(gold_events: list[dict], pred_events: list[dict], *,
                       tol: float = DEFAULT_TOL_SEC,
                       gold_final: Optional[dict] = None,
                       pred_final: Optional[dict] = None) -> dict:
    g_shots = [e for e in gold_events if _is_shot(e)]
    p_shots = [e for e in pred_events if _is_shot(e)]
    pairs = match_by_time(g_shots, p_shots, tol)

    made_ok = sum(1 for i, j in pairs if _made(p_shots[j]) is not None
                  and _made(p_shots[j]) == _made(g_shots[i]))
    value_ok = sum(1 for i, j in pairs if p_shots[j].get("shot_value") == g_shots[i].get("shot_value"))

    g_ft = [i for i, e in enumerate(g_shots) if e.get("shot_value") == 1]
    ft_found = sum(1 for i, j in pairs if i in set(g_ft) and p_shots[j].get("shot_value") == 1)

    # scoring plays: made shots, same value, within tol
    g_score = [e for e in g_shots if _made(e)]
    p_score = [e for e in p_shots if _made(e)]
    sp = match_by_time(g_score, p_score, tol,
                       same=lambda g, p: g.get("shot_value") == p.get("shot_value"))
    union = len(g_score) + len(p_score) - len(sp)

    def pts(rows):
        out = {"home": 0, "away": 0, "unattributed": 0}
        for e in rows:
            if _made(e):
                out[e.get("team") if e.get("team") in ("home", "away") else "unattributed"] += int(e.get("shot_value") or 0)
        return out

    g_pts, p_pts = pts(g_shots), pts(p_shots)
    out = {
        "shots_gold": len(g_shots),
        "shots_pred": len(p_shots),
        "shots_matched": len(pairs),
        "shot_recall": _rate(len(pairs), len(g_shots)),
        "shot_precision": _rate(len(pairs), len(p_shots)),
        "made_miss_accuracy": _rate(made_ok, len(pairs)),
        "made_miss_no_call": sum(1 for _, j in pairs if _made(p_shots[j]) is None),
        "value_accuracy": _rate(value_ok, len(pairs)),
        "ft_gold": len(g_ft),
        "ft_found": ft_found,
        "ft_found_rate": _rate(ft_found, len(g_ft)),
        "scoring_plays_gold": len(g_score),
        "scoring_plays_pred": len(p_score),
        "scoring_play_agreement": _rate(len(sp), union),
        "points_gold": g_pts,
        "points_pred_from_events": p_pts,
        "total_points_gold": g_pts["home"] + g_pts["away"],
        "total_points_pred_from_events": sum(p_pts.values()),
        "tolerance_sec": tol,
    }
    out.update(final_score_check(gold_final, pred_final))
    return out


def final_score_check(gold_final: Optional[dict], pred_final: Optional[dict]) -> dict:
    if not gold_final or not pred_final or pred_final.get("home") is None:
        return {"final_score_exact": None, "final_score_swapped": None, "final_score_abs_error": None}
    swapped, err = _best_swap(gold_final["home"], gold_final["away"],
                              pred_final["home"], pred_final["away"])
    return {"final_score_exact": err == 0, "final_score_swapped": swapped,
            "final_score_abs_error": err}


def event_scoring_changed(base_events: list[dict], arm_events: list[dict], *,
                          tol: float = DEFAULT_TOL_SEC) -> int:
    """Made shots that differ between a baseline arm and another arm (same value, within tol)."""
    b = [e for e in base_events if _is_shot(e) and _made(e)]
    a = [e for e in arm_events if _is_shot(e) and _made(e)]
    pairs = match_by_time(b, a, tol, same=lambda x, y: x.get("shot_value") == y.get("shot_value"))
    return (len(b) - len(pairs)) + (len(a) - len(pairs))


# ── Football ────────────────────────────────────────────────────────────────
def _agree(pairs, g, p, field) -> Optional[float]:
    scored = [(i, j) for i, j in pairs if g[i].get(field) is not None]
    if not scored:
        return None
    return _rate(sum(1 for i, j in scored if str(p[j].get(field) or "").strip().lower()
                     == str(g[i][field]).strip().lower()), len(scored))


def football_metrics(gold_plays: list[dict], pred_plays: list[dict], *,
                     tol: float = DEFAULT_TOL_SEC) -> dict:
    pairs = match_by_time(gold_plays, pred_plays, tol)
    g, p = gold_plays, pred_plays

    dd = [(i, j) for i, j in pairs if g[i].get("down") is not None]
    dd_ok = sum(1 for i, j in dd if p[j].get("down") == g[i]["down"]
                and p[j].get("distance") == g[i].get("distance"))

    yards = [abs(float(p[j]["yards_gained"]) - float(g[i]["yards_gained"]))
             for i, j in pairs
             if g[i].get("yards_gained") is not None and p[j].get("yards_gained") is not None]

    g_sc = [x for x in g if x.get("scoring")]
    p_sc = [x for x in p if x.get("scoring")]
    sc_pairs = match_by_time(g_sc, p_sc, tol, same=lambda a, b: a["scoring"] == b["scoring"])

    # Penalties: the detection reply only says result "Penalty", so this grades
    # that a flag was seen on the right play, not the foul or the yards.
    g_pen = [x for x in g if x.get("penalty")]
    p_pen = [x for x in p if x.get("penalty")]
    pen_pairs = match_by_time(g_pen, p_pen, tol)

    with_j = [(i, j) for i, j in pairs if g[i].get("primary_jersey")]
    read = [(i, j) for i, j in with_j if p[j].get("primary_jersey")]
    jersey_ok = sum(1 for i, j in read if str(p[j]["primary_jersey"]) == str(g[i]["primary_jersey"]))

    return {
        "plays_gold": len(g), "plays_pred": len(p), "plays_matched": len(pairs),
        "play_recall": _rate(len(pairs), len(g)),
        "play_precision": _rate(len(pairs), len(p)),
        "down_distance_agreement": _rate(dd_ok, len(dd)),
        "play_type_agreement": _agree(pairs, g, p, "play_type"),
        "formation_agreement": _agree(pairs, g, p, "formation"),
        "personnel_agreement": _agree(pairs, g, p, "personnel"),
        "result_yards_mae": round(sum(yards) / len(yards), 3) if yards else None,
        "result_yards_n": len(yards),
        "scoring_plays_gold": len(g_sc), "scoring_plays_pred": len(p_sc),
        "scoring_plays_matched": len(sc_pairs),
        "penalties_gold": len(g_pen), "penalties_pred": len(p_pen),
        "penalty_recall": _rate(len(pen_pairs), len(g_pen)),
        "penalty_precision": _rate(len(pen_pairs), len(p_pen)),
        "jersey_read_rate": _rate(len(read), len(with_j)),
        "jersey_accuracy": _rate(jersey_ok, len(read)),
        "tolerance_sec": tol,
    }


JERSEY_MIN_CONFIDENCE = 0.5     # worker_ai_detect.py JERSEY_MIN_CONFIDENCE


def _jersey_text(n) -> Optional[str]:
    """A legal football number as the worker keeps it, else None
    (worker_ai_detect.py _legal_football_jersey and _apply_jersey_reads)."""
    s = str(n if n is not None else "").strip().lstrip("#")
    if s.isdigit() and 1 <= len(s) <= 2:
        return s
    return None


def jersey_metrics(gold_plays: list[dict], reads: list[dict], *,
                   tol: float = DEFAULT_TOL_SEC) -> dict:
    """The jersey stage (JERSEY_PROMPT) against gold primary_jersey.

    A read is accepted the way the worker accepts it: a legal 0 to 99 number at
    primary_confidence 0.5 or more. A wrong accepted read is worse than no read
    (it puts the wrong kid in the coach's personnel report), so it is counted on
    its own and gets its own pass bar.
    """
    g = [x for x in gold_plays if x.get("primary_jersey")]
    accepted = []
    for r in reads:
        num = _jersey_text(r.get("primary_jersey"))
        conf = r.get("primary_confidence") or 0
        if num is not None and float(conf) >= JERSEY_MIN_CONFIDENCE:
            accepted.append({**r, "primary_jersey": num})
    pairs = match_by_time(g, accepted, tol)
    ok = sum(1 for i, j in pairs if accepted[j]["primary_jersey"] == str(g[i]["primary_jersey"]).lstrip("#"))
    wrong = len(pairs) - ok
    return {
        "jersey_plays_gold": len(g), "jersey_plays_sent": len(reads),
        "jersey_accepted": len(accepted),
        "jersey_read_rate": _rate(len(pairs), len(g)),
        "jersey_correct_rate": _rate(ok, len(g)),
        "jersey_accuracy": _rate(ok, len(pairs)),
        "jersey_wrong_reads": wrong,
        "tolerance_sec": tol,
    }


# ── Scoreboard ──────────────────────────────────────────────────────────────
def _digits_agree(a: int, b: int) -> tuple[int, int]:
    sa, sb = str(int(a)), str(int(b))
    width = max(len(sa), len(sb))
    sa, sb = sa.rjust(width, " "), sb.rjust(width, " ")
    return sum(1 for x, y in zip(sa, sb) if x == y), width


def _norm_clock(c) -> Optional[str]:
    if c is None:
        return None
    s = str(c).strip().lstrip("0") or "0"
    return s[1:] if s.startswith(":") else s


def scoring_changes(reads: list[dict]) -> list[dict]:
    """Score increases along a timeline: one row per change (time, side, delta)."""
    out = []
    for a, b in zip(reads, reads[1:]):
        for side in ("home", "away"):
            d = b[side] - a[side]
            if d > 0:
                out.append({"t_sec": b["t_sec"], "side": side, "delta": d})
    return out


def scoreboard_metrics(gold_reads: list[dict], pred_reads: list[dict], *,
                       tol: float = DEFAULT_TOL_SEC) -> dict:
    if not gold_reads:
        return {"reads_gold": 0, "reads_pred": len(pred_reads), "digit_agreement": None,
                "clock_agreement": None, "swapped": None}
    pairs = match_by_time(gold_reads, pred_reads, tol)
    # pick the home/away assignment with more matching digits
    best = None
    for swap in (False, True):
        ok = tot = 0
        for i, j in pairs:
            g, p = gold_reads[i], pred_reads[j]
            ph, pa = (p["away"], p["home"]) if swap else (p["home"], p["away"])
            for gv, pv in ((g["home"], ph), (g["away"], pa)):
                a, w = _digits_agree(gv, pv)
                ok += a
                tot += w
        # gold reads with no prediction count every digit as missed
        for i in set(range(len(gold_reads))) - {i for i, _ in pairs}:
            g = gold_reads[i]
            tot += len(str(g["home"])) + len(str(g["away"]))
        if best is None or ok > best[1]:
            best = (swap, ok, tot)
    clocked = [(i, j) for i, j in pairs if gold_reads[i].get("clock")]
    clock_ok = sum(1 for i, j in clocked
                   if _norm_clock(pred_reads[j].get("clock")) == _norm_clock(gold_reads[i]["clock"]))
    return {
        "reads_gold": len(gold_reads), "reads_pred": len(pred_reads), "reads_matched": len(pairs),
        "digit_agreement": _rate(best[1], best[2]),
        "clock_agreement": _rate(clock_ok, len(clocked)),
        "swapped": best[0],
        "tolerance_sec": tol,
    }


def scoring_plays_changed(base_reads: list[dict], arm_reads: list[dict], *,
                          tol: float = DEFAULT_TOL_SEC, swapped: bool = False) -> int:
    """How many score changes differ between a baseline timeline and an arm.

    A change is the same when both timelines show the same side going up by the
    same amount within ``tol`` seconds. Returns baseline-only plus arm-only
    changes (0 means the scoring plays did not move).
    """
    b = scoring_changes(base_reads)
    a = scoring_changes(arm_reads)
    if swapped:
        a = [{**x, "side": "away" if x["side"] == "home" else "home"} for x in a]
    pairs = match_by_time(b, a, tol, same=lambda x, y: x["side"] == y["side"] and x["delta"] == y["delta"])
    return (len(b) - len(pairs)) + (len(a) - len(pairs))


# ── Ops ─────────────────────────────────────────────────────────────────────
def _pct(values: list[float], q: float) -> Optional[float]:
    if not values:
        return None
    s = sorted(values)
    k = (len(s) - 1) * q
    lo, hi = math.floor(k), math.ceil(k)
    return round(s[lo] + (s[hi] - s[lo]) * (k - lo), 3)


def needs_review(row: dict) -> bool:
    if row.get("needs_review") is not None:
        return bool(row["needs_review"])
    c = row.get("confidence")
    return (DEFAULT_CONFIDENCE if c is None else float(c)) < NEEDS_REVIEW_THRESHOLD


def ops_metrics(calls: list[dict], rows: Iterable[dict] = (), *,
                duration_sec: Optional[float] = None) -> dict:
    """Call-level health.

    Each call dict: json_valid (bool), stop_reason, latency_ms, output_tokens,
    visible_text_tokens (int or None), thinking_tokens (int or None, only when
    the API reports it), window_start, window_end (seconds).

    The Messages API usage block reports output_tokens with thinking included
    and no separate thinking count (platform.claude.com extended thinking docs,
    read 2026-12-04). When thinking_tokens is not reported, the split is
    ESTIMATE: visible text is len(text)/4, thinking is the rest.
    """
    calls = list(calls)
    rows = list(rows)
    n = len(calls)
    lat = [float(c["latency_ms"]) for c in calls if c.get("latency_ms") is not None]
    out_tok = sum(int(c.get("output_tokens") or 0) for c in calls)
    reported = [c for c in calls if c.get("thinking_tokens") is not None]
    if reported and len(reported) == n:
        think = sum(int(c["thinking_tokens"]) for c in calls)
        split_label = "MEASURED"
    else:
        vis = sum(int(c.get("visible_text_tokens") or 0) for c in calls)
        think = max(0, out_tok - vis)
        split_label = "ESTIMATE"
    covered = 0.0
    if duration_sec:
        spans = sorted((float(c["window_start"]), float(c["window_end"])) for c in calls
                       if c.get("json_valid") and c.get("window_start") is not None)
        cur_s = cur_e = None
        for s, e in spans:
            if cur_e is None or s > cur_e:
                if cur_e is not None:
                    covered += cur_e - cur_s
                cur_s, cur_e = s, e
            else:
                cur_e = max(cur_e, e)
        if cur_e is not None:
            covered += cur_e - cur_s
    return {
        "calls": n,
        # A window with no answer (missing: no recorded reply, or a batch result
        # that errored, expired, was canceled or never came back) is not a JSON
        # failure, so it is left out of this rate and counted on its own.
        "json_validity_rate": _rate(sum(1 for c in calls if c.get("json_valid")),
                                    sum(1 for c in calls if not c.get("missing"))),
        "missing_calls": sum(1 for c in calls if c.get("missing")),
        "truncation_rate": _rate(sum(1 for c in calls if c.get("stop_reason") == "max_tokens"), n),
        # Production only logs a max_tokens stop (worker_ai_detect.py line 2568), so
        # any truncation is silent to the coach.
        "silent_truncations": sum(1 for c in calls if c.get("stop_reason") == "max_tokens"),
        "needs_review_rate": _rate(sum(1 for r in rows if needs_review(r)), len(rows)),
        "coverage_pct": round(100.0 * min(covered, duration_sec) / duration_sec, 2) if duration_sec else None,
        "latency_p50_ms": _pct(lat, 0.5),
        "latency_p95_ms": _pct(lat, 0.95),
        "output_tokens": out_tok,
        "thinking_tokens": think,
        "visible_text_tokens": out_tok - think,
        "thinking_split": split_label,
    }
