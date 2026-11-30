"""
Analysis credits (LOCKED pricing model).

Two credit buckets (rollover rules approved by Jason 2026-11-29):
  included   the plan's monthly credits (Coach 30, AD 120 shared pool). RESET to the
             plan amount each billing cycle: unused credits do NOT roll over, and they
             are dropped on cancellation.
  purchased  credits bought in bundles. They ROLL OVER: a cycle reset never touches
             them, they do not expire, and they are kept if the org cancels.
Standard analyses draw `included` first, then `purchased`. DEEP analysis (deep /
deep+grade) NEVER draws plan credits: it is paid from `purchased` only and is refused
with 402 "Deep analysis is paid with credit bundles." when purchased credits are short
(approved terms; see split_spend(purchased_only=True) and charge_analysis()). The free
Live Game Logger never uses credits.

Subscriptions are cheap access, not credits:
  Coach  $29.99/mo ($299/yr)  one head coach + assistants, own credit wallet,
                              30 included credits per month.
  AD     $99.99/mo ($999/yr)  all sports, unlimited seats, 120 included credits per
                              month in a shared school pool with AD-set per-sport /
                              per-coach caps. Fair-use cap of 60 to 75 games per
                              year: a WARNING ONLY, never a block (Jason,
                              2026-11-30). At 60+ completed games in the trailing
                              365 days the response carries a notice; see
                              services/fair_use.py. Credits are the only hard limit.
  Annual prices approved by Jason 2026-11-29. Annual subscribers get the same included
  credits granted and reset EVERY MONTH (Coach 30, AD 120), not a yearly pool (Jason,
  2026-11-29). The annual reset runs on the UTC CALENDAR MONTH (cron on the 1st,
  00:05 UTC), NOT on the subscriber's billing anniversary. See allotment_cycle() and
  annual_reset_due().
  Deep analysis is paid with credit bundles.

A deep film analysis spends a fixed number of credits by type (below), drawn from the
org's wallet, and is refunded if the run fails.

Margin: a 50% gross floor (Jay, 2026-11-11, down from 65% to price more accessibly
while launching; raise it back as the base grows and compute keeps getting cheaper).
Validate against the CHEAPEST credit price ($0.70 at the Department bundle) versus real
compute cost, if it holds at $0.70 it holds everywhere. max_cogs_at_floor() gives the
ceiling per analysis size.
"""
import math
from typing import Optional, Tuple

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

# ── Subscription tiers (access only; credits are separate). Prices are reference for
#    the UI; the actual charge is the Stripe price, which must be set to match. ──
SUBSCRIPTION_TIERS = {
    "coach": {"label": "Coach", "monthly_cents": 2999, "annual_cents": 29900},
    "athletic_dept": {"label": "Athletic Dept", "monthly_cents": 9999, "annual_cents": 99900},
}

# ── Credits per analysis (LOCKED). deep+grade basketball (60) is PROVISIONAL, pending
#    a validation run, treat as TBD, not final. ──
STANDARD_CREDITS = {"football": 29, "basketball": 27, "flag": 22}
DEEP_GRADE_CREDITS = {"football": 55, "basketball": 60}   # basketball TBD (provisional)
# Minimum credits for any real run (guards the fixed per-run overhead on a tiny
# segment). This is NOT a "re-analysis discount": re-running detection costs the full
# price below, because a re-run re-executes the whole vision pipeline at full compute.
# The only cheap path is regenerating the REPORT from stored events, and that is free.
MIN_RUN_CREDITS = 9
_DEFAULT_STANDARD = 29    # safe fallback for an unlisted sport (highest standard)
_DEFAULT_DEEP = 55


def credits_for(sport: Optional[str], deep: bool, is_rerun: bool = False) -> int:
    """Credit cost of one analysis, by sport and whether it is the deep+grade path.
    Unknown sports fall back to the football cost.

    ``is_rerun`` does NOT change the price. A re-run re-executes the full detection
    pipeline, so it costs exactly as much as a fresh run of the same type, never a flat
    discount (that mismatch would sell a full-compute run below cost). The flag is kept
    only so callers can require confirmation and staff notification before a second full
    charge on already-analyzed film. Regenerating the REPORT from stored events is a
    separate, free action (no re-detection)."""
    s = (sport or "football").strip().lower()
    if deep:
        return DEEP_GRADE_CREDITS.get(s, _DEFAULT_DEEP)
    return STANDARD_CREDITS.get(s, _DEFAULT_STANDARD)


# A segment run is charged at least this much (guards the fixed per-run overhead on a
# tiny slice), never less than the minimum real-run cost.
SEGMENT_MIN_CREDITS = MIN_RUN_CREDITS


