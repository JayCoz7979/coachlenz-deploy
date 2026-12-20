"""
A URL import (Hudl, YouTube, NFHS, direct link) reserves the trial slot and
inserts the game before the worker fetches the film. When the fetch fails
(login-gated Hudl, expired link, dead host) the coach must not lose the trial
game. These tests pin the refund rules:

  - refunded only when the game is a trial game, has no stored film
    (r2_key IS NULL) and has no plays;
  - refunded once (the same UPDATE clears is_trial_game, so a later delete or a
    repeat call cannot hand back a second slot);
  - the worker refunds on a failed URL import and on a dead-lettered URL
    import, never for an uploaded file, and a refund error never masks the
    original failure.
"""
import asyncio
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy.dialects import postgresql

import backend.workers.worker_ingest as wi
from backend.services.trial import refund_failed_import_slot
from backend.workers.worker_ingest import IngestWorker


def _sql(stmt) -> str:
    return str(stmt.compile(dialect=postgresql.dialect())).lower()


class _Result:
    def __init__(self, value):
        self.value = value

    def scalar_one_or_none(self):
        return self.value


class _RefundDB:
    """Records statements. `plays` is the event count, `claimed_org` is what the
    guarded games UPDATE returns (None when the guard matched no row)."""

    def __init__(self, plays=0, claimed_org="org-1"):
        self.plays = plays
        self.claimed_org = claimed_org
        self.executed = []
        self.committed = False

    async def scalar(self, _stmt):
        return self.plays

    async def execute(self, stmt):
        self.executed.append(stmt)
        if len(self.executed) == 1:
            return _Result(self.claimed_org)
        return _Result(None)

    async def commit(self):
        self.committed = True


@pytest.mark.unit
def test_refunds_trial_slot_when_no_film_and_no_plays():
    db = _RefundDB()
    assert asyncio.run(refund_failed_import_slot(db, "g1")) is True
    assert len(db.executed) == 2
    claim, refund = (_sql(s) for s in db.executed)
    # The claim only matches a still-trial game with no stored film, and it
    # clears is_trial_game in the same statement (refund-once guard).
    assert claim.startswith("update games")
    assert "is_trial_game is true" in claim
    assert "r2_key is null" in claim
    assert "set is_trial_game" in claim
    assert "returning games.organization_id" in claim
    # The org counter never goes below zero.
    assert refund.startswith("update organizations")
    assert "trial_games_used - " in refund
    assert "trial_games_used >" in refund
    assert not db.committed  # caller owns the transaction


@pytest.mark.unit
def test_no_refund_when_game_has_plays():
    db = _RefundDB(plays=3)
    assert asyncio.run(refund_failed_import_slot(db, "g1")) is False
    assert db.executed == []


@pytest.mark.unit
def test_no_refund_when_already_refunded_or_film_stored():
    # Guard matched no row: not a trial game, already refunded, or the film is
    # stored (r2_key set). The org counter must not be touched.
    db = _RefundDB(claimed_org=None)
    assert asyncio.run(refund_failed_import_slot(db, "g1")) is False
    assert len(db.executed) == 1


class _Ctx:
    def __init__(self, db):
        self.db = db

    async def __aenter__(self):
        return self.db

    async def __aexit__(self, *_a):
        return False


class _WorkerDB:
    def __init__(self):
        self.executed = []
        self.commits = 0

    async def execute(self, stmt):
        self.executed.append(stmt)

    async def commit(self):
        self.commits += 1


@pytest.mark.unit
def test_failed_url_import_marks_error_then_refunds():
    db = _WorkerDB()
    worker = IngestWorker()
    login_gated = ValueError("Could not capture this Hudl film: login required")
    with patch.object(wi, "AsyncSessionLocal", lambda: _Ctx(db)), \
         patch.object(IngestWorker, "_ingest_from_url_inner", AsyncMock(side_effect=login_gated)), \
         patch("backend.services.trial.refund_failed_import_slot", AsyncMock(return_value=True)) as refund:
        with pytest.raises(ValueError):
            asyncio.run(worker._ingest_from_url("g1", "https://www.hudl.com/video/3/1/abc", "hudl"))
    refund.assert_awaited_once()
    assert refund.await_args.args[1] == "g1"
    sql = [_sql(s) for s in db.executed]
    assert "status" in sql[0] and "error_message" in sql[0]  # marked failed first
    # The coach is told the trial game was not used.
    assert any("concat" in s and "error_message" in s for s in sql[1:])
    assert db.commits == 2


@pytest.mark.unit
def test_failed_url_import_without_refund_leaves_message_alone():
    db = _WorkerDB()
    with patch.object(wi, "AsyncSessionLocal", lambda: _Ctx(db)), \
         patch.object(IngestWorker, "_ingest_from_url_inner", AsyncMock(side_effect=ValueError("boom"))), \
         patch("backend.services.trial.refund_failed_import_slot", AsyncMock(return_value=False)):
        with pytest.raises(ValueError):
            asyncio.run(IngestWorker()._ingest_from_url("g1", "https://example.com/v.mp4", "generic"))
    assert len(db.executed) == 1  # only the status=error update


@pytest.mark.unit
def test_refund_error_does_not_mask_import_failure():
    db = _WorkerDB()
    with patch.object(wi, "AsyncSessionLocal", lambda: _Ctx(db)), \
         patch.object(IngestWorker, "_ingest_from_url_inner", AsyncMock(side_effect=ValueError("original"))), \
         patch("backend.services.trial.refund_failed_import_slot", AsyncMock(side_effect=RuntimeError("db down"))):
        with pytest.raises(ValueError, match="original"):
            asyncio.run(IngestWorker()._ingest_from_url("g1", "https://example.com/v.mp4", "generic"))


@pytest.mark.unit
def test_failed_uploaded_file_ingest_does_not_refund():
    db = _WorkerDB()
    with patch.object(wi, "AsyncSessionLocal", lambda: _Ctx(db)), \
         patch.object(IngestWorker, "_ingest_uploaded_file_inner", AsyncMock(side_effect=ValueError("ffprobe"))), \
         patch.object(IngestWorker, "_refund_failed_import", AsyncMock()) as refund:
        with pytest.raises(ValueError):
            asyncio.run(IngestWorker()._ingest_uploaded_file("g1"))
    refund.assert_not_awaited()


class _Game:
    def __init__(self, status):
        self.status = status
        self.error_message = None


class _DeadDB:
    def __init__(self, game):
        self.game = game

    async def get(self, _model, _pk):
        return self.game

    async def commit(self):
        pass


@pytest.mark.unit
@pytest.mark.parametrize("payload,expect_refund", [
    ({"game_id": "g1", "source_url": "https://www.hudl.com/video/3/1/abc"}, True),
    ({"game_id": "g1"}, False),  # uploaded file: film is stored, keep the slot
])
def test_dead_letter_refunds_only_url_imports(payload, expect_refund):
    db = _DeadDB(_Game("downloading"))
    with patch.object(wi, "AsyncSessionLocal", lambda: _Ctx(db)), \
         patch.object(IngestWorker, "_refund_failed_import", AsyncMock()) as refund:
        asyncio.run(IngestWorker().on_dead_letter(payload, "OOM killed"))
    assert db.game.status == "error"
    assert refund.await_count == (1 if expect_refund else 0)
