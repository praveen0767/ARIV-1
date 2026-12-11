"""PostgreSQL-backed tests for durable billing runs (Task 003).

Set BILLING_TEST_DATABASE_URL to a PostgreSQL instance (e.g.
``postgresql+asyncpg://ariv:pw@localhost:55432/ariv_test``). Each test creates
its own empty disposable database, upgrades it to head, and drops it after.
"""
import asyncio
import hashlib
import hmac
import json
import os
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import uuid4

import httpx
import pytest
from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.config import Config
from alembic.migration import MigrationContext
from sqlalchemy import func, inspect, select, text, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from app.core.config import normalize_database_url, settings
from app.domain import Base
from app.domain.billing_reliability.models import (
    BillingContract,
    BillingContractVersion,
    BillingScenario,
    BillingScenarioVersion,
    EvidenceObject,
    RunAttempt,
    RunOutbox,
    RunStep,
    TestRun,
)
from app.domain.billing_reliability.schemas import (
    Action as BillingAction,
    ContractDefinition,
    ExecutionStatus,
    StepExecutionStatus,
)
from app.domain.tenant import Tenant, TenantType
from app.services.billing_reliability.billing_worker import (
    BillingReliabilityWorker,
    LocalTestStepExecutor,
    content_hash_for,
)
from app.services.billing_reliability.contract_engine import (
    register_contract_version,
    resolve_contract,
)
from app.services.billing_reliability.run_orchestrator import (
    InvalidStateTransition,
    RunOrchestrator,
)
from app.services.billing_reliability.scenario_compiler import CompiledPlan


FIXTURES = Path(__file__).parent / "fixtures" / "billing_reliability"
RUN_TABLES = {
    TestRun.__tablename__,
    RunStep.__tablename__,
    RunAttempt.__tablename__,
    EvidenceObject.__tablename__,
    RunOutbox.__tablename__,
}
BASE_URL = os.environ.get("BILLING_TEST_DATABASE_URL")


# ---------------------------------------------------------------------------
# Database helpers
# ---------------------------------------------------------------------------


def _url_for(database: str) -> str:
    normalized = normalize_database_url(BASE_URL)
    parsed = normalized.rsplit("/", 1)
    return f"{parsed[0]}/{database}"


@asynccontextmanager
async def _admin_connection():
    engine = create_async_engine(_url_for(BASE_URL.rsplit("/", 1)[-1]), isolation_level="AUTOCOMMIT")
    try:
        async with engine.connect() as conn:
            yield conn
    finally:
        await engine.dispose()


@asynccontextmanager
async def fresh_database(monkeypatch):
    """Yield an async_sessionmaker bound to a new empty DB upgraded to head."""
    if not BASE_URL:
        pytest.skip("requires BILLING_TEST_DATABASE_URL for disposable PostgreSQL")
    name = f"billing_run_{uuid4().hex[:12]}"
    async with _admin_connection() as conn:
        await conn.execute(text(f'CREATE DATABASE "{name}"'))
    url = _url_for(name)
    monkeypatch.setattr(settings, "DATABASE_URL", url)
    try:
        await asyncio.to_thread(command.upgrade, Config("alembic.ini"), "head")
        engine = create_async_engine(url, poolclass=NullPool)
        maker = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)
        try:
            yield maker
        finally:
            await engine.dispose()
    finally:
        async with _admin_connection() as conn:
            await conn.execute(text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))


def _terms(amount: int = 4900) -> dict:
    terms = json.loads((FIXTURES / "pro_monthly.json").read_text())["terms"]
    terms["unit_amount_minor"] = amount
    return terms


