"""Phase 2 — Voice capture Tier 3: the online LLM fallback parse.

The ON-DEVICE constrained grammar (frontend/components/live/voiceGrammar.ts) is Tier 2
and handles the overwhelming majority of coach utterances with ZERO network and ZERO
cost. This module is Tier 3: a single cheap, metered LLM call that the client reaches
ONLY when (a) the grammar came back below its confidence bar AND (b) the device is
online. It exists to catch the long tail the local grammar missed, never to replace it.

Contract (mirrors services/halftime_loop.phrase_sheet):
  * Read-only. It interprets words into a structured play; it never logs, never spends a
    credit, never touches possession state. The caller logs the returned Action through
    the SAME POST /live/plays flow the tap screen uses.
  * Never raises. No API key, a bad response, or any error -> a clean no-match
    ({"action": null, "confidence": 0, "note": ...}) so the UI falls back to a manual
    tap. Logging is NEVER blocked on this call (cost-guardrail rule).
  * Metered. The one call is tracked into a UsageMeter so per-game voice cost can be
    surfaced next to the $2 halftime-loop tripwire.

The output shape is byte-for-byte the shape the local grammar produces (VoiceParse), so
the client feeds a Tier-3 result into the exact same confirmation chip.
"""
import re
import json
import logging
from typing import Any, Dict, List, Optional

logger = logging.getLogger(__name__)

# The Action union (possessionRows.ts) + VoiceExtra (voiceGrammar.ts), taught to the model
# so a Tier-3 parse lands in the same structured shape as the on-device grammar. block ->
# missed, steal -> turnover (no voice-only action kinds); credits/openness/spot/side ride
# in `extra`, never changing possession or points.
VOICE_PARSE_SYSTEM = """You convert ONE spoken basketball play-by-play utterance from a coach into a single structured play. Output ONLY a JSON object, no prose, no code fence.

Shape:
{
  "action": <one of the forms below, or null if the utterance names no play>,
  "confidence": <0..1>,
  "extra": { ...optional metadata... },
  "note": <short string only when action is null or you are unsure>
}

action is EXACTLY one of:
  {"kind":"tip","possession":"us"|"them"}        // who controls the opening/OT tip
  {"kind":"held"}                                  // jump ball / held ball / tie-up
  {"kind":"made","pts":2|3}                        // made field goal
  {"kind":"missed"}                                // missed FG, blocked shot, or air ball
  {"kind":"turnover"}                              // any turnover, including a steal against us
  {"kind":"reb","off":true|false}                  // rebound (true=offensive)
  {"kind":"foul","foulType":"common"|"shooting"|"intentional"|"player_control"|"technical","on":"us"|"them"(optional),"shotValue":2|3(optional),"madeBasket":true(optional, for and-1),"player":"<jersey>"(optional, the committing player)}
  {"kind":"ft","made":true|false}                  // one free throw
  {"kind":"endPeriod"}                             // end of quarter/half/period

Rules:
- A blocked shot is {"kind":"missed"} (put the blocker in extra.block_jersey).
- A steal is {"kind":"turnover"} with extra.turnover_type="steal" (put the stealer in extra.steal_jersey).
- "and one" is a shooting foul: foulType="shooting", madeBasket=true, shotValue 2 (or 3 if a three).
- An offensive foul / charge is foulType="player_control".
- NEVER invent a jersey number that was not spoken.

extra (all optional, include ONLY what was clearly spoken):
  "jersey": "<roster number of the shooter / ball handler / rebounder>"
  "assist_jersey","steal_jersey","block_jersey": "<defender/passer number>"
  "shot_contested": "open"|"contested"|"heavily_contested"
  "spot": "left_wing"|"right_wing"|"top"|"left_corner"|"right_corner"|"left_elbow"|"right_elbow"|"nail"|"paint"|"free_throw_line"|"left_block"|"right_block"
  "inbound_side": "left"|"right"|"baseline"    // ONLY if the utterance is about an inbound/BLOB/SLOB
  "fast_break": true
  "turnover_type": "bad_pass"|"travel"|"double_dribble"|"out_of_bounds"|"shot_clock"|"five_second"|"three_seconds"|"offensive_foul"|"lost_ball"|"steal"|"other"
  "def_set": the opponent's defensive set if the coach named it, EXACTLY one of: "Man"|"2-3 Zone"|"3-2 Zone"|"1-3-1"|"2-1-2"|"1-2-2"|"Box-and-One"|"Triangle-and-Two"|"Full-Court Press"|"Half-Court Press"|"Zone"
  "off_set": the coach's offensive set name if called (e.g. "Motion", "Horns", "Flex", or a team's own set name), as a short string

A play can also carry a set call ("man to man, we ran Horns, made two"): include def_set/off_set in extra alongside the action. If the utterance is ONLY a set call with no play ("they're in a 2-3", "ran Horns"), return action=null with def_set/off_set in extra and confidence about 0.85. If it names no basketball play and no set, return action=null, confidence=0, and a short note."""

