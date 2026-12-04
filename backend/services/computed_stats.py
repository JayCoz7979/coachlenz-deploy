"""Deterministic basketball report stats from saved plays (report_computed_stats).

A port of the Dec 3 wave 2 pre-aggregator (source pack bundle 05, aggregator.py)
so the report model copies numbers instead of counting them. Pure: standard
library only, no DB, no network, no model call. The same events always give the
same dict.

What changed from the wave 2 script:

* No fixture patch. The wave 2 script swapped in a hard-coded dead-time list
  for fixture FX-04 (FX04_DEAD). Here dead time is the windows the caller
  passes in plus windows inferred from the scoreboard clock reads, so FX-04's
  warmup, halftime and film gap come out of its own reads:
    - the clock goes UP inside one period (a warmup or pregame clock);
    - the clock shows the same value in the same period for 180 s or more
      (a stopped clock: a long break, or a gap in the film);
    - the period's clock shows 0:00, until the next period starts (halftime or
      a break between periods).
  An inferred window removes field goals. A free throw inside one is kept and
  its time is listed under free_throw_flags, because free throws are taken with
  the clock stopped.
* Three-point counts use the canonical zone OR a 3-point attempt, so a three
  saved with a zone name the canonicalizer does not know is still a three.
* ``event_from_saved`` maps a saved Event row (or its dict) to the wave 2 event
  shape, so production plays can be aggregated without a new table.

Production note: score reads and dead-time windows are not saved for detected
films today (worker_ai_detect.py keeps them in memory), so on a saved film the
clock rules only run when the caller passes reads. Without reads, dead time is
whatever the caller passes, and the scoring runs come from the made shots'
points instead of score_after.
"""
from __future__ import annotations

import collections
import math
import re
from typing import Any, Iterable, Optional

FORMAT = "computed_stats/1"
FLAG = "report_computed_stats"      # admin flag (feature_flags.FLAGS), off by default
RUN_MIN_POINTS = 8               # wave 2: report runs of 8 or more unanswered points
DUP_WINDOW_S = 5                 # wave 2: same type, team, jersey and zone within 5 s
STOPPED_CLOCK_S = 180            # same clock in one period this long = not live play
LOW_CONFIDENCE = 0.5             # a saved play below this is a "low" confidence read
TEAMS = ("home", "away")


# ── event shape ──────────────────────────────────────────────────────────────
def canon_zone(z: Optional[str]) -> str:
    """Wave 2 canon_zone, extended to the worker's own zone names (DETECTION_PROMPT_BASKETBALL)."""
    z = (z or "unknown").strip().lower()
    if z in ("free throw line", "free_throw_line", "ft", "line"):
        return "free_throw"
    if "three" in z or z.endswith(("_3", " 3")) or z.startswith("3") or "half court" in z:
        return "three"
    if "mid" in z or "elbow" in z:
        return "midrange"
    if "paint" in z or "rim" in z or "restricted" in z:
        return "paint"
    return z


def _get(e: Any, key: str, default=None):
    if isinstance(e, dict):
        return e.get(key, default)
    return getattr(e, key, default)


