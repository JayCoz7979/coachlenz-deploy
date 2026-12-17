"""
Basketball Halftime Loop: the plan-vs-first-half comparison sheet that ships WITH a
paid film breakdown (no extra credits, no new tier).

TWO INPUTS, ONE SHEET
  A. The pregame plan  = the opponent tendency report's ``scouting`` block (game_plan +
     game_plan_priorities + head_coach_priorities). v1 treats "the plan" as ALL
     engine-generated suggestions: the logger stores no kept/dismissed state, so there is
     nothing to filter on yet (named blocker — see docs/halftime_loop_blockers.md).
  B. First-half live  = the game's Live Tracker possessions scoped to ``extra_data.half == 1``.

THREE BUCKETS (max 3 items each)
  - holding_true : a plan read the first half CONFIRMS on repeated evidence.
  - changed      : a plan read the first half CONTRADICTS, or an opponent shift the plan
                   did not emphasize, on repeated evidence.
  - open_now     : an opportunity to attack now, or a call of ours to stop.

DESIGN: everything here is DETERMINISTIC — code counts the evidence, applies the
flagging rules, and assigns the bucket. A separate, cheap LLM call (``phrase_sheet``)
only turns the computed buckets into a coordinator's language; it never re-buckets,
drops, or invents. So ``build_halftime_sheet`` is pure and fully unit-testable with no
network, and the sheet is usable (with template wording) even if the LLM call is skipped.

FLAGGING RULES (from the brief, enforced in code):
  - Single-possession events are never tendencies: 1-2 supporting possessions -> a
    ``watching`` line, never a bucket item. A bucket item needs >= ``BUCKET_MIN``.
  - Shot quality is graded by zone + action + defensive context, NEVER by make/miss:
    a 0-for-5 stretch of good looks must not become a "stop calling" item.
  - If a defensive stretch has no logged ``defensive_set``, the read is marked
    ``results_based`` and must be labelled as results, not a defensive read.

NAMED DATA GAPS (the logger does not populate these; surfaced in ``data_gaps``, never
faked): shot openness/contested; per-player foul attribution (``fouled_by_jersey`` has no
logger UI); inbound SIDE (only BLOB vs SLOB area); the coach's own set-name language;
kept/dismissed suggestion state. See docs/halftime_loop_blockers.md.
"""
import re
import json
import logging
from typing import Any, Dict, List, Optional, Tuple

from backend.services.live_game_report import (
    _extra, _rp, _int, _pct, _made, _poss_points, compute_basketball_stats,
)

logger = logging.getLogger(__name__)

# ── thresholds ────────────────────────────────────────────────────────────────
BUCKET_MIN = 3        # possessions of evidence before a signal can be a bucket item
MAX_PER_BUCKET = 3    # the brief caps each bucket at 3
HALF1_FILTER = {"max_half": 1}

# Input A is, for v1, every engine-generated suggestion (no kept/dismissed store exists).
PLAN_SOURCE_ALL = "all_engine_suggestions"

# ── shot-quality grading (zone + context, NEVER make/miss) ──────────────────────
# Base tier by shot zone. A long two (mid_*) is a low-value / forced look; the rim and a
# corner three are good looks; wing/top threes are neutral.
_ZONE_TIER = {
    "paint": "good", "ft": "good",
    "corner3_left": "good", "corner3_right": "good",
    "wing3_left": "neutral", "wing3_right": "neutral", "top3": "neutral",
    "mid_left": "forced", "mid_right": "forced", "mid_center": "forced",
}
_TIER_ORDER = ["forced", "neutral", "good"]


def _bump(tier: str, steps: int = 1) -> str:
    i = min(len(_TIER_ORDER) - 1, _TIER_ORDER.index(tier) + steps)
    return _TIER_ORDER[i]


# Opponent points we gave up, read off the defensive-result column (BB_DEF_RESULT). This
# is the only place an opponent make is recorded, so it drives opponent PPP.
_DEF_RESULT_POINTS = {"gave up 2": 2, "gave up 3": 3, "and-1 allowed": 3}

# Turnover types that flip the ball live (fuel transition) vs dead-ball turnovers, from
# the fixed BB_TURNOVER_TYPE vocabulary — so "live-ball TOs" is exact, not guessed.
_LIVE_BALL_TO = {"bad pass", "ball handling"}
_DEAD_BALL_TO = {"travel", "charge", "5-second", "shot clock"}


