from typing import List, Dict, Any
from collections import Counter, defaultdict
from .basketball_scout import build_scouting_report
from . import court_zones


def _x(e, key, default=None):
    ed = getattr(e, "extra_data", None)
    if not ed:
        return default
    return ed.get(key, default)


def _is_made(e) -> bool:
    return (e.result or "").lower() in ("made", "good", "and-1")


def _is_free_throw(e) -> bool:
    st = (_x(e, "shot_type") or "").strip().lower()
    return st in ("free throw", "ft", "free-throw") or court_zones.is_free_throw_zone(_x(e, "shot_zone"))


def _is_three(e) -> bool:
    st = (_x(e, "shot_type") or "").lower()
    if st in ("3pt", "3", "three"):
        return True
    if st in ("2pt", "2", "two"):
        return False
    return court_zones.is_three_zone(_x(e, "shot_zone"))


def _is_paint(e) -> bool:
    return court_zones.is_paint_zone(_x(e, "shot_zone"))


def _is_mid_range(e) -> bool:
    return court_zones.is_mid_zone(_x(e, "shot_zone"))


def analyze_basketball(events) -> Dict[str, Any]:
    if not events:
        return {"total_plays": 0}

    shots = [e for e in events if e.event_type == "shot"]
    # Field goals only for shooting %/eFG/zone views — free throws are not FGA and
    # would distort every shooting split and the shot-zone map.
    field_goals = [e for e in shots if not _is_free_throw(e)]
    turnovers = [e for e in events if e.event_type == "turnover"]
    fouls = [e for e in events if e.event_type == "foul"]
    rebounds = [e for e in events if e.event_type == "rebound"]
    steals = [e for e in events if e.event_type == "steal"]
    blocks = [e for e in events if e.event_type == "block"]
    timeouts = [e for e in events if e.event_type == "timeout"]

    offense_events = [e for e in events if (e.side or "offense") in ("offense", "transition")]
    defense_events = [e for e in events if (e.side or "offense") == "defense"]

    return {
        # Headline play count = the possessions on the log (offense + defense), the same way
        # football sums its sides (engine.py). Using len(events) counted non-possession events
        # too (e.g. the opening tip, which belongs to neither side), so the "Total Plays"
        # headline read one higher than its own Offense+Defense split and than the logged plays.
        "total_plays": len(offense_events) + len(defense_events),
        "offense_plays": len(offense_events),
        "defense_plays": len(defense_events),
        # Six-category opponent scouting brief, in strict order of importance
        # (Category 1 weighted heaviest). Drives the coach-facing report sections.
        "scouting": build_scouting_report(events),
        "shooting_overview": _shooting_overview(field_goals),
        "shot_zone_map": _shot_zone_map(field_goals),
        # §12 Map 2 — per-player shot spots (eFG by zone, hot/cold).
        "player_shot_zones": _player_shot_zones(field_goals),
        "shot_creation": _shot_creation(field_goals),
        "pick_and_roll": _pick_and_roll_analysis(offense_events),
        "isolation": _isolation_analysis(offense_events),
        "post_up": _post_up_analysis(offense_events),
        "transition": _transition_analysis(events),
        "paint_and_drive": _paint_drive_analysis(offense_events),
        "screen_usage": _screen_analysis(offense_events),
        "inbound_plays": _inbound_analysis(offense_events),
        "inbound_defense": _inbound_defense_analysis(defense_events),
        "zone_offense": _zone_offense_analysis(offense_events),
        "press_break": _press_break_analysis(events),
        "clutch": _clutch_analysis(events),
        "foul_drawing": _foul_drawing_analysis(events),
        "transition_defense": _transition_defense_analysis(defense_events),
        "shot_clock": _shot_clock_analysis(shots),
        "quarter_breakdown": _quarter_breakdown(events),
        "game_script": _game_script_analysis(events),
        "defensive_scheme": _defensive_scheme_analysis(defense_events),
        "ball_screen_defense": _ball_screen_defense_analysis(defense_events),
        "turnovers": _turnover_analysis(turnovers),
        # §12 Map 3 — where/how they give it away (clustered; no fake court coords).
        "turnover_map": _turnover_map(turnovers),
        "fouls": _foul_analysis(fouls),
        "rebounding": _rebound_analysis(rebounds),
        "steals": len(steals),
        "blocks": len(blocks),
        "timeouts_used": len(timeouts),
    }


def _shooting_overview(shots) -> Dict[str, Any]:
    if not shots:
        return {"total_shots": 0}

    makes = [e for e in shots if _is_made(e)]
    threes = [e for e in shots if _is_three(e)]
    threes_made = [e for e in threes if _is_made(e)]
    paint = [e for e in shots if _is_paint(e)]
    paint_made = [e for e in paint if _is_made(e)]
    mid = [e for e in shots if _is_mid_range(e)]
    mid_made = [e for e in mid if _is_made(e)]

    return {
        "total_shots": len(shots),
        "total_made": len(makes),
        "overall_fg_pct": round(len(makes) / len(shots) * 100, 1),
        "three_point": {
            "attempts": len(threes),
            "made": len(threes_made),
            "fg_pct": round(len(threes_made) / len(threes) * 100, 1) if threes else 0,
            "pct_of_shots": round(len(threes) / len(shots) * 100, 1),
        },
        "paint": {
            "attempts": len(paint),
            "made": len(paint_made),
            "fg_pct": round(len(paint_made) / len(paint) * 100, 1) if paint else 0,
            "pct_of_shots": round(len(paint) / len(shots) * 100, 1),
        },
        "mid_range": {
            "attempts": len(mid),
            "made": len(mid_made),
            "fg_pct": round(len(mid_made) / len(mid) * 100, 1) if mid else 0,
            "pct_of_shots": round(len(mid) / len(shots) * 100, 1),
        },
    }


