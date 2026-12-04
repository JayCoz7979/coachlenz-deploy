"""
QA #2: annual subscribers get the monthly allotment every month.

Covers POST /billing/allotment/run-monthly (the endpoint the scheduled GitHub Actions
cron calls at 00:05 UTC on the 1st: auth, per-org reset/skip, commits) and the
annual-vs-monthly routing of invoice.payment_succeeded. No live DB or Stripe: a fake
session plus signed webhook payloads (same scheme as test_stripe_webhook).
"""
import asyncio
import time
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from backend.config import settings
from backend.routers import billing as B
from backend.services import credits as C
from backend.tests.test_stripe_webhook import _FakeRequest, _event, _sign

CRON_KEY = "cron-test-key"


class _Scalars:
    def __init__(self, rows):
        self._rows = rows

    def all(self):
        return self._rows


class _Res:
    def __init__(self, rows=None, one=None):
        self._rows = rows or []
        self._one = one

    def scalars(self):
        return _Scalars(self._rows)

    def scalar_one_or_none(self):
        return self._one


class _DB:
    def __init__(self, rows=None, one=None):
        self.rows, self.one = rows, one
        self.added, self.commits = [], 0

    def add(self, obj):
        self.added.append(obj)

    async def flush(self):
        pass

    async def commit(self):
        self.commits += 1

    async def rollback(self):
        pass

    async def execute(self, *_a, **_k):
        return _Res(rows=self.rows, one=self.one)


def _org(oid, tier, interval="annual"):
    return SimpleNamespace(id=oid, subscription_tier=tier, billing_interval=interval)


@pytest.fixture
def grants(monkeypatch):
    log = []

    async def _grant(db, org_id, tier):
        log.append((org_id, tier))

    async def _ensure(db, org_id):
        return SimpleNamespace(included=0, purchased=0)

    monkeypatch.setattr(C, "grant_monthly_allotment", _grant)
    monkeypatch.setattr(C, "_ensure", _ensure)
    return log


# ── Endpoint auth ──

@pytest.mark.parametrize("secret,key", [("", ""), ("", "anything"), (CRON_KEY, ""), (CRON_KEY, "wrong")])
def test_run_monthly_rejects_without_valid_cron_key(monkeypatch, secret, key):
    monkeypatch.setattr(settings, "RECAP_CRON_SECRET", secret)
    with pytest.raises(HTTPException) as e:
        asyncio.run(B.allotment_run_monthly(key=key, db=_DB()))
    assert e.value.status_code == 403


# ── Endpoint behavior ──

def test_run_monthly_resets_due_annual_orgs_and_skips_already_reset(monkeypatch, grants):
    monkeypatch.setattr(settings, "RECAP_CRON_SECRET", CRON_KEY)
    done = {"b"}                                       # org b was already reset this month

    async def _last(db, org_id, cycle):
        return cycle if org_id in done else None

    monkeypatch.setattr(B, "_last_reset_cycle", _last)
    db = _DB(rows=[_org("a", "coach"), _org("b", "athletic_dept"), _org("c", "athletic_dept")])
    out = asyncio.run(B.allotment_run_monthly(key=CRON_KEY, db=db))
    assert out["cycle"] == C.allotment_cycle(__import__("datetime").datetime.utcnow())
    assert (out["eligible_orgs"], out["reset"], out["skipped"]) == (3, 2, 1)
    assert grants == [("a", "coach"), ("c", "athletic_dept")]   # monthly amount, not 12x
    assert db.commits == 3                             # one per org (releases the row lock)
    markers = [o for o in db.added if getattr(o, "phase", None) == "allotment_reset"]
    assert [m.detail["cycle"] for m in markers] == [out["cycle"]] * 2


def test_run_monthly_rerun_same_month_is_a_noop(monkeypatch, grants):
    monkeypatch.setattr(settings, "RECAP_CRON_SECRET", CRON_KEY)

    async def _last(db, org_id, cycle):
        return cycle                                   # everyone already reset this month

    monkeypatch.setattr(B, "_last_reset_cycle", _last)
    out = asyncio.run(B.allotment_run_monthly(key=CRON_KEY, db=_DB(rows=[_org("a", "coach")])))
    assert (out["reset"], out["skipped"]) == (0, 1) and grants == []


def test_run_monthly_never_resets_a_monthly_sub(monkeypatch, grants):
    # The SQL filters to annual subs; even if a monthly row slipped through, the helper
    # refuses it (monthly subs are reset by their monthly invoice only).
    monkeypatch.setattr(settings, "RECAP_CRON_SECRET", CRON_KEY)

    async def _last(db, org_id, cycle):
        return None

    monkeypatch.setattr(B, "_last_reset_cycle", _last)
    out = asyncio.run(B.allotment_run_monthly(key=CRON_KEY, db=_DB(rows=[_org("m", "coach", "monthly")])))
    assert (out["reset"], out["skipped"]) == (0, 1) and grants == []


# ── invoice.payment_succeeded routing: annual vs monthly ──

def _invoice(db):
    body = _event("invoice.payment_succeeded",
                  {"customer": "cus_1", "subscription": "sub_1", "id": "in_1"}, event_id="evt_inv")
    return asyncio.run(B.stripe_webhook(_FakeRequest(body.encode()),
                                        stripe_signature=_sign(body, int(time.time())), db=db))


def _spy_reset(monkeypatch):
    calls = []

    async def _reset(db, org_id, tier, interval, cycle, already_granted=False):
        calls.append((org_id, tier, interval, cycle))
        return True

    monkeypatch.setattr(B, "_reset_annual_allotment", _reset)
    return calls


def test_invoice_for_monthly_sub_resets_via_grant(monkeypatch, grants):
    resets = _spy_reset(monkeypatch)
    out = _invoice(_DB(one=_org("m", "coach", "monthly")))
    assert out == {"received": True}
    assert grants == [("m", "coach")]                  # monthly invoice drives the reset
    assert resets == []                                # annual path not used


def test_invoice_for_annual_sub_routes_to_monthly_guarded_reset(monkeypatch, grants):
    resets = _spy_reset(monkeypatch)
    out = _invoice(_DB(one=_org("y", "athletic_dept", "annual")))
    assert out == {"received": True}
    assert grants == []                                # never a direct (unguarded) refill
    assert len(resets) == 1
    org_id, tier, interval, cycle = resets[0]
    assert (org_id, tier, interval) == ("y", "athletic_dept", "annual")
    # Keyed to the UTC calendar month, not the billing anniversary.
    assert cycle == C.allotment_cycle(__import__("datetime").datetime.utcnow())
