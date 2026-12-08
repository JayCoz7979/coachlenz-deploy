"""
$7 Live Tracker buyer delivery email + buyer sequence (Resend), wired into the
Stripe webhook behind LIVE_TRACKER_BUYER_EMAIL_ENABLED (default off).

Everything is driven locally, no live Stripe and no live Resend: payloads are
self-signed with the same HMAC scheme Stripe uses, and the three Resend seams in
backend.services.buyer_notifications are patched so we assert the orchestration
(how many of each, with what args, and that failures are swallowed) without any
network. Buyer notification runs on FastAPI BackgroundTasks, so each test drives
the webhook and then executes the queued tasks in the same event loop.

Covers the contract in the task:
  - flag off: paid $7 session grants, zero Resend calls
  - flag on, grant made: exactly one send, one contact upsert (buyer_live_tracker
    true, purchased_at set), one live_tracker.purchased event
  - flag on, Resend raises on send / upsert / event: grant stays, webhook 200
  - redelivered event: no Resend calls
  - extra payment (already unlocked by another session): no Resend calls
  - completed-but-unpaid: no grant, no Resend calls
  - other checkout kinds: no Resend calls
  - no buyer email found: grant stays, Resend skipped, one warning
"""
import asyncio
import hashlib
import hmac
import json
import logging
import time

import pytest
from fastapi import BackgroundTasks
from sqlalchemy.exc import IntegrityError

from backend.config import settings
from backend.routers.billing import stripe_webhook
from backend.services import buyer_notifications as bn

SECRET = settings.STRIPE_WEBHOOK_SECRET  # conftest sets this to a test placeholder


# ── Stripe signing + event helpers ────────────────────────────────────────────
def _sign(payload: str, ts: int, secret: str = SECRET) -> str:
    signed = f"{ts}.{payload}".encode()
    sig = hmac.new(secret.encode(), signed, hashlib.sha256).hexdigest()
    return f"t={ts},v1={sig}"


class _FakeRequest:
    def __init__(self, body: bytes):
        self._body = body

    async def body(self) -> bytes:
        return self._body


def _event(event_type: str, obj: dict, event_id: str = "evt_lt_buyer", created: int = 1765000000) -> str:
    return json.dumps({"id": event_id, "object": "event", "type": event_type,
                       "created": created, "data": {"object": obj}})


def _session(payment_status="paid", mode="payment", org_id="org_lt", sid="cs_test_lt",
             kind="live_tracker", with_customer_email=True, user_id="u1"):
    md = {"org_id": org_id, "kind": kind}
    if user_id:
        md["user_id"] = user_id
    obj = {"id": sid, "object": "checkout.session", "mode": mode,
           "payment_status": payment_status, "customer": "cus_lt", "metadata": md}
    if with_customer_email:
        obj["customer_details"] = {"email": "coach@example.com", "name": "Jordan Rivera"}
    return obj


# ── Fake async DB session ──────────────────────────────────────────────────────
class _Result:
    def __init__(self, rowcount=1, row=None, scalar=None):
        self.rowcount = rowcount
        self._row = row
        self._scalar = scalar

    def first(self):
        return self._row

    def scalar_one_or_none(self):
        return self._scalar

    def scalar_one(self):
        return self._scalar if self._scalar is not None else 0


class _DB:
    """Records the idempotency marker + effect writes. grant_rowcount controls whether
    grant_live_tracker reports it made the grant (1) or not (0, already unlocked).
    user_row is what the dispatch's User email/name lookup returns."""
    def __init__(self, duplicate=False, grant_rowcount=1, user_row=None):
        self.duplicate = duplicate
        self.grant_rowcount = grant_rowcount
        self.user_row = user_row
        self.added, self.statements = [], []
        self.executed = 0
        self.committed = self.rolled_back = False

    def add(self, obj):
        self.added.append(obj)

    async def flush(self):
        if self.duplicate:
            raise IntegrityError("duplicate event", {}, Exception("unique_violation"))

    async def commit(self):
        self.committed = True

    async def rollback(self):
        self.rolled_back = True

    async def execute(self, *a, **k):
        self.executed += 1
        stmt = a[0] if a else None
        self.statements.append(stmt)
        if stmt is not None and stmt.__class__.__name__ == "Update":
            return _Result(rowcount=self.grant_rowcount)
        return _Result(rowcount=0, row=self.user_row)