def event_from_saved(e: Any, *, scouted: str = "home") -> Optional[dict]:
    """A saved basketball Event row (or dict) -> the wave 2 event shape.

    ``side`` offense/defense is relative to the scouted team, so offense is the
    ``scouted`` team ("home" by default) and defense the other. Returns None
    for a row with no time.
    """
    t = _get(e, "time_seconds")
    if t is None:
        return None
    extra = _get(e, "extra_data") or {}
    etype = (_get(e, "event_type") or "").strip().lower()
    zone_raw = extra.get("shot_zone")
    shot_type = (extra.get("shot_type") or "").strip().lower()
    is_ft = shot_type == "free throw" or canon_zone(zone_raw) == "free_throw"
    other = "away" if scouted == "home" else "home"
    team = scouted if (_get(e, "side") or "offense") == "offense" else other
    res_raw = (_get(e, "result") or "").strip().lower()
    result = "made" if res_raw in ("made", "and-1", "and 1", "and_one") else "missed" if res_raw == "missed" else None
    conf = extra.get("confidence")
    try:
        low = conf is not None and float(conf) < LOW_CONFIDENCE
    except (TypeError, ValueError):
        low = False
    pts = extra.get("points")
    if is_ft:
        pts_att = 1
    elif isinstance(pts, (int, float)) and not isinstance(pts, bool) and pts in (2, 3):
        pts_att = int(pts)
    elif canon_zone(zone_raw) == "three" or shot_type == "3-pointer":
        pts_att = 3
    else:
        pts_att = 2
    jersey = _get(e, "player") or extra.get("primary_player_jersey")
    return {
        "t_sec": float(t),
        "type": ("free_throw" if is_ft else "shot") if etype == "shot" else etype,
        "team": team,
        "jersey": str(jersey).strip().lstrip("#") if jersey not in (None, "") else None,
        "jersey_legible": jersey not in (None, ""),
        "shot_zone": None if is_ft else (canon_zone(zone_raw) if zone_raw else None),
        "points_attempted": pts_att if etype == "shot" else None,
        "result": result,
        "result_evidence": "unknown" if result is None else (extra.get("result_source") or "visual"),
        "confidence": "low" if low else "high",
    }


# ── dead time ────────────────────────────────────────────────────────────────
def _clock_s(v) -> Optional[float]:
    if v is None:
        return None
    s = str(v).strip()
    try:
        if ":" in s:
            m, sec = s.split(":", 1)
            out = int(m) * 60 + float(sec)
        else:
            out = float(s)
    except ValueError:
        return None
    # NaN, inf and negative clocks are misreads, not clocks (chunk 4 hostile review).
    return out if math.isfinite(out) and out >= 0 else None


def infer_dead_time(reads: Iterable[dict]) -> list[dict]:
    """Dead-time windows from legible scoreboard clock reads (see module doc).

    Chunk 4 hostile review:
      * a 0:00 window covers one unbroken run of 0:00 reads. It used to run to
        the period's LAST 0:00 read, so one misread 0:00 mid-period (or reads
        with no period at all) dropped every field goal up to the real 0:00;
      * NaN, infinite and negative clocks are ignored.
    Known limit, left as is: one misread clock that jumps UP inside a period
    opens a window to the next read, so the plays in that one read gap are
    dropped. A rule that ignores a lone high read would also keep FX-04's
    pregame clock (8:00, then 11:43, then 6:00 looks the same), so the choice
    is Jason's; the staging check in the chunk 4 report measures it.
    """
    rs = sorted((r for r in reads if r.get("legible", True) and _clock_s(r.get("clock")) is not None
                 and r.get("t_sec") is not None), key=lambda r: r["t_sec"])
    out = []
    for a, b in zip(rs, rs[1:]):
        if a.get("period") != b.get("period"):
            continue
        ca, cb = _clock_s(a["clock"]), _clock_s(b["clock"])
        if cb > ca:
            out.append({"start_sec": a["t_sec"], "end_sec": b["t_sec"], "end_open": True,
                        "reason": "clock went up inside a period (warmup or pregame clock)"})
        elif cb == ca and b["t_sec"] - a["t_sec"] >= STOPPED_CLOCK_S:
            out.append({"start_sec": a["t_sec"], "end_sec": b["t_sec"], "end_open": False,
                        "reason": "same clock for %d s (break or film gap)" % int(b["t_sec"] - a["t_sec"])})
    # A period's opening clock is the longest clock any read shows (8:00 for FX-06).
    full = max(_clock_s(r["clock"]) for r in rs) if rs else 0
    for i, r in enumerate(rs):
        if _clock_s(r["clock"]) != 0:
            continue
        if i and rs[i - 1].get("period") == r.get("period") and _clock_s(rs[i - 1]["clock"]) == 0:
            continue                                   # already inside this period's 0:00 window
        k = i
        while (k + 1 < len(rs) and rs[k + 1].get("period") == r.get("period")
               and _clock_s(rs[k + 1]["clock"]) == 0):
            k += 1                                     # the unbroken run of 0:00 reads
        end, open_end = rs[k]["t_sec"], False
        nxt = rs[k + 1] if k + 1 < len(rs) else None
        # Only run the window up to the next period's first read when that read is in
        # another period and still shows the opening clock (play has not restarted).
        # A mid-period read (6:21 in FX-06) means play restarted at some unknown point
        # before it, so the window stops at the last 0:00 read rather than dropping
        # real plays. Reads with no period never extend.
        if (nxt is not None and r.get("period") is not None and nxt.get("period") != r.get("period")
                and _clock_s(nxt["clock"]) >= full):
            end, open_end = nxt["t_sec"], True
        out.append({"start_sec": r["t_sec"], "end_sec": end, "end_open": open_end,
                    "reason": "period %s clock at 0:00" % r.get("period")})
    return sorted(out, key=lambda d: (d["start_sec"], d["end_sec"]))