def segment_credits(sport: Optional[str], deep: bool,
                    full_seconds: Optional[float], segment_seconds: Optional[float]) -> int:
    """Discounted credit cost for analyzing only a segment (e.g. one quarter).

    Charge the full-run cost scaled by the fraction of the film analyzed. This is
    margin-NEUTRAL: compute cost and revenue both scale with the slice, so the 50%
    floor holds exactly as it does on a full run. Falls back to the full cost when the
    film length is unknown, and never charges more than a full run or less than the
    segment floor."""
    base = credits_for(sport, deep, is_rerun=False)
    if not full_seconds or full_seconds <= 0 or not segment_seconds or segment_seconds <= 0:
        return base
    frac = min(1.0, float(segment_seconds) / float(full_seconds))
    charged = math.ceil(base * frac)
    return max(SEGMENT_MIN_CREDITS, min(base, charged))


# ── Credit bundles (one-time purchases): id -> (credits, price_cents). ──
BUNDLES = {
    "starter":    (30, 2900),
    "sideline":   (100, 8900),
    "season":     (250, 19900),
    "program":    (500, 36900),
    "department": (1000, 69900),
}

# ── Margin floor: validate the cheapest credit ($0.70, Department) vs real COGS. ──
# MARGIN_FLOOR is the pass line (acceptable gross margin); MARGIN_FAIL is the hard
# loss-risk line. Between them is the "watch" (thin) band. Lowered 0.65 -> 0.50 on
# 2026-11-11 (Jay) to price more accessibly at launch; nudge back up as scale grows.
MARGIN_FLOOR = 0.50
MARGIN_FAIL = 0.40
FLOOR_CREDIT_PRICE = 0.70   # Department bundle per-credit price (the worst case)

# Welcome credits granted on signup. 0 by design (credits are purchased); the free
# Live Game Logger is the no-cost way to experience the product. Config knob.
WELCOME_CREDITS = 0

# ── Monthly INCLUDED allotment (F1, value-lock 2026-09-23). The subscription grants
#    this many credits into the `included` bucket, RESET (not accumulated) every
#    billing cycle, so the base fee always delivers credits without a separate bundle.
#    `split_spend` already draws `included` before `purchased`, so no spend/refund
#    change is needed.
#
#    Numbers (approved pricing change, 2026-11-29; supersedes the 2026-09-23 Coach 9 /
#    AD 29 allotment): Coach $29.99/mo includes 30 credits, enough for one full
#    standard analysis per cycle (flag 22 / basketball 27 / football 29). Athletic Dept
#    $99.99/mo includes 120 credits in the shared school pool, subject to a fair-use
#    cap of 60 to 75 games per year (warning only, never blocks; services/fair_use.py). Deep analysis is paid with credit bundles: a deep
#    run (55-60) never draws included credits (purchased_only). Monthly credits reset
#    each cycle (no rollover) and are spent before purchased credits on standard runs.
#
#    Keyed by TIER (org.subscription_tier), NOT by Stripe price ID. Decision (Jason,
#    2026-11-30, HOLD released): there are no paying subscribers today, so every
#    subscriber gets the new amounts for their tier. No migration or grandfathering.
MONTHLY_INCLUDED = {"coach": 30, "athletic_dept": 120}


def max_cogs_at_floor(credits: int) -> float:
    """Max compute cost (USD) an analysis of this credit size may cost and still clear
    the 50% gross floor at the cheapest bundle price. Real per-run cost must stay under
    this."""
    revenue = credits * FLOOR_CREDIT_PRICE
    return round(revenue * (1 - MARGIN_FLOOR), 4)


def margin_verdict(avg_cost_usd: float, credits: int) -> str:
    """Compare a measured average per-run cost to the credit revenue at the cheapest
    bundle price. 'pass' holds the 50% floor, 'watch' is 40-50% (thin), 'fail' is below
    40% margin (or a loss). This is the stress-test at $0.70/credit."""
    revenue = credits * FLOOR_CREDIT_PRICE
    if revenue <= 0:
        return "no_data"
    margin = 1 - (avg_cost_usd / revenue)
    if margin >= MARGIN_FLOOR:
        return "pass"
    if margin >= MARGIN_FAIL:
        return "watch"
    return "fail"


DEEP_PURCHASED_ONLY_MSG = "Deep analysis is paid with credit bundles."


def split_spend(included: int, purchased: int, n: int,
                purchased_only: bool = False) -> Optional[Tuple[int, int]]:
    """Pure: draw `n` credits, included bucket first then purchased. Returns
    (from_included, from_purchased) or None if the wallet cannot cover `n`.

    ``purchased_only`` (True for DEEP runs): plan credits are never touched; the whole
    draw must come from purchased bundle credits, else None."""
    if n <= 0:
        return (0, 0)
    if purchased_only:
        included = 0
    if included + purchased < n:
        return None
    from_inc = min(included, n)
    return (from_inc, n - from_inc)


