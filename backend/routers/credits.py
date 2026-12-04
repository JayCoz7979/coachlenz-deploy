"""
Analysis-credit wallet + bundle purchase. Monthly plan credits reset each billing
cycle (no rollover); credits bought in bundles roll over and never expire. This is where a
coach checks the balance and buys more. Bundles use one-time Stripe Checkout with
inline price_data, so they need no pre-created Stripe products.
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


@router.get("")
async def my_credits(user: User = Depends(get_current_user),
                     org: Organization = Depends(get_current_org),
                     db: AsyncSession = Depends(get_db)):
    """Wallet balance, the purchasable bundles, the per-analysis credit costs, and
    recent history. Monthly plan credits reset each cycle (no rollover); purchased
    bundle credits roll over and never expire."""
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
    # Athletic Dept fair-use notice (warn only, never blocks; None for other tiers).
    from backend.services.fair_use import fair_use_notice
    fair_use = await fair_use_notice(db, org)
    return {"plan": plan_for(org), **bal, "monthly_allotment": monthly_allotment,
            "fair_use_warning": fair_use,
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
    if body.bundle not in credit_svc.BUNDLES:
        raise HTTPException(status_code=400, detail="Unknown credit bundle")
    n, price_cents = credit_svc.BUNDLES[body.bundle]

    customer_id = org.stripe_customer_id
    if not customer_id:
        customer = stripe.Customer.create(email=user.email, name=org.name, metadata={"org_id": str(org.id)})
        customer_id = customer.id
        await db.execute(update(Organization).where(Organization.id == org.id).values(stripe_customer_id=customer_id))
        await db.commit()

    session = stripe.checkout.Session.create(
        customer=customer_id,
        mode="payment",
        line_items=[{
            "quantity": 1,
            "price_data": {
                "currency": "usd",
                "unit_amount": price_cents,
                "product_data": {"name": f"{n} CoachLenz analysis credits ({body.bundle.title()} bundle)"},
            },
        }],
        success_url=body.success_url,
        cancel_url=body.cancel_url,
        metadata={"org_id": str(org.id), "kind": "credit_bundle", "credits": str(n)},
    )
    return {"checkout_url": session.url}
