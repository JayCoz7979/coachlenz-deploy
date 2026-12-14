"""
Basketball Halftime Loop endpoint: the plan-vs-first-half comparison sheet that is
INCLUDED with a paid film breakdown (no extra credits, no new tier, no add-on charge).

Read-only by contract: it never triggers or substitutes a breakdown, never calls
credits.spend / writes AnalysisUsage, and never routes through auto-detect. It only reads
logged plays + the pregame plan and runs ONE cheap, metered phrasing call.

Gate: a $7 Live-Tracker coach always reaches this (live_tracker_org). The comparison
BUCKETS need Input A — the pregame plan from a paid breakdown — so until this game has a
breakdown the buckets are empty and an upsell line is returned; the live blocks (pace,
shot quality, special situations, late game) still render from the free logger.

Cost: metered per game into halftime_loop_runs. The one LLM call is cached per game (a
GET reuses the stored sheet unless ?refresh=true), so cost stays per-GAME, not per-view.
The $2/game tripwire is surfaced as an advisory; it never auto-gates (Jay's decision).
"""
import uuid
from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import select, func
from sqlalchemy.ext.asyncio import AsyncSession

from backend.models.base import get_db
from backend.models.user import User
from backend.models.organization import Organization
from backend.models.halftime_loop import HalftimeLoopRun
from backend.services.auth import get_current_user
from backend.routers.live_game import live_tracker_org, _load_session
from backend.services.halftime_loop import generate_halftime_loop

router = APIRouter(prefix="/live", tags=["halftime-loop"])

COST_TRIPWIRE_USD = 2.0  # surface (don't gate) if measured plan+loop avg exceeds this


async def _org_cost_advisory(db: AsyncSession, org_id) -> dict:
    """Average measured plan+loop cost per run for this org, and whether it trips $2."""
    avg = (await db.execute(
        select(func.avg(HalftimeLoopRun.total_cost_usd))
        .where(HalftimeLoopRun.organization_id == org_id)
    )).scalar()
    avg_f = round(float(avg), 4) if avg is not None else None
    return {
        "avg_per_game_usd": avg_f,
        "tripwire_usd": COST_TRIPWIRE_USD,
        "tripwire_exceeded": bool(avg_f is not None and avg_f > COST_TRIPWIRE_USD),
    }


@router.get("/{session_id}/halftime-loop")
async def halftime_loop(
    session_id: str,
    refresh: bool = False,
    user: User = Depends(get_current_user),
    org: Organization = Depends(live_tracker_org),
    db: AsyncSession = Depends(get_db),
):
    game = await _load_session(db, session_id, user.organization_id)
    if (game.sport or "").lower() != "basketball":
        raise HTTPException(status_code=422,
                            detail="The Halftime Loop is basketball-only for now.")

    # Cache: reuse the most recent stored sheet for this game unless asked to refresh, so
    # the one metered LLM call is spent per GAME, not per view. A gated (no-breakdown)
    # sheet is never cached — once the coach runs a breakdown the buckets must fill in.
    if not refresh:
        existing = (await db.execute(
            select(HalftimeLoopRun)
            .where(HalftimeLoopRun.game_id == game.id,
                   HalftimeLoopRun.organization_id == org.id)
            .order_by(HalftimeLoopRun.created_at.desc())
            .limit(1)
        )).scalar_one_or_none()
        if existing is not None and existing.sheet and not (existing.sheet or {}).get("gated"):
            return {"sheet": existing.sheet, "cached": True,
                    "cost": {"this_run_usd": float(existing.total_cost_usd),
                             **await _org_cost_advisory(db, org.id)}}

    sheet, meter, plan_report_id = await generate_halftime_loop(db, org, game)
    summary = meter.summary()

    # Persist cost telemetry (+ the sheet as the phase-2 persistence hook) only for a real
    # computed loop, not for a gated/empty sheet (which costs $0 and must stay re-checkable).
    if not sheet.get("gated"):
        db.add(HalftimeLoopRun(
            organization_id=org.id,
            game_id=game.id,
            plan_report_id=(uuid.UUID(plan_report_id) if plan_report_id else None),
            model_usage=summary,
            total_cost_usd=summary["total_usd"],
            call_count=summary["calls"],
            sheet=sheet,
        ))
        await db.commit()

    return {"sheet": sheet, "cached": False,
            "cost": {"this_run_usd": summary["total_usd"],
                     **await _org_cost_advisory(db, org.id)}}
