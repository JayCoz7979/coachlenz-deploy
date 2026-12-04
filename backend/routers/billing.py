import stripe
from fastapi import APIRouter, Depends, HTTPException, Request, Header
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from pydantic import BaseModel
from typing import Optional
from backend.models.base import get_db
from backend.models.user import User
from backend.models.organization import Organization
from backend.models.job import Job
from backend.models.billing_event import ProcessedStripeEvent
from backend.models.purchase_ip import PurchaseIPLog
from backend.services.auth import get_current_user, get_current_org
from backend.config import settings

stripe.api_key = settings.STRIPE_SECRET_KEY

# Monthly (default) price IDs, keyed by tier. Kept FLAT (tier -> price id) so the
# existing checkout + tier-coverage tests keep their contract.
PRICE_MAP = {
    "coach": settings.STRIPE_PRICE_COACH,
    "athletic_dept": settings.STRIPE_PRICE_ATHLETIC_DEPT,
    "district": settings.STRIPE_PRICE_DISTRICT,
}

# Annual (yearly-interval) price IDs, same keys. Empty until configured -> annual stays
# dormant (no toggle, annual checkout refused) and goes live the moment these are set.
ANNUAL_PRICE_MAP = {
    "coach": settings.STRIPE_PRICE_COACH_ANNUAL,
    "athletic_dept": settings.STRIPE_PRICE_ATHLETIC_DEPT_ANNUAL,
    "district": settings.STRIPE_PRICE_DISTRICT_ANNUAL,
}


def annual_available() -> bool:
    """True once the self-serve tiers have an annual price configured. Until then the
    annual toggle stays hidden and annual checkout is refused — so the wiring ships
    dormant and goes live the moment the annual price IDs are set in the env."""
    return bool(ANNUAL_PRICE_MAP["coach"] and ANNUAL_PRICE_MAP["athletic_dept"])

# Tiers with no self-serve Stripe price — they're sales-assisted. Kept out of
# PRICE_MAP on purpose; checkout returns a clear "contact sales" message instead of
# the bare "Invalid tier" (the UI already routes these to a Contact Sales CTA).
CONTACT_SALES_TIERS = {"enterprise"}

router = APIRouter(prefix="/billing", tags=["billing"])

class CheckoutRequest(BaseModel):
    tier: str
    success_url: str
    cancel_url: str
    # "monthly" (default) or "annual". Annual is refused until its price IDs are set.
    interval: str = "monthly"

@router.post("/checkout")
async def create_checkout(body: CheckoutRequest, request: Request, user: User = Depends(get_current_user), org: Organization = Depends(get_current_org), db: AsyncSession = Depends(get_db)):
    if body.tier in CONTACT_SALES_TIERS:
        raise HTTPException(
            status_code=400,
            detail=f"The {body.tier.title()} plan is sales-assisted — email info@cosbyaisolutions.com to get set up.",
        )
    if body.tier not in PRICE_MAP:
        raise HTTPException(status_code=400, detail="Invalid tier")
    interval = (body.interval or "monthly").strip().lower()
    if interval not in ("monthly", "annual"):
        raise HTTPException(status_code=400, detail="Invalid billing interval")
    price_id = (ANNUAL_PRICE_MAP if interval == "annual" else PRICE_MAP).get(body.tier)
    if not price_id:
        if interval == "annual":
            raise HTTPException(
                status_code=400,
                detail="Annual billing isn't available yet — choose monthly, or email info@cosbyaisolutions.com.",
            )
        raise HTTPException(status_code=400, detail="Tier not configured")
    # Don't mint a SECOND subscription for an org that already has a live one. A
    # duplicate checkout orphans the first subscription (it keeps billing monthly,
    # but its customer.subscription.* webhooks no longer match this org because we
    # overwrite stripe_subscription_id with the newest), i.e. silent double-billing
    # the customer can't cancel cleanly. Route them to the portal to change/cancel.
    if org.stripe_subscription_status in ("active", "trialing", "past_due"):
        raise HTTPException(
            status_code=409,
            detail="You already have an active plan. Manage or change it from Billing.",
        )
    customer_id = org.stripe_customer_id
    if not customer_id:
        customer = stripe.Customer.create(email=user.email, name=org.name, metadata={"org_id": str(org.id)})
        customer_id = customer.id
        await db.execute(update(Organization).where(Organization.id == org.id).values(stripe_customer_id=customer_id))
        await db.commit()
    # Chargeback evidence: the IP + user agent of whoever initiated this purchase.
    # Pushed into Stripe metadata (session + subscription, so it shows in Stripe's
    # dispute view) AND logged in our DB (queryable per org during a dispute).
    ip = request.client.host if request.client else None
    ua = request.headers.get("user-agent")
    session = stripe.checkout.Session.create(
        customer=customer_id,
        line_items=[{"price": price_id, "quantity": 1}],
        mode="subscription",
        success_url=body.success_url,
        cancel_url=body.cancel_url,
        metadata={"org_id": str(org.id), "tier": body.tier, "interval": interval, "client_ip": ip or ""},
        subscription_data={"metadata": {"org_id": str(org.id), "interval": interval, "client_ip": ip or ""}},
    )
    db.add(PurchaseIPLog(
        organization_id=org.id, user_id=user.id, ip=ip, user_agent=(ua or "")[:400],
        tier=body.tier, stripe_session_id=session.id,
    ))
    await db.commit()
    return {"checkout_url": session.url}