async def seed(session):
    """Seed tenants A/B, approved contracts v1(4900)/v2(5900), scenarios v1/v2."""
    tenant_a, tenant_b = uuid4(), uuid4()
    session.add_all([
        Tenant(id=tenant_a, type=TenantType.CONSUMER, name="Billing Tenant A",
               config={"account_id": "acc_billing_a"}),
        Tenant(id=tenant_b, type=TenantType.CONSUMER, name="Billing Tenant B",
               config={"account_id": "acc_billing_b"}),
    ])
    await session.flush()
    session.add_all([
        BillingContract(tenant_id=tenant_a, contract_id="pro_monthly"),
        BillingScenario(tenant_id=tenant_a, scenario_id="pro_monthly_renewal"),
    ])
    await session.flush()
    session.add_all([
        BillingContractVersion(tenant_id=tenant_a, contract_id="pro_monthly",
                               version=1, approval="approved", terms=_terms(4900)),
        BillingContractVersion(tenant_id=tenant_a, contract_id="pro_monthly",
                               version=2, approval="approved", terms=_terms(5900)),
        BillingScenarioVersion(
            tenant_id=tenant_a, scenario_id="pro_monthly_renewal", version=1,
            contract_id="pro_monthly", contract_version=1,
            steps=[a.value for a in BillingAction]),
        BillingScenarioVersion(
            tenant_id=tenant_a, scenario_id="pro_monthly_renewal", version=2,
            contract_id="pro_monthly", contract_version=2,
            steps=[a.value for a in BillingAction]),
    ])
    await session.flush()
    return tenant_a, tenant_b


async def seed_draft_scenario(session, tenant_a):
    session.add(BillingContractVersion(
        tenant_id=tenant_a, contract_id="pro_monthly", version=3,
        approval="draft", terms=_terms(4900)))
    await session.flush()
    session.add(BillingScenarioVersion(
        tenant_id=tenant_a, scenario_id="pro_monthly_renewal", version=3,
        contract_id="pro_monthly", contract_version=3,
        steps=[a.value for a in BillingAction]))
    await session.flush()


async def create_run(session, tenant_a, creation_id="run-1", **kwargs):
    run = await RunOrchestrator.create_run(
        session, tenant_a, "pro_monthly_renewal", 1, creation_id, **kwargs,
    )
    await session.commit()
    return run


async def load_run(maker, run_id):
    async with maker() as session:
        return await session.get(TestRun, run_id)


async def load_steps(maker, run_id):
    async with maker() as session:
        result = await session.execute(
            select(RunStep).where(RunStep.run_id == run_id).order_by(RunStep.step_order)
        )
        return list(result.scalars().all())


async def expire_lease(maker, run_id):
    async with maker() as session:
        async with session.begin():
            await session.execute(update(RunOutbox).where(
                RunOutbox.run_id == run_id,
            ).values(lease_expires_at=datetime.now(timezone.utc) - timedelta(seconds=1)))


def amount_step(plan: dict) -> dict:
    return next(s for s in plan["steps"] if s["action"] == "assert_invoice_amount")


class SimulatedCrash(BaseException):
    """Stands in for abrupt process death (not caught as an executor error)."""


class CountingExecutor(LocalTestStepExecutor):
    def __init__(self, *args, crash_on=None, crash_always=False, **kwargs):
        super().__init__(*args, **kwargs)
        self.crash_on = crash_on
        self.crash_always = crash_always
        self.calls: list[BillingAction] = []
        self._crashed = False

    async def execute(self, ctx):
        self.calls.append(ctx.action)
        if self.crash_on is not None and ctx.action == self.crash_on:
            if self.crash_always or not self._crashed:
                self._crashed = True
                raise SimulatedCrash(f"crash at {ctx.action.value}")
        return await super().execute(ctx)


@asynccontextmanager
async def api_client(maker):
    from app.infrastructure.database import get_db_session
    from app.main import app

    async def override():
        async with maker() as session:
            yield session

    app.dependency_overrides[get_db_session] = override
    transport = httpx.ASGITransport(app=app)
    try:
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            yield client
    finally:
        app.dependency_overrides.pop(get_db_session, None)


def auth_headers(account: str) -> dict:
    signature = hmac.new(
        settings.INTERNAL_API_KEY.encode(), account.encode(), hashlib.sha256,
    ).hexdigest()
    return {"X-Account-ID": account, "X-Signature": signature}


