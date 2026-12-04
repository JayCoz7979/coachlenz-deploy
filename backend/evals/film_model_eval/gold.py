"""Gold labels for the film model eval: schema, CSV templates, validating loader.

A gold file is the human truth for one film. It is either one JSON file or a
folder holding ``meta.json`` plus the CSVs from ``templates/`` (see
GOLD_FORMAT.md). ``load_gold(path)`` reads either form, checks every row, and
raises ``GoldError`` listing every problem found (file, row, field).

The same normalized shape is used for model predictions, so metrics.py can
compare gold to an arm with plain functions. ``basketball_from_detection`` and
``football_from_detection`` turn one window of raw detection JSON (the shape
DETECTION_PROMPT_BASKETBALL and DETECTION_PROMPT ask for, worker_ai_detect.py
lines 510 and 260 at 5b14dc8) into that shape.

Pure standard library. No DB, model or network imports.
"""
from __future__ import annotations

import csv
import json
import os
from typing import Iterable, Optional

FORMAT = "coachlenz-film-gold/1"

# ── Basketball ──────────────────────────────────────────────────────────────
BB_EVENT_TYPES = (
    "made_fg", "missed_fg", "made_ft", "missed_ft", "turnover", "steal",
    "block", "off_rebound", "def_rebound", "foul", "timeout",
)
BB_SHOT_TYPES = ("made_fg", "missed_fg", "made_ft", "missed_ft")
BB_MADE_TYPES = ("made_fg", "made_ft")
# shot_zone values allowed by DETECTION_PROMPT_BASKETBALL (worker line 571)
BB_ZONES = (
    "Free Throw Line", "Restricted Area", "Paint Non-RA", "Left Corner 3",
    "Right Corner 3", "Left Wing 3", "Right Wing 3", "Top of Key 3",
    "Left Elbow Mid", "Right Elbow Mid", "Left Mid-Range", "Right Mid-Range",
    "Mid-Range Center", "Half Court",
)
BB_THREE_ZONES = ("Left Corner 3", "Right Corner 3", "Left Wing 3", "Right Wing 3",
                  "Top of Key 3", "Half Court")
BB_EVENT_COLUMNS = ("t_sec", "period", "clock", "event_type", "team", "shot_value",
                    "shooter_jersey", "court_zone", "note")

# ── Football ────────────────────────────────────────────────────────────────
# play_type values from DETECTION_PROMPT (offense) plus special teams units
FB_PLAY_TYPES = (
    "Run", "Pass", "Screen", "Draw", "Option", "RPO", "QB Sneak", "Other",
    "Punt", "Field Goal", "PAT", "Kickoff", "Kick Return", "Punt Return", "Two-Point",
)
FB_SCORING = ("TD", "FG", "PAT", "2PT", "Safety")
FB_PLAY_COLUMNS = ("t_sec", "quarter", "clock", "offense_team", "down", "distance",
                   "field_position", "formation", "personnel", "play_type",
                   "result", "yards_gained", "scoring", "penalty", "primary_jersey", "note")

# ── Scoreboard timeline (both sports) ───────────────────────────────────────
SB_COLUMNS = ("t_sec", "period", "home", "away", "clock", "clock_running")

TEAMS = ("home", "away")


class GoldError(ValueError):
    """Raised with every validation problem found, one per line."""

    def __init__(self, problems: list[str]):
        self.problems = list(problems)
        super().__init__("\n".join(self.problems))


# ── small parsers ───────────────────────────────────────────────────────────
def _blank(v) -> bool:
    return v is None or (isinstance(v, str) and v.strip() == "")


def _num(v, kind, where, field, problems, *, required=False, lo=None, hi=None):
    if _blank(v):
        if required:
            problems.append(f"{where}: {field} is required")
        return None
    try:
        out = kind(float(v)) if kind is int else kind(v)
    except (TypeError, ValueError):
        problems.append(f"{where}: {field} must be a number, got {v!r}")
        return None
    if kind is int and float(v) != int(float(v)):
        problems.append(f"{where}: {field} must be a whole number, got {v!r}")
        return None
    if lo is not None and out < lo:
        problems.append(f"{where}: {field} must be >= {lo}, got {out}")
    if hi is not None and out > hi:
        problems.append(f"{where}: {field} must be <= {hi}, got {out}")
    return out


def _choice(v, allowed, where, field, problems, *, required=False):
    if _blank(v):
        if required:
            problems.append(f"{where}: {field} is required")
        return None
    s = str(v).strip()
    if s not in allowed:
        problems.append(f"{where}: {field} must be one of {', '.join(allowed)}; got {s!r}")
        return None
    return s


