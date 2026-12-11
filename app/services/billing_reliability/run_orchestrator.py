"""Durable creation, retry, and lifecycle guards for billing runs.

Run creation is a single database transaction: resolve the exact tenant-owned
scenario version, resolve its exact approved contract version from the
database (client-supplied approval/terms are never accepted), compile with
the existing deterministic compiler, persist the compiled plan JSON and its
SHA-256, create ordered RunStep rows, and seed the initial RunOutbox command.
No external API calls occur inside this transaction. The caller commits.

Repeated creation requests carrying the same explicit creation identity
return the existing run. A caller that intentionally starts another scenario
execution supplies a new creation identity and receives a new run identity.
"""
from __future__ import annotations

import uuid
from datetime import datetime, timezone
from typing import Union
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.domain.billing_reliability.models import (
    BillingScenarioVersion,
    RunAttempt,
    RunOutbox,
    RunStep,
    TestRun,
)
from app.domain.billing_reliability.schemas import (
    Action,
    AttemptStatus,
    BillingStatus,
    ExecutionStatus,
    FailureClassification,
    OutboxStatus,
    StepExecutionStatus,
    Verdict,
)
from app.domain.tenant import Tenant
from app.services.billing_reliability.contract_engine import resolve_contract
from app.services.billing_reliability.scenario_compiler import compile_scenario


class InvalidStateTransition(ValueError):
    """Requested billing-run execution-status transition is not allowed."""


class CreationIdentityConflict(ValueError):
    """A creation identity was reused with different run references."""


# Forward-only lifecycle. Terminal states have no outgoing transitions;
# retry_run is the single explicit recovery path back to QUEUED.
RUN_TRANSITIONS: dict[ExecutionStatus, frozenset[ExecutionStatus]] = {
    ExecutionStatus.QUEUED: frozenset({
        ExecutionStatus.PROVISIONING, ExecutionStatus.INFRA_ERROR,
        ExecutionStatus.TIMED_OUT, ExecutionStatus.CANCELLED,
    }),
    ExecutionStatus.PROVISIONING: frozenset({
        ExecutionStatus.DRIVING_APP, ExecutionStatus.ADVANCING_CLOCK,
        ExecutionStatus.AWAITING_STRIPE, ExecutionStatus.COLLECTING_EVIDENCE,
        ExecutionStatus.VALIDATING, ExecutionStatus.COMPLETED,
        ExecutionStatus.INFRA_ERROR, ExecutionStatus.TIMED_OUT,
        ExecutionStatus.CANCELLED,
    }),
    ExecutionStatus.DRIVING_APP: frozenset({
        ExecutionStatus.ADVANCING_CLOCK, ExecutionStatus.AWAITING_STRIPE,
        ExecutionStatus.COLLECTING_EVIDENCE, ExecutionStatus.VALIDATING,
        ExecutionStatus.COMPLETED, ExecutionStatus.INFRA_ERROR,
        ExecutionStatus.TIMED_OUT, ExecutionStatus.CANCELLED,
    }),
    ExecutionStatus.ADVANCING_CLOCK: frozenset({
        ExecutionStatus.AWAITING_STRIPE, ExecutionStatus.DRIVING_APP,
        ExecutionStatus.COLLECTING_EVIDENCE, ExecutionStatus.VALIDATING,
        ExecutionStatus.COMPLETED, ExecutionStatus.INFRA_ERROR,
        ExecutionStatus.TIMED_OUT, ExecutionStatus.CANCELLED,
    }),
    ExecutionStatus.AWAITING_STRIPE: frozenset({
        ExecutionStatus.DRIVING_APP, ExecutionStatus.COLLECTING_EVIDENCE,
        ExecutionStatus.VALIDATING, ExecutionStatus.COMPLETED,
        ExecutionStatus.INFRA_ERROR, ExecutionStatus.TIMED_OUT,
        ExecutionStatus.CANCELLED,
    }),
    ExecutionStatus.COLLECTING_EVIDENCE: frozenset({
        ExecutionStatus.VALIDATING, ExecutionStatus.COMPLETED,
        ExecutionStatus.INFRA_ERROR, ExecutionStatus.TIMED_OUT,
        ExecutionStatus.CANCELLED,
    }),
    ExecutionStatus.VALIDATING: frozenset({
        ExecutionStatus.COMPLETED, ExecutionStatus.INFRA_ERROR,
        ExecutionStatus.TIMED_OUT, ExecutionStatus.CANCELLED,
    }),
    ExecutionStatus.COMPLETED: frozenset(),
    ExecutionStatus.INFRA_ERROR: frozenset(),
    ExecutionStatus.TIMED_OUT: frozenset(),
    ExecutionStatus.CANCELLED: frozenset(),
}