# ---------------------------------------------------------------------------
# Creation, pinning, dedupe, immutability
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_run_creation_with_approved_contract_exact_pinning(monkeypatch):
    async with fresh_database(monkeypatch) as maker:
        async with maker() as session:
            tenant_a, _ = await seed(session)
            await session.commit()

            run = await create_run(session, tenant_a, "pin-1",
                                   contract_id="pro_monthly", contract_version=1)
            assert run.execution_status.value == "QUEUED"
            assert run.verdict.value == "NOT_EVALUATED"
            assert run.billing_status.value == "NOT_ELIGIBLE"
            assert run.contract_version == 1 and run.scenario_version == 1
            assert amount_step(run.compiled_plan)["expected"] == 4900

            steps = await load_steps_for(session, run.id)
            assert [s.step_order for s in steps] == list(range(1, 9))
            assert [s.step_type for s in steps] == [a.value for a in BillingAction]
            assert all(s.execution_status == StepExecutionStatus.PENDING for s in steps)
            assert steps[0].operation_identity == f"billing-run:{run.id}:step:1:merchant_subscription_signup"

            outbox = (await session.execute(
                select(RunOutbox).where(RunOutbox.run_id == run.id)
            )).scalar_one()
            assert outbox.status.value == "PENDING"
            assert outbox.command_identity == f"billing-run:{run.id}:execute:0"
            assert outbox.step_id == steps[0].id

            # Exact pinning: v2 exists but a v1 scenario must not drift to it,
            # and explicitly requesting v2 for the v1 scenario is rejected.
            with pytest.raises(ValueError):
                await RunOrchestrator.create_run(
                    session, tenant_a, "pro_monthly_renewal", 1, "pin-bad",
                    contract_version=2,
                )
            await session.rollback()
            run2 = await RunOrchestrator.create_run(
                session, tenant_a, "pro_monthly_renewal", 2, "pin-2",
            )
            await session.commit()
            assert run2.contract_version == 2 and run2.scenario_version == 2
            assert amount_step(run2.compiled_plan)["expected"] == 5900


async def load_steps_for(session, run_id):
    result = await session.execute(
        select(RunStep).where(RunStep.run_id == run_id).order_by(RunStep.step_order)
    )
    return list(result.scalars().all())


@pytest.mark.asyncio
async def test_reject_unapproved_contract(monkeypatch):
    async with fresh_database(monkeypatch) as maker:
        async with maker() as session:
            tenant_a, _ = await seed(session)
            await seed_draft_scenario(session, tenant_a)
            await session.commit()
            with pytest.raises(ValueError, match="requires approval"):
                await RunOrchestrator.create_run(
                    session, tenant_a, "pro_monthly_renewal", 3, "draft-1",
                )
            await session.rollback()

        async with api_client(maker) as client:
            response = await client.post(
                "/v1/billing-reliability/runs",
                headers=auth_headers("acc_billing_a"),
                json={"scenario_id": "pro_monthly_renewal", "scenario_version": 3,
                      "creation_id": "draft-api"},
            )
            assert response.status_code == 422


@pytest.mark.asyncio
async def test_register_contract_version_server_controls_approval(monkeypatch):
    from app.domain.billing_reliability.schemas import ContractRef

    async with fresh_database(monkeypatch) as maker:
        async with maker() as session:
            tenant_a, _ = await seed(session)
            await session.commit()
            claimed_approved = ContractDefinition(
                tenant_id=tenant_a, contract_id="pro_monthly", version=7,
                approval="approved", terms=_terms(4900),
            )
            row = await register_contract_version(session, claimed_approved, approved=False)
            assert row.approval == "draft"
            await session.commit()
            with pytest.raises(ValueError, match="requires approval"):
                await resolve_contract(
                    session, tenant_a,
                    ContractRef(contract_id="pro_monthly", version=7),
                )

            claimed_draft = claimed_approved.model_copy(
                update={"version": 8, "approval": "draft"}
            )
            row2 = await register_contract_version(session, claimed_draft, approved=True)
            assert row2.approval == "approved"
            await session.commit()
            resolved = await resolve_contract(
                session, tenant_a,
                ContractRef(contract_id="pro_monthly", version=8),
            )
            assert resolved.approval.value == "approved"