def _off_plays(plays) -> List:
    return [e for e in plays if (getattr(e, "side", None) or "offense") == "offense"]


def _def_plays(plays) -> List:
    return [e for e in plays if getattr(e, "side", None) == "defense"]


# ── shot quality ────────────────────────────────────────────────────────────────
def grade_shot_quality(plays, *, allowed: bool = False) -> Dict[str, Any]:
    """Grade shots by zone + entry context, independent of makes/misses.

    ``allowed=False`` grades OUR offense (shot_zone); ``allowed=True`` grades what we
    give up on defense (shot_zone_allowed). Openness is NOT in the data, so it is not
    used and is reported as a gap by the caller. The result carries
    ``independent_of_result: True`` so a reviewer (and a test) can see makes never enter.
    """
    zone_key = "shot_zone_allowed" if allowed else "shot_zone"
    tiers = {"good": 0, "neutral": 0, "forced": 0}
    by_zone: Dict[str, int] = {}
    # Phase 2 voice capture closes the openness gap: a voice play carries shot_contested
    # (open / contested / heavily_contested) and shot_spot. We tally whatever voice gave
    # us; when nothing did, openness_captured stays False and the caller keeps the gap line.
    openness = {"open": 0, "contested": 0, "heavily_contested": 0}
    by_spot: Dict[str, int] = {}
    for e in plays:
        x = _extra(e)
        c = _rp(x.get("shot_contested"))
        if c in openness:
            openness[c] += 1
        sp = x.get("shot_spot")
        if sp:
            by_spot[str(sp)] = by_spot.get(str(sp), 0) + 1
        z = x.get(zone_key)
        if not z:
            continue
        by_zone[z] = by_zone.get(z, 0) + 1
        tier = _ZONE_TIER.get(z, "neutral")
        entry = _rp(x.get("ball_entry"))
        action = _rp(x.get("primary_action") if not allowed else x.get("opp_primary_action"))
        # Transition / rim-run context bumps a look up one tier (an open-floor shot is a
        # better look than the same zone in the half court). Context, not result.
        if "transition" in entry or "transition" in action or "transition layup" in action:
            tier = _bump(tier)
        tiers[tier] += 1
    attempts = sum(tiers.values())
    openness_total = sum(openness.values())
    return {
        "attempts": attempts,
        "tiers": tiers,
        "by_zone": by_zone,
        "forced_rate_pct": _pct(tiers["forced"], attempts),
        "good_rate_pct": _pct(tiers["good"], attempts),
        "independent_of_result": True,
        "openness": openness,
        "openness_captured": openness_total > 0,
        "contested_rate_pct": _pct(openness["contested"] + openness["heavily_contested"], openness_total),
        "by_spot": by_spot,
    }


# ── pace ──────────────────────────────────────────────────────────────────────
def _points_for(off) -> int:
    return sum(_poss_points(_extra(e).get("possession_result")) for e in off)


def _opp_points_for(deff) -> Tuple[int, bool]:
    """Opponent points from the defensive-result column. Returns (points, measurable):
    measurable is False when no defensive result carried a made-shot value, so the caller
    can label opponent PPP a gap rather than report a false 0."""
    pts, saw = 0, False
    for e in deff:
        r = _rp(getattr(e, "result", "")) or _rp(_extra(e).get("def_result"))
        if r in _DEF_RESULT_POINTS:
            pts += _DEF_RESULT_POINTS[r]
            saw = True
    return pts, saw


def _turnovers(off) -> Dict[str, Any]:
    live, dead, unknown = 0, 0, 0
    for e in off:
        x = _extra(e)
        is_to = "turnover" in _rp(x.get("possession_result")) or "turnover" in _rp(x.get("shot_result"))
        if not is_to:
            continue
        t = _rp(x.get("turnover_type"))
        if t in _LIVE_BALL_TO:
            live += 1
        elif t in _DEAD_BALL_TO:
            dead += 1
        else:
            unknown += 1
    return {"total": live + dead + unknown, "live_ball": live, "dead_ball": dead,
            "unclassified": unknown}


