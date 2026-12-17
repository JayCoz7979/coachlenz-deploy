"""Phase 2 — Voice capture: the Tier-3 parse endpoint + per-game voice cost meter.

Two routes, both on the /live prefix and both behind the $7 Live-Tracker gate
(live_tracker_org), mirroring halftime_loop.py:

    POST /live/session/{id}/voice-parse   one metered LLM parse of a spoken utterance
    GET  /live/{id}/voice-cost            this game's voice cost, next to the $2 tripwire

Contract:
  * voice-parse is READ-ONLY and never logs a play — it only interprets words into the
    same structured shape the on-device grammar produces. The client logs the returned
    Action through POST /live/plays, attaching the voice metadata to that play row.
  * Logging is NEVER gated on cost. voice-cost is advisory only: it surfaces this game's
    voice spend and flags a game over $1 of voice cost, sitting beside the halftime
    loop's $2/game tripwire. It changes nothing.
  * No new table / migration: per-game voice cost is summed from the voice metadata that
    rides on each voice-logged play row (voice_logged / voice_stt_seconds /
    voice_parse_usd / voice_parse_tokens), so it is server-authoritative on read.
"""
from typing import Optional, List

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.models.base import get_db
from backend.models.user import User
from backend.models.organization import Organization
from backend.models.event import Event
from backend.services.auth import get_current_user
from backend.services.llm_metering import UsageMeter
from backend.services.voice_parse import parse_voice_llm
from backend.routers.live_game import live_tracker_org, _load_session
from backend.routers.halftime_loop import COST_TRIPWIRE_USD

router = APIRouter(prefix="/live", tags=["live-voice"])

# Flag (don't gate) a game whose voice cost clears this. Sits one tier under the halftime
# loop's $2/game advisory so a runaway voice bill shows up well before the loop tripwire.
VOICE_FLAG_USD = 1.0


class VoiceParseBody(BaseModel):
    transcript: str
    roster: Optional[List[str]] = None       # our roster numbers, to steer jersey reads
    off_sets: Optional[List[str]] = None      # this team's coach-named offensive sets, for the grammar
    stt_seconds: Optional[float] = None       # client STT duration, echoed back for metering


async def _assert_basketball(game) -> None:
    if (game.sport or "").lower() != "basketball":
        raise HTTPException(status_code=422, detail="Voice capture is basketball-only for now.")


@router.post("/session/{session_id}/voice-parse")
async def voice_parse(
    session_id: str,
    body: VoiceParseBody,
    user: User = Depends(get_current_user),
    org: Organization = Depends(live_tracker_org),
    db: AsyncSession = Depends(get_db),
):
    """Tier-3 online parse of ONE spoken utterance. The client calls this only when the
    on-device grammar was low-confidence AND the device is online. Returns a
    VoiceParse-shaped result ({action, confidence, extra, note}) plus the measured cost so
    the client can attach it to the play it logs. Never logs a play and never raises on a
    model failure — it degrades to a no-match so the coach taps instead."""
    game = await _load_session(db, session_id, user.organization_id)
    await _assert_basketball(game)

    meter = UsageMeter()
    result = await parse_voice_llm(body.transcript, body.roster, meter, off_sets=body.off_sets)
    summary = meter.summary()
    return {
        **result,
        "cost": {
            "this_parse_usd": summary["total_usd"],
            "parse_tokens": sum(
                (m.get("in", 0) + m.get("out", 0) + m.get("cache_w", 0) + m.get("cache_r", 0))
                for m in summary["models"].values()
            ),
            "stt_seconds": float(body.stt_seconds) if body.stt_seconds else 0.0,
        },
    }


def _voice_cost_from_plays(rows: List[Event]) -> dict:
    """Sum the voice metadata that rides on each voice-logged play row for one game."""
    voice_plays = 0
    stt_seconds = 0.0
    parse_tokens = 0
    parse_usd = 0.0
    for e in rows:
        extra = e.extra_data or {}
        if not extra.get("voice_logged"):
            continue
        voice_plays += 1
        try:
            stt_seconds += float(extra.get("voice_stt_seconds") or 0)
        except (TypeError, ValueError):
            pass
        try:
            parse_tokens += int(extra.get("voice_parse_tokens") or 0)
        except (TypeError, ValueError):
            pass
        try:
            parse_usd += float(extra.get("voice_parse_usd") or 0)
        except (TypeError, ValueError):
            pass
    parse_usd = round(parse_usd, 4)
    return {
        "voice_plays": voice_plays,
        "stt_seconds": round(stt_seconds, 1),
        "parse_tokens": parse_tokens,
        "parse_usd": parse_usd,
        "flag_usd": VOICE_FLAG_USD,
        "flagged": bool(parse_usd > VOICE_FLAG_USD),
        # The halftime-loop $2/game advisory this chip sits beside, for one combined view.
        "halftime_tripwire_usd": COST_TRIPWIRE_USD,
    }


@router.get("/{session_id}/voice-cost")
async def voice_cost(
    session_id: str,
    user: User = Depends(get_current_user),
    org: Organization = Depends(live_tracker_org),
    db: AsyncSession = Depends(get_db),
):
    """This game's voice cost: plays logged by voice, STT seconds, parse tokens, parse
    USD, and whether it clears the $1 advisory flag. Read-only; surfaced next to the
    halftime loop's $2/game tripwire. Never gates logging."""
    game = await _load_session(db, session_id, user.organization_id)
    rows = (await db.execute(
        select(Event).where(
            Event.game_id == game.id,
            Event.organization_id == org.id,
            Event.event_type == "play",
        )
    )).scalars().all()
    return {"session_id": str(game.id), **_voice_cost_from_plays(rows)}