def reset_included(included: int, target: int) -> int:
    """Pure: the `included` bucket after a billing-cycle reset. Leftover monthly
    credits from the ending cycle are discarded (no rollover) and the bucket is SET to
    the plan amount. Purchased credits are not an input: a reset never touches them."""
    return max(0, int(target or 0))


def refund_split(inc_back: int, pur_back: int, reset_since_spend: bool) -> Tuple[int, int]:
    """Pure: how much of a failed run's spend goes back to each bucket.

    Purchased credits always come back. Included credits come back only if the
    `included` bucket has NOT been reset (new cycle) or forfeited (cancel) since the
    spend. Otherwise those monthly credits belong to a cycle that already ended, and
    returning them would roll them over on top of the fresh allotment."""
    return (0 if reset_since_spend else max(0, inc_back), max(0, pur_back))


def allotment_cycle(now) -> str:
    """Pure: the monthly allotment cycle key ("YYYY-MM") for a datetime.

    Callers pass a UTC datetime, so the annual monthly reset is keyed to the UTC
    CALENDAR MONTH (the cron fires 00:05 UTC on the 1st), NOT the subscriber's billing
    anniversary. An annual sub who checks out on the 20th gets that month's allotment
    at checkout and the next reset on the 1st of the following UTC month."""
    return now.strftime("%Y-%m")


def annual_reset_due(billing_interval: Optional[str], last_reset_cycle: Optional[str],
                     cycle: str) -> bool:
    """Pure: does an org's `included` bucket need its monthly reset for `cycle`?

    Annual subscribers (Jason, 2026-11-29) get the SAME monthly allotment as monthly
    subscribers (Coach 30, AD 120 shared pool), granted and reset EVERY MONTH. There is
    no yearly pool (never 12x up front). Their invoice fires only once a year, so the
    monthly cron drives the reset, at most once per calendar month. Monthly
    subscribers are never due here: their monthly invoice drives the reset, and the
    cron would otherwise reset them twice a cycle."""
    if (billing_interval or "monthly").strip().lower() != "annual":
        return False
    return last_reset_cycle != cycle


async def _row(db: AsyncSession, org_id, *, lock: bool = False):
    from backend.models.credits import OrgCredits
    q = select(OrgCredits).where(OrgCredits.organization_id == org_id)
    if lock:
        q = q.with_for_update()
    return (await db.execute(q)).scalar_one_or_none()


async def has_account(db: AsyncSession, org_id) -> bool:
    """True once the org has a credit wallet (any bundle purchased or welcome grant)."""
    return (await _row(db, org_id)) is not None


async def balance(db: AsyncSession, org_id) -> dict:
    row = await _row(db, org_id)
    inc = row.included if row else 0
    pur = row.purchased if row else 0
    # Split the wallet so the UI can show the monthly INCLUDED allotment (F1) apart
    # from PURCHASED bundle credits. `balance` stays the total for existing callers.
    return {"balance": inc + pur, "included": inc, "purchased": pur, "on_system": row is not None}


def _ledger(org_id, kind, amount, inc_delta, pur_delta, ref=None, note=None):
    from backend.models.credits import CreditLedger
    return CreditLedger(organization_id=org_id, kind=kind, amount=amount,
                        included_delta=inc_delta, purchased_delta=pur_delta, ref=ref, note=note)


async def _ensure(db: AsyncSession, org_id):
    from backend.models.credits import OrgCredits
    row = await _row(db, org_id, lock=True)
    if row is None:
        row = OrgCredits(organization_id=org_id, included=0, purchased=0)
        db.add(row)
        await db.flush()
    return row


async def add_credits(db: AsyncSession, org_id, n: int, ref: Optional[str] = None,
                      note: str = "bundle") -> None:
    """Add purchased bundle credits. They roll over: cycle resets never touch them and
    they do not expire. Idempotent per stripe session via `ref`."""
    from backend.models.credits import CreditLedger
    if n <= 0:
        return
    if ref:
        dup = await db.execute(select(CreditLedger.id).where(
            CreditLedger.kind == "purchase", CreditLedger.ref == ref).limit(1))
        if dup.scalar_one_or_none():
            return
    row = await _ensure(db, org_id)
    row.purchased += n
    db.add(_ledger(org_id, "purchase", n, 0, n, ref=ref, note=note))


async def grant_welcome(db: AsyncSession, org_id) -> None:
    """One-time signup grant. No-op when WELCOME_CREDITS is 0 (the default)."""
    if WELCOME_CREDITS <= 0:
        return
    row = await _ensure(db, org_id)
    row.purchased += WELCOME_CREDITS
    db.add(_ledger(org_id, "welcome", WELCOME_CREDITS, 0, WELCOME_CREDITS, note="signup"))