@pytest.mark.asyncio
async def test_immutable_plan_and_stable_sha256(monkeypatch):
    async with fresh_database(monkeypatch) as maker:
        async with maker() as session:
            tenant_a, _ = await seed(session)
            await session.commit()
            run = await create_run(session, tenant_a, "immut-1")
            other = await create_run(session, tenant_a, "immut-2")
            assert run.compiled_plan_sha256 == other.compiled_plan_sha256
            reconstructed = CompiledPlan.model_validate(run.compiled_plan)
            assert reconstructed.sha256() == run.compiled_plan_sha256
            assert len(run.compiled_plan_sha256) == 64

            for values in ({"compiled_plan": {}}, {"compiled_plan_sha256": "0" * 64}):
                with pytest.raises(IntegrityError, match="immutable"):
                    async with session.begin_nested():
                        await session.execute(
                            update(TestRun).where(TestRun.id == run.id).values(**values)
                        )
            session.expunge_all()
            reloaded = await session.get(TestRun, run.id)
            assert amount_step(reloaded.compiled_plan)["expected"] == 4900


@pytest.mark.asyncio
async def test_duplicate_creation_protection_and_api(monkeypatch):
    async with fresh_database(monkeypatch) as maker:
        async with maker() as session:
            tenant_a, _ = await seed(session)
            await session.commit()
            first = await create_run(session, tenant_a, "dup-1")
            again = await RunOrchestrator.create_run(
                session, tenant_a, "pro_monthly_renewal", 1, "dup-1",
            )
            assert again.id == first.id
            count = await session.scalar(
                select(func.count()).select_from(TestRun).where(
                    TestRun.tenant_id == tenant_a
                )
            )
            assert count == 1
            different = await create_run(session, tenant_a, "dup-2")
            assert different.id != first.id

        async with api_client(maker) as client:
            headers = auth_headers("acc_billing_a")
            body = {"scenario_id": "pro_monthly_renewal", "scenario_version": 1,
                    "creation_id": "dup-api"}
            r1 = await client.post("/v1/billing-reliability/runs", headers=headers, json=body)
            r2 = await client.post("/v1/billing-reliability/runs", headers=headers, json=body)
            assert r1.status_code == 201 and r2.status_code == 201
            assert r1.json()["run_id"] == r2.json()["run_id"]

            bypass = await client.post(
                "/v1/billing-reliability/runs", headers=headers,
                json={**body, "creation_id": "dup-bypass", "approval": "approved"},
            )
            assert bypass.status_code == 422


@pytest.mark.asyncio
async def test_tenant_isolation(monkeypatch):
    async with fresh_database(monkeypatch) as maker:
        async with maker() as session:
            tenant_a, tenant_b = await seed(session)
            await session.commit()
            with pytest.raises(LookupError):
                await RunOrchestrator.create_run(
                    session, tenant_b, "pro_monthly_renewal", 1, "iso-1",
                )
            await session.rollback()
            run = await create_run(session, tenant_a, "iso-2")

            # Database-level: a step for tenant B cannot attach to A's run.
            with pytest.raises(IntegrityError):
                async with session.begin_nested():
                    session.add(RunStep(
                        tenant_id=tenant_b, run_id=run.id, step_order=1,
                        step_type="merchant_subscription_signup",
                        operation_identity="cross-tenant-step",
                    ))
                    await session.flush()

        async with api_client(maker) as client:
            headers_b = auth_headers("acc_billing_b")
            for suffix in ("", "/evidence"):
                response = await client.get(
                    f"/v1/billing-reliability/runs/{run.id}{suffix}", headers=headers_b,
                )
                assert response.status_code == 404
            retry = await client.post(
                f"/v1/billing-reliability/runs/{run.id}/retry", headers=headers_b,
            )
            assert retry.status_code == 404


