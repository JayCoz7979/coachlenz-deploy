"""
Analysis-credit model (pure): locked per-analysis credit costs, bundle catalog, the
spend bucket math, and the 50% margin-floor helper.
"""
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
    # The allotment is spent BEFORE purchased credits, so it is used, not stranded.
    assert C.split_spend(30, 100, 55) == (30, 25)     # 30 included first, then 25 purchased
    assert C.split_spend(30, 100, 29) == (29, 0)      # a 29-credit draw comes entirely from included


def test_allotment_sizing_matches_intent():
    # Coach 30 covers one full standard analysis of any sport (flag 22 / basketball 27 /
    # football 29) per cycle, but not a deep film-grade run (55-60), which is a top-up.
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
    # Annual = monthly x10 ("2 months free"), approved 2026-11-29.
    assert C.SUBSCRIPTION_TIERS["coach"]["annual_cents"] == 29900
    assert C.SUBSCRIPTION_TIERS["athletic_dept"]["annual_cents"] == 99900
    for tier in C.SUBSCRIPTION_TIERS.values():
        assert tier["annual_cents"] == round(tier["monthly_cents"] * 10, -2)
    # No monthly credit grant exists in the model.
    assert not hasattr(C, "PLAN_MONTHLY_CREDITS")
    assert not hasattr(C, "grant_monthly")
