"""Durable billing-reliability worker.

Separate from the Razorpay ExecutionWorker. It claims RunOutbox commands
with PostgreSQL ``FOR UPDATE SKIP LOCKED`` plus database-backed leases,
delegates each step to a pluggable executor (deterministic local executor
by default; the Task 004 Stripe sandbox executor when configured), and
checkpoints every step in its own committed transaction:

1. attempt-start checkpoint (attempt RUNNING, step RUNNING, phase advanced),
2. executor call outside any transaction,
3. outcome checkpoint (attempt outcome, step outcome, evidence, phase).

A worker that dies between checkpoints therefore leaves either a fully
committed completed step or an orphaned RUNNING attempt. On resume (after
lease expiry) orphaned RUNNING attempts are marked WORKER_INTERRUPTED and
their steps re-run under the same stable operation identity; SUCCEEDED steps
are never executed again.

An executor outcome of UNKNOWN (ambiguous external mutation, in a future
phase) is preserved end-to-end — step UNKNOWN, outbox UNKNOWN, run
INFRA_ERROR/UNKNOWN_OPERATION — and is never blindly replayed.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone, timedelta
from typing import Any, Awaitable, Callable, Protocol
from uuid import UUID

from sqlalchemy import and_, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.domain.billing_reliability.models import (
    EvidenceObject,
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
from app.services.billing_reliability.run_orchestrator import transition_run
from app.services.billing_reliability.scenario_compiler import CompiledPlan

logger = logging.getLogger("ariv.services.billing_worker")

# Run execution phase entered while a given compiled step executes.
ACTION_PHASES: dict[Action, ExecutionStatus] = {
    Action.SIGNUP: ExecutionStatus.PROVISIONING,
    Action.ADVANCE: ExecutionStatus.ADVANCING_CLOCK,
    Action.OBSERVE: ExecutionStatus.AWAITING_STRIPE,
    Action.COLLECT: ExecutionStatus.COLLECTING_EVIDENCE,
    Action.AMOUNT: ExecutionStatus.VALIDATING,
    Action.CURRENCY: ExecutionStatus.VALIDATING,
    Action.PAYMENT: ExecutionStatus.VALIDATING,
    Action.ENTITLEMENT: ExecutionStatus.VALIDATING,
}

SessionFactory = Callable[[], AsyncSession]


@dataclass(frozen=True)
class ExternalResourceRecord:
    """An external object persisted for this run by a previous attempt."""

    resource_type: str
    external_id: str
    operation_identity: str | None = None
    metadata: dict[str, Any] = field(default_factory=dict)


# Callback the worker supplies so executors can persist an external object
# ID immediately after a successful external POST, before returning.
RecordExternalResource = Callable[..., Awaitable[None]]


@dataclass(frozen=True)
class StepContext:
    tenant_id: UUID
    run_id: UUID
    step_id: UUID
    step_order: int
    action: Action
    operation_identity: str
    attempt_number: int
    plan_sha256: str
    compiled_plan: CompiledPlan
    expected: Any = None
    prior_external_resources: tuple[ExternalResourceRecord, ...] = ()
    record_external_resource: RecordExternalResource | None = field(
        default=None, repr=False, compare=False,
    )


@dataclass(frozen=True)
class EvidenceSpec:
    """One evidence object an executor wants persisted for its step."""

    source_system: str
    object_type: str
    external_id: str | None
    snapshot: dict[str, Any]
    api_version: str | None = None
    observed_at: datetime | None = None
    storage_reference: str | None = None


@dataclass
class StepOutcome:
    """Typed executor result. Session/DB recording is the worker's job."""

    status: AttemptStatus  # SUCCEEDED, FAILED, or UNKNOWN (never RUNNING)
    observation: Any = None
    assertion_passed: bool | None = None
    error_classification: FailureClassification | None = None
    error_message: str | None = None
    source_system: str = "local_test_executor"
    object_type: str = "step_observation"
    external_id: str | None = None
    api_version: str | None = "1"
    # When supplied, the worker persists exactly these evidence objects
    # (e.g. one per Stripe object) instead of the single default wrapper.
    evidence_objects: tuple[EvidenceSpec, ...] | list[EvidenceSpec] | None = None


class StepExecutor(Protocol):
    """Executor interface consumed by BillingReliabilityWorker."""

    async def execute(self, ctx: StepContext) -> StepOutcome: ...


