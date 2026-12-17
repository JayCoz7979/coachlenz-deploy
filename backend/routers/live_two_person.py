"""
Phase 2 — Two-person confirmation mode (basketball + any live sport).

A second device joins the SAME live game as the primary and takes one of two roles:

  * CONFIRM        — sees each play the primary logs and taps Confirm or Flag.
  * SPLIT (side)   — owns one side (offense or defense) and logs only its plays,
                     while the primary owns the other. Both feed the one
                     server-authoritative, timestamp-ordered play log.

This router adds ONLY the join + confirm plumbing. The shared play log, idempotent
client_uid sync (POST /live/plays), possession replay (poss_event), and the halftime
sheet / reports are unchanged and already read from the merged log. Join metadata lives
on the game_meta event's extra_data, so there is NO migration: the code rides on the
JSONB that already persists per game.

Endpoints (prefix /live):
    POST /live/{session_id}/join-code   primary: create/return the short join code
    POST /live/join                     joiner: resolve a code + role -> session
    POST /live/play/{event_id}/confirm  confirmer: set confirmed / flagged / unconfirmed

Every write is behind the same $7 Live Tracker gate and org scoping as live_game.py;
a second device is another user in the SAME org, so org isolation is preserved.
"""
import secrets
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm.attributes import flag_modified

from backend.models.base import get_db
from backend.models.user import User
from backend.models.organization import Organization
from backend.models.game import Game
from backend.services.auth import get_current_user
from backend.routers.live_game import (
    live_tracker_org, _load_session, _meta_event, _load_play, _event_to_play,
)

router = APIRouter(prefix="/live", tags=["live-two-person"])

# Roles a second device may take when it joins.
ROLES = {"confirm", "split_offense", "split_defense"}
# Per-play confirmation states. Absent extra_data.confirm_status == "unconfirmed".
CONFIRM_STATUSES = {"unconfirmed", "confirmed", "flagged"}

# Short join codes a coach reads aloud / shows on the primary. No 0/O/1/I/L so it is
# unambiguous at arm's length on a phone screen.
_CODE_ALPHABET = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"
CODE_LEN = 6


def _gen_code() -> str:
    return "".join(secrets.choice(_CODE_ALPHABET) for _ in range(CODE_LEN))


# ── models ───────────────────────────────────────────────────────────────────
class JoinBody(BaseModel):
    code: str
    role: str


class ConfirmBody(BaseModel):
    status: str
    note: Optional[str] = None


def _actor(user: User) -> str:
    return getattr(user, "name", None) or getattr(user, "email", None) or str(getattr(user, "id", "")) or "coach"


# ── endpoints ────────────────────────────────────────────────────────────────
@router.post("/{session_id}/join-code")
async def ensure_join_code(
    session_id: str,
    user: User = Depends(get_current_user),
    _org: Organization = Depends(live_tracker_org),
    db: AsyncSession = Depends(get_db),
):
    """Primary device: return this live game's join code, creating one on first call.

    Idempotent — the code is stored on the game_meta event, so a reload or a second
    tap returns the same code for the life of the session.
    """
    game = await _load_session(db, session_id, user.organization_id)
    meta = await _meta_event(db, game.id, user.organization_id)
    if not meta:
        raise HTTPException(status_code=404, detail="Live game session not found")
    data = dict(meta.extra_data or {})
    code = data.get("join_code")
    if not code:
        code = _gen_code()
        data["join_code"] = code
        meta.extra_data = data
        flag_modified(meta, "extra_data")
        await db.commit()
    return {"session_id": str(game.id), "join_code": code}


@router.post("/join")
async def join_session(
    body: JoinBody,
    user: User = Depends(get_current_user),
    _org: Organization = Depends(live_tracker_org),
    db: AsyncSession = Depends(get_db),
):
    """Joiner device: resolve a join code + chosen role to a live session.

    Scans this org's live games for the matching code in Python (a handful of rows;
    dialect-safe across SQLite and Postgres — no JSONB operator). A wrong or stale
    code is a plain 404 so the joiner is told to re-check the primary's screen.
    """
    role = (body.role or "").strip().lower()
    if role not in ROLES:
        raise HTTPException(
            status_code=422,
            detail="Pick a role: confirm, split_offense, or split_defense.",
        )
    code = (body.code or "").strip().upper()
    if not code:
        raise HTTPException(status_code=422, detail="Enter the join code shown on the first device.")

    result = await db.execute(
        select(Game).where(
            Game.organization_id == user.organization_id,
            Game.status == "live",
        )
    )
    for game in result.scalars().all():
        meta = await _meta_event(db, game.id, user.organization_id)
        data = (meta.extra_data if meta else {}) or {}
        if str(data.get("join_code") or "").strip().upper() == code:
            return {
                "session_id": str(game.id),
                "sport": game.sport,
                "opponent": getattr(game, "opponent", None),
                "role": role,
                "team_name": data.get("team_name") or "Us",
            }
    raise HTTPException(
        status_code=404,
        detail="That code didn't match a live game. Check the code on the first device.",
    )


@router.post("/play/{event_id}/confirm")
async def confirm_play(
    event_id: str,
    body: ConfirmBody,
    user: User = Depends(get_current_user),
    _org: Organization = Depends(live_tracker_org),
    db: AsyncSession = Depends(get_db),
):
    """Confirmer device: mark a logged play confirmed / flagged / unconfirmed.

    Confirmation NEVER edits the play itself (no points, no possession) — it only
    annotates extra_data, so the possession engine and the halftime sheet are
    untouched. Flagging records an optional reason both devices can read; the
    primary corrects a flagged play through the existing PATCH/DELETE edit path.
    Setting 'unconfirmed' clears the annotation (an undo of a confirm/flag).
    """
    status = (body.status or "").strip().lower()
    if status not in CONFIRM_STATUSES:
        raise HTTPException(
            status_code=422,
            detail="status must be one of: confirmed, flagged, unconfirmed.",
        )
    ev = await _load_play(db, event_id, user.organization_id)
    data = dict(ev.extra_data or {})
    if status == "unconfirmed":
        data.pop("confirm_status", None)
        data.pop("confirm_note", None)
        data.pop("confirmed_by", None)
    else:
        data["confirm_status"] = status
        data["confirmed_by"] = _actor(user)
        if status == "flagged":
            note = (body.note or "").strip()
            if note:
                data["confirm_note"] = note
            else:
                data.pop("confirm_note", None)
        else:  # confirmed clears any prior flag note
            data.pop("confirm_note", None)
    ev.extra_data = data
    flag_modified(ev, "extra_data")
    await db.commit()
    await db.refresh(ev)
    return {"event_id": str(ev.id), "play": _event_to_play(ev)}