# A zone must take at least this share of all shots to count as HIGH volume for a
# priority take-away flag (§12 F).
PRIORITY_MIN_SHARE_PCT = 15.0


def _player_jersey(e):
    """The shooter's jersey for a shot event (first-class column, then extra_data)."""
    return getattr(e, "player", None) or _x(e, "primary_player_jersey") or _x(e, "ball_carrier_jersey")


# §12 Map 2 — a player needs this many shots before we map their spots, and this
# many in a zone before it can be called a hot/cold zone (small samples lie).
_PSZ_MIN_SHOTS = 3
_PSZ_ZONE_MIN = 2
_PSZ_MAX_PLAYERS = 6


def _player_shot_zones(shots) -> list:
    """Per-player shot-spot map: for each notable scorer, their eFG by zone plus
    their hot (best-eFG) and cold (worst-eFG) zones. Zones are the same reads the
    team shot chart uses; no fabricated court coordinates."""
    by_player = defaultdict(list)
    for e in shots:
        j = _player_jersey(e)
        if j:
            by_player[str(j).lstrip("#")].append(e)

    out = []
    for jersey, ps in by_player.items():
        if len(ps) < _PSZ_MIN_SHOTS:
            continue
        by_zone = defaultdict(list)
        for e in ps:
            z = _x(e, "shot_zone")
            if z:
                by_zone[z].append(e)
        zones = []
        for z, zs in sorted(by_zone.items(), key=lambda kv: -len(kv[1])):
            makes = [e for e in zs if _is_made(e)]
            tm = [e for e in makes if _is_three(e)]
            zones.append({"zone": z, "attempts": len(zs), "made": len(makes),
                          "efg_pct": round((len(makes) + 0.5 * len(tm)) / len(zs) * 100, 1)})
        if not zones:
            continue
        rankable = [z for z in zones if z["attempts"] >= _PSZ_ZONE_MIN]
        hot = [z["zone"] for z in sorted(rankable, key=lambda z: -z["efg_pct"])[:2]]
        cold = [z["zone"] for z in sorted(rankable, key=lambda z: z["efg_pct"])[:2] if z["zone"] not in hot]
        out.append({"jersey": jersey, "shots": len(ps), "zones": zones,
                    "hot_zones": hot, "cold_zones": cold})
    out.sort(key=lambda p: -p["shots"])
    return out[:_PSZ_MAX_PLAYERS]


def _zone_confidence(zshots):
    """Mean detection confidence across a zone's shots, or None if none carried one."""
    vals = [_x(e, "confidence") for e in zshots]
    vals = [v for v in vals if isinstance(v, (int, float))]
    return round(sum(vals) / len(vals), 3) if vals else None


def _shot_zone_map(shots) -> Dict[str, Any]:
    if not shots:
        return {}

    by_zone = defaultdict(list)
    for e in shots:
        zone = _x(e, "shot_zone")
        if zone:
            by_zone[zone].append(e)

    zone_map = {}
    for zone, zshots in sorted(by_zone.items(), key=lambda x: -len(x[1])):
        makes = [e for e in zshots if _is_made(e)]
        threes_made = [e for e in makes if _is_three(e)]
        zone_map[zone] = {
            "attempts": len(zshots),
            "made": len(makes),
            "fg_pct": round(len(makes) / len(zshots) * 100, 1),
            # Effective FG% credits the extra point a made 3 is worth:
            # eFG = (FG + 0.5*3PM) / FGA. This is the metric the heat-map bands key
            # off (§12) — a 33% 3-point zone (eFG 50) is not "cold" like a 33% 2.
            "efg_pct": round((len(makes) + 0.5 * len(threes_made)) / len(zshots) * 100, 1),
            "pct_of_all_shots": round(len(zshots) / len(shots) * 100, 1),
            # Mean detection confidence for the zone's shots (single-camera reads
            # vary). None when no shot carried a confidence. The heat map never
            # paints a zone RED on a LOW-confidence read (§12).
            "confidence": _zone_confidence(zshots),
        }

    if not zone_map:
        return {}

    # §12 F — a priority take-away is a zone the opponent both shoots WELL (RED eFG
    # band) and shoots OFTEN (high share). Band + color come from the shared band
    # logic so screen and print agree; the RED->downgrade-on-low-confidence rule is
    # applied there, so a shaky read is never flagged as a priority.
    from backend.services import heatmap as _hm
    priority_takeaways = []
    for zone, z in zone_map.items():
        band = _hm.efg_band_coach(z["efg_pct"], z["confidence"])
        z["band"] = band["band"]
        z["band_color"] = band["color"]
        z["band_label"] = band["label"]
        z["priority_takeaway"] = (band["band"] == "red"
                                  and z["pct_of_all_shots"] >= PRIORITY_MIN_SHARE_PCT)
        if z["priority_takeaway"]:
            priority_takeaways.append(zone)

    return {
        "zones": zone_map,
        "priority_takeaways": priority_takeaways,
        "hottest_zone": max(zone_map, key=lambda z: zone_map[z]["fg_pct"]),
        "most_frequent_zone": max(zone_map, key=lambda z: zone_map[z]["attempts"]),
        "left_side_pct": round(sum(v["attempts"] for k, v in zone_map.items() if "Left" in k) / len(shots) * 100, 1),
        "right_side_pct": round(sum(v["attempts"] for k, v in zone_map.items() if "Right" in k) / len(shots) * 100, 1),
        "corner_three_pct": round(
            sum(v["attempts"] for k, v in zone_map.items() if "Corner" in k) / len(shots) * 100, 1
        ),
    }


