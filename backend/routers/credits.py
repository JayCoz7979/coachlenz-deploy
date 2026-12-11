"""
Analysis-credit wallet + bundle purchase. Credits are separate from the subscription,
purchased in bundles, and never expire while the account is active. This is where a
coach checks the balance and buys more. Bundles use one-time (mode=payment) Stripe
Checkout against pre-created Stripe prices whose IDs come from env only
(STRIPE_PRICE_CREDITS_*). The credit COUNT per bundle stays server-side in
services/credits.BUNDLES; the webhook derives it from the bundle id.
"""
import stripe
from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from backend.models.base import get_db
from backend.models.user import User
from backend.models.organization import Organization
from backend.models.credits import CreditLedger
from backend.services.auth import get_current_user, get_current_org
from backend.services import credits as credit_svc
from backend.services.trial import plan_for
from backend.config import settings

stripe.api_key = settings.STRIPE_SECRET_KEY

router = APIRouter(prefix="/credits", tags=["credits"])

# Bundle id -> Stripe price ID, env-backed (never hardcoded). Keys match BUNDLES.
BUNDLE_PRICE_MAP = {
    "starter": settings.STRIPE_PRICE_CREDITS_STARTER,
    "sideline": settings.STRIPE_PRICE_CREDITS_SIDELINE,
    "season": settings.STRIPE_PRICE_CREDITS_SEASON,
    "program": settings.STRIPE_PRICE_CREDITS_PROGRAM,
    "department": settings.STRIPE_PRICE_CREDITS_DEPARTMENT,
}


@router.get("")
async def my_credits(user: User = Depends(get_current_user),
                     org: Organization = Depends(get_current_org),
                     db: AsyncSession = Depends(get_db)):
    """Wallet balance, the purchasable bundles, the per-analysis credit costs, and
    recent history. Credits never expire while the account is active."""
    bal = await credit_svc.balance(db, org.id)
    rows = (await db.execute(
        select(CreditLedger).where(CreditLedger.organization_id == org.id)
        .order_by(CreditLedger.created_at.desc()).limit(10)
    )).scalars().all()
    bundles = [{"id": k, "credits": c, "price_cents": p, "per_credit": round(p / 100 / c, 2)}
               for k, (c, p) in credit_svc.BUNDLES.items()]
    costs = {
        "standard": credit_svc.STANDARD_CREDITS,
        "deep_grade": credit_svc.DEEP_GRADE_CREDITS,
        # Regenerating a report from stored events costs nothing; re-analyzing the
        # film runs a new analysis at full price (no discounted "re-analysis" line).
        "report_regeneration": 0,
    }
    # The tier's monthly INCLUDED allotment (F1), so the UI can show what the base fee
    # funds each cycle, not just the raw balance.
    monthly_allotment = credit_svc.MONTHLY_INCLUDED.get(
        (org.subscription_tier or "").strip().lower(), 0)
    return {"plan": plan_for(org), **bal, "monthly_allotment": monthly_allotment,
            "bundles": bundles, "analysis_costs": costs,
            "history": [{"kind": r.kind, "amount": r.amount, "note": r.note,
                         "created_at": r.created_at.isoformat()} for r in rows]}


class BundleCheckout(BaseModel):
    bundle: str
    success_url: str
    cancel_url: str


@router.post("/checkout")
async def buy_bundle(body: BundleCheckout, request: Request,
                     user: User = Depends(get_current_user),
                     org: Organization = Depends(get_current_org),
                     db: AsyncSession = Depends(get_db)):
    from backend.routers.billing import refuse_live_key_outside_production
    refuse_live_key_outside_production()
    if body.bundle not in credit_svc.BUNDLES:
        raise HTTPException(status_code=400, detail="Unknown credit bundle")
    n, _price_cents = credit_svc.BUNDLES[body.bundle]
    price_id = BUNDLE_PRICE_MAP.get(body.bundle)
    if not price_id:
        raise HTTPException(status_code=400, detail="Credit bundle not configured")

    customer_id = org.stripe_customer_id
    if not customer_id:
        customer = stripe.Customer.create(email=user.email, name=org.name, metadata={"org_id": str(org.id)})
        customer_id = customer.id
        await db.execute(update(Organization).where(Organization.id == org.id).values(stripe_customer_id=customer_id))
        await db.commit()

    # allow_promotion_codes: a code can be TYPED on Stripe's hosted page (nothing is
    # auto-applied or shown in our UI). automatic_tax deliberately NOT enabled.
    # Metadata: product_line + bundle + signed-in user id (spec); org_id is what the
    # webhook credits (the wallet is per org). `kind`/`credits` kept for continuity.
    session = stripe.checkout.Session.create(
        customer=customer_id,
        mode="payment",
        line_items=[{"price": price_id, "quantity": 1}],
        allow_promotion_codes=True,
        success_url=body.success_url,
        cancel_url=body.cancel_url,
        metadata={
            "product_line": "coachlenz", "bundle": body.bundle, "user_id": str(user.id),
            "org_id": str(org.id), "kind": "credit_bundle", "credits": str(n),
        },
    )
    return {"checkout_url": session.url}