@router.post("/portal")
async def billing_portal(user: User = Depends(get_current_user), org: Organization = Depends(get_current_org)):
    if not org.stripe_customer_id:
        raise HTTPException(status_code=400, detail="No billing account found")
    session = stripe.billing_portal.Session.create(
        customer=org.stripe_customer_id,
        return_url=f"{settings.APP_URL}/settings/billing",
    )
    return {"portal_url": session.url}

@router.get("/status")
async def billing_status(org: Organization = Depends(get_current_org)):
    return {
        "tier": org.subscription_tier,
        "is_trial": org.is_trial,
        "stripe_status": org.stripe_subscription_status,
        "has_coach_tenure_access": org.has_coach_tenure_access,
        "billing_interval": org.billing_interval,
        # Lets the UI show the annual toggle only once annual price IDs are configured.
        "annual_available": annual_available(),
    }

async def _last_reset_cycle(db: AsyncSession, org_id, cycle: str) -> Optional[str]:
    """`cycle` if this org's included allotment was already reset this month, else None."""
    from backend.models.agent_log import AgentLog
    hit = (await db.execute(select(AgentLog.id).where(
        AgentLog.organization_id == org_id,
        AgentLog.phase == "allotment_reset",
        AgentLog.detail["cycle"].as_string() == cycle,
    ).limit(1))).scalar_one_or_none()
    return cycle if hit else None


async def _reset_annual_allotment(db: AsyncSession, org_id, tier: Optional[str],
                                  interval: Optional[str], cycle: str,
                                  already_granted: bool = False) -> bool:
    """Monthly reset of an ANNUAL subscriber's included credits (Coach 30, AD 120),
    at most once per calendar month, recorded with an agent_logs marker. Annual subs
    get the monthly allotment every month, never a yearly pool. Returns True if this
    call reset (or, with already_granted, just marked) the cycle. Does not commit.

    `cycle` is the UTC calendar month (allotment_cycle(utcnow())), NOT the billing
    anniversary.

    Race guard: the org's wallet row is locked (SELECT ... FOR UPDATE via _ensure)
    BEFORE the reset-marker check. Two concurrent resets for the same org (cron vs a
    yearly invoice, or two cron runs) serialize on that lock; the second one then sees
    the first one's committed marker and skips, so a month is never reset twice."""
    from backend.services import credits as credit_svc
    from backend.models.agent_log import AgentLog
    if not credit_svc.annual_reset_due(interval, None, cycle):
        return False                            # not an annual sub: never touched here
    await credit_svc._ensure(db, org_id)        # row lock first, then the marker check
    last = await _last_reset_cycle(db, org_id, cycle)
    if not credit_svc.annual_reset_due(interval, last, cycle):
        return False
    if not already_granted:
        await credit_svc.grant_monthly_allotment(db, org_id, tier)
    db.add(AgentLog(
        organization_id=org_id, agent_name="Billing", agent_role="billing",
        phase="allotment_reset", action=f"Annual included allotment reset for {cycle}",
        level="success", detail={"cycle": cycle, "tier": tier},
    ))
    return True


