"""Issue #306: Stripe billing (TEST mode) wiring.

Pure unit tests, no live Stripe and no DB: Checkout Session kwargs are captured via a
monkeypatched stripe.checkout.Session.create, and webhook events are signed locally
(same HMAC scheme as test_stripe_webhook) and driven against a stub session. Credit
service calls are monkeypatched so we assert WHAT the webhook asks the wallet to do.

Covers:
  * subscription + bundle checkout: env price IDs, allow_promotion_codes, NO
    automatic_tax, metadata product_line / plan|bundle / user_id.
  * checkout.session.completed (payment): grants the server-side bundle count to the
    PURCHASED bucket, only once payment cleared.
  * invoice.paid: RESETs the monthly allotment for the billed plan (purchased untouched).
  * invoice.payment_failed: marks past_due, grants nothing.
  * customer.subscription.updated -> canceled drops to the free tier.
"""
import asyncio
import time
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

import backend.routers.billing as billing
import backend.routers.credits as credits_router
from backend.services import credits as credit_svc
from backend.tests.test_stripe_webhook import _StubDB, _event, _sign, _call


# ── helpers ──────────────────────────────────────────────────────────────────

class _DB:
    def __init__(self):
        self.added = []

    async def execute(self, *_a, **_k):
        return None

    def add(self, obj):
        self.added.append(obj)

    async def commit(self):
        return None


def _req():
    return SimpleNamespace(client=SimpleNamespace(host="1.2.3.4"), headers={"user-agent": "pytest"})


def _org(**kw):
    base = dict(id="o1", name="Test HS", stripe_customer_id="cus_1",
                stripe_subscription_status=None, stripe_subscription_id=None,
                subscription_tier="trial")
    base.update(kw)
    return SimpleNamespace(**base)


def _user():
    return SimpleNamespace(id="u1", email="coach@example.com")


def _capture_session(monkeypatch, module):
    seen = {}

    def _create(**k):
        seen.update(k)
        return SimpleNamespace(url="https://checkout.example", id="cs_test_1")

    monkeypatch.setattr(module.stripe.checkout.Session, "create", _create)
    return seen


class _OrgResult:
    def __init__(self, org):
        self._org = org

    def scalar_one_or_none(self):
        return self._org


class _OrgDB(_StubDB):
    """Stub session whose SELECTs return a given org and which records UPDATE params."""
    def __init__(self, org=None):
        super().__init__()
        self.org = org
        self.updates = []

    async def execute(self, stmt, *_a, **_k):
        self.executed += 1
        if stmt.__class__.__name__ == "Update":
            self.updates.append(stmt.compile().params)
        return _OrgResult(self.org)


# ── subscription checkout ────────────────────────────────────────────────────

@pytest.mark.parametrize("plan", ["coach", "athletic_dept"])
def test_subscription_checkout_session_shape(monkeypatch, plan):
    monkeypatch.setattr(billing, "PRICE_MAP", {"coach": "price_coach", "athletic_dept": "price_ad"})
    seen = _capture_session(monkeypatch, billing)
    body = billing.CheckoutRequest(tier=plan, success_url="https://app/s", cancel_url="https://app/c")
    out = asyncio.run(billing.create_checkout(body, _req(), user=_user(), org=_org(), db=_DB()))
    assert out["checkout_url"] == "https://checkout.example"
    assert seen["mode"] == "subscription"
    assert seen["line_items"] == [{"price": "price_coach" if plan == "coach" else "price_ad", "quantity": 1}]
    assert seen["allow_promotion_codes"] is True
    assert "automatic_tax" not in seen            # tax decision: no tax collection
    assert "discounts" not in seen                # promo is never auto-applied
    md = seen["metadata"]
    assert md["product_line"] == "coachlenz" and md["plan"] == plan and md["user_id"] == "u1"
    assert md["org_id"] == "o1"
    assert seen["success_url"] == "https://app/s" and seen["cancel_url"] == "https://app/c"


def test_price_map_prefers_monthly_env_names():
    # Module-level wiring reads the canonical *_MONTHLY names first.
    from backend.config import settings
    expect = settings.STRIPE_PRICE_COACH_MONTHLY or settings.STRIPE_PRICE_COACH
    assert billing.PRICE_MAP["coach"] == expect


