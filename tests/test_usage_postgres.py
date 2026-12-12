"""PostgreSQL-only tests for the usage ledger and delivery outbox.

These tests use an isolated Testcontainers PostgreSQL instance. They skip with
an explicit reason when Testcontainers or a working Docker daemon is absent;
they never fall back to SQLite or a configured application database.
"""

from __future__ import annotations

import importlib.util
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
import pytest_asyncio
from sqlalchemy import inspect, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.domain.recovery.usage_ledger import UsageLedger, UsageReportingStatus
from app.domain.recovery.usage_outbox import UsageOutbox, UsageOutboxStatus
from app.services.recovery.usage_outbox_worker import UsageOutboxWorker


@pytest.fixture(scope="module")
def pg_url():
    """Start a throwaway PostgreSQL container, or skip clearly if unavailable."""
    pytest.importorskip("testcontainers.postgres", reason="testcontainers is required for PostgreSQL tests")
    from testcontainers.postgres import PostgresContainer

    try:
        import docker

        docker_client = docker.from_env()
        docker_client.ping()
        docker_client.close()
        container = PostgresContainer("postgres:16-alpine")
        container.start()
    except Exception as exc:
        pytest.skip(f"PostgreSQL tests require Docker and an available postgres:16-alpine image: {exc}")
    try:
        url = container.get_connection_url()
        yield url.replace("postgresql+psycopg2://", "postgresql+asyncpg://")
    finally:
        container.stop()


@pytest_asyncio.fixture
async def db(pg_url):
    engine = create_async_engine(pg_url)
    async with engine.begin() as conn:
        await conn.execute(text("CREATE TABLE tenant (id UUID PRIMARY KEY)"))
        await conn.execute(text("CREATE TABLE recovery_outcome (id UUID PRIMARY KEY)"))
        migration_path = Path(__file__).parents[1] / "alembic" / "versions" / "20261212_01_add_usage_ledger_and_outbox.py"
        spec = importlib.util.spec_from_file_location("usage_migration", migration_path)
        migration = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(migration)

        def upgrade(sync_connection):
            from alembic.migration import MigrationContext
            from alembic.operations import Operations

            with Operations.context(MigrationContext.configure(sync_connection)):
                migration.upgrade()

        await conn.run_sync(upgrade)
    yield async_sessionmaker(engine, expire_on_commit=False)
    await engine.dispose()


async def add_ledger(session, tenant_id, outcome_id, *, status=UsageOutboxStatus.PENDING):
    ledger_id = uuid.uuid4()
    ledger = UsageLedger(
        id=ledger_id,
        tenant_id=tenant_id,
        recovery_outcome_id=outcome_id,
        ariv_billing_customer_id=f"cus_ariv_{tenant_id.hex}",
        currency="USD",
        recovered_amount_minor=1234,
        meter_value="12.34",
        meter_event_identifier=f"ariv_ledger_{ledger_id.hex}",
        reporting_status=UsageReportingStatus.PENDING,
    )
    session.add(ledger)
    await session.flush()
    outbox = UsageOutbox(
        id=uuid.uuid4(),
        usage_ledger_id=ledger_id,
        ariv_billing_customer_id=ledger.ariv_billing_customer_id,
        meter_event_identifier=ledger.meter_event_identifier,
        event_name="ariv_recovered_usd",
        payload='{"stripe_customer_id":"%s","value":"12.34"}' % ledger.ariv_billing_customer_id,
        status=status,
    )
    session.add(outbox)
    await session.flush()
    return ledger, outbox


@pytest.mark.postgresql
@pytest.mark.asyncio
async def test_migration_adds_usage_tables_and_unique_constraints(db):
    async with db() as session:
        def schema(sync_connection):
            inspector = inspect(sync_connection)
            return (
                set(inspector.get_table_names()),
                inspector.get_unique_constraints("usage_ledger"),
                inspector.get_unique_constraints("usage_outbox"),
            )

        tables, ledger_constraints, outbox_constraints = await session.run_sync(schema)
    assert {"usage_ledger", "usage_outbox"} <= tables
    assert {"recovery_outcome_id"} == next(
        set(c["column_names"]) for c in ledger_constraints
        if c["name"] == "uq_usage_ledger_recovery_outcome"
    )
    assert {("usage_ledger_id",), ("meter_event_identifier",)} == {
        tuple(c["column_names"]) for c in outbox_constraints
    }