TERMINAL_RUN_STATUSES = frozenset({
    ExecutionStatus.COMPLETED, ExecutionStatus.INFRA_ERROR,
    ExecutionStatus.TIMED_OUT, ExecutionStatus.CANCELLED,
})


def transition_run(
    run: TestRun,
    new_status: ExecutionStatus,
    *,
    failure_classification: FailureClassification | str | None = None,
    now: datetime | None = None,
) -> TestRun:
    """Move a run to ``new_status`` if the transition graph allows it.

    Transitioning to the current status is a no-op (worker resume re-enters
    the phase it crashed in). Raises :class:`InvalidStateTransition` otherwise.
    """
    now = now or datetime.now(timezone.utc)
    current = ExecutionStatus(run.execution_status)
    new_status = ExecutionStatus(new_status)
    if new_status == current:
        return run
    if new_status not in RUN_TRANSITIONS[current]:
        raise InvalidStateTransition(
            f"billing run cannot transition from {current.value} to {new_status.value}"
        )
    run.execution_status = new_status
    run.updated_at = now
    if run.started_at is None and new_status not in TERMINAL_RUN_STATUSES:
        run.started_at = now
    if new_status in TERMINAL_RUN_STATUSES:
        run.finished_at = now
        if failure_classification is not None:
            run.failure_classification = (
                failure_classification.value
                if isinstance(failure_classification, FailureClassification)
                else str(failure_classification)
            )
    return run


def _tenant_id_of(tenant_or_id: Union[Tenant, UUID]) -> UUID:
    return tenant_or_id.id if isinstance(tenant_or_id, Tenant) else UUID(str(tenant_or_id))


def _operation_identity(run_id: UUID, step_order: int, action: Action) -> str:
    """Stable operation identity, identical across every retry of the step."""
    return f"billing-run:{run_id}:step:{step_order}:{action.value}"


def _command_identity(run_id: UUID, generation: int) -> str:
    return f"billing-run:{run_id}:execute:{generation}"


async def _find_by_creation_id(
    session: AsyncSession, tenant_id: UUID, creation_id: str
) -> TestRun | None:
    result = await session.execute(
        select(TestRun).where(
            TestRun.tenant_id == tenant_id, TestRun.creation_id == creation_id,
        )
    )
    return result.scalar_one_or_none()


def _check_existing_matches(
    existing: TestRun, *, scenario_id: str, scenario_version: int,
    contract_id: str | None, contract_version: int | None,
) -> None:
    if (
        existing.scenario_id != scenario_id
        or existing.scenario_version != scenario_version
        or (contract_id is not None and existing.contract_id != contract_id)
        or (contract_version is not None and existing.contract_version != contract_version)
    ):
        raise CreationIdentityConflict(
            "creation identity already used for a run with different references"
        )