def _grant_made(db) -> bool:
    for stmt in db.statements:
        if stmt.__class__.__name__ == "Update" and "live_tracker_purchased_at" in stmt.compile().params:
            return True
    return False


def _invoke(body: str, db, bg=None, ts: int | None = None, secret: str = SECRET):
    """Drive the webhook, then run any queued background tasks in the same loop."""
    header = _sign(body, ts or int(time.time()), secret=secret)

    async def _go():
        out = await stripe_webhook(_FakeRequest(body.encode()), stripe_signature=header,
                                   background_tasks=bg, db=db)
        if bg is not None:
            await bg()  # execute the buyer-notification background task(s)
        return out

    return asyncio.run(_go())


@pytest.fixture
def seams(monkeypatch):
    """Patch the three Resend operation seams with async mocks. Returns them so a test
    can assert call counts and args. Each is a no-op unless a side_effect is set."""
    from unittest.mock import AsyncMock
    send = AsyncMock(name="_send_buyer_email_1")
    upsert = AsyncMock(name="_upsert_buyer_contact")
    event = AsyncMock(name="_emit_purchased_event")
    monkeypatch.setattr(bn, "_send_buyer_email_1", send)
    monkeypatch.setattr(bn, "_upsert_buyer_contact", upsert)
    monkeypatch.setattr(bn, "_emit_purchased_event", event)
    return send, upsert, event


def _flag_on(monkeypatch):
    monkeypatch.setattr(settings, "LIVE_TRACKER_BUYER_EMAIL_ENABLED", True)


# ── Tests ──────────────────────────────────────────────────────────────────────
def test_flag_off_grants_access_and_makes_zero_resend_calls(monkeypatch, seams):
    # Default off: the paid $7 session still grants, but nothing touches Resend.
    assert settings.LIVE_TRACKER_BUYER_EMAIL_ENABLED is False
    send, upsert, event = seams
    db = _DB()
    bg_box = BackgroundTasks()
    out = _invoke(_event("checkout.session.completed", _session()), db, bg=bg_box)
    assert out == {"received": True}
    assert _grant_made(db) and db.committed
    assert send.await_count == upsert.await_count == event.await_count == 0


def test_flag_on_grant_made_fires_one_send_one_upsert_one_event(monkeypatch, seams):
    _flag_on(monkeypatch)
    send, upsert, event = seams
    db = _DB()
    bg_box = BackgroundTasks()
    out = _invoke(_event("checkout.session.completed", _session()), db, bg=bg_box)
    assert out == {"received": True}
    assert _grant_made(db) and db.committed
    assert send.await_count == 1 and upsert.await_count == 1 and event.await_count == 1

    # send got (email, first_name); upsert got purchased_at (ISO 8601 UTC, ...Z).
    assert send.await_args.args[0] == "coach@example.com"
    up_args = upsert.await_args.args
    assert up_args[0] == "coach@example.com"
    purchased_at = up_args[2]
    assert isinstance(purchased_at, str) and purchased_at.endswith("Z") and "T" in purchased_at
    assert event.await_args.args[1] == purchased_at  # same timestamp to the event


def test_contact_and_event_payloads_carry_the_right_fields():
    # The buyer mark and event shape are verified on the pure builders (no network).
    contact = bn._contact_payload("coach@example.com", "Jordan", "2026-12-07T00:00:00Z")
    assert contact["buyer_live_tracker"] is True
    assert contact["purchased_at"] == "2026-12-07T00:00:00Z"
    assert contact["email"] == "coach@example.com"

    evt = bn._event_payload("2026-12-07T00:00:00Z")
    assert evt == {"purchased_at": "2026-12-07T00:00:00Z", "product": "live_tracker",
                   "source": "stripe_webhook"}
    assert bn.LIVE_TRACKER_PURCHASED_EVENT == "live_tracker.purchased"


def test_email1_payload_template_vs_builtin(monkeypatch):
    # No template id -> built-in html/text. With a template id -> template + variables.
    monkeypatch.setattr(settings, "RESEND_TEMPLATE_LIVE_TRACKER_BUYER_E1", "")
    p = bn._email1_payload("coach@example.com", "Jordan")
    assert p["subject"] == "Your Live Tracker is unlocked"
    assert "html" in p and "text" in p and "template" not in p

    monkeypatch.setattr(settings, "RESEND_TEMPLATE_LIVE_TRACKER_BUYER_E1", "tmpl_123")
    p2 = bn._email1_payload("coach@example.com", "Jordan")
    assert p2["template"] == "tmpl_123"
    assert p2["variables"]["USER_FIRST_NAME"] == "Jordan"
    assert p2["variables"]["LIVE_TRACKER_URL"].endswith("/live-tracker")
    assert "html" not in p2


