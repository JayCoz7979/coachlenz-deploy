"""Two overlapping refunds for one job must credit the wallet once."""
import asyncio
import inspect
import pathlib
import uuid

import pytest
from sqlalchemy import text
from sqlalchemy.dialects import sqlite
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from backend.models.credits import CreditLedger, OrgCredits
from backend.models.organization import Organization
from backend.services import credits as C


def test_refund_locks_the_wallet_before_the_existing_refund_check():
    src = inspect.getsource(C.refund_for_job)
    assert src.index("_ensure(") < src.index('kind == "refund"')


def test_sqlite_uuid_patch_is_in_place_before_models_bind():
    """conftest replaces Postgres UUID before models import.

    A dashed string round-trip is what the SQLite harness refresh looks up.
    This does not depend on which test file ran first.
    """
    dialect = sqlite.dialect()
    value = uuid.uuid4()
    bound = Organization.id.type.process_bind_param(value, dialect)
    assert bound == str(value)
    assert Organization.id.type.process_result_value(bound, dialect) == value


def test_refund_migration_raises_before_building_the_index():
    root = pathlib.Path(__file__).parents[1] / "migrations"
    files = sorted(root.glob("*credit_refund_ref_unique.sql"))
    assert [p.name for p in files] == ["070_credit_refund_ref_unique.sql"]
    assert not (root / "066_credit_refund_ref_unique.sql").exists()
    sql = files[0].read_text()
    # The pre-deploy read-only check, and the same predicate inside the migration.
    assert (
        "SELECT ref FROM credit_ledger WHERE kind = 'refund' AND ref IS NOT NULL "
        "GROUP BY ref HAVING count(*) > 1"
    ) in sql.replace("''", "'")
    assert "SELECT ref INTO dup_ref" in sql
    assert "WHERE kind = 'refund' AND ref IS NOT NULL" in sql
    assert "HAVING count(*) > 1" in sql
    assert "RAISE EXCEPTION" in sql
    assert sql.index("HAVING count(*) > 1") < sql.index("RAISE EXCEPTION")
    assert sql.index("RAISE EXCEPTION") < sql.index("CREATE UNIQUE INDEX")


@pytest.mark.integration
def test_concurrent_refunds_credit_the_job_once(tmp_path):
    url = f"sqlite+aiosqlite:///{tmp_path / 'wallet.db'}"
    engine = create_async_engine(url, connect_args={"timeout": 30})
    factory = async_sessionmaker(engine, expire_on_commit=False)
    org_id = uuid.uuid4()
    ref = "job-race-1"

    async def _prepare():
        async with engine.begin() as conn:
            await conn.execute(text(
                "CREATE TABLE org_credits ("
                "organization_id VARCHAR PRIMARY KEY, included INTEGER NOT NULL, "
                "purchased INTEGER NOT NULL, updated_at DATETIME)"
            ))
            await conn.execute(text(
                "CREATE TABLE credit_ledger ("
                "id VARCHAR PRIMARY KEY, organization_id VARCHAR NOT NULL, "
                "kind VARCHAR NOT NULL, amount INTEGER NOT NULL, "
                "included_delta INTEGER NOT NULL, purchased_delta INTEGER NOT NULL, "
                "ref VARCHAR, note VARCHAR, created_at DATETIME)"
            ))
            await conn.execute(text(
                "CREATE UNIQUE INDEX ux_credit_ledger_refund_ref "
                "ON credit_ledger (ref) WHERE kind = 'refund' AND ref IS NOT NULL"
            ))
        async with factory() as db:
            db.add(OrgCredits(organization_id=org_id, included=0, purchased=10))
            db.add(CreditLedger(
                organization_id=org_id, kind="spend", amount=-22,
                included_delta=0, purchased_delta=-22, ref=ref, note="analysis"))
            await db.commit()

    async def _once():
        async with factory() as db:
            await C.refund_for_job(db, ref)
            await db.commit()

    async def _race():
        await _prepare()
        await asyncio.gather(_once(), _once())
        async with factory() as db:
            row = await db.get(OrgCredits, org_id)
            refunds = (await db.execute(
                CreditLedger.__table__.select().where(CreditLedger.kind == "refund")
            )).fetchall()
            return row.purchased, len(refunds)

    purchased, refund_rows = asyncio.run(_race())
    assert purchased == 32  # 10 on hand + the 22 that were spent
    assert refund_rows == 1

    asyncio.run(engine.dispose())


