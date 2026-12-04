"""
Athletic Dept fair-use cap: WARN ONLY, NEVER BLOCK (Jason, 2026-11-30).

Completed analysis jobs over the trailing 365 days: 59 -> no warning, 60 -> warning,
75 and 76 -> warning and the request still succeeds (no 402, no hard stop). Other
tiers never warn. Counting is fail-open. No live DB: a fake session returns the count.
"""
import asyncio
import inspect
from types import SimpleNamespace

import pytest
from sqlalchemy.dialects import postgresql

from backend.services import fair_use as F


class _Res:
    def __init__(self, n):
        self._n = n

    def scalar_one(self):
        return self._n


class _CountDB:
    """Fake session: every execute() returns the given completed-games count."""

    def __init__(self, n, boom=False):
        self.n, self.boom, self.statements = n, boom, []

    async def execute(self, stmt):
        if self.boom:
            raise RuntimeError("db down")
        self.statements.append(stmt)
        return _Res(self.n)


def _org(tier="athletic_dept"):
    return SimpleNamespace(id="org-1", subscription_tier=tier)


def _run(coro):
    return asyncio.run(coro)


# ── Pure threshold ──────────────────────────────────────────────────────────

def test_59_games_no_warning():
    assert F.fair_use_warning("athletic_dept", 59) is None


def test_60_games_warns():
    w = F.fair_use_warning("athletic_dept", 60)
    assert w is not None
    assert w["blocking"] is False
    assert w["games_last_365_days"] == 60
    assert w["cta_url"] == "/settings/billing#credit-bundles"
    assert "buy more credits anytime" in w["message"]


@pytest.mark.parametrize("n", [75, 76, 200])
def test_75_76_and_beyond_still_warn_never_block(n):
    w = F.fair_use_warning("athletic_dept", n)
    assert w is not None and w["blocking"] is False and w["level"] == "warning"


def test_warning_copy_has_no_contact_us():
    msg = F.fair_use_warning("athletic_dept", 80)["message"].lower()
    assert "contact" not in msg and "sales" not in msg


@pytest.mark.parametrize("tier", ["coach", "trial", "", None])
def test_other_tiers_never_warn(tier):
    assert F.fair_use_warning(tier, 500) is None


# ── Async notice (what the analysis response and /credits attach) ───────────

@pytest.mark.parametrize("n,warns", [(59, False), (60, True), (75, True), (76, True)])
def test_notice_from_db_count(n, warns):
    w = _run(F.fair_use_notice(_CountDB(n), _org()))
    assert (w is not None) is warns
    if warns:
        assert w["games_last_365_days"] == n


def test_notice_skips_count_for_non_ad():
    db = _CountDB(500)
    assert _run(F.fair_use_notice(db, _org("coach"))) is None
    assert db.statements == []


def test_notice_is_fail_open():
    # A counting error must never fail the analysis request: no warning, no raise.
    assert _run(F.fair_use_notice(_CountDB(0, boom=True), _org())) is None


def test_count_query_filters_completed_ai_detect_trailing_365_days():
    db = _CountDB(3)
    assert _run(F.completed_games_last_365(db, "org-1")) == 3
    sql = str(db.statements[0].compile(dialect=postgresql.dialect())).lower()
    assert "jobs.job_type" in sql and "jobs.status" in sql
    assert "jobs.created_at >=" in sql and "jobs.organization_id" in sql
    assert "dry_run" in sql and "test" in sql


# ── The analysis request still succeeds at 60 / 75 / 76 ─────────────────────

def test_fair_use_module_never_raises_http_errors():
    src = inspect.getsource(F)
    assert "HTTPException" not in src and "402" not in src


def test_ai_detect_attaches_warning_after_commit_on_success_response():
    import backend.routers.ai_detect as ai

    src = inspect.getsource(ai.trigger_auto_detect)
    commit_pos = src.rfind("await db.commit()")
    notice_pos = src.find("fair_use_notice(db, org)")
    ret_pos = src.find('"fair_use_warning": warning')
    assert commit_pos != -1 and notice_pos != -1 and ret_pos != -1
    # The job is committed BEFORE the count, and the warning rides on the
    # "queued" (success) response, so the run is never blocked by it.
    assert commit_pos < notice_pos < ret_pos
    assert '"status": "queued"' in src[notice_pos:]