def _second_chance(off) -> Dict[str, Any]:
    """Second-chance work off the only signal the logger has: offensive_rebound (bool).
    Points on those possessions approximate second-chance points; labelled approximate."""
    oreb = [e for e in off if _extra(e).get("offensive_rebound")]
    pts = _points_for(oreb)
    return {"possessions": len(oreb), "points_approx": pts}


def build_pace(off, deff) -> Dict[str, Any]:
    our_pts = _points_for(off)
    opp_pts, opp_measurable = _opp_points_for(deff)
    return {
        "possessions": {"ours": len(off), "theirs": len(deff)},
        "ppp_ours": round(our_pts / len(off), 2) if off else None,
        "ppp_theirs": (round(opp_pts / len(deff), 2) if (deff and opp_measurable) else None),
        "ppp_theirs_measurable": opp_measurable,
        "points": {"ours": our_pts, "theirs": opp_pts if opp_measurable else None},
        "turnovers": _turnovers(off),
        "second_chance": _second_chance(off),
    }


# ── special situations: by AREA (BLOB / SLOB / ATO), offense vs defense ─────────
# Side (left/right) is NOT captured by the logger, so we bucket by area only.
_AREA_KEYS = (("BLOB", "blob"), ("SLOB", "slob"), ("ATO", "ato"))


def build_special_situations(plays) -> Dict[str, Any]:
    def tally(side_plays):
        out = {"BLOB": 0, "SLOB": 0, "ATO": 0}
        for e in side_plays:
            x = _extra(e)
            entry = _rp(x.get("ball_entry"))
            ss = _rp(x.get("special_situation"))
            for label, token in _AREA_KEYS:
                if token in entry or token in ss:
                    out[label] += 1
        return out
    # Phase 2 voice capture closes the inbound-SIDE gap: a voice play about a BLOB/SLOB
    # carries inbound_side (left / right / baseline). Tally whatever voice gave us; when
    # nothing did, sides_captured stays False and the caller keeps the gap line.
    sides = {"left": 0, "right": 0, "baseline": 0}
    for e in plays:
        s = _rp(_extra(e).get("inbound_side"))
        if s in sides:
            sides[s] += 1
    sides_captured = sum(sides.values()) > 0
    note = "By area only (BLOB=baseline, SLOB=sideline, ATO=after timeout)."
    if not sides_captured:
        note += " Inbound SIDE (left/right) is captured only when a play is logged by voice."
    return {
        "offense": tally(_off_plays(plays)),
        "defense": tally(_def_plays(plays)),
        "inbound_side": sides,
        "sides_captured": sides_captured,
        "note": note,
    }


# ── late-game file ──────────────────────────────────────────────────────────────
def build_late_game(plays) -> Dict[str, Any]:
    late = [e for e in plays if _extra(e).get("late_game")]
    late_off = _off_plays(late)
    late_def = _def_plays(late)
    # Press expectation: did we face or apply a press late? pressure_applied is on our
    # defense; a full/half-court defensive_set is the other signal.
    press_signals = 0
    for e in late:
        x = _extra(e)
        if _rp(x.get("pressure_applied")) in ("yes", "true", "full", "half") or "press" in _rp(x.get("defensive_set")):
            press_signals += 1
    return {
        "late_possessions": len(late),
        "ours": len(late_off),
        "theirs": len(late_def),
        "press_signals": press_signals,
        # Fouling math (who to foul, per-player FT%) is NOT captured by the logger.
        "fouling_math_available": False,
    }


# ── fouls: honest partial ────────────────────────────────────────────────────────
def build_fouls(off, deff) -> Dict[str, Any]:
    # Per-player foul attribution (fouled_by_jersey) has NO logger UI, so it is almost
    # always empty; report it only if present, never a fabricated list.
    our_fouls: Dict[str, int] = {}
    for e in deff:
        j = _extra(e).get("fouled_by_jersey")
        if j:
            our_fouls[str(j)] = our_fouls.get(str(j), 0) + 1
    # Opponent foul tempo IS derivable: how often WE drew a shooting foul (And-1 /
    # Fouled No Shot / Foul Drawn) -> they are accumulating team fouls toward the bonus.
    fouls_drawn = 0
    for e in off:
        x = _extra(e)
        sr, pr = _rp(x.get("shot_result")), _rp(x.get("possession_result"))
        if "and-1" in sr or "fouled" in sr or "foul drawn" in pr:
            fouls_drawn += 1
    return {
        "our_player_fouls": [{"jersey": k, "fouls": v}
                             for k, v in sorted(our_fouls.items(), key=lambda kv: -kv[1])],
        "our_player_fouls_captured": bool(our_fouls),
        "opponent_fouls_drawn_on_us": fouls_drawn,
    }