@router.post("/allotment/run-monthly")
async def allotment_run_monthly(key: str = "", db: AsyncSession = Depends(get_db)):
    """Cron-driven monthly reset of the INCLUDED credit allotment for ANNUAL subscribers.

    Monthly subs get this reset from their monthly invoice (invoice.payment_succeeded).
    An annual sub's invoice fires only once a year, so without this their monthly
    included credits would refresh yearly instead of each month. Resets `included` only
    (purchased credits are never touched), idempotent per calendar month via an
    agent_logs marker so a re-run never double-resets. Guarded by RECAP_CRON_SECRET
    (?key=); dormant until that secret is set. Monthly subs are intentionally excluded
    here so their allotment is not reset twice a cycle.

    Annual subs get the SAME monthly allotment (Coach 30, AD 120 shared pool) reset
    every month, never a yearly pool (Jason, 2026-11-29). Checkout and the yearly
    renewal invoice record the same monthly marker, so this sweep never refills an
    annual sub a second time in the month they subscribed or renewed.

    TIMING: the reset is keyed to the UTC CALENDAR MONTH, not the subscriber's billing
    anniversary. The scheduled caller (GitHub Actions, cron '5 0 1 * *') fires at
    00:05 UTC on the 1st, so every annual sub refills on the 1st (UTC)."""
    import hmac
    from datetime import datetime as _dt
    from backend.services import credits as credit_svc

    if not (settings.RECAP_CRON_SECRET and key
            and hmac.compare_digest(key, settings.RECAP_CRON_SECRET)):
        raise HTTPException(status_code=403, detail="forbidden")

    cycle = credit_svc.allotment_cycle(_dt.utcnow())

    orgs = (await db.execute(select(Organization).where(
        Organization.subscription_tier.in_(["coach", "athletic_dept"]),
        Organization.stripe_subscription_status == "active",
        Organization.billing_interval == "annual",
    ))).scalars().all()

    reset, skipped = 0, 0
    for row in orgs:
        if not await _reset_annual_allotment(db, row.id, row.subscription_tier,
                                             row.billing_interval, cycle):
            skipped += 1
        else:
            reset += 1
        # Commit per org either way: persists the reset + marker, and releases the
        # wallet row lock taken in _reset_annual_allotment.
        await db.commit()

    return {"cycle": cycle, "eligible_orgs": len(orgs), "reset": reset, "skipped": skipped}