def _in(t: float, windows: list[dict]) -> bool:
    for d in windows:
        if d["start_sec"] <= t and (t < d["end_sec"] if d.get("end_open") else t <= d["end_sec"]):
            return True
    return False


# ── aggregate ────────────────────────────────────────────────────────────────
def _res(e: dict) -> str:
    r = e.get("result")
    if r not in ("made", "missed") or e.get("confidence") == "low" or e.get("result_evidence") == "unknown":
        return "unknown"
    return r


def _blank() -> dict:
    return {"attempts": 0, "made": 0, "missed": 0, "unknown_result": 0}


def aggregate(events: list[dict], *, kind: str = "full", halftime_sec: Optional[float] = None,
              dead_time: Optional[list[dict]] = None, scoreboard_reads: Optional[list[dict]] = None) -> dict:
    """Wave 2 aggregate() without the FX-04 patch. ``events`` are wave 2 shaped."""
    if kind not in ("full", "half"):
        raise ValueError("kind must be 'full' or 'half'")
    if kind == "half" and halftime_sec is None:
        raise ValueError("kind 'half' needs halftime_sec")
    h = halftime_sec
    given = [dict(d, end_open=False) for d in (dead_time or [])]
    reads_all = list(scoreboard_reads or [])
    inferred = infer_dead_time(reads_all)
    ev = [dict(e, shot_zone=canon_zone(e["shot_zone"]) if e.get("shot_zone") else e.get("shot_zone"))
          for e in events if kind == "full" or e["t_sec"] <= h]

    def dead_for(e):
        if _in(e["t_sec"], given):
            return True
        return e.get("type") != "free_throw" and _in(e["t_sec"], inferred)

    stats: dict = {"format": FORMAT, "scope": "first_half_to_%ds" % h if kind == "half" else "full_game"}
    excl_dead = [e for e in ev if dead_for(e)]
    live = [e for e in ev if not dead_for(e)]
    clean, last, dups = [], {}, []
    for e in live:
        key = (e["type"], e["team"], e.get("jersey"), e.get("shot_zone"))
        if key in last and e["t_sec"] - last[key] <= DUP_WINDOW_S:
            dups.append(e["t_sec"])
            continue
        last[key] = e["t_sec"]
        clean.append(e)
    shots = [e for e in clean if e["type"] == "shot"]
    fts = [e for e in clean if e["type"] == "free_throw"]
    team = {t: _blank() for t in TEAMS}
    threes = {t: _blank() for t in TEAMS}
    zones = {t: collections.defaultdict(_blank) for t in TEAMS}
    players = collections.defaultdict(lambda: {**_blank(), "evidence_t_secs": []})
    unlabeled = {t: 0 for t in TEAMS}
    for e in shots:
        r = _res(e)
        t = e["team"]
        k = "unknown_result" if r == "unknown" else r
        for d in (team[t], zones[t][e.get("shot_zone") or "unknown"]):
            d["attempts"] += 1
            d[k] += 1
        if e.get("shot_zone") == "three" or e.get("points_attempted") == 3:
            threes[t]["attempts"] += 1
            threes[t][k] += 1
        if e.get("jersey") and e.get("jersey_legible"):
            d = players[(t, str(e["jersey"]))]
            d["attempts"] += 1
            d[k] += 1
            d["evidence_t_secs"].append(e["t_sec"])
        else:
            unlabeled[t] += 1
    stats["team_shooting"] = [{"team": t, **team[t], "three_attempts": threes[t]["attempts"],
                               "three_made": threes[t]["made"],
                               "by_zone": [{"zone": z, **v} for z, v in sorted(zones[t].items())]}
                              for t in TEAMS]
    stats["player_lines"] = [{"team": t, "jersey": j, **d} for (t, j), d in sorted(players.items())]
    stats["shots_without_legible_jersey"] = dict(unlabeled)
    stats["free_throws"] = {t: {"attempts": sum(1 for e in fts if e["team"] == t),
                                "made": sum(1 for e in fts if e["team"] == t and e.get("result") == "made")}
                            for t in TEAMS}
    flags = [e["t_sec"] for e in fts if e.get("points_attempted") not in (None, 1)]
    flags += [e["t_sec"] for e in fts if _in(e["t_sec"], inferred) and e["t_sec"] not in flags]
    stats["free_throw_flags"] = sorted(flags)
    stats["excluded"] = {"dead_time_events": len(excl_dead),
                         "dead_time_event_t_secs": [e["t_sec"] for e in excl_dead],
                         "duplicates_collapsed": len(dups), "duplicate_t_secs": dups,
                         "rejected_by_triage": sum(1 for e in ev if e.get("triage_label") == "reject")}
    stats["dead_time"] = {"given": [{k: d[k] for k in ("start_sec", "end_sec", "reason") if k in d} for d in given],
                          "inferred": [{k: d[k] for k in ("start_sec", "end_sec", "reason")} for d in inferred]}

    reads = [s for s in reads_all if kind == "full" or s["t_sec"] <= h]
    acc, anomalies = [], []
    legible = [s for s in reads if s.get("legible", True)
               and isinstance(s.get("home"), int) and isinstance(s.get("away"), int)]
    for s in sorted(legible, key=lambda s: s["t_sec"]):
        if acc and (s["home"] < acc[-1]["home"] or s["away"] < acc[-1]["away"]):
            anomalies.append({"t_sec": s["t_sec"], "issue": "decrease", "read": [s["home"], s["away"]],
                              "last_accepted": [acc[-1]["home"], acc[-1]["away"]]})
            continue
        if acc and acc[-1]["home"] == s["home"] and acc[-1]["away"] == s["away"]:
            continue
        acc.append(s)
    stats["scoreboard"] = {"reads_raw": len(reads), "reads_legible": len(legible),
                           "reads_accepted_after_collapse": len(acc),
                           "accepted": [{"t_sec": s["t_sec"], "home": s["home"], "away": s["away"]} for s in acc],
                           "anomalies": anomalies}
    scored = sorted((e for e in ev if not dead_for(e)), key=lambda e: e["t_sec"])
    with_after = [e for e in scored if e.get("score_after")]
    la = with_after[-1] if with_after else None
    stats["last_event_score_after"] = ({"t_sec": la["t_sec"], "home": la["score_after"]["home"],
                                        "away": la["score_after"]["away"]} if la else None)
    stats["last_accepted_scoreboard_read"] = ({"t_sec": acc[-1]["t_sec"], "home": acc[-1]["home"],
                                               "away": acc[-1]["away"]} if acc else None)
    stats["event_counts"] = {"shots_after_cleaning": len(shots), "free_throws_after_cleaning": len(fts),
                             "events_in_scope": len(ev)}
    stats["scoring_runs_8plus"], stats["runs_source"] = _runs(with_after, clean)
    return stats


