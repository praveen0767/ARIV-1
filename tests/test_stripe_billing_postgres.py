"""PostgreSQL-backed Stripe driver tests (Task 004, mocked gateway).

Uses a fresh disposable database per test (see BILLING_TEST_DATABASE_URL)
and the in-memory FakeStripeGateway — default runs never call Stripe.
"""
import json

import pytest
from sqlalchemy import select

from app.domain.billing_reliability.models import EvidenceObject, RunAttempt, RunOutbox
from app.services.billing_reliability.billing_worker import BillingReliabilityWorker
from app.services.billing_reliability.demo_merchant import DemoMerchantApp
from app.services.billing_reliability.run_orchestrator import (
    InvalidStateTransition,
    RunOrchestrator,
)
from app.services.billing_reliability.stripe_executor import StripeTestStepExecutor
from app.services.billing_reliability.stripe_fixtures import ensure_pro_monthly_prices
from app.services.billing_reliability.stripe_gateway import StripeApiFailure
from app.services.billing_reliability.stripe_reconciliation import StripeReconciliationService
from fake_stripe import FakeCrash, FakeStripeGateway
from test_billing_runs_postgres import create_run, expire_lease, fresh_database, load_run, load_steps, seed


async def make_executor(amount=4900):
    gateway = FakeStripeGateway()
    prices = await ensure_pro_monthly_prices(gateway)
    merchant = DemoMerchantApp(gateway, price_mapping={"pro_monthly": prices[amount].price_id})
    executor = StripeTestStepExecutor(
        gateway, merchant_app=merchant,
        poll_interval_seconds=0.01, advance_timeout_seconds=5.0,
    )
    return gateway, merchant, executor


@pytest.mark.asyncio
async def test_stripe_worker_correct_mapping_passes_with_real_evidence_shape(monkeypatch):
    async with fresh_database(monkeypatch) as maker:
        async with maker() as session:
            tenant_a, _ = await seed(session)
            await session.commit()
            run = await create_run(session, tenant_a, "stripe-pass-1")
        identities_before = [
            (s.step_order, s.operation_identity) for s in await load_steps(maker, run.id)
        ]

        gateway, merchant, executor = await make_executor(amount=4900)
        worker = BillingReliabilityWorker(worker_id="stripe-worker", executor=executor)
        await worker.run_until_idle(maker)

        finished = await load_run(maker, run.id)
        assert finished.execution_status.value == "COMPLETED"
        assert finished.verdict.value == "PASS"
        assert finished.billing_status.value == "ELIGIBLE"
        assert finished.failure_classification is None

        steps = await load_steps(maker, run.id)
        assert [(s.step_order, s.operation_identity) for s in steps] == identities_before
        assert all(s.execution_status.value == "SUCCEEDED" for s in steps)

        # External resources were persisted immediately on the signup attempt.
        async with maker() as session:
            attempts = list((await session.execute(
                select(RunAttempt).where(RunAttempt.run_id == run.id)
                .order_by(RunAttempt.started_at, RunAttempt.attempt_number)
            )).scalars().all())
            evidence = list((await session.execute(
                select(EvidenceObject).where(EvidenceObject.run_id == run.id)
            )).scalars().all())
        signup_attempt = next(a for a in attempts if a.step_id == steps[0].id)
        recorded = {
            r["resource_type"]: r["external_id"]
            for r in signup_attempt.details["external_resources"]
        }
        assert set(recorded) == {"test_clock", "customer", "payment_method", "subscription"}
        assert recorded["test_clock"] in gateway.clocks
        assert recorded["customer"] in gateway.customers
        assert recorded["subscription"] in gateway.subscriptions

        stripe_evidence = [e for e in evidence if e.source_system == "stripe"]
        assert len(stripe_evidence) >= 8
        assert all(e.api_version == "2026-11-18.endive" for e in stripe_evidence)
        invoice_evidence = [e for e in stripe_evidence if e.object_type == "invoice"]
        assert invoice_evidence
        assert all(e.snapshot["total"] == 4900 for e in invoice_evidence)
        assert all(e.external_id.startswith("in_test_") for e in invoice_evidence)
        blob = json.dumps([e.snapshot for e in evidence])
        assert "example.test" not in blob  # customer email never persisted
        assert "4242424242424242" not in blob  # full test card number never persisted

        assert len(merchant.create_subscription_calls) == 1
        assert gateway.created["test_clock"] == 1
        assert gateway.created["customer"] == 1
        assert gateway.created["subscription"] == 1
        customer = next(iter(gateway.customers.values()))
        clock = next(iter(gateway.clocks.values()))
        assert customer["test_clock"] == clock["id"]


