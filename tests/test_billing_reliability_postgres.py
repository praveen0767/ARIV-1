"""Set BILLING_TEST_DATABASE_URL to a disposable, empty PostgreSQL database."""
import asyncio
import os
from pathlib import Path
from uuid import uuid4

import pytest
from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.config import Config
from alembic.migration import MigrationContext
from sqlalchemy import delete, inspect, text, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from app.core.config import normalize_database_url, settings
from app.domain import Base
from app.domain.billing_reliability.models import (
    BillingContract, BillingContractVersion, BillingScenario, BillingScenarioVersion,
)
from app.domain.billing_reliability.schemas import ContractDefinition, ContractRef, ScenarioDefinition
from app.domain.tenant import Tenant, TenantType
from app.services.billing_reliability.contract_engine import resolve_contract
from app.services.billing_reliability.scenario_compiler import compile_scenario, compile_stored_scenario


FIXTURES = Path(__file__).parent / "fixtures" / "billing_reliability"
BILLING_TABLES = {model.__tablename__ for model in (
    BillingContract, BillingContractVersion, BillingScenario, BillingScenarioVersion,
)}


def schema_snapshot(conn):
    inspector = inspect(conn)
    snapshot = {}
    for table in inspector.get_table_names():
        columns = [(c["name"], str(c["type"]), c["nullable"], c["default"])
                   for c in inspector.get_columns(table)]
        snapshot[table] = (columns, inspector.get_pk_constraint(table),
                           inspector.get_foreign_keys(table), inspector.get_unique_constraints(table),
                           inspector.get_indexes(table), inspector.get_check_constraints(table))
    return snapshot


def billing_metadata_diff(conn):
    def include_object(obj, name, kind, reflected, compare_to):
        table_name = name if kind == "table" else obj.table.name
        return table_name in BILLING_TABLES

    context = MigrationContext.configure(conn, opts={"include_object": include_object})
    return compare_metadata(context, Base.metadata)


async def check_persisted_versions(session):
    contract = ContractDefinition.model_validate_json((FIXTURES / "pro_monthly.json").read_bytes())
    scenario = ScenarioDefinition.model_validate_json((FIXTURES / "pro_monthly_renewal.json").read_bytes())
    owner = contract.tenant_id
    other = uuid4()
    session.add_all([Tenant(id=t, type=TenantType.CONSUMER, name="fixture") for t in (owner, other)])
    await session.flush()
    session.add_all([
        BillingContract(tenant_id=owner, contract_id=contract.contract_id),
        BillingScenario(tenant_id=owner, scenario_id=scenario.scenario_id),
        BillingScenario(tenant_id=other, scenario_id=scenario.scenario_id),
    ])
    await session.flush()
    session.add(BillingContractVersion.from_definition(contract))
    newer = contract.model_copy(update={"version": 2})
    session.add(BillingContractVersion.from_definition(newer))
    await session.flush()
    session.add(BillingScenarioVersion.from_definition(scenario))
    await session.flush()
    session.expunge_all()

    actual = await compile_stored_scenario(session, owner, scenario.scenario_id, 1)
    assert actual == compile_scenario(scenario, contract)
    assert actual.contract.version == 1
    with pytest.raises(LookupError):
        await compile_stored_scenario(session, other, scenario.scenario_id, 1)
    with pytest.raises(LookupError):
        await resolve_contract(session, owner, ContractRef(contract_id=contract.contract_id, version=3))

    # A direct SQL writer cannot change a published version or attach a
    # tenant's scenario to another tenant's contract.
    for statement in (
        update(BillingContractVersion).values(terms={}),
        delete(BillingContractVersion),
        update(BillingScenarioVersion).values(steps=[]),
        delete(BillingScenarioVersion),
    ):
        with pytest.raises(IntegrityError, match="Billing versions are immutable"):
            async with session.begin_nested():
                await session.execute(statement)

    with pytest.raises(IntegrityError):
        async with session.begin_nested():
            session.add(BillingContractVersion.from_definition(contract))
            await session.flush()
    with pytest.raises(IntegrityError):
        async with session.begin_nested():
            session.add(BillingScenarioVersion.from_definition(scenario.model_copy(update={"tenant_id": other})))
            await session.flush()


@pytest.mark.asyncio
async def test_billing_migration_roundtrip_and_compilation(monkeypatch):
    url = os.environ.get("BILLING_TEST_DATABASE_URL")
    if not url:
        pytest.skip("requires BILLING_TEST_DATABASE_URL pointing to an empty disposable PostgreSQL database")
    url = normalize_database_url(url)
    monkeypatch.setattr(settings, "DATABASE_URL", url)
    engine = create_async_engine(url)
    config = Config("alembic.ini")
    try:
        async with engine.connect() as conn:
            assert await conn.run_sync(schema_snapshot) == {}, "requires an empty disposable database"

        await asyncio.to_thread(command.upgrade, config, "20260904_07")
        async with engine.connect() as conn:
            before = await conn.run_sync(schema_snapshot)
        await asyncio.to_thread(command.upgrade, config, "20261211_01")
        async with engine.connect() as conn:
            after = await conn.run_sync(schema_snapshot)
            assert after.keys() - before.keys() == BILLING_TABLES
            assert {name: after[name] for name in before} == before
            assert await conn.run_sync(billing_metadata_diff) == []
        async with AsyncSession(engine) as session:
            async with session.begin():
                await check_persisted_versions(session)
        await asyncio.to_thread(command.downgrade, config, "20260904_07")
        async with engine.connect() as conn:
            assert await conn.run_sync(schema_snapshot) == before
            assert await conn.scalar(text("SELECT to_regprocedure('billing_reject_version_change()')")) is None
        await asyncio.to_thread(command.upgrade, config, "20261211_01")
    finally:
        await engine.dispose()