def _shot_creation(shots) -> Dict[str, Any]:
    if not shots:
        return {"total": 0}

    by_type = defaultdict(list)
    for e in shots:
        st = _x(e, "shot_type")
        if st:
            by_type[st].append(e)

    type_detail = {}
    for st, sp in sorted(by_type.items(), key=lambda x: -len(x[1])):
        makes = [e for e in sp if _is_made(e)]
        type_detail[st] = {
            "attempts": len(sp),
            "made": len(makes),
            "fg_pct": round(len(makes) / len(sp) * 100, 1),
            "pct_of_shots": round(len(sp) / len(shots) * 100, 1),
        }

    by_action = defaultdict(list)
    for e in shots:
        pa = _x(e, "play_action")
        if pa:
            by_action[pa].append(e)

    action_detail = {}
    for pa, ap in sorted(by_action.items(), key=lambda x: -len(x[1])):
        makes = [e for e in ap if _is_made(e)]
        action_detail[pa] = {
            "attempts": len(ap),
            "made": len(makes),
            "fg_pct": round(len(makes) / len(ap) * 100, 1),
            "pct_of_shots": round(len(ap) / len(shots) * 100, 1),
        }

    return {
        "total_shots": len(shots),
        "by_shot_type": type_detail,
        "by_play_action": action_detail,
        "best_action": max(action_detail, key=lambda k: action_detail[k]["fg_pct"]) if action_detail else None,
        "most_used_action": max(action_detail, key=lambda k: action_detail[k]["attempts"]) if action_detail else None,
    }


def _pick_and_roll_analysis(events) -> Dict[str, Any]:
    pnr = [e for e in events if _x(e, "play_action") in ("Pick and Roll", "Pick and Pop")]
    if not pnr:
        return {"total": 0}

    rolls = [e for e in pnr if _x(e, "play_action") == "Pick and Roll"]
    pops = [e for e in pnr if _x(e, "play_action") == "Pick and Pop"]
    shots_pnr = [e for e in pnr if e.event_type == "shot"]
    made_pnr = [e for e in shots_pnr if _is_made(e)]
    tos_pnr = [e for e in pnr if e.event_type == "turnover"]

    by_position = defaultdict(list)
    for e in pnr:
        pos = _x(e, "ball_screen_position")
        if pos:
            by_position[pos].append(e)

    pos_detail = {}
    for pos, pp in sorted(by_position.items(), key=lambda x: -len(x[1])):
        pshots = [e for e in pp if e.event_type == "shot"]
        pmakes = [e for e in pshots if _is_made(e)]
        pos_detail[pos] = {
            "count": len(pp),
            "shot_attempts": len(pshots),
            "fg_pct": round(len(pmakes) / len(pshots) * 100, 1) if pshots else 0,
        }

    return {
        "total_pnr": len(pnr),
        "pct_of_offense": round(len(pnr) / max(len(events), 1) * 100, 1),
        "roll_count": len(rolls),
        "pop_count": len(pops),
        "roll_pct": round(len(rolls) / len(pnr) * 100, 1),
        "shot_attempts": len(shots_pnr),
        "fg_pct": round(len(made_pnr) / len(shots_pnr) * 100, 1) if shots_pnr else 0,
        "turnovers": len(tos_pnr),
        "by_screen_position": pos_detail,
        "preferred_position": max(pos_detail, key=lambda k: pos_detail[k]["count"]) if pos_detail else None,
    }


def _isolation_analysis(events) -> Dict[str, Any]:
    iso = [e for e in events if _x(e, "play_action") == "Isolation"]
    if not iso:
        return {"total": 0}

    shots = [e for e in iso if e.event_type == "shot"]
    makes = [e for e in shots if _is_made(e)]
    tos = [e for e in iso if e.event_type == "turnover"]

    by_zone = defaultdict(list)
    for e in shots:
        zone = _x(e, "shot_zone")
        if zone:
            by_zone[zone].append(e)

    zone_detail = {}
    for zone, zp in sorted(by_zone.items(), key=lambda x: -len(x[1])):
        zm = [e for e in zp if _is_made(e)]
        zone_detail[zone] = {
            "attempts": len(zp),
            "fg_pct": round(len(zm) / len(zp) * 100, 1),
        }

    return {
        "total_iso": len(iso),
        "pct_of_offense": round(len(iso) / max(len(events), 1) * 100, 1),
        "shot_attempts": len(shots),
        "fg_pct": round(len(makes) / len(shots) * 100, 1) if shots else 0,
        "turnovers": len(tos),
        "by_zone": zone_detail,
    }


