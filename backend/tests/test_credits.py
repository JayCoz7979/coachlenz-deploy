"""
Analysis-credit model (pure): locked per-analysis credit costs, bundle catalog, the
spend bucket math, and the 50% margin-floor helper.
"""
import asyncio
from types import SimpleNamespace

from backend.services import credits as C


def test_split_spend_bucket_order_and_insufficient():
    assert C.split_spend(0, 30, 29) == (0, 29)       # drawn from the purchased wallet
    assert C.split_spend(0, 0, 1) is None
    assert C.split_spend(0, 28, 29) is None          # one short
    assert C.split_spend(5, 5, 0) == (0, 0)


def test_monthly_included_allotment_config_and_spend_order():
    # F1: the subscription funds a monthly `included` allotment (Jay, 2026-09-23).
    # Updated 2026-11-29 (approved pricing change): Coach 30, Athletic Dept 120.
    assert C.MONTHLY_INCLUDED["coach"] == 30
    assert C.MONTHLY_INCLUDED["athletic_dept"] == 120
    # On a STANDARD run the allotment is spent BEFORE purchased credits.
    assert C.split_spend(30, 100, 29) == (29, 0)      # a 29-credit draw comes entirely from included


# ── Deep analysis is paid with credit bundles (approved terms): a deep run NEVER
#    draws plan (included) credits, and is refused with 402 when purchased is short. ──

def test_deep_split_draws_purchased_only():
    assert C.split_spend(30, 100, 55, purchased_only=True) == (0, 55)
    assert C.split_spend(120, 60, 60, purchased_only=True) == (0, 60)
    # Plenty of plan credits but too few purchased -> refused, plan credits never used.
    assert C.split_spend(120, 54, 55, purchased_only=True) is None
    assert C.split_spend(120, 0, 55, purchased_only=True) is None
    # Standard runs are unchanged (included first).
    assert C.split_spend(120, 0, 29) == (29, 0)


def test_deep_run_spends_only_purchased_credits(monkeypatch):
    row = _wallet(monkeypatch, included=120, purchased=100)
    db = _FakeDB()
    asyncio.run(C.charge_analysis(db, "org", C.credits_for("football", deep=True), ref="j1", deep=True))
    assert (row.included, row.purchased) == (120, 45)        # 55 from bundles, plan untouched
    led = db.added[-1]
    assert led.included_delta == 0 and led.purchased_delta == -55
    # A standard run still uses the plan credits first.
    asyncio.run(C.charge_analysis(db, "org", 29, ref="j2", deep=False))
    assert (row.included, row.purchased) == (91, 45)


def test_deep_run_returns_402_when_purchased_short(monkeypatch):
    import pytest
    from fastapi import HTTPException
    for inc in (30, 120):                                    # Coach / AD plan credits
        row = _wallet(monkeypatch, included=inc, purchased=54)
        db = _FakeDB()
        with pytest.raises(HTTPException) as e:
            asyncio.run(C.charge_analysis(db, "org", 55, ref="j", deep=True))
        assert e.value.status_code == 402
        assert e.value.detail == "Deep analysis is paid with credit bundles."
        assert (row.included, row.purchased) == (inc, 54)    # nothing drawn
        assert db.added == []
    # Low-level spend agrees: purchased_only refuses even with a full plan pool.
    row = _wallet(monkeypatch, included=120, purchased=0)
    assert asyncio.run(C.spend(_FakeDB(), "org", 55, ref="j", purchased_only=True)) is False
    assert row.included == 120


def test_standard_run_short_keeps_generic_402(monkeypatch):
    import pytest
    from fastapi import HTTPException
    _wallet(monkeypatch, included=10, purchased=5)

    async def _bal(db, org_id):
        return {"balance": 15}

    monkeypatch.setattr(C, "balance", _bal)
    with pytest.raises(HTTPException) as e:
        asyncio.run(C.charge_analysis(_FakeDB(), "org", 29, ref="j", deep=False))
    assert e.value.status_code == 402 and "needs 29 credits" in e.value.detail