def _text(v) -> Optional[str]:
    return None if _blank(v) else str(v).strip()


def _jersey(v, where, field, problems) -> Optional[str]:
    if _blank(v):
        return None
    s = str(v).strip()
    if not s.isdigit() or len(s) > 2:
        problems.append(f"{where}: {field} must be a 0-99 jersey number as text, got {s!r}")
        return None
    return s


def _bool(v) -> Optional[bool]:
    if _blank(v):
        return None
    if isinstance(v, bool):
        return v
    return str(v).strip().lower() in ("1", "true", "yes", "y")


# ── row validators ──────────────────────────────────────────────────────────
def shot_value_default(event_type: str, court_zone: Optional[str]) -> Optional[int]:
    if event_type in ("made_ft", "missed_ft"):
        return 1
    if event_type in ("made_fg", "missed_fg"):
        return 3 if court_zone in BB_THREE_ZONES else 2 if court_zone else None
    return None


def validate_bb_event(row: dict, where: str, problems: list) -> Optional[dict]:
    n0 = len(problems)
    et = _choice(row.get("event_type"), BB_EVENT_TYPES, where, "event_type", problems, required=True)
    zone = _choice(row.get("court_zone"), BB_ZONES, where, "court_zone", problems)
    ev = {
        "t_sec": _num(row.get("t_sec"), float, where, "t_sec", problems, required=True, lo=0),
        "period": _num(row.get("period"), int, where, "period", problems, lo=1, hi=9),
        "clock": _text(row.get("clock")),
        "event_type": et,
        "team": _choice(row.get("team"), TEAMS, where, "team", problems,
                        required=et in BB_SHOT_TYPES),
        "shot_value": _num(row.get("shot_value"), int, where, "shot_value", problems, lo=1, hi=3),
        "shooter_jersey": _jersey(row.get("shooter_jersey"), where, "shooter_jersey", problems),
        "court_zone": zone,
        "note": _text(row.get("note")),
    }
    if et in BB_SHOT_TYPES:
        if ev["shot_value"] is None:
            ev["shot_value"] = shot_value_default(et, zone)
            if ev["shot_value"] is None:
                problems.append(f"{where}: shot_value or court_zone is required for {et}")
        if et in ("made_ft", "missed_ft") and ev["shot_value"] not in (None, 1):
            problems.append(f"{where}: a free throw has shot_value 1")
        if et in ("made_fg", "missed_fg") and ev["shot_value"] == 1:
            problems.append(f"{where}: a field goal has shot_value 2 or 3")
    elif ev["shot_value"] is not None:
        problems.append(f"{where}: shot_value is only for shots")
    return ev if len(problems) == n0 else None


def validate_fb_play(row: dict, where: str, problems: list) -> Optional[dict]:
    n0 = len(problems)
    play = {
        "t_sec": _num(row.get("t_sec"), float, where, "t_sec", problems, required=True, lo=0),
        "quarter": _num(row.get("quarter"), int, where, "quarter", problems, lo=1, hi=9),
        "clock": _text(row.get("clock")),
        "offense_team": _choice(row.get("offense_team"), TEAMS, where, "offense_team", problems),
        "down": _num(row.get("down"), int, where, "down", problems, lo=1, hi=4),
        "distance": _num(row.get("distance"), int, where, "distance", problems, lo=0, hi=99),
        "field_position": _text(row.get("field_position")),
        "formation": _text(row.get("formation")),
        "personnel": _text(row.get("personnel")),
        "play_type": _choice(row.get("play_type"), FB_PLAY_TYPES, where, "play_type", problems),
        "result": _text(row.get("result")),
        "yards_gained": _num(row.get("yards_gained"), int, where, "yards_gained", problems, lo=-99, hi=109),
        "scoring": _choice(row.get("scoring"), FB_SCORING, where, "scoring", problems),
        "penalty": _text(row.get("penalty")),
        "primary_jersey": _jersey(row.get("primary_jersey"), where, "primary_jersey", problems),
        "note": _text(row.get("note")),
    }
    fp = play["field_position"]
    if fp is not None:
        parts = fp.split()
        if not (len(parts) == 2 and parts[0] in ("OWN", "OPP") and parts[1].isdigit()
                and 1 <= int(parts[1]) <= 50):
            problems.append(f"{where}: field_position must look like 'OWN 32' or 'OPP 14', got {fp!r}")
    pers = play["personnel"]
    if pers is not None and not (len(pers) == 2 and pers.isdigit()):
        problems.append(f"{where}: personnel must be two digits like '11', got {pers!r}")
    return play if len(problems) == n0 else None