class LocalTestStepExecutor:
    """Deterministic local executor for Task 003. No external calls.

    Observations default to the compiled plan's own expectations, so a run
    passes unless a test injects an observed override (simulating a merchant
    defect) or a failure/unknown/timeout action. Assertion steps report
    ``assertion_passed`` separately from execution success: a mismatch is a
    DEFECT verdict, never an infrastructure failure.
    """

    def __init__(
        self,
        *,
        observed_overrides: dict[Any, Any] | None = None,
        fail_on: Any = None,
        unknown_on: Any = None,
        timeout_on: Any = None,
    ):
        self.observed_overrides = {
            self._norm(key): value for key, value in (observed_overrides or {}).items()
        }
        self.fail_on = {self._norm(a) for a in (fail_on or set())}
        self.unknown_on = {self._norm(a) for a in (unknown_on or set())}
        self.timeout_on = {self._norm(a) for a in (timeout_on or set())}

    @staticmethod
    def _norm(action: Any) -> Action:
        return action if isinstance(action, Action) else Action(str(action))

    async def execute(self, ctx: StepContext) -> StepOutcome:
        if ctx.action in self.unknown_on:
            return StepOutcome(
                status=AttemptStatus.UNKNOWN,
                observation={"ambiguous_outcome": True, "step": ctx.action.value},
                error_classification=FailureClassification.UNKNOWN_OPERATION,
                error_message="executor reported an ambiguous operation outcome",
            )
        if ctx.action in self.timeout_on:
            return StepOutcome(
                status=AttemptStatus.FAILED,
                error_classification=FailureClassification.TIMEOUT,
                error_message="local executor step timed out",
            )
        if ctx.action in self.fail_on:
            return StepOutcome(
                status=AttemptStatus.FAILED,
                error_classification=FailureClassification.EXECUTOR_ERROR,
                error_message=f"local executor failed step {ctx.action.value}",
            )

        if ctx.action in self.observed_overrides:
            observed = self.observed_overrides[ctx.action]
        elif ctx.expected is not None:
            observed = ctx.expected
        elif ctx.action == Action.SIGNUP:
            observed = {
                "local_subscription_id": f"local-sub-{ctx.run_id.hex[:12]}",
                "state": ctx.compiled_plan.terms.subscription_state,
            }
        elif ctx.action == Action.ADVANCE:
            observed = {"clock_advanced_to_next_renewal": True}
        elif ctx.action == Action.COLLECT:
            amount = next(
                (s.expected for s in ctx.compiled_plan.steps if s.action == Action.AMOUNT),
                None,
            )
            observed = {
                "amount_minor": amount,
                "currency": ctx.compiled_plan.terms.currency,
            }
        else:  # pragma: no cover - closed Action set is exhaustive above
            observed = {"step": ctx.action.value}

        assertion_passed = None if ctx.expected is None else observed == ctx.expected
        return StepOutcome(
            status=AttemptStatus.SUCCEEDED,
            observation=observed,
            assertion_passed=assertion_passed,
        )


def _redact(value: Any) -> Any:
    """Strip secret-looking keys before an observation becomes evidence."""
    secret_markers = ("secret", "password", "token", "api_key", "apikey", "authorization")
    if isinstance(value, dict):
        return {
            key: _redact(item)
            for key, item in value.items()
            if not any(marker in str(key).lower() for marker in secret_markers)
        }
    if isinstance(value, list):
        return [_redact(item) for item in value]
    return value