def _runs(with_after: list[dict], clean: list[dict]) -> tuple[list[dict], str]:
    """Runs of RUN_MIN_POINTS or more unanswered points.

    From score_after when the events carry it (wave 2), else from the made
    shots' and free throws' own points (saved films keep no score_after).
    """
    if with_after:
        steps = [(e["t_sec"], (e["score_after"]["home"], e["score_after"]["away"])) for e in with_after]
        source = "score_after"
    else:
        h = a = 0
        steps = []
        for e in sorted(clean, key=lambda e: e["t_sec"]):
            if e["type"] not in ("shot", "free_throw") or _res(e) != "made":
                continue
            pts = 1 if e["type"] == "free_throw" else int(e.get("points_attempted") or 2)
            if e["team"] == "home":
                h += pts
            else:
                a += pts
            steps.append((e["t_sec"], (h, a)))
        source = "made_shot_points"
    runs, cur, prev = [], None, (0, 0)
    for t, s in steps:
        dh, da = s[0] - prev[0], s[1] - prev[1]
        if (dh > 0 and da <= 0) or (da > 0 and dh <= 0):
            side = "home" if dh > 0 else "away"
            pts = max(dh, da)
            if cur and cur["team"] == side:
                cur["points"] += pts
                cur["end_t_sec"] = t
                cur["score_end"] = list(s)
            else:
                if cur and cur["points"] >= RUN_MIN_POINTS:
                    runs.append(cur)
                cur = {"team": side, "points": pts, "start_t_sec": t, "end_t_sec": t, "score_end": list(s)}
        if dh > 0 and da > 0:
            cur = None
        prev = s
    if cur and cur["points"] >= RUN_MIN_POINTS:
        runs.append(cur)
    return runs, source