def validate_sb_read(row: dict, where: str, problems: list) -> Optional[dict]:
    n0 = len(problems)
    read = {
        "t_sec": _num(row.get("t_sec"), float, where, "t_sec", problems, required=True, lo=0),
        "period": _num(row.get("period"), int, where, "period", problems, lo=1, hi=9),
        "home": _num(row.get("home"), int, where, "home", problems, required=True, lo=0, hi=999),
        "away": _num(row.get("away"), int, where, "away", problems, required=True, lo=0, hi=999),
        "clock": _text(row.get("clock")),
        "clock_running": _bool(row.get("clock_running")),
    }
    return read if len(problems) == n0 else None


# ── whole-file checks ───────────────────────────────────────────────────────
def _check_sorted(rows: list, label: str, problems: list) -> None:
    for i in range(1, len(rows)):
        if rows[i]["t_sec"] < rows[i - 1]["t_sec"]:
            problems.append(f"{label}: rows must be in time order (row {i + 2} goes back in time)")
            return


def _check_scoreboard_monotonic(reads: list, problems: list) -> None:
    for i in range(1, len(reads)):
        a, b = reads[i - 1], reads[i]
        if b["home"] < a["home"] or b["away"] < a["away"]:
            problems.append(f"scoreboard row {i + 2}: a score went down "
                            f"({a['home']}-{a['away']} to {b['home']}-{b['away']})")


def bb_points(events: Iterable[dict]) -> dict:
    pts = {"home": 0, "away": 0}
    for e in events:
        if e["event_type"] in BB_MADE_TYPES and e.get("team") in pts:
            pts[e["team"]] += int(e["shot_value"] or 0)
    return pts


def validate_gold(gold: dict) -> dict:
    """Validate an already-parsed gold dict. Returns a normalized copy."""
    problems: list[str] = []
    if gold.get("format") != FORMAT:
        problems.append(f"meta: format must be {FORMAT!r}")
    sport = gold.get("sport")
    if sport not in ("basketball", "football", "flag_football"):
        problems.append("meta: sport must be 'basketball', 'football' or 'flag_football'")
    if _blank(gold.get("film_id")):
        problems.append("meta: film_id is required")
    out = {"format": FORMAT, "sport": sport, "film_id": gold.get("film_id"),
           "duration_sec": _num(gold.get("duration_sec"), float, "meta", "duration_sec", problems, lo=0),
           "has_scoreboard": bool(gold.get("has_scoreboard", False))}

    fs = gold.get("final_score") or {}
    out["final_score"] = {
        "home": _num(fs.get("home"), int, "meta", "final_score.home", problems, required=True, lo=0),
        "away": _num(fs.get("away"), int, "meta", "final_score.away", problems, required=True, lo=0),
    }
    ps = []
    for i, p in enumerate(gold.get("period_scores") or [], start=1):
        where = f"meta period_scores[{i}]"
        ps.append({"period": _num(p.get("period"), int, where, "period", problems, required=True, lo=1),
                   "home": _num(p.get("home"), int, where, "home", problems, required=True, lo=0),
                   "away": _num(p.get("away"), int, where, "away", problems, required=True, lo=0)})
    out["period_scores"] = ps
    if ps and all(p["home"] is not None and p["away"] is not None for p in ps):
        th, ta = sum(p["home"] for p in ps), sum(p["away"] for p in ps)
        if (th, ta) != (out["final_score"]["home"], out["final_score"]["away"]):
            problems.append(f"meta: period_scores add up to {th}-{ta}, final_score says "
                            f"{out['final_score']['home']}-{out['final_score']['away']}")

    if sport == "basketball":
        evs = []
        for i, row in enumerate(gold.get("events") or [], start=2):
            ev = validate_bb_event(row, f"events row {i}", problems)
            if ev:
                evs.append(ev)
        _check_sorted(evs, "events", problems)
        out["events"] = evs
        if evs and out["final_score"]["home"] is not None and gold.get("events_complete", True):
            pts = bb_points(evs)
            if (pts["home"], pts["away"]) != (out["final_score"]["home"], out["final_score"]["away"]):
                problems.append(f"events: made shots add up to {pts['home']}-{pts['away']}, "
                                f"final_score says {out['final_score']['home']}-{out['final_score']['away']}"
                                " (set events_complete false in meta if the film is partial)")
    elif sport in ("football", "flag_football"):
        # Flag football uses the same play columns (GOLD_FORMAT.md, flag football).
        plays = []
        for i, row in enumerate(gold.get("plays") or [], start=2):
            pl = validate_fb_play(row, f"plays row {i}", problems)
            if pl:
                plays.append(pl)
        _check_sorted(plays, "plays", problems)
        out["plays"] = plays

    reads = []
    for i, row in enumerate(gold.get("scoreboard") or [], start=2):
        r = validate_sb_read(row, f"scoreboard row {i}", problems)
        if r:
            reads.append(r)
    _check_sorted(reads, "scoreboard", problems)
    _check_scoreboard_monotonic(reads, problems)
    out["scoreboard"] = reads
    out["events_complete"] = bool(gold.get("events_complete", True))

    if problems:
        raise GoldError(problems)
    return out