def content_hash_for(snapshot: Any) -> str:
    """SHA-256 over the canonical snapshot JSON (integrity check only)."""
    canonical = json.dumps(snapshot, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _evidence_snapshot(ctx: StepContext, outcome: StepOutcome) -> dict[str, Any]:
    return {
        "step_type": ctx.action.value,
        "step_order": ctx.step_order,
        "operation_identity": ctx.operation_identity,
        "plan_sha256": ctx.plan_sha256,
        "expected": ctx.expected,
        "observed": _redact(outcome.observation),
        "assertion_passed": outcome.assertion_passed,
    }


class BillingReliabilityWorker:
    """Claims and executes billing-run outbox commands durably."""

    def __init__(
        self,
        *,
        worker_id: str | None = None,
        lease_seconds: int = 30,
        batch_size: int = 1,
        max_attempts: int = 3,
        executor: StepExecutor | None = None,
    ):
        self.worker_id = worker_id or f"billing-worker-{uuid.uuid4().hex[:12]}"
        self.lease_seconds = lease_seconds
        self.batch_size = batch_size
        self.max_attempts = max_attempts
        self.executor = executor or LocalTestStepExecutor()

    # -- session handling ----------------------------------------------------
    @staticmethod
    def _factory(session_factory_or_session) -> SessionFactory:
        if callable(session_factory_or_session):
            return session_factory_or_session
        # An AsyncSession: derive a maker bound to the same engine so each
        # checkpoint can commit independently of the caller's session.
        maker = async_sessionmaker(
            bind=session_factory_or_session.bind, expire_on_commit=False,
        )
        return maker

    # -- claiming ------------------------------------------------------------
    async def claim_next(self, session: AsyncSession) -> RunOutbox | None:
        """Claim one due command under a lease. Flushes; caller commits."""
        now = datetime.now(timezone.utc)
        stmt = (
            select(RunOutbox)
            .where(
                and_(
                    or_(
                        RunOutbox.status == OutboxStatus.PENDING,
                        and_(
                            RunOutbox.status == OutboxStatus.CLAIMED,
                            RunOutbox.lease_expires_at < now,
                        ),
                    ),
                    RunOutbox.attempt_count < RunOutbox.max_attempts,
                    or_(
                        RunOutbox.next_retry_at.is_(None),
                        RunOutbox.next_retry_at <= now,
                    ),
                )
            )
            .order_by(RunOutbox.created_at.asc())
            .with_for_update(skip_locked=True)
            .limit(1)
        )
        result = await session.execute(stmt)
        outbox = result.scalar_one_or_none()
        if outbox is None:
            return None
        outbox.status = OutboxStatus.CLAIMED
        outbox.claimed_by = self.worker_id
        outbox.claimed_at = now
        outbox.lease_expires_at = now + timedelta(seconds=self.lease_seconds)
        outbox.attempt_count += 1
        outbox.updated_at = now
        await session.flush()
        return outbox

    async def _claim_ids(self, factory: SessionFactory) -> list[UUID]:
        ids: list[UUID] = []
        async with factory() as session:
            async with session.begin():
                for _ in range(self.batch_size):
                    outbox = await self.claim_next(session)
                    if outbox is None:
                        break
                    ids.append(outbox.id)
        return ids

    async def _expire_exhausted_claims(self, factory: SessionFactory) -> None:
        """Dead-letter claims whose workers kept dying until attempts ran out."""
        now = datetime.now(timezone.utc)
        async with factory() as session:
            async with session.begin():
                result = await session.execute(
                    select(RunOutbox).where(
                        RunOutbox.status == OutboxStatus.CLAIMED,
                        RunOutbox.lease_expires_at < now,
                        RunOutbox.attempt_count >= RunOutbox.max_attempts,
                    )
                )
                for outbox in result.scalars().all():
                    outbox.status = OutboxStatus.DEAD_LETTERED
                    outbox.last_error = "worker lease expired and attempt budget exhausted"
                    outbox.lease_expires_at = None
                    outbox.updated_at = now
                    run = await session.get(TestRun, outbox.run_id)
                    if run is not None and run.execution_status not in (
                        ExecutionStatus.COMPLETED, ExecutionStatus.INFRA_ERROR,
                        ExecutionStatus.TIMED_OUT, ExecutionStatus.CANCELLED,
                    ):
                        transition_run(
                            run, ExecutionStatus.INFRA_ERROR,
                            failure_classification=FailureClassification.ATTEMPTS_EXHAUSTED,
                            now=now,
                        )

    # -- polling -------------------------------------------------------------
    async def poll_once(self, session_factory_or_session) -> int:
        """Claim and process up to ``batch_size`` commands.

        Accepts a session factory (preferred) or an ``AsyncSession`` (a maker
        is derived from its engine). Returns the number of commands claimed.
        A ``BaseException`` from the executor (e.g. a simulated process
        crash) propagates deliberately, leaving the committed claim and any
        committed step checkpoints in place for the next worker.
        """
        factory = self._factory(session_factory_or_session)
        await self._expire_exhausted_claims(factory)
        claimed_ids = await self._claim_ids(factory)
        for outbox_id in claimed_ids:
            await self._process_claimed(factory, outbox_id)
        return len(claimed_ids)

    async def run_until_idle(self, session_factory_or_session, *, max_polls: int = 100) -> int:
        """Poll until no command is claimable (or ``max_polls`` is hit)."""
        total = 0
        for _ in range(max_polls):
            processed = await self.poll_once(session_factory_or_session)
            total += processed
            if processed == 0:
                break
        return total

    async def run_forever(
        self, session_factory_or_session, *, interval_seconds: float = 5.0,
    ) -> None:
        """Background loop helper. Not wired into the web lifespan by default."""
        while True:
            try:
                await self.poll_once(session_factory_or_session)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # a failed sweep must not kill the loop
                logger.error("billing worker sweep failed (non-fatal): %s", exc)
            await asyncio.sleep(interval_seconds)

    # -- per-command processing ---------------------------------------------
    async def _process_claimed(self, factory: SessionFactory, outbox_id: UUID) -> None:
        while True:
            ctx_attempt = await self._begin_next_step(factory, outbox_id)
            if ctx_attempt is None:
                return  # Run finalized or terminally stopped inside begin.
            ctx, attempt_id = ctx_attempt

            try:
                outcome = await self.executor.execute(ctx)
            except Exception as exc:  # ordinary executor errors are infra failures
                outcome = StepOutcome(
                    status=AttemptStatus.FAILED,
                    error_classification=FailureClassification.EXECUTOR_ERROR,
                    error_message=f"{type(exc).__name__}: {exc}",
                )
            # BaseException (simulated crash / KeyboardInterrupt) propagates:
            # the RUNNING attempt committed in _begin_next_step stays orphaned
            # for resume handling. Prior step checkpoints are already durable.

            action = await self._record_outcome(factory, outbox_id, ctx, attempt_id, outcome)
            if action != "continue":
                return

    async def _begin_next_step(
        self, factory: SessionFactory, outbox_id: UUID
    ) -> tuple[StepContext, UUID] | None:
        """Checkpoint attempt-start for the first incomplete step, or finalize."""
        now = datetime.now(timezone.utc)
        async with factory() as session:
            async with session.begin():
                outbox = await session.get(RunOutbox, outbox_id)
                run = await session.get(TestRun, outbox.run_id)
                if run.execution_status in (
                    ExecutionStatus.COMPLETED, ExecutionStatus.CANCELLED,
                    ExecutionStatus.TIMED_OUT,
                ):
                    outbox.status = OutboxStatus.COMPLETED
                    outbox.lease_expires_at = None
                    outbox.updated_at = now
                    return None

                steps = list((await session.execute(
                    select(RunStep)
                    .where(RunStep.run_id == run.id)
                    .order_by(RunStep.step_order)
                )).scalars().all())

                if any(s.execution_status == StepExecutionStatus.UNKNOWN for s in steps):
                    outbox.status = OutboxStatus.UNKNOWN
                    outbox.last_error = "run has an UNKNOWN step requiring reconciliation"
                    outbox.lease_expires_at = None
                    outbox.updated_at = now
                    if run.execution_status != ExecutionStatus.INFRA_ERROR:
                        transition_run(
                            run, ExecutionStatus.INFRA_ERROR,
                            failure_classification=FailureClassification.UNKNOWN_OPERATION,
                            now=now,
                        )
                    return None

                incomplete = [
                    s for s in steps
                    if s.execution_status in (
                        StepExecutionStatus.PENDING, StepExecutionStatus.RUNNING,
                    )
                ]
                if not incomplete:
                    defect_count = await session.scalar(
                        select(func.count()).select_from(RunAttempt).where(
                            and_(
                                RunAttempt.run_id == run.id,
                                RunAttempt.status == AttemptStatus.SUCCEEDED,
                                RunAttempt.details["assertion_passed"].as_boolean() == False,  # noqa: E712
                            )
                        )
                    )
                    self._finalize_run(run, bool(defect_count), outbox, now)
                    return None

                step = incomplete[0]
                if step.execution_status == StepExecutionStatus.RUNNING:
                    # Orphaned by a crashed worker (we now own the lease):
                    # close its RUNNING attempts, then re-run the step.
                    running = list((await session.execute(
                        select(RunAttempt).where(
                            RunAttempt.step_id == step.id,
                            RunAttempt.status == AttemptStatus.RUNNING,
                        )
                    )).scalars().all())
                    for attempt in running:
                        attempt.status = AttemptStatus.FAILED
                        attempt.error_classification = (
                            FailureClassification.WORKER_INTERRUPTED.value
                        )
                        attempt.error_message = "worker interrupted before outcome was recorded"
                        attempt.finished_at = now
                    step.execution_status = StepExecutionStatus.PENDING

                action = Action(step.step_type)
                if run.execution_status == ExecutionStatus.QUEUED:
                    # Requeued runs (retry/reconciliation) re-enter via PROVISIONING.
                    transition_run(run, ExecutionStatus.PROVISIONING, now=now)
                transition_run(run, ACTION_PHASES[action], now=now)

                prior_attempts = list((await session.execute(
                    select(RunAttempt)
                    .where(RunAttempt.run_id == run.id)
                    .order_by(RunAttempt.started_at, RunAttempt.attempt_number)
                )).scalars().all())
                prior_resources: list[ExternalResourceRecord] = []
                for prior in prior_attempts:
                    for entry in (prior.details or {}).get("external_resources") or []:
                        if isinstance(entry, dict) and entry.get("external_id"):
                            prior_resources.append(ExternalResourceRecord(
                                resource_type=str(entry.get("resource_type")),
                                external_id=str(entry["external_id"]),
                                operation_identity=entry.get("operation_identity"),
                                metadata=dict(entry.get("metadata") or {}),
                            ))

                existing_attempts = await session.scalar(
                    select(func.count()).select_from(RunAttempt).where(
                        RunAttempt.step_id == step.id
                    )
                )
                attempt_number = int(existing_attempts) + 1
                attempt = RunAttempt(
                    tenant_id=run.tenant_id,
                    run_id=run.id,
                    step_id=step.id,
                    attempt_number=attempt_number,
                    status=AttemptStatus.RUNNING,
                    worker_id=self.worker_id,
                    operation_identity=step.operation_identity,
                    started_at=now,
                )
                session.add(attempt)
                await session.flush()

                step.execution_status = StepExecutionStatus.RUNNING
                step.attempt_count = attempt_number
                if step.started_at is None:
                    step.started_at = now
                step.last_error_classification = None
                step.last_error = None
                step.updated_at = now
                run.updated_at = now

                plan = CompiledPlan.model_validate(run.compiled_plan)
                expected = next(
                    (p.expected for p in plan.steps if p.action == action), None,
                )
                attempt_pk = attempt.id

                async def record_external_resource(
                    resource_type: str,
                    external_id: str,
                    metadata: dict[str, Any] | None = None,
                    operation_identity: str | None = None,
                ) -> None:
                    """Persist an external ID on the RUNNING attempt, committed now."""
                    recorded_at = datetime.now(timezone.utc)
                    async with factory() as record_session:
                        async with record_session.begin():
                            current = await record_session.get(RunAttempt, attempt_pk)
                            details = dict(current.details or {})
                            resources = [
                                entry for entry in details.get("external_resources") or []
                                if not (
                                    entry.get("resource_type") == resource_type
                                    and entry.get("external_id") == external_id
                                )
                            ]
                            resources.append({
                                "resource_type": resource_type,
                                "external_id": external_id,
                                "operation_identity": operation_identity
                                or step.operation_identity,
                                "metadata": metadata or {},
                                "recorded_at": recorded_at.isoformat(),
                            })
                            details["external_resources"] = resources
                            current.details = details

                ctx = StepContext(
                    tenant_id=run.tenant_id,
                    run_id=run.id,
                    step_id=step.id,
                    step_order=step.step_order,
                    action=action,
                    operation_identity=step.operation_identity,
                    attempt_number=attempt_number,
                    plan_sha256=run.compiled_plan_sha256,
                    compiled_plan=plan,
                    expected=expected,
                    prior_external_resources=tuple(prior_resources),
                    record_external_resource=record_external_resource,
                )
                return ctx, attempt.id

    @staticmethod
    def _finalize_run(run: TestRun, defect: bool, outbox: RunOutbox, now) -> None:
        """All steps SUCCEEDED: verdict from recorded assertion outcomes."""
        # Direct terminal assignment: finalize is an internal worker action
        # after every step succeeded, entered from the last step's phase.
        run.execution_status = ExecutionStatus.COMPLETED
        run.verdict = Verdict.DEFECT if defect else Verdict.PASS
        # DEFECT is an evaluation outcome, not a failure: still billable-eligible.
        run.billing_status = BillingStatus.ELIGIBLE
        run.failure_classification = None
        run.finished_at = now
        run.updated_at = now
        if run.started_at is None:
            run.started_at = now
        outbox.status = OutboxStatus.COMPLETED
        outbox.lease_expires_at = None
        outbox.last_error = None
        outbox.updated_at = now

    async def _record_outcome(
        self,
        factory: SessionFactory,
        outbox_id: UUID,
        ctx: StepContext,
        attempt_id: UUID,
        outcome: StepOutcome,
    ) -> str:
        now = datetime.now(timezone.utc)
        async with factory() as session:
            async with session.begin():
                outbox = await session.get(RunOutbox, outbox_id)
                run = await session.get(TestRun, ctx.run_id)
                step = await session.get(RunStep, ctx.step_id)
                attempt = await session.get(RunAttempt, attempt_id)

                attempt.status = outcome.status
                attempt.finished_at = now
                # Merge (never replace) so external resources recorded by the
                # executor during execution via the callback are preserved.
                merged_details = dict(attempt.details or {})
                merged_details.update({
                    "worker_id": self.worker_id,
                    "observation": _redact(outcome.observation),
                    "assertion_passed": outcome.assertion_passed,
                })
                attempt.details = merged_details
                if outcome.error_classification is not None:
                    attempt.error_classification = outcome.error_classification.value
                attempt.error_message = outcome.error_message

                if outcome.evidence_objects:
                    for spec in outcome.evidence_objects:
                        snapshot = _redact(spec.snapshot)
                        session.add(EvidenceObject(
                            tenant_id=ctx.tenant_id,
                            run_id=ctx.run_id,
                            step_id=ctx.step_id,
                            attempt_id=attempt.id,
                            source_system=spec.source_system,
                            object_type=spec.object_type,
                            external_id=spec.external_id,
                            observed_at=spec.observed_at or now,
                            api_version=spec.api_version,
                            snapshot=snapshot,
                            storage_reference=spec.storage_reference,
                            content_hash=content_hash_for(snapshot),
                        ))
                elif outcome.observation is not None:
                    snapshot = _evidence_snapshot(ctx, outcome)
                    session.add(EvidenceObject(
                        tenant_id=ctx.tenant_id,
                        run_id=ctx.run_id,
                        step_id=ctx.step_id,
                        attempt_id=attempt.id,
                        source_system=outcome.source_system,
                        object_type=outcome.object_type,
                        external_id=outcome.external_id
                        or f"{ctx.operation_identity}:attempt:{ctx.attempt_number}",
                        observed_at=now,
                        api_version=outcome.api_version,
                        snapshot=snapshot,
                        content_hash=content_hash_for(snapshot),
                    ))

                if outcome.status == AttemptStatus.SUCCEEDED:
                    step.execution_status = StepExecutionStatus.SUCCEEDED
                    step.finished_at = now
                    step.updated_at = now
                    step.last_error_classification = None
                    step.last_error = None
                    run.updated_at = now
                    return "continue"

                classification = (
                    outcome.error_classification or FailureClassification.EXECUTOR_ERROR
                )
                message = outcome.error_message or "step execution failed"
                step.last_error_classification = classification.value
                step.last_error = message
                step.finished_at = now
                step.updated_at = now
                run.failure_classification = classification.value
                run.updated_at = now

                if outcome.status == AttemptStatus.UNKNOWN:
                    # Ambiguous outcome: preserve UNKNOWN, never replay.
                    step.execution_status = StepExecutionStatus.UNKNOWN
                    outbox.status = OutboxStatus.UNKNOWN
                    outbox.last_error = f"UNKNOWN_OPERATION: {message}"
                else:
                    step.execution_status = StepExecutionStatus.FAILED
                    outbox.status = OutboxStatus.FAILED
                    outbox.last_error = f"{classification.value}: {message}"
                outbox.lease_expires_at = None
                outbox.updated_at = now

                if classification == FailureClassification.TIMEOUT:
                    transition_run(run, ExecutionStatus.TIMED_OUT,
                                   failure_classification=classification, now=now)
                else:
                    transition_run(run, ExecutionStatus.INFRA_ERROR,
                                   failure_classification=classification, now=now)
                return "stop"


def executor_from_settings(settings_obj: Any) -> StepExecutor:
    """Build the configured step executor. Fails closed on bad Stripe config.

    ``BILLING_RELIABILITY_EXECUTOR=local`` (default) never touches Stripe.
    ``stripe`` requires a validated sandbox test key (see stripe_gateway);
    live/invalid keys raise before any API call is attempted.
    """
    mode = str(getattr(settings_obj, "BILLING_RELIABILITY_EXECUTOR", "local") or "local").lower()
    if mode == "local":
        return LocalTestStepExecutor()
    if mode != "stripe":
        raise ValueError(
            "BILLING_RELIABILITY_EXECUTOR must be 'local' or 'stripe'"
        )
    from app.services.billing_reliability.stripe_executor import build_stripe_executor

    return build_stripe_executor(settings_obj)