# ---------------------------------------------------------------------------
# Worker execution
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_ordered_execution_and_evidence_linkage(monkeypatch):
    async with fresh_database(monkeypatch) as maker:
        async with maker() as session:
            tenant_a, _ = await seed(session)
            await session.commit()
            run = await create_run(session, tenant_a, "exec-1")

        worker = BillingReliabilityWorker(worker_id="w-ordered")
        processed = await worker.run_until_idle(maker)
        assert processed >= 1

        finished = await load_run(maker, run.id)
        assert finished.execution_status == ExecutionStatus.COMPLETED
        assert finished.verdict.value == "PASS"
        assert finished.billing_status.value == "ELIGIBLE"

        steps = await load_steps(maker, run.id)
        assert [s.execution_status.value for s in steps] == ["SUCCEEDED"] * 8
        assert [s.attempt_count for s in steps] == [1] * 8

        async with maker() as session:
            attempts = list((await session.execute(
                select(RunAttempt).where(RunAttempt.run_id == run.id)
            )).scalars().all())
            evidence = list((await session.execute(
                select(EvidenceObject).where(EvidenceObject.run_id == run.id)
            )).scalars().all())
        assert len(attempts) == 8
        assert len(evidence) == 8
        step_type_by_id = {str(s.id): s.step_type for s in steps}
        for item in evidence:
            assert item.snapshot["step_type"] == step_type_by_id[str(item.step_id)]
            assert content_hash_for(item.snapshot) == item.content_hash
            assert len(item.content_hash) == 64

        async with api_client(maker) as client:
            response = await client.get(
                f"/v1/billing-reliability/runs/{run.id}/evidence",
                headers=auth_headers("acc_billing_a"),
            )
            assert response.status_code == 200
            payload = response.json()
            assert payload["total"] == 8
            assert {e["step_id"] for e in payload["evidence"]} == set(step_type_by_id)


@pytest.mark.asyncio
async def test_lease_based_claiming_and_skip_locked(monkeypatch):
    async with fresh_database(monkeypatch) as maker:
        async with maker() as session:
            tenant_a, _ = await seed(session)
            await session.commit()
            run = await create_run(session, tenant_a, "lease-1")

        worker_one = BillingReliabilityWorker(worker_id="w-one")
        worker_two = BillingReliabilityWorker(worker_id="w-two")
        async with maker() as session_one:
            claimed = await worker_one.claim_next(session_one)
            assert claimed is not None
            assert claimed.status.value == "CLAIMED"
            assert claimed.claimed_by == "w-one"
            assert claimed.lease_expires_at > datetime.now(timezone.utc)
            await session_one.commit()

        # Active lease: another worker cannot claim the same command.
        async with maker() as session_two:
            assert await worker_two.claim_next(session_two) is None
            await session_two.rollback()

        # Expired lease but row locked by an open claim transaction:
        # SKIP LOCKED makes the contender skip instead of blocking/duplicating.
        await expire_lease(maker, run.id)
        async with maker() as session_three:
            reclaimed = await worker_one.claim_next(session_three)
            assert reclaimed is not None and reclaimed.claimed_by == "w-one"
            async with maker() as session_four:
                assert await worker_two.claim_next(session_four) is None
                await session_four.rollback()
            await session_three.rollback()


@pytest.mark.asyncio
async def test_worker_crash_after_checkpoint_resume_no_repeats(monkeypatch):
    async with fresh_database(monkeypatch) as maker:
        async with maker() as session:
            tenant_a, _ = await seed(session)
            await session.commit()
            run = await create_run(session, tenant_a, "crash-1")
        before_steps = await load_steps(maker, run.id)
        before_identities = [
            (s.step_order, s.step_type, s.operation_identity) for s in before_steps
        ]

        executor = CountingExecutor(crash_on=BillingAction.OBSERVE)
        worker_one = BillingReliabilityWorker(worker_id="w-crash", executor=executor)
        with pytest.raises(SimulatedCrash):
            await worker_one.poll_once(maker)

        steps = await load_steps(maker, run.id)
        assert [s.execution_status.value for s in steps[:2]] == ["SUCCEEDED", "SUCCEEDED"]
        assert steps[2].execution_status.value == "RUNNING"
        assert executor.calls == [
            BillingAction.SIGNUP, BillingAction.ADVANCE, BillingAction.OBSERVE,
        ]

        await expire_lease(maker, run.id)
        worker_two = BillingReliabilityWorker(worker_id="w-resume", executor=executor)
        await worker_two.run_until_idle(maker)

        finished = await load_run(maker, run.id)
        assert finished.execution_status == ExecutionStatus.COMPLETED
        # Completed steps were not repeated; the interrupted step alone reran.
        assert executor.calls.count(BillingAction.SIGNUP) == 1
        assert executor.calls.count(BillingAction.ADVANCE) == 1
        assert executor.calls.count(BillingAction.OBSERVE) == 2
        assert executor.calls.count(BillingAction.COLLECT) == 1

        after_steps = await load_steps(maker, run.id)
        assert [
            (s.step_order, s.step_type, s.operation_identity) for s in after_steps
        ] == before_identities
        async with maker() as session:
            step_three_attempts = list((await session.execute(
                select(RunAttempt)
                .where(RunAttempt.step_id == steps[2].id)
                .order_by(RunAttempt.attempt_number)
            )).scalars().all())
        assert [a.status.value for a in step_three_attempts] == ["FAILED", "SUCCEEDED"]
        assert step_three_attempts[0].error_classification == "WORKER_INTERRUPTED"