@pytest.mark.asyncio
async def test_stripe_worker_stale_mapping_is_defect_eligible(monkeypatch):
    async with fresh_database(monkeypatch) as maker:
        async with maker() as session:
            tenant_a, _ = await seed(session)
            await session.commit()
            run = await create_run(session, tenant_a, "stripe-stale-1")

        _, _, executor = await make_executor(amount=2900)
        await BillingReliabilityWorker(executor=executor).run_until_idle(maker)

        finished = await load_run(maker, run.id)
        assert finished.execution_status.value == "COMPLETED"
        assert finished.verdict.value == "DEFECT"
        assert finished.billing_status.value == "ELIGIBLE"
        assert finished.failure_classification is None

        steps = await load_steps(maker, run.id)
        amount_step = steps[4]
        assert amount_step.execution_status.value == "SUCCEEDED"
        async with maker() as session:
            attempt = (await session.execute(
                select(RunAttempt).where(RunAttempt.step_id == amount_step.id)
            )).scalar_one()
            invoice_evidence = list((await session.execute(
                select(EvidenceObject).where(
                    EvidenceObject.step_id == amount_step.id,
                    EvidenceObject.object_type == "invoice",
                )
            )).scalars().all())
        assert attempt.details["assertion_passed"] is False
        assert attempt.details["observation"] == 2900
        assert invoice_evidence[0].snapshot["total"] == 2900


@pytest.mark.asyncio
async def test_stripe_api_failure_is_infra_error_not_defect(monkeypatch):
    async with fresh_database(monkeypatch) as maker:
        async with maker() as session:
            tenant_a, _ = await seed(session)
            await session.commit()
            run = await create_run(session, tenant_a, "stripe-fail-1")

        gateway, _, executor = await make_executor()
        gateway.fail_before["create_test_clock"] = StripeApiFailure("definitive 400")
        await BillingReliabilityWorker(executor=executor).run_until_idle(maker)

        finished = await load_run(maker, run.id)
        assert finished.execution_status.value == "INFRA_ERROR"
        assert finished.verdict.value == "NOT_EVALUATED"
        assert finished.billing_status.value == "NOT_ELIGIBLE"
        assert finished.failure_classification == "EXECUTOR_ERROR"


@pytest.mark.asyncio
async def test_reconciliation_adopts_ambiguous_subscription_and_completes(monkeypatch):
    async with fresh_database(monkeypatch) as maker:
        async with maker() as session:
            tenant_a, _ = await seed(session)
            await session.commit()
            run = await create_run(session, tenant_a, "stripe-reconcile-1")

        gateway, merchant, executor = await make_executor()
        gateway.ambiguous_after_once.add("create_subscription")
        worker = BillingReliabilityWorker(worker_id="w1", executor=executor)
        await worker.run_until_idle(maker)

        failed = await load_run(maker, run.id)
        assert failed.execution_status.value == "INFRA_ERROR"
        assert failed.failure_classification == "UNKNOWN_OPERATION"
        steps = await load_steps(maker, run.id)
        assert steps[0].execution_status.value == "UNKNOWN"
        assert gateway.created["subscription"] == 1

        # Retry is blocked while UNKNOWN is unresolved.
        async with maker() as session:
            with pytest.raises(InvalidStateTransition, match="UNKNOWN"):
                await RunOrchestrator.retry_run(session, tenant_a, run.id)
            await session.rollback()

        service = StripeReconciliationService(gateway)
        report = await service.reconcile_run(maker, tenant_a, run.id)
        assert report.fully_resolved
        assert report.resolved_step_ids == [str(steps[0].id)]
        assert report.adopted_resources["subscription"] in gateway.subscriptions

        after = await load_run(maker, run.id)
        assert after.execution_status.value == "QUEUED"
        steps = await load_steps(maker, run.id)
        assert steps[0].execution_status.value == "SUCCEEDED"
        async with maker() as session:
            step_attempts = list((await session.execute(
                select(RunAttempt).where(RunAttempt.step_id == steps[0].id)
                .order_by(RunAttempt.attempt_number)
            )).scalars().all())
        assert [a.status.value for a in step_attempts] == ["UNKNOWN", "SUCCEEDED"]
        assert step_attempts[1].details["reconciled"] is True

        await BillingReliabilityWorker(worker_id="w2", executor=executor).run_until_idle(maker)
        finished = await load_run(maker, run.id)
        assert finished.execution_status.value == "COMPLETED"
        assert finished.verdict.value == "PASS"
        assert gateway.created["test_clock"] == 1
        assert gateway.created["customer"] == 1
        assert gateway.created["subscription"] == 1
        assert len(merchant.create_subscription_calls) == 1