def _post_up_analysis(events) -> Dict[str, Any]:
    post = [e for e in events if _x(e, "play_action") == "Post Up"]
    if not post:
        return {"total": 0}

    shots = [e for e in post if e.event_type == "shot"]
    makes = [e for e in shots if _is_made(e)]
    tos = [e for e in post if e.event_type == "turnover"]
    kick_outs = [e for e in post if _x(e, "kick_out")]

    return {
        "total_post": len(post),
        "pct_of_offense": round(len(post) / max(len(events), 1) * 100, 1),
        "shot_attempts": len(shots),
        "fg_pct": round(len(makes) / len(shots) * 100, 1) if shots else 0,
        "turnovers": len(tos),
        "kick_out_count": len(kick_outs),
    }


def _transition_analysis(events) -> Dict[str, Any]:
    transition = [e for e in events if e.side == "transition" or _x(e, "transition_type")]
    if not transition:
        return {"total": 0}

    shots = [e for e in transition if e.event_type == "shot"]
    makes = [e for e in shots if _is_made(e)]
    by_type = Counter(_x(e, "transition_type") for e in transition if _x(e, "transition_type"))

    return {
        "total": len(transition),
        "by_type": dict(by_type.most_common(4)),
        "shot_attempts": len(shots),
        "fg_pct": round(len(makes) / len(shots) * 100, 1) if shots else 0,
        "primary_break_count": by_type.get("Primary Break", 0),
        "pct_of_offense": round(len(transition) / max(len(events), 1) * 100, 1),
    }


def _paint_drive_analysis(events) -> Dict[str, Any]:
    paint_touches = [e for e in events if _x(e, "paint_touch")]
    kick_outs = [e for e in events if _x(e, "kick_out")]
    paint_shots = [e for e in events if e.event_type == "shot" and _is_paint(e)]
    paint_made = [e for e in paint_shots if _is_made(e)]
    drive_kick = [e for e in events if _x(e, "play_action") == "Drive and Kick"]

    return {
        "paint_touch_count": len(paint_touches),
        "kick_out_count": len(kick_outs),
        "paint_shot_attempts": len(paint_shots),
        "paint_fg_pct": round(len(paint_made) / len(paint_shots) * 100, 1) if paint_shots else 0,
        "drive_and_kick_count": len(drive_kick),
    }


def _screen_analysis(events) -> Dict[str, Any]:
    screened = [e for e in events if _x(e, "screen_type")]
    if not screened:
        return {"total": 0}

    by_type = defaultdict(list)
    for e in screened:
        st = _x(e, "screen_type")
        by_type[st].append(e)

    type_detail = {}
    for st, sp in sorted(by_type.items(), key=lambda x: -len(x[1])):
        shots = [e for e in sp if e.event_type == "shot"]
        makes = [e for e in shots if _is_made(e)]
        type_detail[st] = {
            "count": len(sp),
            "shot_attempts": len(shots),
            "fg_pct": round(len(makes) / len(shots) * 100, 1) if shots else 0,
        }

    return {
        "total": len(screened),
        "by_type": type_detail,
        "most_used": max(type_detail, key=lambda k: type_detail[k]["count"]) if type_detail else None,
    }


def _inbound_set_detail(plays) -> Dict[str, Any]:
    """Break down a group of inbound plays by set, primary action, scoring zone, and FG%."""
    if not plays:
        return {}

    shots = [e for e in plays if e.event_type == "shot"]
    makes = [e for e in shots if _is_made(e)]

    by_set = defaultdict(list)
    for e in plays:
        s = _x(e, "inbound_set")
        if s:
            by_set[s].append(e)

    set_detail = {}
    for s, sp in sorted(by_set.items(), key=lambda x: -len(x[1])):
        ss = [e for e in sp if e.event_type == "shot"]
        sm = [e for e in ss if _is_made(e)]
        set_detail[s] = {
            "count": len(sp),
            "shot_attempts": len(ss),
            "fg_pct": round(len(sm) / len(ss) * 100, 1) if ss else 0,
        }

    by_action = defaultdict(list)
    for e in plays:
        a = _x(e, "inbound_primary_action")
        if a:
            by_action[a].append(e)

    action_detail = {}
    for a, ap in sorted(by_action.items(), key=lambda x: -len(x[1])):
        as_ = [e for e in ap if e.event_type == "shot"]
        am = [e for e in as_ if _is_made(e)]
        action_detail[a] = {
            "count": len(ap),
            "shot_attempts": len(as_),
            "fg_pct": round(len(am) / len(as_) * 100, 1) if as_ else 0,
        }

    by_zone = defaultdict(list)
    for e in plays:
        z = _x(e, "inbound_result_zone") or _x(e, "shot_zone")
        if z:
            by_zone[z].append(e)

    zone_detail = {}
    for z, zp in sorted(by_zone.items(), key=lambda x: -len(x[1])):
        zs = [e for e in zp if e.event_type == "shot"]
        zm = [e for e in zs if _is_made(e)]
        zone_detail[z] = {
            "attempts": len(zp),
            "fg_pct": round(len(zm) / len(zs) * 100, 1) if zs else 0,
        }

    by_situation = Counter(_x(e, "inbound_situation") for e in plays if _x(e, "inbound_situation"))
    by_defense = Counter(_x(e, "inbound_defense_coverage") for e in plays if _x(e, "inbound_defense_coverage"))
    by_side = Counter(_x(e, "inbound_side") for e in plays if _x(e, "inbound_side"))

    return {
        "total": len(plays),
        "shot_attempts": len(shots),
        "fg_pct": round(len(makes) / len(shots) * 100, 1) if shots else 0,
        "by_set": set_detail,
        "most_used_set": max(set_detail, key=lambda k: set_detail[k]["count"]) if set_detail else None,
        "best_set": max(set_detail, key=lambda k: set_detail[k]["fg_pct"]) if set_detail else None,
        "by_primary_action": action_detail,
        "most_used_action": max(action_detail, key=lambda k: action_detail[k]["count"]) if action_detail else None,
        "best_action": max(action_detail, key=lambda k: action_detail[k]["fg_pct"]) if action_detail else None,
        "by_scoring_zone": zone_detail,
        "hottest_zone": max(zone_detail, key=lambda k: zone_detail[k]["fg_pct"]) if zone_detail else None,
        "most_targeted_zone": max(zone_detail, key=lambda k: zone_detail[k]["attempts"]) if zone_detail else None,
        "by_situation": dict(by_situation.most_common()),
        "defense_coverage_seen": dict(by_defense.most_common()),
        "by_inbound_side": dict(by_side.most_common()),
    }