@pytest.mark.asyncio
async def test_critical_acceptance_scenario(monkeypatch):
    """Pro Monthly renewal: interrupt after 2 steps, resume same run intact."""
    async with fresh_database(monkeypatch) as maker:
        async with maker() as session:
            tenant_a, _ = await seed(session)
            await session.commit()
            run = await create_run(
                session, tenant_a, "acceptance-1",
                contract_id="pro_monthly", contract_version=1,
            )
            run_id, sha_before = run.id, run.compiled_plan_sha256
            plan_before = json.loads(json.dumps(run.compiled_plan))

        executor = CountingExecutor(crash_on=BillingAction.OBSERVE)
        with pytest.raises(SimulatedCrash):
            await BillingReliabilityWorker(
                worker_id="acceptance-w1", executor=executor,
            ).poll_once(maker)

        mid = await load_run(maker, run_id)
        assert mid.compiled_plan_sha256 == sha_before
        assert amount_step(mid.compiled_plan)["expected"] == 4900

        await expire_lease(maker, run_id)
        await BillingReliabilityWorker(
            worker_id="acceptance-w2", executor=executor,
        ).run_until_idle(maker)

        finished = await load_run(maker, run_id)
        assert finished.id == run_id
        assert finished.contract_id == "pro_monthly" and finished.contract_version == 1
        assert finished.scenario_id == "pro_monthly_renewal"
        assert finished.scenario_version == 1
        assert finished.compiled_plan_sha256 == sha_before
        assert finished.compiled_plan == plan_before
        assert amount_step(finished.compiled_plan)["expected"] == 4900
        assert finished.execution_status == ExecutionStatus.COMPLETED
        assert finished.verdict.value == "PASS"
        assert executor.calls.count(BillingAction.SIGNUP) == 1
        assert executor.calls.count(BillingAction.ADVANCE) == 1


@pytest.mark.asyncio
async def test_ambiguous_operation_preserved_unknown(monkeypatch):
    async with fresh_database(monkeypatch) as maker:
        async with maker() as session:
            tenant_a, _ = await seed(session)
            await session.commit()
            run = await create_run(session, tenant_a, "unknown-1")

        executor = CountingExecutor(unknown_on={BillingAction.ADVANCE})
        worker = BillingReliabilityWorker(worker_id="w-unknown", executor=executor)
        await worker.run_until_idle(maker)

        finished = await load_run(maker, run.id)
        assert finished.execution_status.value == "INFRA_ERROR"
        assert finished.failure_classification == "UNKNOWN_OPERATION"
        assert finished.verdict.value == "NOT_EVALUATED"
        steps = await load_steps(maker, run.id)
        assert steps[1].execution_status.value == "UNKNOWN"
        assert steps[1].last_error_classification == "UNKNOWN_OPERATION"

        async with maker() as session:
            outbox = (await session.execute(
                select(RunOutbox).where(RunOutbox.run_id == run.id)
            )).scalar_one()
            assert outbox.status.value == "UNKNOWN"

        # Never blindly replayed, even after lease expiry + a fresh worker.
        await expire_lease(maker, run.id)
        assert await worker.poll_once(maker) == 0
        assert executor.calls.count(BillingAction.ADVANCE) == 1

        async with maker() as session:
            with pytest.raises(InvalidStateTransition, match="UNKNOWN"):
                await RunOrchestrator.retry_run(session, tenant_a, run.id)
            await session.rollback()

        async with api_client(maker) as client:
            response = await client.post(
                f"/v1/billing-reliability/runs/{run.id}/retry",
                headers=auth_headers("acc_billing_a"),
            )
            assert response.status_code == 409