def test_allotment_sizing_matches_intent():
    # Coach 30 covers one full standard analysis of any sport (flag 22 / basketball 27 /
    # football 29) per cycle. Deep runs (55-60) are paid with credit bundles only.
    assert C.MONTHLY_INCLUDED["coach"] >= max(C.STANDARD_CREDITS.values())
    assert C.MONTHLY_INCLUDED["coach"] < min(C.DEEP_GRADE_CREDITS.values())
    # AD 120 (shared school pool) covers several full standard analyses per cycle.
    assert C.MONTHLY_INCLUDED["athletic_dept"] >= 4 * max(C.STANDARD_CREDITS.values())


def test_segment_credits_are_prorated_and_margin_neutral():
    # Football deep = 55. A 12-min slice of a 48-min game = 25% -> ceil(55*.25)=14.
    assert C.segment_credits("football", deep=True, full_seconds=48 * 60, segment_seconds=12 * 60) == 14
    # Basketball deep = 60. Half the film -> 30.
    assert C.segment_credits("basketball", deep=True, full_seconds=3600, segment_seconds=1800) == 30
    # A tiny slice is floored (never charged near-zero).
    assert C.segment_credits("football", deep=True, full_seconds=97 * 60, segment_seconds=5 * 60) == C.SEGMENT_MIN_CREDITS
    # A full-length "segment" is never more than the full run.
    assert C.segment_credits("football", deep=True, full_seconds=2880, segment_seconds=2880) == 55
    # Unknown film length -> fall back to the full cost (no unfair discount).
    assert C.segment_credits("football", deep=True, full_seconds=None, segment_seconds=720) == 55
    assert C.segment_credits("football", deep=True, full_seconds=0, segment_seconds=720) == 55


def test_locked_credit_costs():
    # Standard by sport
    assert C.credits_for(sport="football", deep=False, is_rerun=False) == 29
    assert C.credits_for(sport="basketball", deep=False, is_rerun=False) == 27
    assert C.credits_for(sport="flag", deep=False, is_rerun=False) == 22
    # Deep + grade by sport
    assert C.credits_for(sport="football", deep=True, is_rerun=False) == 55
    assert C.credits_for(sport="basketball", deep=True, is_rerun=False) == 60  # provisional
    # A re-run is NOT discounted: re-detection re-executes the full pipeline, so it
    # costs the full price of its type (never a flat 9 that would sell it below cost).
    # Regenerating the report from stored events is the free path, not this.
    assert C.credits_for(sport="football", deep=True, is_rerun=True) == 55
    assert C.credits_for(sport="football", deep=False, is_rerun=True) == 29
    # Unknown sport falls back to the football cost (safe, highest)
    assert C.credits_for(sport="soccer", deep=False, is_rerun=False) == 29
    assert C.credits_for(sport=None, deep=True, is_rerun=False) == 55


def test_bundles_catalog_and_descending_per_credit():
    assert C.BUNDLES["starter"] == (30, 2900)
    assert C.BUNDLES["sideline"] == (100, 8900)
    assert C.BUNDLES["season"] == (250, 19900)
    assert C.BUNDLES["program"] == (500, 36900)
    assert C.BUNDLES["department"] == (1000, 69900)
    # Per-credit price must fall as bundles get bigger.
    per = [p / c for c, p in C.BUNDLES.values()]
    assert per == sorted(per, reverse=True)
    # Cheapest credit is the Department price used for the margin floor.
    assert round(min(per) / 100, 2) == C.FLOOR_CREDIT_PRICE


def test_margin_floor_ceilings():
    # Max compute cost per run to hold 50% at the cheapest ($0.70) credit price.
    assert C.max_cogs_at_floor(29) == 10.15    # standard football
    assert C.max_cogs_at_floor(55) == 19.25    # deep+grade football
    assert C.max_cogs_at_floor(9) == 3.15      # re-analysis
    assert C.MARGIN_FLOOR == 0.50
    assert C.MARGIN_FAIL == 0.40


