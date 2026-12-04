"""
Athletic Dept fair-use notice (Jason, 2026-11-30): WARN ONLY, NEVER BLOCK.

The AD plan's fair-use cap is a heads-up, not a limit. We count the org's COMPLETED
analysis jobs (ai_detect, status "done", excluding dry-run previews and quick tests)
created over the trailing 365 days. At 60 and every game after, the analysis response
carries a non-blocking ``fair_use_warning`` and the app shows a notice: they are a heavy
user and can buy more credits anytime (link to the credit bundles).

There is no 402, no hard stop at 75 or anywhere else, and no contact-us step. Credits
remain the only hard limit (the existing 402 when the wallet is short). Other tiers
never get this warning. Everything here is fail-open: a counting error yields no
warning, never a failed request.
"""
import logging
from datetime import datetime, timedelta
from typing import Optional

from sqlalchemy import select, func, or_
from sqlalchemy.ext.asyncio import AsyncSession

from backend.models.job import Job

log = logging.getLogger(__name__)

FAIR_USE_TIER = "athletic_dept"
FAIR_USE_WARN_AT = 60          # warn at this many completed games and every one after
FAIR_USE_WINDOW_DAYS = 365     # trailing window
CREDIT_BUNDLES_URL = "/settings/billing#credit-bundles"
FAIR_USE_MESSAGE = (
    "You're a heavy user: {count} games analyzed in the last 12 months. "
    "You can buy more credits anytime."
)


def fair_use_warning(tier: Optional[str], completed_games: int) -> Optional[dict]:
    """Pure: the warning payload for this tier + trailing-365-day completed count, or
    None. Athletic Dept only; warns at FAIR_USE_WARN_AT and every game after. Never a
    block: callers attach it to a successful response."""
    if (tier or "").strip().lower() != FAIR_USE_TIER:
        return None
    if completed_games < FAIR_USE_WARN_AT:
        return None
    return {
        "level": "warning",
        "blocking": False,
        "games_last_365_days": completed_games,
        "threshold": FAIR_USE_WARN_AT,
        "message": FAIR_USE_MESSAGE.format(count=completed_games),
        "cta_label": "Buy credits",
        "cta_url": CREDIT_BUNDLES_URL,
    }


async def completed_games_last_365(db: AsyncSession, org_id, now: Optional[datetime] = None) -> int:
    """The org's completed analysis jobs created in the trailing 365 days. Dry-run
    previews and quick tests deliver no analysis, so they don't count."""
    since = (now or datetime.utcnow()) - timedelta(days=FAIR_USE_WINDOW_DAYS)
    dry = Job.payload["dry_run"].as_string()
    test = Job.payload["test"].as_string()
    res = await db.execute(
        select(func.count()).select_from(Job).where(
            Job.organization_id == org_id,
            Job.job_type == "ai_detect",
            Job.status == "done",
            Job.created_at >= since,
            or_(dry.is_(None), dry != "true"),
            or_(test.is_(None), test != "true"),
        )
    )
    return int(res.scalar_one() or 0)


async def fair_use_notice(db: AsyncSession, org) -> Optional[dict]:
    """The org's current fair-use warning, or None. Fail-open: never raises, so it can
    never turn a successful analysis request into an error."""
    try:
        if (getattr(org, "subscription_tier", None) or "").strip().lower() != FAIR_USE_TIER:
            return None  # skip the count entirely for non-AD orgs
        count = await completed_games_last_365(db, org.id)
        return fair_use_warning(org.subscription_tier, count)
    except Exception:  # noqa: BLE001 - warn-only path must never fail the request
        log.warning("fair-use count failed; no warning shown", exc_info=True)
        return None