def test_plan_for_price_reverse_lookup(monkeypatch):
    monkeypatch.setattr(billing, "PRICE_MAP", {"coach": "price_coach", "athletic_dept": "price_ad"})
    monkeypatch.setattr(billing, "ANNUAL_PRICE_MAP", {"coach": "", "athletic_dept": ""})
    assert billing.plan_for_price("price_coach") == "coach"
    assert billing.plan_for_price("price_ad") == "athletic_dept"
    assert billing.plan_for_price("price_other") is None
    assert billing.plan_for_price("") is None


# ── bundle checkout ──────────────────────────────────────────────────────────

def test_bundle_checkout_uses_env_price_and_metadata(monkeypatch):
    monkeypatch.setitem(credits_router.BUNDLE_PRICE_MAP, "starter", "price_starter")
    seen = _capture_session(monkeypatch, credits_router)
    body = credits_router.BundleCheckout(bundle="starter", success_url="s", cancel_url="c")
    out = asyncio.run(credits_router.buy_bundle(body, _req(), user=_user(), org=_org(), db=_DB()))
    assert out["checkout_url"] == "https://checkout.example"
    assert seen["mode"] == "payment"
    assert seen["line_items"] == [{"price": "price_starter", "quantity": 1}]
    assert seen["allow_promotion_codes"] is True
    assert "automatic_tax" not in seen
    md = seen["metadata"]
    assert md["product_line"] == "coachlenz" and md["bundle"] == "starter" and md["user_id"] == "u1"


def test_bundle_checkout_refuses_unconfigured_price(monkeypatch):
    monkeypatch.setitem(credits_router.BUNDLE_PRICE_MAP, "season", "")
    body = credits_router.BundleCheckout(bundle="season", success_url="s", cancel_url="c")
    with pytest.raises(HTTPException) as exc:
        asyncio.run(credits_router.buy_bundle(body, _req(), user=_user(), org=_org(), db=_DB()))
    assert exc.value.status_code == 400


def test_bundle_price_map_covers_every_bundle():
    assert set(credits_router.BUNDLE_PRICE_MAP) == set(credit_svc.BUNDLES)


# ── webhook ──────────────────────────────────────────────────────────────────

def _spy(monkeypatch, name):
    calls = []

    async def _fn(*a, **k):
        calls.append((a, k))

    monkeypatch.setattr(credit_svc, name, _fn)
    return calls


@pytest.mark.parametrize("bundle,credits", [("starter", 30), ("sideline", 100), ("season", 250),
                                            ("program", 500), ("department", 1000)])
def test_bundle_completed_grants_server_side_count(monkeypatch, bundle, credits):
    adds = _spy(monkeypatch, "add_credits")
    body = _event("checkout.session.completed", {
        "id": "cs_1", "mode": "payment", "payment_status": "paid",
        # A tampered `credits` value must be ignored: the count comes from BUNDLES.
        "metadata": {"org_id": "o1", "bundle": bundle, "credits": "999999", "product_line": "coachlenz"},
    })
    assert _call(body, _sign(body, int(time.time())), _StubDB()) == {"received": True}
    assert len(adds) == 1
    args, kw = adds[0]
    assert args[1] == "o1" and args[2] == credits and kw["ref"] == "cs_1"


def test_bundle_completed_unpaid_grants_nothing(monkeypatch):
    adds = _spy(monkeypatch, "add_credits")
    body = _event("checkout.session.completed", {
        "id": "cs_2", "mode": "payment", "payment_status": "unpaid",
        "metadata": {"org_id": "o1", "bundle": "starter"},
    })
    _call(body, _sign(body, int(time.time())), _StubDB())
    assert adds == []


