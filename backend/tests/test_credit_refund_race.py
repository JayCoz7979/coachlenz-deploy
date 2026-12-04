"""Two overlapping refunds for one job must credit the wallet once."""
import asyncio
import inspect
import uuid

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from backend.models.credits import CreditLedger, OrgCredits
from backend.services import credits as C


def test_refund_locks_the_wallet_before_the_existing_refund_check():
    src = inspect.getsource(C.refund_for_job)
    assert src.index("_ensure(") < src.index('kind == "refund"')


def _sqlite_uuid_columns():
    """Match the integration harness: Postgres UUID columns become CHAR before
    the mapper is configured. Doing it the other way around makes a later
    refresh of Organization fail in the same pytest process."""
    import uuid as uuidlib

    from sqlalchemy.types import CHAR, TypeDecorator

    from backend.models.base import Base

    class GUID(TypeDecorator):
        impl = CHAR
        cache_ok = True

        def load_dialect_impl(self, dialect):
            return dialect.type_descriptor(CHAR(32))

        def process_bind_param(self, value, dialect):
            if value is None:
                return None
            return value.hex if isinstance(value, uuidlib.UUID) else uuidlib.UUID(str(value)).hex

        def process_result_value(self, value, dialect):
            return None if value is None else uuidlib.UUID(str(value))

    for table in Base.metadata.tables.values():
        for col in table.columns:
            if col.type.__class__.__name__ == "UUID":
                col.type = GUID()


@pytest.mark.integration
def test_concurrent_refunds_credit_the_job_once(tmp_path):
    _sqlite_uuid_columns()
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