async def grant_monthly_allotment(db: AsyncSession, org_id, tier: Optional[str]) -> None:
    """Set the org's INCLUDED bucket to this tier's monthly allotment (F1).

    RESET semantics (set, not add): unused monthly credits from the ending cycle do
    NOT roll over, and the allotment never stacks. Call on subscription activation AND
    each renewal (invoice.payment_succeeded); because it is a SET, the
    first-invoice-after-checkout case is a harmless no-op. PURCHASED (bundle) credits
    are never touched here, so they roll over. No-op for a tier with no allotment."""
    target = MONTHLY_INCLUDED.get((tier or "").strip().lower(), 0)
    row = await _ensure(db, org_id)
    new_inc = reset_included(row.included, target)
    if row.included == new_inc:
        return
    delta = new_inc - row.included
    row.included = new_inc
    db.add(_ledger(org_id, "allotment", delta, delta, 0, note=f"monthly included ({tier})"))


async def spend(db: AsyncSession, org_id, n: int, ref: str,
                purchased_only: bool = False) -> bool:
    """Atomically draw `n` credits under a row lock. False if the wallet is short.
    ``purchased_only`` (deep runs) draws only purchased bundle credits."""
    row = await _row(db, org_id, lock=True)
    if row is None:
        return False
    plan = split_spend(row.included, row.purchased, n, purchased_only=purchased_only)
    if plan is None:
        return False
    from_inc, from_pur = plan
    row.included -= from_inc
    row.purchased -= from_pur
    db.add(_ledger(org_id, "spend", -n, -from_inc, -from_pur, ref=ref, note="analysis"))
    return True


async def charge_analysis(db: AsyncSession, org_id, cost: int, ref: str, deep: bool) -> None:
    """Charge one analysis or raise 402. DEEP runs are purchased-only (never plan
    credits) and are refused with "Deep analysis is paid with credit bundles." when
    purchased credits are short. Standard runs draw included first, then purchased."""
    from fastapi import HTTPException
    if await spend(db, org_id, cost, ref=ref, purchased_only=bool(deep)):
        return
    if deep:
        raise HTTPException(status_code=402, detail=DEEP_PURCHASED_ONLY_MSG)
    bal = (await balance(db, org_id))["balance"]
    raise HTTPException(status_code=402, detail=(
        f"This analysis needs {cost} credits and you have {bal}. Buy a credit bundle to continue."))


async def refund_for_job(db: AsyncSession, ref: str) -> None:
    """Reverse the spend tied to a job. Idempotent (no spend, or already refunded)."""
    from backend.models.credits import CreditLedger
    if not ref:
        return
    spent = (await db.execute(select(CreditLedger).where(
        CreditLedger.kind == "spend", CreditLedger.ref == ref).limit(1))).scalar_one_or_none()
    if not spent:
        return
    already = await db.execute(select(CreditLedger.id).where(
        CreditLedger.kind == "refund", CreditLedger.ref == ref).limit(1))
    if already.scalar_one_or_none():
        return
    # Was the included bucket reset (new cycle) or forfeited (cancel) after this spend?
    # If so, the included part of the spend belonged to a finished cycle and is not
    # returned (no rollover). The purchased part always comes back.
    reset_since = False
    if spent.included_delta:
        later = await db.execute(select(CreditLedger.id).where(
            CreditLedger.organization_id == spent.organization_id,
            CreditLedger.kind.in_(("allotment", "forfeit")),
            CreditLedger.created_at > spent.created_at).limit(1))
        reset_since = later.scalar_one_or_none() is not None
    row = await _ensure(db, org_id=spent.organization_id)
    inc_back, pur_back = refund_split(-spent.included_delta, -spent.purchased_delta, reset_since)
    row.included += inc_back
    row.purchased += pur_back
    db.add(_ledger(spent.organization_id, "refund", inc_back + pur_back, inc_back, pur_back,
                   ref=ref, note="analysis failed"))


async def forfeit(db: AsyncSession, org_id) -> None:
    """On cancellation, forfeit ONLY the free monthly `included` allotment (F2,
    value-lock 2026-09-23).

    PURCHASED credits were paid for in cash and survive cancellation — they stay in
    the wallet and are honored if the org resubscribes. Taking a coach's paid-for,
    unused credits on cancel was a trust and word-of-mouth risk in a tight coaching
    community, so it is no longer done."""
    row = await _row(db, org_id, lock=True)
    if row is None or row.included == 0:
        return
    inc = row.included
    row.included = 0
    db.add(_ledger(org_id, "forfeit", -inc, -inc, 0,
                   note="subscription canceled (included allotment only; purchased retained)"))