class RunOrchestrator:
    """Creates and retries durable billing runs. See module docstring."""

    MAX_ATTEMPTS = 3

    @staticmethod
    async def create_run(
        session: AsyncSession,
        tenant_or_id: Union[Tenant, UUID],
        scenario_id: str | None = None,
        scenario_version: int | None = None,
        creation_id: str | None = None,
        *,
        creation_identity: str | None = None,
        contract_id: str | None = None,
        contract_version: int | None = None,
    ) -> TestRun:
        """Create a run for an exact approved scenario/contract version pair.

        Only references are accepted from the caller — never approval state,
        commercial terms, expected amounts, or a compiled plan. The stored
        scenario row is authoritative for its contract reference; an optional
        caller-supplied contract reference must match it exactly.

        Flushes the run, steps, and initial outbox in the caller's
        transaction (atomic with the caller's commit). If ``creation_id`` is
        supplied and a run already exists for it (matching references), that
        existing run is returned unchanged.
        """
        tenant_id = _tenant_id_of(tenant_or_id)
        if scenario_id is None or scenario_version is None:
            raise ValueError("scenario_id and scenario_version are required")
        if creation_id is not None and creation_identity is not None:
            if creation_id != creation_identity:
                raise ValueError("creation_id and creation_identity disagree")
        creation_id = creation_id or creation_identity or uuid.uuid4().hex

        existing = await _find_by_creation_id(session, tenant_id, creation_id)
        if existing is not None:
            _check_existing_matches(
                existing, scenario_id=scenario_id, scenario_version=scenario_version,
                contract_id=contract_id, contract_version=contract_version,
            )
            return existing

        scenario_row = await session.get(
            BillingScenarioVersion, (tenant_id, scenario_id, scenario_version)
        )
        if scenario_row is None:
            raise LookupError("scenario version does not exist for this tenant")
        scenario = scenario_row.definition()

        if contract_id is not None and contract_id != scenario.contract.contract_id:
            raise ValueError("scenario references a different contract_id than supplied")
        if contract_version is not None and contract_version != scenario.contract.version:
            raise ValueError("scenario references a different contract version than supplied")

        # resolve_contract loads the stored row and requires APPROVED state.
        contract = await resolve_contract(session, tenant_id, scenario.contract)
        plan = compile_scenario(scenario, contract)
        plan_json = plan.model_dump(mode="json", exclude_none=True)
        plan_sha = plan.sha256()

        now = datetime.now(timezone.utc)
        run_id = uuid.uuid4()
        run = TestRun(
            id=run_id,
            tenant_id=tenant_id,
            creation_id=creation_id,
            contract_id=contract.contract_id,
            contract_version=contract.version,
            scenario_id=scenario.scenario_id,
            scenario_version=scenario.version,
            compiled_plan=plan_json,
            compiled_plan_sha256=plan_sha,
            execution_status=ExecutionStatus.QUEUED,
            verdict=Verdict.NOT_EVALUATED,
            billing_status=BillingStatus.NOT_ELIGIBLE,
        )
        try:
            async with session.begin_nested():
                session.add(run)
                await session.flush()
                steps = [
                    RunStep(
                        tenant_id=tenant_id,
                        run_id=run_id,
                        step_order=index,
                        step_type=planned.action.value,
                        operation_identity=_operation_identity(run_id, index, planned.action),
                        execution_status=StepExecutionStatus.PENDING,
                        attempt_count=0,
                    )
                    for index, planned in enumerate(plan.steps, start=1)
                ]
                session.add_all(steps)
                await session.flush()
                session.add(RunOutbox(
                    command_identity=_command_identity(run_id, 0),
                    tenant_id=tenant_id,
                    run_id=run_id,
                    step_id=steps[0].id,
                    payload={
                        "command": "execute_run",
                        "run_id": str(run_id),
                        "step_id": str(steps[0].id),
                        "operation_identity": steps[0].operation_identity,
                        "plan_sha256": plan_sha,
                    },
                    status=OutboxStatus.PENDING,
                    attempt_count=0,
                    max_attempts=RunOrchestrator.MAX_ATTEMPTS,
                    next_retry_at=now,
                ))
                await session.flush()
        except IntegrityError:
            # Concurrent duplicate creation_id: the savepoint rolled back;
            # return the winner instead of leaking a uniqueness failure.
            raced = await _find_by_creation_id(session, tenant_id, creation_id)
            if raced is None:
                raise
            _check_existing_matches(
                raced, scenario_id=scenario_id, scenario_version=scenario_version,
                contract_id=contract_id, contract_version=contract_version,
            )
            return raced
        return run

    # Backwards-friendly alias.
    create = create_run

    @staticmethod
    async def get_run(
        session: AsyncSession, tenant_or_id: Union[Tenant, UUID], run_id: UUID
    ) -> TestRun | None:
        """Tenant-scoped run lookup; ``None`` for another tenant's run."""
        tenant_id = _tenant_id_of(tenant_or_id)
        result = await session.execute(
            select(TestRun).where(TestRun.id == run_id, TestRun.tenant_id == tenant_id)
        )
        return result.scalar_one_or_none()

    @staticmethod
    async def retry_run(
        session: AsyncSession, tenant_or_id: Union[Tenant, UUID], run_id: UUID
    ) -> TestRun:
        """Requeue an existing run in place: same identity, same compiled plan.

        Completed (SUCCEEDED) steps are never reset or re-executed. FAILED or
        orphaned RUNNING steps become PENDING again under their original
        stable operation identities. Runs with an UNKNOWN step are rejected:
        an ambiguous external operation must first be resolved by
        ``StripeReconciliationService`` (Task 004), which establishes the
        outcome and then reuses this retry path. Flushes only; caller commits.
        """
        tenant_id = _tenant_id_of(tenant_or_id)
        run = await RunOrchestrator.get_run(session, tenant_id, run_id)
        if run is None:
            raise LookupError("billing run does not exist for this tenant")
        if run.execution_status == ExecutionStatus.COMPLETED:
            raise InvalidStateTransition(
                "completed billing run cannot be retried; start a new run instead"
            )

        steps_result = await session.execute(
            select(RunStep)
            .where(RunStep.tenant_id == tenant_id, RunStep.run_id == run_id)
            .order_by(RunStep.step_order)
        )
        steps = list(steps_result.scalars().all())
        if any(step.execution_status == StepExecutionStatus.UNKNOWN for step in steps):
            raise InvalidStateTransition(
                "billing run has an UNKNOWN step outcome that requires "
                "reconciliation before any retry"
            )

        now = datetime.now(timezone.utc)
        active = await session.execute(
            select(RunOutbox).where(
                RunOutbox.tenant_id == tenant_id,
                RunOutbox.run_id == run_id,
                RunOutbox.status.in_([OutboxStatus.PENDING, OutboxStatus.CLAIMED]),
            )
        )
        active_outboxes = list(active.scalars().all())
        if any(
            item.status == OutboxStatus.PENDING
            or (item.lease_expires_at is not None and item.lease_expires_at > now)
            for item in active_outboxes
        ):
            return run  # Already queued or actively leased: retry is a no-op.

        for step in steps:
            if step.execution_status in (
                StepExecutionStatus.FAILED, StepExecutionStatus.RUNNING,
            ):
                if step.execution_status == StepExecutionStatus.RUNNING:
                    attempts = await session.execute(
                        select(RunAttempt).where(
                            RunAttempt.step_id == step.id,
                            RunAttempt.status == AttemptStatus.RUNNING,
                        )
                    )
                    for attempt in attempts.scalars().all():
                        attempt.status = AttemptStatus.FAILED
                        attempt.error_classification = (
                            FailureClassification.WORKER_INTERRUPTED.value
                        )
                        attempt.error_message = "superseded by retry after worker interruption"
                        attempt.finished_at = now
                step.execution_status = StepExecutionStatus.PENDING
                step.last_error_classification = None
                step.last_error = None
                step.finished_at = None
                step.updated_at = now

        generation = await session.scalar(
            select(func.count()).select_from(RunOutbox).where(
                RunOutbox.tenant_id == tenant_id, RunOutbox.run_id == run_id,
            )
        )
        first_incomplete = next(
            (s for s in steps if s.execution_status == StepExecutionStatus.PENDING), None,
        )
        if first_incomplete is None:
            raise InvalidStateTransition("billing run has no incomplete steps to retry")

        run.execution_status = ExecutionStatus.QUEUED
        run.verdict = Verdict.NOT_EVALUATED
        run.billing_status = BillingStatus.NOT_ELIGIBLE
        run.failure_classification = None
        run.finished_at = None
        run.updated_at = now
        session.add(RunOutbox(
            command_identity=_command_identity(run_id, int(generation)),
            tenant_id=tenant_id,
            run_id=run_id,
            step_id=first_incomplete.id,
            payload={
                "command": "execute_run",
                "run_id": str(run_id),
                "step_id": str(first_incomplete.id),
                "operation_identity": first_incomplete.operation_identity,
                "plan_sha256": run.compiled_plan_sha256,
            },
            status=OutboxStatus.PENDING,
            attempt_count=0,
            max_attempts=RunOrchestrator.MAX_ATTEMPTS,
            next_retry_at=now,
        ))
        await session.flush()
        return run