_ACTION_KINDS = {"tip", "held", "made", "missed", "turnover", "reb", "foul", "ft", "endPeriod"}
_SPOTS = {
    "left_wing", "right_wing", "top", "left_corner", "right_corner", "left_elbow",
    "right_elbow", "nail", "paint", "free_throw_line", "left_block", "right_block",
}
_TO_TYPES = {
    "bad_pass", "travel", "double_dribble", "out_of_bounds", "shot_clock",
    "five_second", "three_seconds", "offensive_foul", "lost_ball", "steal", "other",
}
_CONTESTED = {"open", "contested", "heavily_contested"}
_SIDES = {"left", "right", "baseline"}
# Defensive sets land in the existing defensive_set field; constrain to known labels so the
# model can't write free text into it. Offensive sets (off_set) are team-named, so they are
# sanitized as a short free string rather than whitelisted.
_DEF_SETS = {
    "Man", "2-3 Zone", "3-2 Zone", "1-3-1", "2-1-2", "1-2-2",
    "Box-and-One", "Triangle-and-Two", "Full-Court Press", "Half-Court Press", "Zone",
}


def _no_match(note: str) -> Dict[str, Any]:
    return {"action": None, "confidence": 0.0, "extra": {}, "note": note}


def _clean_jersey(v: Any) -> Optional[str]:
    """A spoken jersey is 0-99. Reject anything that isn't, so the model can't inject junk."""
    if v is None:
        return None
    s = re.sub(r"\D", "", str(v))
    if s == "" or len(s) > 2:
        return None
    return str(int(s))


def _sanitize_action(a: Any) -> Optional[Dict[str, Any]]:
    """Keep only well-formed Actions; drop anything the model hallucinated out of shape."""
    if not isinstance(a, dict):
        return None
    kind = a.get("kind")
    if kind not in _ACTION_KINDS:
        return None
    if kind == "tip":
        return {"kind": "tip", "possession": "them" if a.get("possession") == "them" else "us"}
    if kind == "held":
        return {"kind": "held"}
    if kind == "made":
        return {"kind": "made", "pts": 3 if a.get("pts") == 3 else 2}
    if kind == "missed":
        return {"kind": "missed"}
    if kind == "turnover":
        return {"kind": "turnover"}
    if kind == "reb":
        return {"kind": "reb", "off": bool(a.get("off"))}
    if kind == "ft":
        return {"kind": "ft", "made": bool(a.get("made"))}
    if kind == "endPeriod":
        return {"kind": "endPeriod"}
    if kind == "foul":
        ft = a.get("foulType")
        out: Dict[str, Any] = {
            "kind": "foul",
            "foulType": ft if ft in {"common", "shooting", "intentional", "player_control", "technical"} else "common",
        }
        if a.get("on") in {"us", "them"}:
            out["on"] = a["on"]
        if a.get("shotValue") in (2, 3):
            out["shotValue"] = a["shotValue"]
        if a.get("madeBasket") is True:
            out["madeBasket"] = True
        player = _clean_jersey(a.get("player"))
        if player is not None:
            out["player"] = player
        return out
    return None