@pytest.mark.parametrize("which", ["send", "upsert", "event"])
def test_resend_failure_never_blocks_or_undoes_the_grant(monkeypatch, seams, which):
    _flag_on(monkeypatch)
    send, upsert, event = seams
    target = {"send": send, "upsert": upsert, "event": event}[which]
    target.side_effect = RuntimeError("resend down")
    db = _DB()
    bg_box = BackgroundTasks()
    # Must not raise even though a Resend op blows up; grant stays; response is 200.
    out = _invoke(_event("checkout.session.completed", _session()), db, bg=bg_box)
    assert out == {"received": True}
    assert _grant_made(db) and db.committed


def test_redelivered_event_makes_no_resend_calls(monkeypatch, seams):
    _flag_on(monkeypatch)
    send, upsert, event = seams
    db = _DB(duplicate=True)
    bg_box = BackgroundTasks()
    out = _invoke(_event("checkout.session.completed", _session()), db, bg=bg_box)
    assert out == {"received": True, "duplicate": True}
    assert db.rolled_back and not db.committed
    assert send.await_count == upsert.await_count == event.await_count == 0


def test_extra_payment_already_unlocked_makes_no_resend_calls(monkeypatch, seams):
    _flag_on(monkeypatch)
    send, upsert, event = seams
    db = _DB(grant_rowcount=0)  # grant_live_tracker reports it did NOT make the grant
    bg_box = BackgroundTasks()
    out = _invoke(_event("checkout.session.completed", _session()), db, bg=bg_box)
    assert out == {"received": True}
    assert send.await_count == upsert.await_count == event.await_count == 0


@pytest.mark.parametrize("payment_status", ["unpaid", "no_payment_required"])
def test_completed_but_unpaid_makes_no_resend_calls(monkeypatch, seams, payment_status):
    _flag_on(monkeypatch)
    send, upsert, event = seams
    db = _DB()
    bg_box = BackgroundTasks()
    out = _invoke(_event("checkout.session.completed", _session(payment_status=payment_status)), db, bg=bg_box)
    assert out == {"received": True}
    assert not _grant_made(db)
    assert send.await_count == upsert.await_count == event.await_count == 0


def test_other_checkout_kind_makes_no_resend_calls(monkeypatch, seams):
    _flag_on(monkeypatch)
    send, upsert, event = seams
    db = _DB()
    bg_box = BackgroundTasks()
    # A subscription checkout (no live_tracker kind) must never notify a buyer.
    obj = {"id": "cs_sub", "object": "checkout.session", "mode": "subscription",
           "payment_status": "paid", "metadata": {"org_id": "o1", "tier": "coach"}}
    out = _invoke(_event("checkout.session.completed", obj), db, bg=bg_box)
    assert out == {"received": True}
    assert send.await_count == upsert.await_count == event.await_count == 0


def test_no_buyer_email_skips_resend_and_logs_one_warning(monkeypatch, seams, caplog):
    _flag_on(monkeypatch)
    send, upsert, event = seams
    # No customer_details.email, and the user lookup returns nothing -> no email.
    db = _DB(user_row=None)
    bg_box = BackgroundTasks()
    sess = _session(with_customer_email=False)
    with caplog.at_level(logging.WARNING):
        out = _invoke(_event("checkout.session.completed", sess), db, bg=bg_box)
    assert out == {"received": True}
    assert _grant_made(db) and db.committed              # grant stays
    assert send.await_count == upsert.await_count == event.await_count == 0
    assert sum("no email" in r.message.lower() or "no buyer email" in r.message.lower()
               for r in caplog.records) >= 1


def test_user_fallback_email_resolves_the_buyer(monkeypatch, seams):
    _flag_on(monkeypatch)
    send, upsert, event = seams
    # No customer_details, but metadata.user_id resolves to a user row (email, name).
    db = _DB(user_row=("fromuser@example.com", "Casey Byrd"))
    bg_box = BackgroundTasks()
    out = _invoke(_event("checkout.session.completed", _session(with_customer_email=False)), db, bg=bg_box)
    assert out == {"received": True}
    assert send.await_count == 1 and upsert.await_count == 1 and event.await_count == 1
    assert send.await_args.args[0] == "fromuser@example.com"