def _inbound_analysis(events) -> Dict[str, Any]:
    blobs = [e for e in events if _x(e, "play_action") == "BLOB" or _x(e, "inbound_type") == "BLOB"]
    slobs = [e for e in events if _x(e, "play_action") == "SLOB" or _x(e, "inbound_type") == "SLOB"]
    all_inbounds = blobs + slobs

    if not all_inbounds:
        return {"total": 0}

    all_shots = [e for e in all_inbounds if e.event_type == "shot"]
    all_makes = [e for e in all_shots if _is_made(e)]

    late_game = [e for e in all_inbounds if _x(e, "inbound_situation") in ("End of Game (<30s)", "End of Quarter")]
    after_timeout = [e for e in all_inbounds if _x(e, "inbound_situation") == "After Timeout"]

    return {
        "total": len(all_inbounds),
        "overall_fg_pct": round(len(all_makes) / len(all_shots) * 100, 1) if all_shots else 0,
        "blob": _inbound_set_detail(blobs),
        "slob": _inbound_set_detail(slobs),
        "late_game_inbounds": len(late_game),
        "after_timeout_inbounds": len(after_timeout),
        "most_dangerous_play": (
            max(
                [
                    (k, v) for d in [
                        (_x(e, "inbound_set") or "", _x(e, "inbound_primary_action") or "")
                        for e in all_inbounds
                    ]
                    for k in [d[0]]
                    for v in [d[1]]
                    if k and v
                ],
                key=lambda x: sum(
                    1 for e in all_inbounds
                    if _x(e, "inbound_set") == x[0]
                    and _x(e, "inbound_primary_action") == x[1]
                    and e.event_type == "shot"
                    and _is_made(e)
                ),
                default=None,
            )
        ),
    }


def _inbound_defense_analysis(events) -> Dict[str, Any]:
    """How this team defends opponent BLOB/SLOB — what our offense can exploit."""
    oob_defense = [e for e in events if _x(e, "oob_defense_coverage")]
    if not oob_defense:
        return {"total": 0}

    coverage_counts = Counter(_x(e, "oob_defense_coverage") for e in oob_defense)
    total = sum(coverage_counts.values())

    shots_allowed = [e for e in oob_defense if e.event_type == "shot"]
    made_allowed = [e for e in shots_allowed if _is_made(e)]

    by_zone = defaultdict(list)
    for e in oob_defense:
        z = _x(e, "inbound_result_zone") or _x(e, "shot_zone")
        if z:
            by_zone[z].append(e)

    zone_allowed = {}
    for z, zp in sorted(by_zone.items(), key=lambda x: -len(x[1])):
        zs = [e for e in zp if e.event_type == "shot"]
        zm = [e for e in zs if _is_made(e)]
        zone_allowed[z] = {
            "attempts": len(zp),
            "fg_pct": round(len(zm) / len(zs) * 100, 1) if zs else 0,
        }

    return {
        "total": total,
        "primary_coverage": coverage_counts.most_common(1)[0][0] if coverage_counts else None,
        "coverage_distribution": dict(coverage_counts.most_common()),
        "shots_allowed": len(shots_allowed),
        "fg_pct_allowed": round(len(made_allowed) / len(shots_allowed) * 100, 1) if shots_allowed else 0,
        "zones_surrendered": zone_allowed,
        "most_vulnerable_zone": (
            max(zone_allowed, key=lambda k: zone_allowed[k]["fg_pct"]) if zone_allowed else None
        ),
    }