async def _wallet_engine(tmp_path, *, with_spend=True, purchased=10, spend_amount=22, ref="job-once-1"):
    """Minimal org_credits + credit_ledger SQLite helper used by the sequential tests."""
    url = f"sqlite+aiosqlite:///{tmp_path / 'wallet-seq.db'}"
    engine = create_async_engine(url, connect_args={"timeout": 30})
    factory = async_sessionmaker(engine, expire_on_commit=False)
    org_id = uuid.uuid4()
    async with engine.begin() as conn:
        await conn.execute(text(
            "CREATE TABLE org_credits ("
            "organization_id VARCHAR PRIMARY KEY, included INTEGER NOT NULL, "
            "purchased INTEGER NOT NULL, updated_at DATETIME)"
        ))
        await conn.execute(text(
            "CREATE TABLE credit_ledger ("
            "id VARCHAR PRIMARY KEY, organization_id VARCHAR NOT NULL, "
            "kind VARCHAR NOT NULL, amount INTEGER NOT NULL, "
            "included_delta INTEGER NOT NULL, purchased_delta INTEGER NOT NULL, "
            "ref VARCHAR, note VARCHAR, created_at DATETIME)"
        ))
        await conn.execute(text(
            "CREATE UNIQUE INDEX ux_credit_ledger_refund_ref "
            "ON credit_ledger (ref) WHERE kind = 'refund' AND ref IS NOT NULL"
        ))
    async with factory() as db:
        db.add(OrgCredits(organization_id=org_id, included=0, purchased=purchased))
        if with_spend:
            db.add(CreditLedger(
                organization_id=org_id, kind="spend", amount=-spend_amount,
                included_delta=0, purchased_delta=-spend_amount, ref=ref, note="analysis"))
        await db.commit()
    return engine, factory, org_id, ref


@pytest.mark.integration
def test_refund_for_job_credits_once_on_repeated_calls(tmp_path):
    """A second refund_for_job on the same ref must not credit the wallet again."""
    async def _run():
        engine, factory, org_id, ref = await _wallet_engine(tmp_path)
        async with factory() as db:
            await C.refund_for_job(db, ref)
            await db.commit()
        async with factory() as db:
            await C.refund_for_job(db, ref)
            await db.commit()
        async with factory() as db:
            row = await db.get(OrgCredits, org_id)
            refunds = (await db.execute(
                CreditLedger.__table__.select().where(CreditLedger.kind == "refund")
            )).fetchall()
            purchased = row.purchased
        await engine.dispose()
        return purchased, len(refunds)

    purchased, refund_rows = asyncio.run(_run())
    assert purchased == 32  # 10 on hand + the 22 that were spent, once
    assert refund_rows == 1


@pytest.mark.integration
def test_refund_for_job_is_noop_without_a_spend_row(tmp_path):
    """No spend row for the job means no refund ledger row and no wallet change."""
    async def _run():
        engine, factory, org_id, ref = await _wallet_engine(tmp_path, with_spend=False)
        async with factory() as db:
            await C.refund_for_job(db, ref)
            await db.commit()
        async with factory() as db:
            row = await db.get(OrgCredits, org_id)
            refunds = (await db.execute(
                CreditLedger.__table__.select().where(CreditLedger.kind == "refund")
            )).fetchall()
            ledger = (await db.execute(CreditLedger.__table__.select())).fetchall()
            purchased = row.purchased
        await engine.dispose()
        return purchased, len(refunds), len(ledger)

    purchased, refund_rows, ledger_rows = asyncio.run(_run())
    assert purchased == 10
    assert refund_rows == 0
    assert ledger_rows == 0