def from_saved_events(events: Iterable[Any], *, scouted: str = "home", kind: str = "full",
                      halftime_sec: Optional[float] = None, dead_time: Optional[list[dict]] = None,
                      scoreboard_reads: Optional[list[dict]] = None) -> dict:
    """computed_stats for a saved basketball film (worker_reports, report_computed_stats)."""
    evs = [x for x in (event_from_saved(e, scouted=scouted) for e in events)
           if x and x["type"] in ("shot", "free_throw")]
    evs.sort(key=lambda e: e["t_sec"])
    return aggregate(evs, kind=kind, halftime_sec=halftime_sec, dead_time=dead_time,
                     scoreboard_reads=scoreboard_reads)


def prompt_block(stats: dict) -> str:
    """The block report_writer adds to the basketball report prompt when the flag is on."""
    import json
    return ("\n\nCOMPUTED STATS (counted by code from the saved plays; copy these numbers exactly, "
            "never recount, round or estimate; if a number you want is not here, do not state one):\n"
            + json.dumps(stats, indent=2, sort_keys=True))


# ── did the report copy the numbers? (chunk 4 hostile review) ───────────────
_PAIR = re.compile(r"(?<![\d:.])(\d{1,3})\s*(?:-|\s)?(?:of|for|/)(?:-|\s)?\s*(\d{1,3})(?![\d:%]|\.\d)", re.I)


def _strings(obj: Any) -> Iterable[str]:
    if isinstance(obj, str):
        yield obj
    elif isinstance(obj, dict):
        for v in obj.values():
            yield from _strings(v)
    elif isinstance(obj, (list, tuple)):
        for v in obj:
            yield from _strings(v)


def _made_attempt_pairs(stats: Any) -> set:
    out = set()
    if isinstance(stats, dict):
        if isinstance(stats.get("made"), int) and isinstance(stats.get("attempts"), int):
            out.add((stats["made"], stats["attempts"]))
        for v in stats.values():
            out |= _made_attempt_pairs(v)
    elif isinstance(stats, (list, tuple)):
        for v in stats:
            out |= _made_attempt_pairs(v)
    return out


def copy_check(report: Any, stats: dict) -> dict:
    """Every "X of Y", "X-for-Y" or "X/Y" in the report text that is not a made and
    attempts pair in ``stats``. With report_computed_stats on, the model is told to
    copy these numbers; this is the check that it did. It only flags: a phrase like
    "2 of 3 quarters" is counted too, so a mismatch is a lead to read, not proof.
    Pure; never raises on shape."""
    allowed = _made_attempt_pairs(stats)
    found, bad = 0, []
    for text in _strings(report):
        for m in _PAIR.finditer(text):
            made, att = int(m.group(1)), int(m.group(2))
            if made > att:
                continue                     # not a shooting line (a date, a score)
            found += 1
            if (made, att) not in allowed:
                bad.append(m.group(0).strip())
    return {"pairs_checked": found, "mismatch_count": len(bad), "mismatches": bad[:5]}