def _zone_offense_analysis(events) -> Dict[str, Any]:
    """Offense vs zone defense — actions, FG%, shot zone distribution."""
    zone_events = [
        e for e in events
        if _x(e, "vs_zone") is True or _x(e, "zone_offense_action") is not None
    ]
    if not zone_events:
        return {"total_zone_possessions": 0}

    shots = [e for e in zone_events if e.event_type == "shot"]
    makes = [e for e in shots if _is_made(e)]
    fg_pct = round(len(makes) / len(shots) * 100, 1) if shots else 0

    actions = Counter(_x(e, "zone_offense_action") for e in zone_events if _x(e, "zone_offense_action"))
    shot_zones = Counter(_x(e, "shot_zone") for e in shots if _x(e, "shot_zone"))

    action_detail = {}
    for action, count in actions.items():
        ae = [e for e in zone_events if _x(e, "zone_offense_action") == action]
        ashots = [e for e in ae if e.event_type == "shot"]
        amakes = [e for e in ashots if _is_made(e)]
        action_detail[action] = {
            "count": count,
            "shot_attempts": len(ashots),
            "fg_pct": round(len(amakes) / len(ashots) * 100, 1) if ashots else 0,
        }

    best_action = max(
        (k for k in action_detail if action_detail[k]["shot_attempts"] >= 2),
        key=lambda k: action_detail[k]["fg_pct"],
        default=None,
    )

    return {
        "total_zone_possessions": len(zone_events),
        "fg_pct_vs_zone": fg_pct,
        "by_action": action_detail,
        "most_effective_action": best_action,
        "shot_zone_distribution": dict(shot_zones.most_common(8)),
    }


def _press_break_analysis(events) -> Dict[str, Any]:
    """How team breaks a full-court press."""
    press_events = [e for e in events if _x(e, "press_break_action") is not None]
    if not press_events:
        return {"press_possessions": 0}

    actions = Counter(_x(e, "press_break_action") for e in press_events)
    turnovers = [e for e in press_events if e.event_type == "turnover"]
    press_turnover_rate = round(len(turnovers) / len(press_events) * 100, 1)

    by_action = {}
    for action in actions:
        ae = [e for e in press_events if _x(e, "press_break_action") == action]
        atos = [e for e in ae if e.event_type == "turnover"]
        by_action[action] = {
            "count": len(ae),
            "turnovers": len(atos),
            "success_rate": round((len(ae) - len(atos)) / len(ae) * 100, 1) if ae else 0,
        }

    return {
        "press_possessions": len(press_events),
        "press_turnovers": len(turnovers),
        "press_turnover_rate": press_turnover_rate,
        "by_action": by_action,
        "primary_method": actions.most_common(1)[0][0] if actions else None,
    }


def _clutch_analysis(events) -> Dict[str, Any]:
    """Last 2 minutes of close-game tendencies (Q4/OT, margin within 5)."""
    clutch = [
        e for e in events
        if _x(e, "clutch_situation") is True
        or (
            (_x(e, "score_margin") or "") in ("Up 1-9", "Down 1-9", "Tied")
            and (_x(e, "quarter") or 0) >= 4
        )
    ]
    if not clutch:
        return {"clutch_possessions": 0}

    shots = [e for e in clutch if e.event_type == "shot"]
    makes = [e for e in shots if _is_made(e)]
    threes = [e for e in shots if _is_three(e)]
    turnovers = [e for e in clutch if e.event_type == "turnover"]
    inbounds = [e for e in clutch if _x(e, "play_action") in ("BLOB", "SLOB") or _x(e, "inbound_type")]
    transition = [e for e in clutch if e.side == "transition" or _x(e, "transition_type")]
    play_actions = Counter(_x(e, "play_action") for e in clutch if _x(e, "play_action"))

    return {
        "clutch_possessions": len(clutch),
        "fg_pct": round(len(makes) / len(shots) * 100, 1) if shots else 0,
        "three_point_attempts": len(threes),
        "turnovers": len(turnovers),
        "primary_play_actions": dict(play_actions.most_common(5)),
        "best_clutch_action": play_actions.most_common(1)[0][0] if play_actions else None,
        "transition_attempts": len(transition),
        "inbound_plays": len(inbounds),
    }


def _foul_drawing_analysis(events) -> Dict[str, Any]:
    """Which offensive actions draw the most fouls."""
    foul_events = [
        e for e in events
        if _x(e, "foul_drawn_action") is not None or e.event_type == "foul"
    ]
    if not foul_events:
        return {"total_fouls_drawn": 0}

    actions = Counter(_x(e, "foul_drawn_action") for e in foul_events if _x(e, "foul_drawn_action"))
    by_quarter = Counter(_x(e, "quarter") for e in foul_events if _x(e, "quarter"))
    offensive = [e for e in foul_events if (e.side or "") in ("offense", "transition")]
    defensive = [e for e in foul_events if (e.side or "") == "defense"]

    return {
        "total_fouls_drawn": len(foul_events),
        "by_action": dict(actions.most_common(8)),
        "most_effective_action": actions.most_common(1)[0][0] if actions else None,
        "by_quarter": {f"Q{k}": v for k, v in by_quarter.items()},
        "offensive_fouls": len(offensive),
        "defensive_fouls": len(defensive),
    }


def _transition_defense_analysis(events) -> Dict[str, Any]:
    """How this team defends fast breaks — FG% allowed, turnovers forced."""
    trans_def = [
        e for e in events
        if _x(e, "transition_type") is not None
        or e.event_type in ("block", "steal")
    ]
    if not trans_def:
        return {"transition_possessions_defended": 0}

    opp_shots = [e for e in trans_def if e.event_type == "shot"]
    opp_makes = [e for e in opp_shots if _is_made(e)]
    steals = [e for e in trans_def if e.event_type == "steal"]
    blocks = [e for e in trans_def if e.event_type == "block"]
    tos_forced = [e for e in trans_def if e.event_type == "turnover"]

    return {
        "transition_possessions_defended": len(trans_def),
        "fg_pct_allowed_in_transition": round(len(opp_makes) / len(opp_shots) * 100, 1) if opp_shots else 0,
        "shots_allowed": len(opp_shots),
        "steals": len(steals),
        "blocks": len(blocks),
        "turnovers_forced": len(tos_forced),
    }