# ── the pregame plan (Input A) ───────────────────────────────────────────────────
def _canon_phase(raw: Optional[str]) -> Optional[str]:
    """Canonicalize a plan item's phase to defense / offense / special, so the
    results-based flag and any phase check compare against one spelling (the engine uses
    'defensive_plan' / 'offensive_plan' / 'special_situations_plan', head-coach items use
    'defense' / 'offense')."""
    t = (raw or "").lower()
    if t.startswith("def"):
        return "defense"
    if t.startswith("off"):
        return "offense"
    if "special" in t:
        return "special"
    return t or None


def normalize_plan_items(scouting: Optional[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Flatten the opponent report's game plan into comparable items. No kept/dismissed
    state exists, so ALL engine suggestions are included. Each item gets a DERIVED id
    (deterministic hash of its text+phase) — stable within a run, since suggestions carry
    no persistent id and are recomputed each engine run."""
    items: List[Dict[str, Any]] = []
    if not scouting:
        return items
    gp = scouting.get("game_plan") or {}
    for phase_key in ("defensive_plan", "offensive_plan", "special_situations_plan"):
        for it in (gp.get(phase_key) or []):
            text = str(it.get("call") or "").strip()
            if not text:
                continue
            items.append({
                "text": text,
                "evidence": it.get("evidence"),
                "phase": _canon_phase(phase_key.replace("_plan", "")),
                "confidence": str(it.get("confidence") or "").upper() or None,
                "source": "game_plan",
            })
    for it in (scouting.get("game_plan_priorities") or []):
        text = str(it.get("adjustment") or "").strip()
        if text:
            items.append({"text": text, "phase": "defense",
                          "confidence": None, "source": "game_plan_priorities",
                          "category": it.get("category")})
    for it in (scouting.get("head_coach_priorities") or []):
        text = str(it.get("call") or "").strip()
        if text:
            items.append({"text": text, "phase": _canon_phase(it.get("phase")),
                          "confidence": str(it.get("confidence") or "").upper() or None,
                          "source": "head_coach_priorities"})
    # De-dupe by derived id (same call surfaced in several lists), keeping the first.
    seen, out = set(), []
    for it in items:
        it["id"] = _derive_id(it["text"], it.get("phase"))
        if it["id"] in seen:
            continue
        seen.add(it["id"])
        it["tokens"] = _plan_tokens(it["text"])
        out.append(it)
    return out


def _derive_id(text: str, phase: Optional[str]) -> str:
    import hashlib
    return hashlib.sha1(f"{(phase or '')}|{text.strip().lower()}".encode()).hexdigest()[:12]


# Observable tokens we can actually check against logged first-half fields.
_ACTION_TOKENS = {
    "pick": "pnr", "roll": "pnr", "pnr": "pnr", "ball screen": "pnr",
    "drive": "drive", "post": "post", "iso": "iso", "isolation": "iso",
    "spot": "spot", "catch and shoot": "spot", "off screen": "off_screen",
    "transition": "transition", "fast break": "transition", "handoff": "dho", "dho": "dho",
}
_ZONE_TOKENS = {
    "paint": "paint", "rim": "paint", "lane": "paint",
    "three": "three", "3": "three", "perimeter": "three", "corner": "three", "wing": "three",
    "mid": "mid", "mid-range": "mid", "midrange": "mid",
}


def _plan_tokens(text: str) -> Dict[str, Any]:
    t = text.lower()
    actions = {v for k, v in _ACTION_TOKENS.items() if k in t}
    zones = {v for k, v in _ZONE_TOKENS.items() if k in t}
    jerseys = set(re.findall(r"#\s?(\d{1,2})\b", text)) | set(re.findall(r"\bno\.?\s?(\d{1,2})\b", t))
    return {"actions": actions, "zones": zones, "jerseys": jerseys}


# ── first-half opponent observations (for matching the plan) ─────────────────────
def _obs_tokens_for(e) -> Dict[str, set]:
    x = _extra(e)
    action = _rp(x.get("opp_primary_action"))
    actions = set()
    if "pick" in action or "roll" in action:
        actions.add("pnr")
    for key in ("drive", "post", "iso", "isolation", "spot", "off screen", "transition"):
        if key in action:
            actions.add(_ACTION_TOKENS.get(key, key))
    z = _rp(x.get("shot_zone_allowed"))
    zones = set()
    if "paint" in z or z == "ft":
        zones.add("paint")
    elif "3" in z or "corner" in z or "wing" in z or "top" in z:
        zones.add("three")
    elif "mid" in z:
        zones.add("mid")
    jerseys = {str(x[k]) for k in ("opp_shooter", "opp_ball_handler") if x.get(k)}
    return {"actions": actions, "zones": zones, "jerseys": jerseys}


def _plan_support(item: Dict[str, Any], def_obs: List[Dict[str, set]]) -> int:
    """How many first-half opponent possessions match this plan item's tokens."""
    tok = item["tokens"]
    want_a, want_z, want_j = tok["actions"], tok["zones"], tok["jerseys"]
    if not (want_a or want_z or want_j):
        return 0
    n = 0
    for o in def_obs:
        if (want_a & o["actions"]) or (want_z & o["zones"]) or (want_j & o["jerseys"]):
            n += 1
    return n


# ── bucketing ─────────────────────────────────────────────────────────────────
def _confidence_rank(c: Optional[str]) -> int:
    return {"HIGH": 3, "MEDIUM": 2, "LOW": 1}.get((c or "").upper(), 0)


def build_buckets(plan_items: List[Dict[str, Any]], plays) -> Dict[str, Any]:
    deff = _def_plays(plays)
    off = _off_plays(plays)
    def_obs = [_obs_tokens_for(e) for e in deff]

    # Results-based flag: a defensive read is results-only when the stretch lacks a logged
    # defensive_set. If most defensive possessions have no set, defensive reads are labelled.
    with_set = sum(1 for e in deff if _extra(e).get("defensive_set"))
    results_based_defense = bool(deff) and (with_set / len(deff) < 0.5)

    holding, changed, watching = [], [], []

    # 1) Each plan item: supported on repeated evidence -> holding_true; a high-confidence
    #    item with the opportunity but ZERO support -> changed (they abandoned it).
    for it in plan_items:
        support = _plan_support(it, def_obs)
        base = {"id": it["id"], "text": it["text"], "phase": it.get("phase"),
                "confidence": it.get("confidence"), "sample": support,
                "results_based": results_based_defense and it.get("phase") == "defense"}
        if support >= BUCKET_MIN:
            holding.append({**base, "kind": "holding_true"})
        elif 1 <= support < BUCKET_MIN:
            watching.append({**base, "reason": "too few possessions to confirm"})
        elif support == 0 and _confidence_rank(it.get("confidence")) >= 3 and len(def_obs) >= BUCKET_MIN:
            changed.append({**base, "kind": "changed",
                            "detail": "expected on the plan, not seen in the first half"})

    # 2) Opponent first-half shifts the plan did not emphasize: a dominant action/zone
    #    with repeated evidence that no plan item already covers.
    covered_actions = set().union(*[it["tokens"]["actions"] for it in plan_items]) if plan_items else set()
    covered_zones = set().union(*[it["tokens"]["zones"] for it in plan_items]) if plan_items else set()
    act_counts: Dict[str, int] = {}
    zone_counts: Dict[str, int] = {}
    for o in def_obs:
        for a in o["actions"]:
            act_counts[a] = act_counts.get(a, 0) + 1
        for z in o["zones"]:
            zone_counts[z] = zone_counts.get(z, 0) + 1
    for a, n in act_counts.items():
        if n >= BUCKET_MIN and a not in covered_actions:
            changed.append({"id": _derive_id(a, "opp_shift"), "text": f"Opponent is leaning on {a}",
                            "phase": "defense", "sample": n, "kind": "changed",
                            "results_based": results_based_defense,
                            "detail": "not emphasized in the pregame plan"})

    # 3) open_now: our offense — a good-look zone with repeated volume (attack it) and a
    #    forced-look pattern to stop. Graded by zone+context, NEVER by make/miss.
    open_now = []
    oq = grade_shot_quality(off)
    good_zones = {z: c for z, c in oq["by_zone"].items()
                  if _ZONE_TIER.get(z) == "good" and c >= BUCKET_MIN}
    for z, c in sorted(good_zones.items(), key=lambda kv: -kv[1]):
        open_now.append({"id": _derive_id(z, "open"), "text": f"Good looks at {z} are there",
                         "phase": "offense", "sample": c, "kind": "open_now",
                         "detail": "keep getting this shot (graded on look quality, not makes)"})
    if oq["tiers"]["forced"] >= BUCKET_MIN:
        open_now.append({"id": _derive_id("forced", "stop"),
                         "text": "Too many forced long-twos", "phase": "offense",
                         "sample": oq["tiers"]["forced"], "kind": "stop_calling",
                         "detail": "stop settling for contested mid-range looks"})

    def _rank(items):
        return sorted(items, key=lambda d: (-(d.get("sample") or 0),
                                            -_confidence_rank(d.get("confidence"))))[:MAX_PER_BUCKET]

    return {
        "holding_true": _rank(holding),
        "changed": _rank(changed),
        "open_now": _rank(open_now),
        "watching": sorted(watching, key=lambda d: -(d.get("sample") or 0))[:5],
        "results_based_defense": results_based_defense,
    }


# ── the whole sheet (pure, deterministic, no network) ────────────────────────────
def build_halftime_sheet(scouting: Optional[Dict[str, Any]], plays,
                         *, opponent: str = "the opponent") -> Dict[str, Any]:
    """Compute the full Halftime Loop sheet from the pregame plan + first-half plays.

    ``plays`` must already be scoped to the first half (``extra_data.half == 1``); the
    endpoint applies that filter. Pure and deterministic: safe on empty inputs, no LLM.
    """
    off, deff = _off_plays(plays), _def_plays(plays)
    plan_items = normalize_plan_items(scouting)
    buckets = build_buckets(plan_items, plays)
    our_shots = grade_shot_quality(off)
    their_shots = grade_shot_quality(deff, allowed=True)
    special = build_special_situations(plays)

    # Phase 2 voice capture closes three of the named gaps WHEN a play was logged by voice;
    # the gap line is kept only while that dimension is still empty, so the sheet never
    # claims data it doesn't have and never hides data it does.
    data_gaps = []
    if not (our_shots["openness_captured"] or their_shots["openness_captured"]):
        data_gaps.append(
            "Shot openness/contested is captured only on plays logged by voice; untyped shot "
            "quality is graded on zone and entry context only.")
    if not special["sides_captured"]:
        data_gaps.append(
            "Inbound SIDE (left/right) is captured only on plays logged by voice; other "
            "special situations are by area only.")
    fouls = build_fouls(off, deff)
    if not fouls["our_player_fouls_captured"]:
        data_gaps.append("Per-player foul attribution is captured only on plays logged by "
                         "voice; player foul-trouble counts are otherwise unavailable.")
    pace = build_pace(off, deff)
    if not pace["ppp_theirs_measurable"]:
        data_gaps.append("Opponent points were not recorded on defensive possessions, so "
                         "opponent PPP is unavailable.")

    return {
        "sport": "basketball",
        "scope": "halftime",
        "opponent": opponent,
        "plan_source": PLAN_SOURCE_ALL,
        "plan_item_count": len(plan_items),
        "has_pregame_plan": bool(plan_items),
        "possessions": {"ours": len(off), "theirs": len(deff)},
        "buckets": {
            "holding_true": buckets["holding_true"],
            "changed": buckets["changed"],
            "open_now": buckets["open_now"],
        },
        "watching": buckets["watching"],
        "results_based_defense": buckets["results_based_defense"],
        "shot_quality": {
            "ours": our_shots,
            "theirs_allowed": their_shots,
        },
        "pace": pace,
        "fouls": fouls,
        "special_situations": special,
        "late_game_file": build_late_game(plays),
        "data_gaps": data_gaps,
    }


# ── first-half scoping (mirror of worker_reports._apply_event_filter for max_half=1) ─
def first_half_plays(events) -> List:
    """Keep first-half play events (extra_data.half <= 1). Mirrors the reports worker's
    _apply_event_filter({"max_half": 1}) so "first half" means the same here as in the
    live report; a play with no recorded half is kept (don't silently drop untimed plays).
    Inlined to keep this request-path module free of the worker stack."""
    out = []
    for e in events:
        if getattr(e, "event_type", None) != "play":
            continue
        h = (e.extra_data or {}).get("half")
        if isinstance(h, (int, float)) and not isinstance(h, bool) and h > 1:
            continue
        out.append(e)
    return out


# ── breakdown-first gate ──────────────────────────────────────────────────────
async def has_paid_breakdown(db, org_id, game_id) -> bool:
    """True iff a DELIVERED, BILLABLE film breakdown exists for this game.

    Derived (there is no single flag): an AnalysisUsage row — written only for a billable
    run and reversed on failure — whose job_id points to a DONE ai_detect Job whose
    payload.game_id is this game. This never triggers or substitutes a breakdown; it only
    reads. See docs/halftime_loop_blockers.md (no single paid-breakdown flag exists).
    """
    from sqlalchemy import select, func
    from backend.models.job import Job
    from backend.models.usage import AnalysisUsage

    q = (
        select(func.count())
        .select_from(AnalysisUsage)
        .join(Job, Job.id == AnalysisUsage.job_id)
        .where(
            AnalysisUsage.organization_id == org_id,
            Job.job_type == "ai_detect",
            Job.status == "done",
            Job.payload["game_id"].as_string() == str(game_id),
        )
    )
    return bool((await db.execute(q)).scalar() or 0)


# ── load the pregame plan (Input A) ──────────────────────────────────────────────
async def load_pregame_plan(db, org_id, game_id) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    """Return (scouting_block, report_id) for the opponent tendency report covering this
    game, or (None, None). summary_json is encrypted; we decrypt and walk the dict. The
    report is matched by report_type='opponent' and game_ids containing this game."""
    from sqlalchemy import select
    from backend.models.report import TendencyReport
    from backend.services.encryption import decrypt_json

    q = (
        select(TendencyReport)
        .where(
            TendencyReport.organization_id == org_id,
            TendencyReport.report_type == "opponent",
            TendencyReport.game_ids.any(game_id),
        )
        .order_by(TendencyReport.generated_at.desc().nullslast())
    )
    for report in (await db.execute(q)).scalars().all():
        if not report.summary_json:
            continue
        try:
            summary = decrypt_json(report.summary_json)
        except Exception:
            logger.warning("[halftime_loop] could not decrypt summary_json for report %s", report.id)
            continue
        scouting = (summary or {}).get("scouting") or {}
        if scouting:
            return scouting, str(report.id)
    return None, None


# ── phrasing: one cheap, metered LLM pass over the computed buckets ──────────────
UPSELL_COPY = (
    "Break down this opponent's film to unlock the plan-vs-first-half comparison. "
    "Your live pace, shot-quality, and special-situation blocks are below; the "
    "Holding true / Changed / Open now buckets fill in once you run a breakdown."
)

PHRASE_SYSTEM = """You are a veteran basketball coordinator writing a HALFTIME sheet for your head coach to read in 20 seconds on a phone. You are given buckets that CODE already computed and assigned. Your only job is to phrase each item in the coach's locker-room voice.

HARD RULES:
- Do NOT move an item to a different bucket, add items, drop items, or invent anything. Phrase exactly the items given, in the given order.
- Cite the sample count in each line (e.g. "7 possessions").
- Where an item is marked results_based, say it is a RESULTS read, not a defensive read ("on results so far", never "they're attacking our X").
- Shot-quality items are about the LOOK, not makes: never say a shot is good/bad because it went in or out.
- Keep each line to one short sentence. No em dashes.
Return ONLY a JSON object: {"holding_true": [...strings...], "changed": [...], "open_now": [...], "late_game_file": [...], "summary": "one-sentence headline"}. Each array aligns 1:1 and in order with the items given; late_game_file is at most 4 one-line strings."""


def _fallback_phrasing(sheet: Dict[str, Any]) -> Dict[str, Any]:
    """Deterministic, no-network wording so the sheet is complete even without the LLM."""
    def line(it):
        s = it.get("sample")
        tail = f" ({s} poss.)" if s else ""
        rb = " [results-based]" if it.get("results_based") else ""
        return f"{it['text']}{tail}{rb}"
    b = sheet["buckets"]
    lg = sheet["late_game_file"]
    late = [f"Late possessions logged: {lg['late_possessions']} (ours {lg['ours']}, theirs {lg['theirs']})."]
    if lg["press_signals"]:
        late.append(f"Press look seen late on {lg['press_signals']} possession(s).")
    late.append("Fouling math (who to foul, FT%) not captured by the logger.")
    return {
        "holding_true": [line(i) for i in b["holding_true"]],
        "changed": [line(i) for i in b["changed"]],
        "open_now": [line(i) for i in b["open_now"]],
        "late_game_file": late[:4],
        "summary": "Halftime snapshot (auto-phrased offline).",
    }


async def phrase_sheet(sheet: Dict[str, Any], meter) -> Dict[str, Any]:
    """Turn the computed buckets into coordinator language with ONE cheap LLM call,
    metered into ``meter``. Never raises and never changes the data: on no API key or any
    error it returns the deterministic fallback wording. Returns the phrasing dict; the
    caller attaches it to the sheet."""
    from backend.config import settings
    if not settings.ANTHROPIC_API_KEY:
        return _fallback_phrasing(sheet)
    try:
        from backend.services.report_writer import client, MODEL, _first_text
        payload = {
            "opponent": sheet.get("opponent"),
            "possessions": sheet.get("possessions"),
            "results_based_defense": sheet.get("results_based_defense"),
            "buckets": sheet["buckets"],
            "watching": sheet.get("watching"),
            "late_game_file": sheet.get("late_game_file"),
            "shot_quality": sheet.get("shot_quality"),
            "data_gaps": sheet.get("data_gaps"),
        }
        msg = await client.messages.create(
            model=MODEL,
            max_tokens=1500,
            system=PHRASE_SYSTEM,
            messages=[{"role": "user", "content": json.dumps(payload, default=str)}],
        )
        meter.track(MODEL, getattr(msg, "usage", None))
        raw = (_first_text(msg) or "").strip()
        if "```" in raw:
            raw = re.sub(r"```(?:json)?", "", raw).strip()
        if "{" in raw and "}" in raw:
            raw = raw[raw.index("{"): raw.rindex("}") + 1]
        parsed = json.loads(raw)
        if isinstance(parsed, dict) and any(k in parsed for k in ("holding_true", "changed", "open_now")):
            return parsed
        logger.warning("[halftime_loop] phrasing returned unexpected shape; using fallback")
    except Exception as exc:
        logger.warning("[halftime_loop] phrasing call failed (%s); using fallback", exc)
    return _fallback_phrasing(sheet)


def _has_bucket_items(sheet: Dict[str, Any]) -> bool:
    b = sheet.get("buckets") or {}
    return any(b.get(k) for k in ("holding_true", "changed", "open_now"))


async def generate_halftime_loop(db, org, game):
    """Compute the full Halftime Loop for a game. Read-only: never triggers or substitutes
    a breakdown, never spends a credit. Returns (sheet, meter, plan_report_id).

    Gate: the comparison buckets need Input A (the pregame plan from a paid breakdown). A
    $7 Live-Tracker coach who has not broken this game down still sees the live blocks
    (pace, shot quality, special situations, late game) with EMPTY buckets + upsell copy.
    The live blocks come from the free logger, so they always render; only the buckets gate.
    """
    from sqlalchemy import select
    from backend.models.event import Event
    from backend.services.llm_metering import UsageMeter

    rows = (await db.execute(
        select(Event).where(
            Event.game_id == game.id,
            Event.organization_id == org.id,
            Event.event_type == "play",
        )
    )).scalars().all()
    plays = first_half_plays(rows)

    gated = not await has_paid_breakdown(db, org.id, game.id)
    scouting, plan_report_id = (None, None)
    if not gated:
        scouting, plan_report_id = await load_pregame_plan(db, org.id, game.id)

    sheet = build_halftime_sheet(scouting, plays, opponent=(game.opponent or "the opponent"))
    sheet["gated"] = gated
    sheet["upsell"] = UPSELL_COPY if gated else None

    meter = UsageMeter()
    # Only spend an LLM call when there are buckets to phrase (never for a gated/empty sheet).
    sheet["phrasing"] = (await phrase_sheet(sheet, meter)
                         if (not gated and _has_bucket_items(sheet))
                         else _fallback_phrasing(sheet))
    return sheet, meter, plan_report_id