@router.post("/webhook")
async def stripe_webhook(request: Request, stripe_signature: str = Header(None), db: AsyncSession = Depends(get_db)):
    payload = await request.body()
    try:
        event = stripe.Webhook.construct_event(payload, stripe_signature, settings.STRIPE_WEBHOOK_SECRET)
    except Exception:
        # Generic 400: don't echo Stripe's verification internals to the caller.
        raise HTTPException(status_code=400, detail="Invalid webhook signature")

    et = event["type"]
    data = event["data"]["object"]

    # Idempotency: Stripe delivers at-least-once and WILL redeliver events. Claim this
    # event id atomically by inserting its marker; if it's already recorded, this is a
    # redelivery — ack and skip so effects (subscription flips, referral credits) are
    # never applied twice. The marker is committed in the SAME transaction as the
    # effects below, so a mid-processing failure leaves the event UN-marked and Stripe
    # safely retries it.
    db.add(ProcessedStripeEvent(event_id=event["id"], event_type=et))
    try:
        await db.flush()
    except IntegrityError:
        await db.rollback()
        return {"received": True, "duplicate": True}

    if et == "checkout.session.completed":
        from backend.services import credits as credit_svc
        md = data.get("metadata", {})
        org_id = md.get("org_id")
        if md.get("kind") == "credit_bundle":
            # One-time credit bundle purchase. Bundle credits roll over and never expire.
            n = int(md.get("credits") or 0)
            if org_id and n:
                await credit_svc.add_credits(db, org_id, n, ref=data.get("id"))
        else:
            tier = md.get("tier")
            if org_id and tier:
                # Subscription = cheap access. It grants NO purchased credits (those are
                # bought in bundles), but it DOES fund a monthly `included` allotment
                # (F1) so the base fee delivers credits every cycle. Store the Stripe
                # customer id too, so renewals (invoice.payment_succeeded) can find the
                # org to reset the allotment.
                interval = (md.get("interval") or "monthly").strip().lower()
                if interval not in ("monthly", "annual"):
                    interval = "monthly"
                await db.execute(update(Organization).where(Organization.id == org_id).values(
                    subscription_tier=tier,
                    is_trial=False,
                    billing_interval=interval,
                    stripe_subscription_id=data.get("subscription"),
                    stripe_subscription_status="active",
                    **({"stripe_customer_id": data.get("customer")} if data.get("customer") else {}),
                ))
                await credit_svc.grant_monthly_allotment(db, org_id, tier)
                if interval == "annual":
                    # Annual subs get the MONTHLY allotment (not a yearly pool). Mark
                    # this month as granted so the monthly cron doesn't refill it again
                    # before next month.
                    from datetime import datetime as _dt
                    await _reset_annual_allotment(
                        db, org_id, tier, interval,
                        credit_svc.allotment_cycle(_dt.utcnow()), already_granted=True)

    elif et == "customer.subscription.updated":
        sub_id = data["id"]
        status = data["status"]
        await db.execute(update(Organization).where(Organization.stripe_subscription_id == sub_id).values(stripe_subscription_status=status))

    elif et == "customer.subscription.deleted":
        sub_id = data["id"]
        # A cancellation is NOT a trial. Setting is_trial=True regranted an
        # active, non-expiring trial to a churned customer (is_trial_active() is
        # True whenever is_trial is set and trial_ends_at is falsy), handing back
        # trial features and a fresh free-analysis slot. Downgrade to the free tier
        # with is_trial=False so they land in a plainly expired state.
        await db.execute(update(Organization).where(Organization.stripe_subscription_id == sub_id).values(
            stripe_subscription_status="canceled",
            subscription_tier="trial",
            is_trial=False,
        ))
        # Cancellation drops only the monthly `included` credits; purchased bundle
        # credits are kept.
        from backend.services import credits as credit_svc
        res = await db.execute(select(Organization).where(Organization.stripe_subscription_id == sub_id))
        cancelled = res.scalar_one_or_none()
        if cancelled:
            await credit_svc.forfeit(db, cancelled.id)

    elif et == "invoice.payment_succeeded":
        customer_id = data.get("customer")
        if customer_id:
            sub = data.get("subscription")
            if sub:
                job = Job(job_type="referral_credit", payload={"customer_id": customer_id, "invoice_id": data["id"]})
                db.add(job)
                # Renewal: reset the monthly `included` allotment for the new cycle (F1).
                # Unused monthly credits do not roll over. PURCHASED bundle credits are
                # untouched and carry into the new cycle.
                # grant_monthly_allotment SETs (not adds), so the first invoice right
                # after checkout is a harmless no-op.
                # ANNUAL subs: the yearly invoice is NOT a yearly pool. It resets to the
                # same monthly allotment, and only if this month's reset hasn't already
                # happened (checkout or the monthly cron); otherwise it is skipped.
                from backend.services import credits as credit_svc
                org_row = (await db.execute(select(Organization).where(
                    Organization.stripe_customer_id == customer_id))).scalar_one_or_none()
                if org_row and (org_row.billing_interval or "monthly") == "annual":
                    from datetime import datetime as _dt
                    await _reset_annual_allotment(
                        db, org_row.id, org_row.subscription_tier, org_row.billing_interval,
                        credit_svc.allotment_cycle(_dt.utcnow()))
                elif org_row:
                    await credit_svc.grant_monthly_allotment(db, org_row.id, org_row.subscription_tier)

    elif et == "invoice.payment_failed":
        customer_id = data.get("customer")
        if customer_id:
            result = await db.execute(select(Organization).where(Organization.stripe_customer_id == customer_id))
            org = result.scalar_one_or_none()
            if org:
                await db.execute(update(Organization).where(Organization.id == org.id).values(stripe_subscription_status="past_due"))

    # One commit: the idempotency marker + all effects persist atomically (or not at all).
    await db.commit()
    return {"received": True}