def _shot_clock_analysis(shots) -> Dict[str, Any]:
    if not shots:
        return {"total": 0}

    by_range = defaultdict(list)
    for e in shots:
        scr = _x(e, "shot_clock_range")
        if scr:
            by_range[scr].append(e)

    range_detail = {}
    for scr, sp in sorted(by_range.items(), key=lambda x: -len(x[1])):
        makes = [e for e in sp if _is_made(e)]
        range_detail[scr] = {
            "attempts": len(sp),
            "fg_pct": round(len(makes) / len(sp) * 100, 1),
            "pct_of_shots": round(len(sp) / len(shots) * 100, 1),
        }

    late = by_range.get("Late (<7s)", [])
    late_makes = [e for e in late if _is_made(e)]

    return {
        "total_shots": len(shots),
        "by_range": range_detail,
        "late_clock_pct": round(len(late) / len(shots) * 100, 1) if shots else 0,
        "late_clock_fg_pct": round(len(late_makes) / len(late) * 100, 1) if late else 0,
    }


def _quarter_breakdown(events) -> Dict[str, Any]:
    by_quarter = defaultdict(list)
    for e in events:
        q = _x(e, "quarter")
        if q:
            by_quarter[q].append(e)

    detail = {}
    for q in sorted(by_quarter.keys()):
        qe = by_quarter[q]
        shots = [e for e in qe if e.event_type == "shot"]
        makes = [e for e in shots if _is_made(e)]
        threes = [e for e in shots if _is_three(e)]
        paint = [e for e in shots if _is_paint(e)]
        tos = [e for e in qe if e.event_type == "turnover"]
        detail[f"Q{q}"] = {
            "events": len(qe),
            "shot_attempts": len(shots),
            "fg_pct": round(len(makes) / len(shots) * 100, 1) if shots else 0,
            "three_attempts": len(threes),
            "paint_attempts": len(paint),
            "turnovers": len(tos),
        }

    return detail


def _game_script_analysis(events) -> Dict[str, Any]:
    by_margin = defaultdict(list)
    for e in events:
        margin = _x(e, "score_margin")
        if margin:
            by_margin[margin].append(e)

    if not by_margin:
        return {"total": 0}

    detail = {}
    for margin, me in sorted(by_margin.items(), key=lambda x: -len(x[1])):
        shots = [e for e in me if e.event_type == "shot"]
        makes = [e for e in shots if _is_made(e)]
        threes = [e for e in shots if _is_three(e)]
        tos = [e for e in me if e.event_type == "turnover"]
        detail[margin] = {
            "count": len(me),
            "shot_attempts": len(shots),
            "fg_pct": round(len(makes) / len(shots) * 100, 1) if shots else 0,
            "three_pt_rate": round(len(threes) / len(shots) * 100, 1) if shots else 0,
            "turnovers": len(tos),
        }

    return detail


def _defensive_scheme_analysis(events) -> Dict[str, Any]:
    if not events:
        return {"total": 0}

    schemes = Counter(_x(e, "defensive_scheme") for e in events if _x(e, "defensive_scheme"))
    total = sum(schemes.values())
    if not total:
        return {"total": 0}

    scheme_detail = {}
    for scheme, count in schemes.most_common(6):
        se = [e for e in events if _x(e, "defensive_scheme") == scheme]
        by_q = Counter(_x(e, "quarter") for e in se if _x(e, "quarter"))
        scheme_detail[scheme] = {
            "count": count,
            "pct": round(count / total * 100, 1),
            "quarters_used": dict(by_q.most_common(4)),
            # Effectiveness of THIS defense: is it working? (from defensive_result +
            # the opponent shots allowed while in it). This is what tells a coach the
            # 1-3-1 forces turnovers, or that they shoot well against man, etc.
            **_defense_effectiveness(se),
        }

    man_pct = round(schemes.get("Man", 0) / total * 100, 1)
    zone_count = sum(v for k, v in schemes.items() if "Zone" in k)
    press_count = sum(v for k, v in schemes.items() if "Press" in k or "Trap" in k)

    return {
        "total": total,
        "primary_scheme": schemes.most_common(1)[0][0],
        "man_pct": man_pct,
        "zone_pct": round(zone_count / total * 100, 1),
        "press_count": press_count,
        "by_scheme": scheme_detail,
        "overall_effectiveness": _defense_effectiveness(events),
    }


# Defensive-possession outcomes a coach tags (mirror of BB_DEF_RESULTS in the UI).
_DEF_STOP_RESULTS = {"Stop (forced miss)", "Defensive rebound", "Forced turnover"}
_DEF_SCORE_RESULTS = {"Basket allowed"}