def test_margin_verdict_bands():
    # Deep+grade football = 55 credits -> $38.50 revenue at the $0.70 floor.
    # pass >= 50%, watch 40-50%, fail < 40%.
    assert C.margin_verdict(10.0, 55) == "pass"      # ~74% margin
    assert C.margin_verdict(19.25, 55) == "pass"     # exactly 50% (floor)
    assert C.margin_verdict(21.0, 55) == "watch"     # ~45% (thin)
    assert C.margin_verdict(25.0, 55) == "fail"      # ~35% (loss risk)
    assert C.margin_verdict(5.0, 0) == "no_data"


def test_subscription_tiers_are_access_only():
    assert C.SUBSCRIPTION_TIERS["coach"]["monthly_cents"] == 2999
    assert C.SUBSCRIPTION_TIERS["athletic_dept"]["monthly_cents"] == 9999
    # Annual prices approved 2026-11-29: Coach $299/yr, Athletic Dept $999/yr.
    assert C.SUBSCRIPTION_TIERS["coach"]["annual_cents"] == 29900
    assert C.SUBSCRIPTION_TIERS["athletic_dept"]["annual_cents"] == 99900
    # No monthly credit grant exists in the model.
    assert not hasattr(C, "PLAN_MONTHLY_CREDITS")
    assert not hasattr(C, "grant_monthly")


# ── Rollover rules (Jason, 2026-11-29): monthly plan credits reset each cycle with no
#    rollover; purchased bundle credits roll over and never expire at cycle reset. ──

class _FakeDB:
    def __init__(self):
        self.added = []

    def add(self, obj):
        self.added.append(obj)


def _wallet(monkeypatch, included, purchased):
    row = SimpleNamespace(included=included, purchased=purchased)

    async def _ensure(db, org_id):
        return row

    async def _row(db, org_id, lock=False):
        return row

    monkeypatch.setattr(C, "_ensure", _ensure)
    monkeypatch.setattr(C, "_row", _row)
    return row


def test_reset_included_is_a_set_not_an_add():
    assert C.reset_included(12, 30) == 30     # unused 12 do NOT roll over to 42
    assert C.reset_included(0, 120) == 120
    assert C.reset_included(120, 120) == 120  # never stacks
    assert C.reset_included(7, 0) == 0        # no allotment for the tier


def test_monthly_credits_reset_without_rollover(monkeypatch):
    for tier, allot in C.MONTHLY_INCLUDED.items():
        row = _wallet(monkeypatch, included=allot, purchased=0)
        db = _FakeDB()
        asyncio.run(C.spend(db, "org", 9, ref="job-1"))       # partly used this cycle
        assert row.included == allot - 9
        asyncio.run(C.grant_monthly_allotment(db, "org", tier))  # renewal
        assert row.included == allot                         # back to plan, not allot + leftover
        asyncio.run(C.grant_monthly_allotment(db, "org", tier))  # duplicate renewal event
        assert row.included == allot                         # still no stacking


def test_purchased_credits_roll_over_across_cycle_resets(monkeypatch):
    row = _wallet(monkeypatch, included=30, purchased=0)
    db = _FakeDB()
    asyncio.run(C.add_credits(db, "org", 100))               # bundle, no ref -> no dup query
    assert row.purchased == 100
    for _ in range(3):                                       # three renewals in a row
        asyncio.run(C.grant_monthly_allotment(db, "org", "coach"))
        assert row.purchased == 100                          # never expire at reset
        assert row.included == 30
    # Spending uses monthly credits first, so the bundle balance is preserved longest.
    asyncio.run(C.spend(db, "org", 55, ref="job-2"))
    assert (row.included, row.purchased) == (0, 75)
    asyncio.run(C.grant_monthly_allotment(db, "org", "coach"))
    assert (row.included, row.purchased) == (30, 75)         # leftover purchased carries over


def test_cancel_drops_monthly_but_keeps_purchased(monkeypatch):
    row = _wallet(monkeypatch, included=120, purchased=40)
    asyncio.run(C.forfeit(_FakeDB(), "org"))
    assert (row.included, row.purchased) == (0, 40)