@pytest.mark.asyncio
async def test_retry_retains_run_identity(monkeypatch):
    async with fresh_database(monkeypatch) as maker:
        async with maker() as session:
            tenant_a, _ = await seed(session)
            await session.commit()
            run = await create_run(session, tenant_a, "retry-1")

        failing = BillingReliabilityWorker(
            worker_id="w-fail",
            executor=LocalTestStepExecutor(fail_on={BillingAction.SIGNUP}),
        )
        await failing.run_until_idle(maker)
        failed = await load_run(maker, run.id)
        assert failed.execution_status.value == "INFRA_ERROR"
        assert failed.verdict.value == "NOT_EVALUATED"

        async with api_client(maker) as client:
            response = await client.post(
                f"/v1/billing-reliability/runs/{run.id}/retry",
                headers=auth_headers("acc_billing_a"),
            )
            assert response.status_code == 200
            assert response.json()["run_id"] == str(run.id)
            assert response.json()["compiled_plan_sha256"] == run.compiled_plan_sha256
            assert response.json()["execution_status"] == "QUEUED"

        await BillingReliabilityWorker(worker_id="w-retry").run_until_idle(maker)
        finished = await load_run(maker, run.id)
        assert finished.id == run.id and finished.verdict.value == "PASS"
        steps = await load_steps(maker, run.id)
        assert steps[0].attempt_count == 2


@pytest.mark.asyncio
async def test_execution_failure_does_not_become_defect(monkeypatch):
    async with fresh_database(monkeypatch) as maker:
        async with maker() as session:
            tenant_a, _ = await seed(session)
            await session.commit()
            run = await create_run(session, tenant_a, "fail-1")

        worker = BillingReliabilityWorker(
            executor=LocalTestStepExecutor(fail_on={BillingAction.AMOUNT}),
        )
        await worker.run_until_idle(maker)
        finished = await load_run(maker, run.id)
        assert finished.execution_status.value == "INFRA_ERROR"
        assert finished.verdict.value == "NOT_EVALUATED"
        assert finished.billing_status.value == "NOT_ELIGIBLE"
        assert finished.failure_classification == "EXECUTOR_ERROR"
        steps = await load_steps(maker, run.id)
        assert steps[4].execution_status.value == "FAILED"
        assert steps[5].execution_status.value == "PENDING"


@pytest.mark.asyncio
async def test_defect_does_not_become_infrastructure_failure(monkeypatch):
    async with fresh_database(monkeypatch) as maker:
        async with maker() as session:
            tenant_a, _ = await seed(session)
            await session.commit()
            run = await create_run(session, tenant_a, "defect-1")

        worker = BillingReliabilityWorker(
            executor=LocalTestStepExecutor(
                observed_overrides={BillingAction.AMOUNT: 2900},
            ),
        )
        await worker.run_until_idle(maker)
        finished = await load_run(maker, run.id)
        assert finished.execution_status == ExecutionStatus.COMPLETED
        assert finished.verdict.value == "DEFECT"
        assert finished.billing_status.value == "ELIGIBLE"
        assert finished.failure_classification is None
        steps = await load_steps(maker, run.id)
        assert all(s.execution_status.value == "SUCCEEDED" for s in steps)


@pytest.mark.asyncio
async def test_worker_timeout_is_timed_out_not_defect(monkeypatch):
    async with fresh_database(monkeypatch) as maker:
        async with maker() as session:
            tenant_a, _ = await seed(session)
            await session.commit()
            run = await create_run(session, tenant_a, "timeout-1")
        worker = BillingReliabilityWorker(
            executor=LocalTestStepExecutor(timeout_on={BillingAction.ADVANCE}),
        )
        await worker.run_until_idle(maker)
        finished = await load_run(maker, run.id)
        assert finished.execution_status.value == "TIMED_OUT"
        assert finished.verdict.value == "NOT_EVALUATED"
        assert finished.failure_classification == "TIMEOUT"