def _read_csv(path: str, columns: tuple) -> list[dict]:
    with open(path, newline="", encoding="utf-8") as fh:
        reader = csv.DictReader(fh)
        missing = [c for c in columns if c not in (reader.fieldnames or [])]
        if missing:
            raise GoldError([f"{os.path.basename(path)}: missing columns {', '.join(missing)}"])
        return [dict(r) for r in reader]


def load_gold(path: str) -> dict:
    """Load and validate a gold file (``*.json``) or folder (meta.json + CSVs)."""
    if os.path.isdir(path):
        with open(os.path.join(path, "meta.json"), encoding="utf-8") as fh:
            gold = json.load(fh)
        ev = os.path.join(path, "basketball_events.csv")
        pl = os.path.join(path, "football_plays.csv")
        sb = os.path.join(path, "scoreboard.csv")
        if os.path.exists(ev):
            gold["events"] = _read_csv(ev, BB_EVENT_COLUMNS)
        if os.path.exists(pl):
            gold["plays"] = _read_csv(pl, FB_PLAY_COLUMNS)
        if os.path.exists(sb):
            gold["scoreboard"] = _read_csv(sb, SB_COLUMNS)
    else:
        with open(path, encoding="utf-8") as fh:
            gold = json.load(fh)
    return validate_gold(gold)


def write_templates(folder: str) -> list[str]:
    """Write empty CSV labeling templates (header row only)."""
    os.makedirs(folder, exist_ok=True)
    out = []
    for name, cols in (("basketball_events.csv", BB_EVENT_COLUMNS),
                       ("football_plays.csv", FB_PLAY_COLUMNS),
                       ("scoreboard.csv", SB_COLUMNS)):
        p = os.path.join(folder, name)
        with open(p, "w", newline="", encoding="utf-8") as fh:
            csv.writer(fh, lineterminator="\n").writerow(cols)
        out.append(p)
    return out


# ── raw detection JSON -> normalized prediction rows ────────────────────────
_MADE_RESULTS = ("Made", "And-1", "Good")
_MISS_RESULTS = ("Missed", "Blocked")


def basketball_from_detection(window: dict, *, t0: float, frame_dt: float) -> list[dict]:
    """One window of DETECTION_PROMPT_BASKETBALL output -> normalized events.

    ``frame`` in the model output is 1-based within the window. ``team`` is not
    in the detection schema (side is offense/defense), so it is left None.
    Shots with a null result keep ``made`` None so metrics count them as an
    attempt with no make/miss call. ``assist`` and ``possession`` have no gold
    counterpart and are dropped.
    """
    out = []
    for p in (window or {}).get("plays") or []:
        if not isinstance(p, dict):
            continue
        et = p.get("event_type")
        t = round(t0 + max(0, int(p.get("frame") or 1) - 1) * frame_dt, 3)
        conf = p.get("confidence")
        base = {"t_sec": t, "team": None, "confidence": conf,
                "needs_review": p.get("needs_review"),
                "shooter_jersey": p.get("primary_player_jersey"),
                "court_zone": p.get("shot_zone") if p.get("shot_zone") in BB_ZONES else None,
                "quarter": p.get("quarter")}
        if et == "shot":
            ft = p.get("shot_type") == "Free Throw" or p.get("shot_zone") == "Free Throw Line"
            res = p.get("result")
            made = True if res in _MADE_RESULTS else False if res in _MISS_RESULTS else None
            if ft:
                value = 1
            elif p.get("shot_type") == "3-Pointer" or base["court_zone"] in BB_THREE_ZONES:
                value = 3
            else:
                value = 2
            kind = "ft" if ft else "fg"
            etype = (f"made_{kind}" if made else f"missed_{kind}") if made is not None else f"unknown_{kind}"
            out.append({**base, "event_type": etype, "made": made, "shot_value": value})
        elif et == "rebound":
            side = p.get("side")
            out.append({**base, "event_type": "off_rebound" if side == "offense" else "def_rebound"})
        elif et in ("turnover", "steal", "block", "foul", "timeout"):
            out.append({**base, "event_type": et})
    return out


