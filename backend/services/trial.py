from datetime import datetime, timedelta
from sqlalchemy import update
from backend.models.organization import Organization
from backend.utils.timeutils import to_naive_utc

TRIAL_LOCKED_FEATURES = {"advanced_tendencies", "multi_game_reports", "film_packages", "coach_tenure"}
TRIAL_GAME_LIMIT = 1
TRIAL_DAYS = 14

def is_trial_active(org: Organization) -> bool:
    if not org.is_trial:
        return False
    if org.trial_ends_at and datetime.utcnow() > to_naive_utc(org.trial_ends_at):
        return False
    return True

def can_upload_game(org: Organization) -> bool:
    if not is_trial_active(org):
        return True
    return org.trial_games_used < TRIAL_GAME_LIMIT


async def reserve_trial_game_slot(db, org: Organization) -> bool:
    """Atomically claim a trial game slot. Returns True if the caller may proceed,
    False if the trial limit is already spent.

    `can_upload_game` above is only a friendly pre-check: it reads a snapshot of
    `trial_games_used`, so N concurrent uploads all see the same value and all
    pass the `< LIMIT` gate — then each does a separate `+1`, blowing past the
    cap (multiple full detection runs on a 1-film trial). This gate is the
    authoritative one: a single conditional UPDATE takes a row lock and only
    increments while still under the limit, so the database serializes concurrent
    callers and at most LIMIT reservations can ever succeed. Call inside the same
    transaction that creates the game so a later failure rolls the reservation
    back with it. Paid/expired orgs are unaffected (no per-game trial cap)."""
    if not is_trial_active(org):
        return True
    res = await db.execute(
        update(Organization)
        .where(Organization.id == org.id,
               Organization.trial_games_used < TRIAL_GAME_LIMIT)
        .values(trial_games_used=Organization.trial_games_used + 1)
    )
    return (res.rowcount or 0) > 0

def is_feature_locked(org: Organization, feature: str) -> bool:
    if not is_trial_active(org):
        return False
    return feature in TRIAL_LOCKED_FEATURES


# Subscription statuses that count as a paying customer.
PAID_SUB_STATUSES = {"active", "trialing", "past_due"}


def plan_for(org: Organization) -> str:
    """The org's current plan, for UI and messaging.

      'paid'  a paying subscription: the full product, including AI film analysis.
      'trial' inside the 14-day trial window.
      'free'  the permanent FREE tier. The Live Game Logger is a separate $7 one-time unlock
              (see services/live_tracker.py); AI film analysis (upload + detect) is
              the paid upgrade.

    An expired, never-paid org lands in 'free', not locked out of the app. The Live
    Game Logger is gated separately by the $7 one-time Live Tracker entitlement
    (see routers/live_game.py), not by this plan; past games and reports stay
    viewable."""
    if (org.stripe_subscription_status or "") in PAID_SUB_STATUSES:
        return "paid"
    if is_trial_active(org):
        return "trial"
    return "free"

def get_trial_days_remaining(org: Organization) -> int:
    if not org.trial_ends_at:
        return 0
    delta = to_naive_utc(org.trial_ends_at) - datetime.utcnow()
    return max(0, delta.days)


async def refund_failed_import_slot(db, game_id) -> bool:
    """Give back the trial slot a URL import reserved when the import failed
    before any film was stored.

    POST /ingest/url reserves the slot and inserts the game before the worker
    fetches the film, because the worker needs a row to report into. If that
    fetch fails (a login-gated Hudl film, an expired link, a dead host), the
    coach is left with an empty `error` game and, without this, a spent trial.

    Only refunds a game that is still marked `is_trial_game`, has no stored
    film (`r2_key IS NULL`), and has no plays. The same statement clears
    `is_trial_game`, so the refund happens once: a retry of this call, or a
    later DELETE /games/{id} (which refunds trial games with no plays), cannot
    hand back a second slot. Does not commit; the caller owns the transaction.
    Returns True if a slot was refunded.
    """
    from sqlalchemy import select, func
    from backend.models.game import Game
    from backend.models.event import Event

    plays = await db.scalar(
        select(func.count()).select_from(Event).where(Event.game_id == game_id)
    )
    if plays:
        return False
    claimed = await db.execute(
        update(Game)
        .where(Game.id == game_id, Game.is_trial_game.is_(True), Game.r2_key.is_(None))
        .values(is_trial_game=False)
        .returning(Game.organization_id)
    )
    org_id = claimed.scalar_one_or_none()
    if org_id is None:
        return False
    await db.execute(
        update(Organization)
        .where(Organization.id == org_id, Organization.trial_games_used > 0)
        .values(trial_games_used=Organization.trial_games_used - 1)
    )
    return True