def test_subscription_completed_activates_plan_and_grants_allotment(monkeypatch):
    grants = _spy(monkeypatch, "grant_monthly_allotment")
    db = _OrgDB()
    body = _event("checkout.session.completed", {
        "id": "cs_3", "mode": "subscription", "subscription": "sub_1", "customer": "cus_1",
        "metadata": {"org_id": "o1", "plan": "athletic_dept", "product_line": "coachlenz"},
    })
    _call(body, _sign(body, int(time.time())), db)
    assert db.updates and db.updates[0]["subscription_tier"] == "athletic_dept"
    assert db.updates[0]["stripe_subscription_status"] == "active"
    assert grants and grants[0][0][2] == "athletic_dept"


@pytest.mark.parametrize("event_type", ["invoice.paid", "invoice.payment_succeeded"])
def test_invoice_paid_resets_monthly_allotment_for_billed_plan(monkeypatch, event_type):
    monkeypatch.setattr(billing, "PRICE_MAP", {"coach": "price_coach", "athletic_dept": "price_ad"})
    grants = _spy(monkeypatch, "grant_monthly_allotment")
    adds = _spy(monkeypatch, "add_credits")
    # Org row still says coach, but the invoice billed the AD price: follow the invoice.
    db = _OrgDB(org=SimpleNamespace(id="o1", subscription_tier="coach"))
    body = _event(event_type, {
        "id": "in_1", "customer": "cus_1", "subscription": "sub_1",
        "lines": {"data": [{"price": {"id": "price_ad"}}]},
    })
    _call(body, _sign(body, int(time.time())), db)
    assert len(grants) == 1 and grants[0][0][2] == "athletic_dept"
    assert adds == []            # purchased credits are never touched by a renewal


def test_invoice_paid_new_api_shape_falls_back_to_org_tier(monkeypatch):
    grants = _spy(monkeypatch, "grant_monthly_allotment")
    db = _OrgDB(org=SimpleNamespace(id="o1", subscription_tier="coach"))
    body = _event("invoice.paid", {
        "id": "in_2", "customer": "cus_1",
        "parent": {"subscription_details": {"subscription": "sub_1"}},
        "lines": {"data": [{"pricing": {"price_details": {"price": "price_unknown"}}}]},
    })
    _call(body, _sign(body, int(time.time())), db)
    assert len(grants) == 1 and grants[0][0][2] == "coach"


def test_one_off_invoice_does_not_reset(monkeypatch):
    grants = _spy(monkeypatch, "grant_monthly_allotment")
    db = _OrgDB(org=SimpleNamespace(id="o1", subscription_tier="coach"))
    body = _event("invoice.paid", {"id": "in_3", "customer": "cus_1"})
    _call(body, _sign(body, int(time.time())), db)
    assert grants == []


def test_payment_failed_marks_past_due_and_grants_nothing(monkeypatch):
    grants = _spy(monkeypatch, "grant_monthly_allotment")
    adds = _spy(monkeypatch, "add_credits")
    db = _OrgDB(org=SimpleNamespace(id="o1", subscription_tier="coach"))
    body = _event("invoice.payment_failed", {"id": "in_4", "customer": "cus_1", "subscription": "sub_1"})
    _call(body, _sign(body, int(time.time())), db)
    assert any(u.get("stripe_subscription_status") == "past_due" for u in db.updates)
    assert grants == [] and adds == []


def test_subscription_updated_to_canceled_drops_to_free(monkeypatch):
    forfeits = _spy(monkeypatch, "forfeit")
    db = _OrgDB(org=SimpleNamespace(id="o1", subscription_tier="coach"))
    body = _event("customer.subscription.updated", {"id": "sub_1", "status": "canceled"})
    _call(body, _sign(body, int(time.time())), db)
    assert db.updates[0]["subscription_tier"] == "trial" and db.updates[0]["is_trial"] is False
    assert forfeits  # monthly allotment forfeited (purchased kept, see services/credits.forfeit)


def test_subscription_updated_status_sync(monkeypatch):
    forfeits = _spy(monkeypatch, "forfeit")
    db = _OrgDB()
    body = _event("customer.subscription.updated", {"id": "sub_1", "status": "past_due"})
    _call(body, _sign(body, int(time.time())), db)
    assert db.updates[0].get("stripe_subscription_status") == "past_due"
    assert "subscription_tier" not in db.updates[0]   # still on the plan while dunning
    assert forfeits == []