@pytest.mark.postgresql
@pytest.mark.asyncio
async def test_ledger_and_outbox_rollback_together_and_uniqueness_is_enforced(db):
    tenant_id, outcome_id = uuid.uuid4(), uuid.uuid4()
    async with db() as session:
        await session.execute(text("INSERT INTO tenant (id) VALUES (:id)"), {"id": tenant_id})
        await session.execute(text("INSERT INTO recovery_outcome (id) VALUES (:id)"), {"id": outcome_id})
        await session.commit()

    async with db() as session:
        try:
            async with session.begin():
                ledger, _ = await add_ledger(session, tenant_id, outcome_id)
                ledger_id = ledger.id
                raise RuntimeError("force transaction rollback")
        except RuntimeError:
            pass
    async with db() as session:
        assert (await session.execute(text("SELECT count(*) FROM usage_ledger"))).scalar_one() == 0
        assert (await session.execute(text("SELECT count(*) FROM usage_outbox"))).scalar_one() == 0

    async with db() as session:
        async with session.begin():
            ledger, _ = await add_ledger(session, tenant_id, outcome_id)
            ledger_id = ledger.id
    async with db() as session:
        duplicate = UsageLedger(
            id=uuid.uuid4(), tenant_id=tenant_id, recovery_outcome_id=outcome_id,
            ariv_billing_customer_id="cus_ariv_test", currency="USD",
            recovered_amount_minor=1234, meter_value="12.34",
            meter_event_identifier="another_identifier",
            reporting_status=UsageReportingStatus.PENDING,
        )
        session.add(duplicate)
        with pytest.raises(IntegrityError):
            await session.flush()
        await session.rollback()
        assert await session.get(UsageLedger, ledger_id) is not None


@pytest.mark.postgresql
@pytest.mark.asyncio
async def test_workers_skip_locked_rows_and_reclaim_expired_lease(db):
    tenant_id, outcome_id = uuid.uuid4(), uuid.uuid4()
    async with db() as session:
        await session.execute(text("INSERT INTO tenant (id) VALUES (:id)"), {"id": tenant_id})
        await session.execute(text("INSERT INTO recovery_outcome (id) VALUES (:id)"), {"id": outcome_id})
        ledger, outbox = await add_ledger(session, tenant_id, outcome_id)
        await session.commit()

    worker_a = UsageOutboxWorker(db, object(), worker_id="worker-a", tenant_id=tenant_id)
    worker_b = UsageOutboxWorker(db, object(), worker_id="worker-b", tenant_id=tenant_id)
    async with db() as first, db() as second:
        async with first.begin():
            claimed = await worker_a.claim_outbox_record(first)
            assert claimed.id == outbox.id
            # The first transaction still owns the row lock; SKIP LOCKED avoids
            # a duplicate claim while another worker is active.
            assert await worker_b.claim_outbox_record(second) is None

    async with db() as session:
        row = await session.get(UsageOutbox, outbox.id)
        row.lease_expires_at = datetime.now(timezone.utc) - timedelta(seconds=1)
        await session.commit()
    async with db() as session:
        reclaimed = await worker_b.claim_outbox_record(session)
        assert reclaimed.id == outbox.id
        assert reclaimed.claimed_by == "worker-b"


@pytest.mark.postgresql
@pytest.mark.asyncio
async def test_due_retries_and_tenant_filter_use_ledger_tenant_id(db):
    tenant_a, tenant_b = uuid.uuid4(), uuid.uuid4()
    async with db() as session:
        for tenant_id in (tenant_a, tenant_b):
            await session.execute(text("INSERT INTO tenant (id) VALUES (:id)"), {"id": tenant_id})
            outcome_id = uuid.uuid4()
            await session.execute(text("INSERT INTO recovery_outcome (id) VALUES (:id)"), {"id": outcome_id})
            _, record = await add_ledger(session, tenant_id, outcome_id)
            if tenant_id == tenant_a:
                record.next_retry_at = datetime.now(timezone.utc) + timedelta(hours=1)
            else:
                record.next_retry_at = datetime.now(timezone.utc) - timedelta(seconds=1)
                target_id = record.id
        await session.commit()

    tenant_worker = UsageOutboxWorker(db, object(), tenant_id=tenant_a)
    async with db() as session:
        assert await tenant_worker.claim_outbox_record(session) is None
    all_worker = UsageOutboxWorker(db, object())
    async with db() as session:
        claimed = await all_worker.claim_outbox_record(session)
        assert claimed.id == target_id
        assert claimed.next_retry_at is None