_FB_SCORE_WORDS = (("touchdown", "TD"), ("field goal good", "FG"), ("safety", "Safety"),
                   ("two-point", "2PT"), ("2-pt", "2PT"), ("pat good", "PAT"),
                   ("extra point good", "PAT"))


def jersey_from_reply(reply: Optional[dict], *, t_sec: float) -> Optional[dict]:
    """One JERSEY_PROMPT reply -> one normalized jersey read for the play at ``t_sec``."""
    if not isinstance(reply, dict):
        return None
    players = [p for p in (reply.get("players") or []) if isinstance(p, dict)]
    return {"t_sec": float(t_sec), "primary_jersey": reply.get("primary_jersey"),
            "primary_confidence": reply.get("primary_confidence"),
            "players": [{"jersey": p.get("jersey"), "team": p.get("team"), "role": p.get("role"),
                         "confidence": p.get("confidence")} for p in players]}


def football_from_detection(window: dict, *, t0: float, frame_dt: float) -> list[dict]:
    """One window of DETECTION_PROMPT output -> normalized plays."""
    out = []
    for p in (window or {}).get("plays") or []:
        if not isinstance(p, dict):
            continue
        res = p.get("result")
        scoring = None
        low = (res or "").lower()
        for word, tag in _FB_SCORE_WORDS:
            if word in low:
                scoring = tag
                break
        play_type = p.get("play_type")
        st = p.get("st_unit")
        if not play_type and st:
            play_type = st
        # DETECTION_PROMPT's result enum has "Made" for kicks, not "field goal good"
        # (worker_ai_detect.py result line), so a made kick is scored from play_type.
        if scoring is None and low == "made":
            kind = (play_type or "").lower()
            if kind == "field goal":
                scoring = "FG"
            elif kind == "pat":
                scoring = "PAT"
        out.append({
            "t_sec": round(t0 + max(0, int(p.get("frame") or 1) - 1) * frame_dt, 3),
            "down": p.get("down"), "distance": p.get("distance"),
            "field_position": p.get("field_position"), "formation": p.get("formation"),
            "personnel": p.get("personnel"), "play_type": play_type, "result": res,
            "yards_gained": p.get("yards_gained"), "scoring": scoring,
            # DETECTION_PROMPT has no penalty field; a play whose result is
            # "Penalty" is the only penalty signal, so only presence is graded.
            "penalty": "Penalty" if low == "penalty" else None,
            "primary_jersey": p.get("primary_player_jersey"),
            "confidence": p.get("confidence"), "needs_review": p.get("needs_review"),
        })
    return out


def scoreboard_from_timeline(window: dict, *, t0: float, frame_dt: float) -> list[dict]:
    """One SCORE_TIMELINE_PROMPT_BB/FB response -> normalized reads."""
    out = []
    for r in (window or {}).get("reads") or []:
        if not isinstance(r, dict) or r.get("home") is None or r.get("away") is None:
            continue
        try:
            home, away = int(r["home"]), int(r["away"])
        except (TypeError, ValueError):
            continue
        out.append({"t_sec": round(t0 + max(0, int(r.get("frame") or 1) - 1) * frame_dt, 3),
                    "home": home, "away": away, "clock": r.get("clock"),
                    "clock_running": r.get("clock_running"), "conf": r.get("conf")})
    return out


def main(argv=None) -> int:
    """``validate PATH`` checks a gold file or folder; ``templates DIR`` writes blank CSVs."""
    import argparse
    import sys

    ap = argparse.ArgumentParser(prog="python -m backend.evals.film_model_eval.gold")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("validate").add_argument("path")
    sub.add_parser("templates").add_argument("folder")
    args = ap.parse_args(argv)
    if args.cmd == "templates":
        for p in write_templates(args.folder):
            print(p)
        return 0
    try:
        g = load_gold(args.path)
    except GoldError as e:
        print(str(e), file=sys.stderr)
        return 1
    n = len(g.get("events") or g.get("plays") or [])
    print(f"OK {g['sport']} {g['film_id']}: {n} rows, {len(g['scoreboard'])} scoreboard reads, "
          f"final {g['final_score']['home']}-{g['final_score']['away']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