def _defense_effectiveness(events) -> Dict[str, Any]:
    """How successful the defense was: from the coach-tagged defensive_result plus the
    opponent shots allowed. Returns empty-ish (Nones) until possessions are graded, so
    the report shows honest 'no data yet' rather than fake 0s."""
    graded = [r for r in (_x(e, "defensive_result") for e in events) if r]
    stops = sum(1 for r in graded if r in _DEF_STOP_RESULTS)
    tos = sum(1 for r in graded if r == "Forced turnover")
    scored = sum(1 for r in graded if r in _DEF_SCORE_RESULTS)
    shots = [e for e in events if e.event_type == "shot"]
    makes = sum(1 for e in shots if (getattr(e, "result", None) or "") == "made")
    threes = [e for e in shots if _x(e, "shot_type") == "3pt"]
    three_makes = sum(1 for e in threes if (getattr(e, "result", None) or "") == "made")
    n = len(graded)
    ns = len(shots)
    return {
        "possessions_graded": n,
        "success_rate": round(stops / n * 100, 1) if n else None,   # stops + forced TOs
        "turnovers_forced": tos,
        "turnover_rate": round(tos / n * 100, 1) if n else None,
        "baskets_allowed": scored,
        "shots_allowed": ns,
        "fg_pct_allowed": round(makes / ns * 100, 1) if ns else None,
        "threes_allowed": len(threes),
        "three_pct_allowed": round(three_makes / len(threes) * 100, 1) if threes else None,
    }


def _ball_screen_defense_analysis(events) -> Dict[str, Any]:
    hedge_plays = [e for e in events if _x(e, "hedge_style")]
    if not hedge_plays:
        return {"total": 0}

    by_hedge = Counter(_x(e, "hedge_style") for e in hedge_plays)
    help_styles = Counter(_x(e, "help_defense") for e in events if _x(e, "help_defense"))
    deny_styles = Counter(_x(e, "deny_style") for e in events if _x(e, "deny_style"))
    press_triggers = Counter(_x(e, "press_trigger") for e in events if _x(e, "press_trigger"))

    return {
        "total": len(hedge_plays),
        "primary_hedge": by_hedge.most_common(1)[0][0] if by_hedge else None,
        "hedge_distribution": dict(by_hedge.most_common(6)),
        "help_defense": dict(help_styles.most_common(4)),
        "deny_style": dict(deny_styles.most_common(3)),
        "press_triggers": dict(press_triggers.most_common(3)),
    }


def _turnover_analysis(turnovers) -> Dict[str, Any]:
    if not turnovers:
        return {"total": 0}

    by_type = Counter(
        _x(e, "play_action") or e.play_type
        for e in turnovers
        if (_x(e, "play_action") or e.play_type)
    )
    by_quarter = Counter(_x(e, "quarter") for e in turnovers if _x(e, "quarter"))

    return {
        "total": len(turnovers),
        "by_type": dict(by_type.most_common(8)),
        "by_quarter": {f"Q{k}": v for k, v in by_quarter.items()},
    }


# Turnover clustering (§12 Map 3). Single-camera film gives no court coordinates
# for turnovers, so we cluster by the real "how/where" signal the detector DOES
# read — transition vs the half-court action they were running — instead of
# fabricating positions on a court. The dominant cluster is the "force them here".
_TO_ACTION_LABELS = {
    "Pick and Roll": "Ball screens", "Pick and Pop": "Ball screens",
    "Isolation": "One-on-one", "Post Up": "The post",
    "Drive and Kick": "Drives to the paint", "DHO (Dribble Handoff)": "Handoffs",
    "Off-Ball Screen": "Off-ball screens", "Transition Layup": "Transition",
    "BLOB": "Inbounds", "SLOB": "Inbounds", "Backdoor Cut": "Cuts",
}
_TO_MIN_TOTAL = 5   # need a real sample before naming a "force them here"
_TO_MIN_TOP = 3     # and the top cluster must have real volume


def _turnover_cluster_label(e) -> str:
    """Map one turnover to a plain, actionable cluster from the fields that exist."""
    origin = (_x(e, "possession_origin") or "").lower()
    if origin == "transition" or _x(e, "transition_type"):
        return "Transition"
    pa = _x(e, "play_action") or e.play_type
    if pa:
        return _TO_ACTION_LABELS.get(pa, str(pa))
    if origin and origin != "unspecified":
        return origin.replace("_", " ").title()
    return "Half-court sets"


def _turnover_map(turnovers) -> Dict[str, Any]:
    if not turnovers:
        return {}
    clusters = Counter(_turnover_cluster_label(e) for e in turnovers)
    total = len(turnovers)
    zones = [{"zone": z, "count": c, "pct": round(c / total * 100, 1)}
             for z, c in clusters.most_common()]
    top = zones[0] if zones else None
    force_here = None
    if top and total >= _TO_MIN_TOTAL and top["count"] >= _TO_MIN_TOP:
        force_here = f"Force them into {top['zone'].lower()} — that's where they give it away."
    return {"total": total, "zones": zones,
            "top_cluster": top["zone"] if top else None, "force_here": force_here}


def _foul_analysis(fouls) -> Dict[str, Any]:
    if not fouls:
        return {"total": 0}

    offensive = [e for e in fouls if (e.side or "") in ("offense", "transition")]
    defensive = [e for e in fouls if (e.side or "") == "defense"]

    return {
        "total": len(fouls),
        "offensive_fouls": len(offensive),
        "defensive_fouls": len(defensive),
    }


def _rebound_analysis(rebounds) -> Dict[str, Any]:
    if not rebounds:
        return {"total": 0}

    offensive = [e for e in rebounds if (e.side or "") in ("offense", "transition")]
    defensive = [e for e in rebounds if (e.side or "") == "defense"]

    return {
        "total": len(rebounds),
        "offensive": len(offensive),
        "defensive": len(defensive),
        "offensive_pct": round(len(offensive) / len(rebounds) * 100, 1) if rebounds else 0,
    }