def _sanitize_extra(e: Any) -> Dict[str, Any]:
    if not isinstance(e, dict):
        return {}
    out: Dict[str, Any] = {}
    for key in ("jersey", "assist_jersey", "steal_jersey", "block_jersey"):
        j = _clean_jersey(e.get(key))
        if j is not None:
            out[key] = j
    if e.get("shot_contested") in _CONTESTED:
        out["shot_contested"] = e["shot_contested"]
    # The grammar's VoiceExtra field is `spot`; Tier-3 matches that shape so the client's
    # confirmation chip and voiceRowFor read it the same way (persisted as shot_spot there).
    if e.get("spot") in _SPOTS:
        out["spot"] = e["spot"]
    if e.get("inbound_side") in _SIDES:
        out["inbound_side"] = e["inbound_side"]
    if e.get("fast_break") is True:
        out["fast_break"] = True
    if e.get("turnover_type") in _TO_TYPES:
        out["turnover_type"] = e["turnover_type"]
    if e.get("def_set") in _DEF_SETS:
        out["def_set"] = e["def_set"]
    off = e.get("off_set")
    if isinstance(off, str):
        off = re.sub(r"[^A-Za-z0-9 \-]", "", off).strip()[:24]
        if off:
            out["off_set"] = off
    return out


async def parse_voice_llm(
    transcript: str,
    roster: Optional[List[str]],
    meter,
    off_sets: Optional[List[str]] = None,
) -> Dict[str, Any]:
    """Interpret one utterance with a single metered LLM call. Never raises; returns a
    VoiceParse-shaped dict ({action, confidence, extra, note}). On no key / any error /
    unusable response, returns a clean no-match so the UI falls back to a manual tap."""
    text = (transcript or "").strip()
    if not text:
        return _no_match("Nothing was heard.")

    from backend.config import settings
    if not settings.ANTHROPIC_API_KEY:
        return _no_match("Offline — tap the play.")

    try:
        from backend.services.report_writer import client, MODEL, _first_text
        user = {"utterance": text}
        if roster:
            # Only clean 0-99 numbers, so a bad roster can't balloon the prompt.
            nums = [n for n in (_clean_jersey(r) for r in roster) if n is not None]
            if nums:
                user["our_roster_numbers"] = nums[:30]
        if off_sets:
            # The team's own offensive set names, so off_set can resolve to one the coach added.
            names = []
            for s in off_sets:
                if isinstance(s, str):
                    s = re.sub(r"[^A-Za-z0-9 \-]", "", s).strip()[:24]
                    if s:
                        names.append(s)
            if names:
                user["team_offensive_sets"] = names[:20]
        msg = await client.messages.create(
            model=MODEL,
            max_tokens=400,
            system=VOICE_PARSE_SYSTEM,
            messages=[{"role": "user", "content": json.dumps(user, default=str)}],
        )
        meter.track(MODEL, getattr(msg, "usage", None))
        raw = (_first_text(msg) or "").strip()
        if "```" in raw:
            raw = re.sub(r"```(?:json)?", "", raw).strip()
        if "{" in raw and "}" in raw:
            raw = raw[raw.index("{"): raw.rindex("}") + 1]
        parsed = json.loads(raw)
        if not isinstance(parsed, dict):
            return _no_match("Could not understand — tap the play.")
        action = _sanitize_action(parsed.get("action"))
        extra = _sanitize_extra(parsed.get("extra"))
        try:
            conf = float(parsed.get("confidence"))
        except (TypeError, ValueError):
            conf = 0.0
        conf = max(0.0, min(1.0, conf))
        if action is None:
            return {"action": None, "confidence": 0.0, "extra": extra,
                    "note": str(parsed.get("note") or "Could not understand — tap the play.")}
        # A Tier-3 parse is advisory: cap confidence below auto-confirm so a voice play that
        # only the LLM could read ALWAYS shows the confirmation chip for a human glance.
        return {"action": action, "confidence": min(conf, 0.75), "extra": extra,
                **({"note": str(parsed["note"])} if parsed.get("note") else {})}
    except Exception as exc:  # noqa: BLE001 — never block logging on a parse failure
        logger.warning("[voice_parse] Tier-3 parse failed (%s); falling back to manual tap", exc)
        return _no_match("Could not understand — tap the play.")