@pytest.mark.asyncio
async def test_unresolved_unknown_blocks_replay(monkeypatch):
    async with fresh_database(monkeypatch) as maker:
        async with maker() as session:
            tenant_a, _ = await seed(session)
            await session.commit()
            run = await create_run(session, tenant_a, "stripe-unresolved-1")

        gateway, _, executor = await make_executor()
        gateway.ambiguous_after_once.add("create_test_clock")
        await BillingReliabilityWorker(executor=executor).run_until_idle(maker)
        steps = await load_steps(maker, run.id)
        assert steps[0].execution_status.value == "UNKNOWN"

        # A second identically-named clock makes adoption ambiguous.
        await gateway.create_test_clock(
            name=f"ariv-billing-run-{run.id}",
            metadata={"ariv_run_id": str(run.id)},
        )
        service = StripeReconciliationService(gateway)
        report = await service.reconcile_run(maker, tenant_a, run.id)
        assert not report.fully_resolved
        assert report.unresolved_step_ids == [str(steps[0].id)]

        steps = await load_steps(maker, run.id)
        assert steps[0].execution_status.value == "UNKNOWN"
        async with maker() as session:
            with pytest.raises(InvalidStateTransition, match="UNKNOWN"):
                await RunOrchestrator.retry_run(session, tenant_a, run.id)
            await session.rollback()
            outbox = (await session.execute(
                select(RunOutbox).where(RunOutbox.run_id == run.id)
            )).scalar_one()
            assert outbox.status.value == "UNKNOWN"

        worker = BillingReliabilityWorker(executor=executor)
        await expire_lease(maker, run.id)
        assert await worker.poll_once(maker) == 0


@pytest.mark.asyncio
async def test_crash_after_stripe_accept_resume_without_duplicates(monkeypatch):
    async with fresh_database(monkeypatch) as maker:
        async with maker() as session:
            tenant_a, _ = await seed(session)
            await session.commit()
            run = await create_run(session, tenant_a, "stripe-crash-1")

        gateway, _, executor = await make_executor()
        gateway.crash_after_once.add("create_subscription")
        worker_one = BillingReliabilityWorker(worker_id="crash-worker", executor=executor)
        with pytest.raises(FakeCrash):
            await worker_one.poll_once(maker)

        steps = await load_steps(maker, run.id)
        assert steps[0].execution_status.value == "RUNNING"
        async with maker() as session:
            attempt = (await session.execute(
                select(RunAttempt).where(RunAttempt.step_id == steps[0].id)
            )).scalar_one()
        recorded_types = {
            r["resource_type"] for r in attempt.details["external_resources"]
        }
        assert recorded_types == {"test_clock", "customer", "payment_method"}
        assert gateway.created["subscription"] == 1

        await expire_lease(maker, run.id)
        await BillingReliabilityWorker(
            worker_id="resume-worker", executor=executor).run_until_idle(maker)

        finished = await load_run(maker, run.id)
        assert finished.execution_status.value == "COMPLETED"
        assert finished.verdict.value == "PASS"
        assert gateway.created["test_clock"] == 1
        assert gateway.created["customer"] == 1
        assert gateway.created["subscription"] == 1
        steps = await load_steps(maker, run.id)
        async with maker() as session:
            step_attempts = list((await session.execute(
                select(RunAttempt).where(RunAttempt.step_id == steps[0].id)
                .order_by(RunAttempt.attempt_number)
            )).scalars().all())
        assert [a.status.value for a in step_attempts] == ["FAILED", "SUCCEEDED"]
        assert step_attempts[0].error_classification == "WORKER_INTERRUPTED"


@pytest.mark.asyncio
async def test_advance_unknown_reconciled_by_clock_inspection(monkeypatch):
    async with fresh_database(monkeypatch) as maker:
        async with maker() as session:
            tenant_a, _ = await seed(session)
            await session.commit()
            run = await create_run(session, tenant_a, "stripe-advance-unknown-1")

        gateway, _, executor = await make_executor()
        gateway.ambiguous_after_once.add("advance_test_clock")
        await BillingReliabilityWorker(executor=executor).run_until_idle(maker)

        steps = await load_steps(maker, run.id)
        assert steps[0].execution_status.value == "SUCCEEDED"
        assert steps[1].execution_status.value == "UNKNOWN"
        assert gateway.calls.count("advance_test_clock") == 1

        service = StripeReconciliationService(gateway)
        first = await service.reconcile_run(maker, tenant_a, run.id)
        assert not first.fully_resolved  # clock still advancing on first look
        second = await service.reconcile_run(maker, tenant_a, run.id)
        assert second.fully_resolved
        assert second.resolved_step_ids == [str(steps[1].id)]
        # The advance POST was never replayed.
        assert gateway.calls.count("advance_test_clock") == 1

        await BillingReliabilityWorker(executor=executor).run_until_idle(maker)
        finished = await load_run(maker, run.id)
        assert finished.execution_status.value == "COMPLETED"
        assert finished.verdict.value == "PASS"
        assert gateway.calls.count("advance_test_clock") == 1