def test_refund_after_reset_does_not_roll_over_monthly_credits():
    # Same cycle: the whole spend comes back to its original buckets.
    assert C.refund_split(30, 25, reset_since_spend=False) == (30, 25)
    # The included bucket was reset/forfeited after the spend: those monthly credits
    # belonged to a finished cycle, so only the purchased part is returned.
    assert C.refund_split(30, 25, reset_since_spend=True) == (0, 25)
    assert C.refund_split(0, 29, reset_since_spend=True) == (0, 29)


# ── Annual subscribers (Jason, 2026-11-29): the same monthly allotment (Coach 30,
#    AD 120 shared pool) is granted and reset EVERY MONTH, not given as a yearly pool. ──

def test_annual_reset_due_once_per_month_and_never_for_monthly_subs():
    assert C.annual_reset_due("annual", None, "2026-12") is True
    assert C.annual_reset_due("annual", "2026-12", "2026-12") is False   # already this month
    assert C.annual_reset_due("annual", "2026-11", "2026-12") is True    # new month
    # Monthly subs are reset by their monthly invoice, never by the annual sweep.
    assert C.annual_reset_due("monthly", None, "2026-12") is False
    assert C.annual_reset_due(None, None, "2026-12") is False


def test_annual_subscribers_get_monthly_allotment_not_a_yearly_pool(monkeypatch):
    from datetime import datetime
    for tier, allot in C.MONTHLY_INCLUDED.items():
        row = _wallet(monkeypatch, included=0, purchased=50)
        db = _FakeDB()
        asyncio.run(C.grant_monthly_allotment(db, "org", tier))       # annual checkout
        assert row.included == allot                                  # one month, not 12x
        last = C.allotment_cycle(datetime(2026, 11, 29))
        for i in range(12):                                           # the next 12 months
            cycle = C.allotment_cycle(datetime(2026 + (11 + i) // 12, (11 + i) % 12 + 1, 1))
            assert asyncio.run(C.spend(db, "org", 9, ref=f"job-{i}"))
            assert row.included == allot - 9                          # partly used
            assert C.annual_reset_due("annual", last, cycle)
            asyncio.run(C.grant_monthly_allotment(db, "org", tier))
            last = cycle
            assert row.included == allot                              # reset, no rollover
            assert not C.annual_reset_due("annual", last, cycle)      # no 2nd reset this month
        assert last == "2027-11"
        assert row.purchased == 50                                    # bundles untouched


def test_annual_reset_helper_skips_when_month_already_reset(monkeypatch):
    from backend.routers import billing as B

    grants = []

    async def _grant(db, org_id, tier):
        grants.append(tier)

    monkeypatch.setattr(C, "grant_monthly_allotment", _grant)

    async def _ensure(db, org_id):
        return SimpleNamespace(included=0, purchased=0)

    monkeypatch.setattr(C, "_ensure", _ensure)

    class _Res:
        def __init__(self, hit):
            self.hit = hit

        def scalar_one_or_none(self):
            return 1 if self.hit else None

    class _DB(_FakeDB):
        def __init__(self, hit):
            super().__init__()
            self.hit = hit

        async def execute(self, *_a, **_k):
            return _Res(self.hit)

    # Not reset yet this month -> reset to the monthly allotment + record the marker.
    db = _DB(hit=False)
    assert asyncio.run(B._reset_annual_allotment(db, "org", "coach", "annual", "2026-12"))
    assert grants == ["coach"] and len(db.added) == 1
    # Already reset this month (checkout, cron, or yearly invoice) -> no second refill.
    db = _DB(hit=True)
    assert not asyncio.run(B._reset_annual_allotment(db, "org", "coach", "annual", "2026-12"))
    assert grants == ["coach"] and db.added == []
    # Checkout already granted -> only the month marker is written, no second grant.
    db = _DB(hit=False)
    assert asyncio.run(B._reset_annual_allotment(db, "org", "athletic_dept", "annual",
                                                 "2026-12", already_granted=True))
    assert grants == ["coach"] and len(db.added) == 1
    # Monthly subscribers are never touched by the annual path.
    db = _DB(hit=False)
    assert not asyncio.run(B._reset_annual_allotment(db, "org", "coach", "monthly", "2026-12"))
    assert grants == ["coach"]


def test_annual_reset_locks_wallet_before_marker_check(monkeypatch):
    # QA #5: the wallet row must be locked (SELECT ... FOR UPDATE via _ensure) BEFORE
    # the same-month marker is read, so concurrent resets serialize and the second one
    # sees the first one's marker instead of resetting the month again.
    from backend.routers import billing as B

    calls = []
    state = {"marker": None}

    async def _ensure(db, org_id):
        calls.append("lock")
        return SimpleNamespace(included=0, purchased=0)

    async def _last(db, org_id, cycle):
        calls.append("marker")
        return state["marker"]

    async def _grant(db, org_id, tier):
        calls.append("grant")

    monkeypatch.setattr(C, "_ensure", _ensure)
    monkeypatch.setattr(C, "grant_monthly_allotment", _grant)
    monkeypatch.setattr(B, "_last_reset_cycle", _last)

    db = _FakeDB()
    assert asyncio.run(B._reset_annual_allotment(db, "org", "coach", "annual", "2026-12"))
    assert calls == ["lock", "marker", "grant"]
    # The racing second reset: once it gets the lock it sees the committed marker.
    state["marker"] = "2026-12"
    calls.clear()
    assert not asyncio.run(B._reset_annual_allotment(db, "org", "coach", "annual", "2026-12"))
    assert calls == ["lock", "marker"]                      # locked, checked, no 2nd grant
    # Monthly subs are filtered out before any lock is taken.
    calls.clear()
    assert not asyncio.run(B._reset_annual_allotment(db, "org", "coach", "monthly", "2026-12"))
    assert calls == []


def test_verify_stripe_prices_expects_all_four_prices():
    # QA #4: the guard must check monthly AND annual prices for both self-serve tiers.
    import importlib.util
    from pathlib import Path
    path = Path(__file__).resolve().parents[2] / "scripts" / "verify_stripe_prices.py"
    spec = importlib.util.spec_from_file_location("verify_stripe_prices", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    got = {k: (v["usd"], v["interval"]) for k, v in mod.EXPECTED.items()}
    assert got == {
        "STRIPE_PRICE_COACH": (29.99, "month"),
        "STRIPE_PRICE_ATHLETIC_DEPT": (99.99, "month"),
        "STRIPE_PRICE_COACH_ANNUAL": (299, "year"),
        "STRIPE_PRICE_ATHLETIC_DEPT_ANNUAL": (999, "year"),
    }
    # And they agree with the cents in services/credits.py.
    assert round(got["STRIPE_PRICE_COACH"][0] * 100) == C.SUBSCRIPTION_TIERS["coach"]["monthly_cents"]
    assert round(got["STRIPE_PRICE_ATHLETIC_DEPT"][0] * 100) == C.SUBSCRIPTION_TIERS["athletic_dept"]["monthly_cents"]
    assert got["STRIPE_PRICE_COACH_ANNUAL"][0] * 100 == C.SUBSCRIPTION_TIERS["coach"]["annual_cents"]
    assert got["STRIPE_PRICE_ATHLETIC_DEPT_ANNUAL"][0] * 100 == C.SUBSCRIPTION_TIERS["athletic_dept"]["annual_cents"]


def test_included_credits_are_keyed_by_tier_not_price_id():
    # HOLD released (Jason, 2026-11-30): no paying subscribers today, so credits stay
    # keyed by tier name. No migration or grandfathering by Stripe price ID.
    assert set(C.MONTHLY_INCLUDED) == {"coach", "athletic_dept"}
    assert set(C.MONTHLY_INCLUDED) == set(C.SUBSCRIPTION_TIERS)
    assert not any(k.startswith("price_") for k in C.MONTHLY_INCLUDED)