@pytest.mark.asyncio
async def test_bounded_attempts_dead_letter_after_repeated_crashes(monkeypatch):
    async with fresh_database(monkeypatch) as maker:
        async with maker() as session:
            tenant_a, _ = await seed(session)
            await session.commit()
            run = await create_run(session, tenant_a, "exhaust-1")

        executor = CountingExecutor(crash_on=BillingAction.OBSERVE, crash_always=True)
        worker = BillingReliabilityWorker(
            worker_id="w-exhaust", executor=executor, max_attempts=3,
        )
        for _ in range(3):
            with pytest.raises(SimulatedCrash):
                await worker.poll_once(maker)
            await expire_lease(maker, run.id)

        assert await worker.poll_once(maker) == 0
        finished = await load_run(maker, run.id)
        assert finished.execution_status.value == "INFRA_ERROR"
        assert finished.failure_classification == "ATTEMPTS_EXHAUSTED"
        async with maker() as session:
            outbox = (await session.execute(
                select(RunOutbox).where(RunOutbox.run_id == run.id)
            )).scalar_one()
            assert outbox.status.value == "DEAD_LETTERED"
            assert outbox.attempt_count == 3


# ---------------------------------------------------------------------------
# Migration roundtrip
# ---------------------------------------------------------------------------


def schema_snapshot(conn):
    inspector = inspect(conn)
    snapshot = {}
    for table in inspector.get_table_names():
        columns = [(c["name"], str(c["type"]), c["nullable"], c["default"])
                   for c in inspector.get_columns(table)]
        snapshot[table] = (columns, inspector.get_pk_constraint(table),
                           inspector.get_foreign_keys(table),
                           inspector.get_unique_constraints(table),
                           inspector.get_indexes(table),
                           inspector.get_check_constraints(table))
    return snapshot


def run_metadata_diff(conn):
    def include_object(obj, name, kind, reflected, compare_to):
        table_name = name if kind == "table" else obj.table.name
        return table_name in RUN_TABLES

    context = MigrationContext.configure(conn, opts={"include_object": include_object})
    return compare_metadata(context, Base.metadata)


@pytest.mark.asyncio
async def test_migration_roundtrip_upgrade_downgrade_reupgrade(monkeypatch):
    if not BASE_URL:
        pytest.skip("requires BILLING_TEST_DATABASE_URL for disposable PostgreSQL")
    name = f"billing_mig_{uuid4().hex[:12]}"
    async with _admin_connection() as conn:
        await conn.execute(text(f'CREATE DATABASE "{name}"'))
    url = _url_for(name)
    monkeypatch.setattr(settings, "DATABASE_URL", url)
    config = Config("alembic.ini")
    engine = create_async_engine(url, poolclass=NullPool)
    try:
        async with engine.connect() as conn:
            assert await conn.run_sync(schema_snapshot) == {}

        await asyncio.to_thread(command.upgrade, config, "20260904_07")
        async with engine.connect() as conn:
            before = await conn.run_sync(schema_snapshot)

        await asyncio.to_thread(command.upgrade, config, "20261211_01")
        async with engine.connect() as conn:
            after_contracts = await conn.run_sync(schema_snapshot)
        assert after_contracts.keys() - before.keys() == {
            "billing_contract", "billing_contract_version",
            "billing_scenario", "billing_scenario_version",
        }

        await asyncio.to_thread(command.upgrade, config, "head")
        async with engine.connect() as conn:
            after_runs = await conn.run_sync(schema_snapshot)
            assert after_runs.keys() - after_contracts.keys() == RUN_TABLES
            assert {k: after_runs[k] for k in after_contracts} == after_contracts
            assert await conn.run_sync(run_metadata_diff) == []

        await asyncio.to_thread(command.downgrade, config, "20261211_01")
        async with engine.connect() as conn:
            assert await conn.run_sync(schema_snapshot) == after_contracts
            enum_count = await conn.scalar(text(
                "SELECT count(*) FROM pg_type WHERE typname LIKE 'billing_run_%_status' "
                "OR typname IN ('billing_run_verdict', 'billing_run_billing_status')"
            ))
            assert enum_count == 0

        await asyncio.to_thread(command.upgrade, config, "head")
        async with engine.connect() as conn:
            assert await conn.run_sync(schema_snapshot) == after_runs
    finally:
        await engine.dispose()
        async with _admin_connection() as conn:
            await conn.execute(text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))
