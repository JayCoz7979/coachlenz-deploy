"""Admin comp of the $7 Live Tracker unlock:
backend/routers/admin.grant_live_tracker_access.

No DB, no network, no Stripe: the DB is a stub and the endpoint function is called
directly (same approach as the checkout tests in test_live_tracker.py). The entitlement
rules and the /live gate live in test_live_tracker.py; the webhook grant path is in
test_stripe_webhook.py. This file only covers the admin comp path.
"""
import asyncio
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

import backend.routers.admin as admin

pytestmark = pytest.mark.unit

ADMIN = SimpleNamespace(id="admin-1")
ORG_ID = "00000000-0000-0000-0000-0000000000aa"


def _org(**kw):
    base = dict(id=ORG_ID, name="Test HS", live_tracker_purchased_at=None)
    base.update(kw)
    return SimpleNamespace(**base)


class _DB:
    """The org-resolve SELECT returns `org` (via scalars().first() for the email join
    or scalar_one_or_none() for the org_id lookup). UPDATEs are captured; commit counted.
    A None org models 'no such account'."""
    def __init__(self, org):
        self.org = org
        self.updates = []
        self.commits = 0

    async def execute(self, stmt=None, *_a, **_k):
        if stmt is not None and stmt.__class__.__name__ == "Update":
            self.updates.append(stmt.compile().params)
            return SimpleNamespace(rowcount=1)
        return SimpleNamespace(
            scalars=lambda: SimpleNamespace(first=lambda: self.org),
            scalar_one_or_none=lambda: self.org,
        )

    async def commit(self):
        self.commits += 1


def _call(body, db):
    return asyncio.run(admin.grant_live_tracker_access(body, user=ADMIN, db=db))


def test_grant_by_email_sets_the_unlock():
    db = _DB(_org())
    out = _call(admin.LiveTrackerGrant(email="Tre@Example.com"), db)
    assert out["status"] == "granted"
    assert out["org_id"] == ORG_ID
    assert len(db.updates) == 1
    p = db.updates[0]
    assert p["live_tracker_purchased_at"] is not None       # the unlock is stamped
    assert p["live_tracker_checkout_session_id"] == "comp:admin:admin-1"  # auditable marker
    assert db.commits == 1


def test_grant_is_idempotent_when_already_unlocked():
    paid = _org(live_tracker_purchased_at=datetime(2026, 11, 28, tzinfo=timezone.utc))
    db = _DB(paid)
    out = _call(admin.LiveTrackerGrant(email="tre@example.com"), db)
    assert out["status"] == "already_granted"
    assert db.updates == []          # never re-writes / moves an existing grant
    assert db.commits == 0


def test_grant_by_org_id_also_works():
    db = _DB(_org())
    out = _call(admin.LiveTrackerGrant(org_id=ORG_ID), db)
    assert out["status"] == "granted"
    assert len(db.updates) == 1
    assert db.updates[0]["live_tracker_checkout_session_id"] == "comp:admin:admin-1"


def test_unknown_email_is_404_and_writes_nothing():
    db = _DB(None)
    with pytest.raises(HTTPException) as exc:
        _call(admin.LiveTrackerGrant(email="nobody@example.com"), db)
    assert exc.value.status_code == 404
    assert db.updates == []


def test_requires_email_or_org_id():
    db = _DB(_org())
    with pytest.raises(HTTPException) as exc:
        _call(admin.LiveTrackerGrant(), db)
    assert exc.value.status_code == 400
    assert db.updates == []


def test_route_is_admin_gated():
    """The POST /admin/live-tracker/grant route must sit behind require_admin, like
    every other /admin route, so a non-admin gets 404 and never flips the flag."""
    from backend.services.auth import require_admin

    def deps(dependant):
        for d in dependant.dependencies:
            yield d.call
            yield from deps(d)

    route = next(r for r in admin.router.routes
                 if getattr(r, "path", "") == "/admin/live-tracker/grant")
    assert require_admin in set(deps(route.dependant))
