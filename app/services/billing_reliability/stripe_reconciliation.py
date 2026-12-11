"""Explicit reconciliation for UNKNOWN billing-run operations (Task 004).

An UNKNOWN step means an external mutation may have been processed but its
outcome was not recorded. This service — invoked explicitly by an operator
or a deterministic job, never automatically by the worker — establishes the
outcome from Stripe state alone:

- SIGNUP: adopt clock/customer/subscription only when each is found by
  deterministic identity (recorded ID, unique clock name, unique customer
  email+run metadata, unique subscription run metadata).
- ADVANCE: resolved when the clock is ``ready`` past the target with a
  renewal invoice present; resolved-as-failed on ``internal_failure``.

Resolved steps gain a new SUCCEEDED (or FAILED, for internal_failure)
attempt plus Stripe evidence; the run is then requeued through the existing
``RunOrchestrator.retry_run`` path. Anything not uniquely resolvable stays
UNKNOWN and blocks replay. This service never creates Stripe resources.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import datetime, timezone
from uuid import UUID

from sqlalchemy import func, select

from app.domain.billing_reliability.models import (
    EvidenceObject,
    RunAttempt,
    RunStep,
)
from app.domain.billing_reliability.schemas import (
    Action,
    AttemptStatus,
    FailureClassification,
    StepExecutionStatus,
)
from app.services.billing_reliability.billing_worker import (
    EvidenceSpec,
    ExternalResourceRecord,
    StepContext,
    content_hash_for,
)
from app.services.billing_reliability.run_orchestrator import RunOrchestrator
from app.services.billing_reliability.scenario_compiler import CompiledPlan
from app.services.billing_reliability.stripe_executor import (
    _AmbiguousReconciliation,
    _IncompleteEvidence,
    _clock_matches_run,
    _clock_name,
    _customer_email,
    _matches_run,
    _prior,
    resolve_renewal_invoice,
)
from app.services.billing_reliability.stripe_gateway import (
    StripeAmbiguousOutcome,
    StripeApiFailure,
    StripeBillingGateway,
    require_test_mode,
    stripe_snapshot,
)

logger = logging.getLogger("ariv.services.stripe_reconciliation")


@dataclass
class ReconciliationReport:
    run_id: str
    resolved_step_ids: list[str] = field(default_factory=list)
    failed_step_ids: list[str] = field(default_factory=list)
    unresolved_step_ids: list[str] = field(default_factory=list)
    adopted_resources: dict[str, str] = field(default_factory=dict)
    messages: list[str] = field(default_factory=list)

    @property
    def fully_resolved(self) -> bool:
        return not self.unresolved_step_ids


def _spec(object_type: str, obj: dict, api_version: str) -> EvidenceSpec:
    require_test_mode(obj)
    return EvidenceSpec(
        source_system="stripe",
        object_type=str(obj.get("object") or object_type),
        external_id=obj.get("id"),
        snapshot=stripe_snapshot(object_type, obj),
        api_version=api_version,
    )


class StripeReconciliationService:
    def __init__(self, gateway: StripeBillingGateway, *, worker_id: str = "stripe-reconciliation"):
        self.gateway = gateway
        self.worker_id = worker_id

    def _api_version(self) -> str:
        return getattr(self.gateway, "api_version", None) or "2026-11-18.endive"

    async def reconcile_run(self, session_factory, tenant_id: UUID, run_id: UUID) -> ReconciliationReport:
        """Resolve UNKNOWN steps of one run from Stripe state. Caller-owned
        factory supplies short transactions; Stripe reads happen outside DB
        transactions. Never creates external resources."""
        report = ReconciliationReport(run_id=str(run_id))

        # Snapshot phase: durable state + prior external resources.
        async with session_factory() as session:
            run = await RunOrchestrator.get_run(session, tenant_id, run_id)
            if run is None:
                raise LookupError("billing run does not exist for this tenant")
            steps = list((await session.execute(
                select(RunStep)
                .where(RunStep.tenant_id == tenant_id, RunStep.run_id == run_id)
                .order_by(RunStep.step_order)
            )).scalars().all())
            plan = run.compiled_plan
            plan_sha = run.compiled_plan_sha256
            prior_attempts = list((await session.execute(
                select(RunAttempt)
                .where(RunAttempt.run_id == run_id)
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

        unknown_steps = [
            s for s in steps if s.execution_status == StepExecutionStatus.UNKNOWN
        ]
        if not unknown_steps:
            report.messages.append("no UNKNOWN steps to reconcile")
            return report

        # Stripe resolution phase (read-only).
        resolutions: dict[str, dict] = {}
        for step in unknown_steps:
            ctx = StepContext(
                tenant_id=tenant_id, run_id=run_id, step_id=step.id,
                step_order=step.step_order, action=Action(step.step_type),
                operation_identity=step.operation_identity, attempt_number=0,
                plan_sha256=plan_sha,
                compiled_plan=CompiledPlan.model_validate(plan),
                expected=None,
                prior_external_resources=tuple(prior_resources),
                record_external_resource=None,
            )
            try:
                resolution = await self._resolve_step(ctx)
            except (_AmbiguousReconciliation, _IncompleteEvidence, StripeApiFailure,
                    StripeAmbiguousOutcome) as exc:
                report.unresolved_step_ids.append(str(step.id))
                report.messages.append(f"step {step.step_order}: unresolved ({exc})")
                continue
            resolutions[str(step.id)] = resolution
            for res_type, obj in resolution["resources"].items():
                report.adopted_resources[res_type] = obj["id"]

        if report.unresolved_step_ids:
            report.messages.append("UNKNOWN steps remain; replay stays blocked")
            return report

        # Persist phase: new attempts + evidence; steps resolved; then the
        # standard retry path requeues the run (no UNKNOWN steps remain).
        now = datetime.now(timezone.utc)
        async with session_factory() as session:
            async with session.begin():
                for step_snapshot in unknown_steps:
                    # Reload inside this session: snapshot-phase objects are detached.
                    step = await session.get(RunStep, step_snapshot.id)
                    resolution = resolutions[str(step.id)]
                    count = await session.scalar(
                        select(func.count()).select_from(RunAttempt).where(
                            RunAttempt.step_id == step.id,
                        )
                    )
                    succeeded = resolution["outcome"] == "succeeded"
                    attempt = RunAttempt(
                        tenant_id=tenant_id, run_id=run_id, step_id=step.id,
                        attempt_number=int(count) + 1,
                        status=AttemptStatus.SUCCEEDED if succeeded else AttemptStatus.FAILED,
                        worker_id=self.worker_id,
                        operation_identity=step.operation_identity,
                        error_classification=None if succeeded else FailureClassification.EXECUTOR_ERROR.value,
                        error_message=None if succeeded else "reconciled failure: test clock internal_failure",
                        details={
                            "reconciled": True,
                            "worker_id": self.worker_id,
                            "observation": resolution.get("observation"),
                            "external_resources": [
                                {
                                    "resource_type": res_type,
                                    "external_id": obj["id"],
                                    "operation_identity": step.operation_identity,
                                    "metadata": {"adopted": True},
                                }
                                for res_type, obj in resolution["resources"].items()
                            ],
                        },
                        started_at=now, finished_at=now,
                    )
                    session.add(attempt)
                    await session.flush()
                    for spec in resolution["evidence"]:
                        session.add(EvidenceObject(
                            tenant_id=tenant_id, run_id=run_id, step_id=step.id,
                            attempt_id=attempt.id,
                            source_system=spec.source_system,
                            object_type=spec.object_type,
                            external_id=spec.external_id,
                            observed_at=spec.observed_at or now,
                            api_version=spec.api_version,
                            snapshot=spec.snapshot,
                            storage_reference=spec.storage_reference,
                            content_hash=content_hash_for(spec.snapshot),
                        ))
                    step.execution_status = (
                        StepExecutionStatus.SUCCEEDED if succeeded
                        else StepExecutionStatus.FAILED
                    )
                    step.last_error_classification = (
                        None if succeeded else FailureClassification.EXECUTOR_ERROR.value
                    )
                    step.last_error = None if succeeded else attempt.error_message
                    step.finished_at = now
                    step.updated_at = now
                    (report.resolved_step_ids if succeeded else report.failed_step_ids).append(
                        str(step.id)
                    )
                await session.flush()
                # Reuse Task 003 retry semantics: resets FAILED steps to
                # PENDING, zeroes verdict/billing, seeds a fresh outbox.
                await RunOrchestrator.retry_run(session, tenant_id, run_id)
        report.messages.append("resolved via reconciliation; run requeued for remaining steps")
        return report

    async def _resolve_step(self, ctx: StepContext) -> dict:
        if ctx.action == Action.SIGNUP:
            return await self._resolve_signup(ctx)
        if ctx.action == Action.ADVANCE:
            return await self._resolve_advance(ctx)
        raise _IncompleteEvidence(f"no reconciliation strategy for step {ctx.action.value}")

    async def _resolve_signup(self, ctx: StepContext) -> dict:
        gateway = self.gateway
        clock_prior = _prior(ctx, "test_clock")
        if clock_prior is not None:
            clock = await gateway.retrieve_test_clock(clock_prior.external_id)
        else:
            matches = [
                c for c in await gateway.list_test_clocks(name=_clock_name(ctx.run_id))
                if _clock_matches_run(c, ctx.run_id)
            ]
            if len(matches) != 1:
                raise _AmbiguousReconciliation(
                    f"expected exactly 1 test clock, found {len(matches)}"
                )
            clock = matches[0]

        cust_prior = _prior(ctx, "customer")
        if cust_prior is not None:
            customer = await gateway.retrieve_customer(cust_prior.external_id)
        else:
            matches = [
                c for c in await gateway.list_customers(email=_customer_email(ctx.run_id))
                if _matches_run(c, ctx.run_id)
            ]
            if len(matches) != 1:
                raise _AmbiguousReconciliation(
                    f"expected exactly 1 customer, found {len(matches)}"
                )
            customer = matches[0]
        if customer.get("test_clock") != clock["id"]:
            raise _AmbiguousReconciliation("customer is not attached to the adopted clock")

        sub_prior = _prior(ctx, "subscription")
        if sub_prior is not None:
            subscription = await gateway.retrieve_subscription(sub_prior.external_id)
        else:
            matches = [
                s for s in await gateway.list_subscriptions(customer_id=customer["id"])
                if _matches_run(s, ctx.run_id)
            ]
            if len(matches) != 1:
                raise _AmbiguousReconciliation(
                    f"expected exactly 1 subscription, found {len(matches)}"
                )
            subscription = matches[0]

        pm_prior = _prior(ctx, "payment_method")
        resources = {
            "test_clock": clock, "customer": customer, "subscription": subscription,
        }
        evidence = [
            _spec("test_clock", clock, self._api_version()),
            _spec("customer", customer, self._api_version()),
            _spec("subscription", subscription, self._api_version()),
        ]
        if pm_prior is not None:
            pm = await gateway.retrieve_payment_method(pm_prior.external_id)
            resources["payment_method"] = pm
            evidence.append(_spec("payment_method", pm, self._api_version()))
        return {
            "outcome": "succeeded",
            "resources": resources,
            "evidence": evidence,
            "observation": {
                "test_clock_id": clock["id"], "customer_id": customer["id"],
                "subscription_id": subscription["id"], "reconciled": True,
            },
        }

    async def _resolve_advance(self, ctx: StepContext) -> dict:
        gateway = self.gateway
        # Read-only adoption only: reconciliation must never create resources.
        clock_prior = _prior(ctx, "test_clock")
        if clock_prior is not None:
            clock = await gateway.retrieve_test_clock(clock_prior.external_id)
        else:
            matches = [
                c for c in await gateway.list_test_clocks(name=_clock_name(ctx.run_id))
                if _clock_matches_run(c, ctx.run_id)
            ]
            if len(matches) != 1:
                raise _AmbiguousReconciliation(
                    f"expected exactly 1 test clock, found {len(matches)}"
                )
            clock = matches[0]
        status = clock.get("status")
        if status == "internal_failure":
            return {
                "outcome": "failed",
                "resources": {"test_clock": clock},
                "evidence": [_spec("test_clock", clock, self._api_version())],
                "observation": {"test_clock_id": clock["id"], "internal_failure": True},
            }
        if status != "ready":
            raise _AmbiguousReconciliation(f"clock still {status}; outcome not yet established")
        customer_prior = _prior(ctx, "customer")
        sub_prior = _prior(ctx, "subscription")
        if customer_prior is None or sub_prior is None:
            raise _IncompleteEvidence("customer/subscription records missing for advance reconciliation")
        invoice, _lines = await resolve_renewal_invoice(
            gateway, customer_id=customer_prior.external_id,
            subscription_id=sub_prior.external_id,
        )
        return {
            "outcome": "succeeded",
            "resources": {"test_clock": clock},
            "evidence": [_spec("test_clock", clock, self._api_version()),
                         _spec("invoice", invoice, self._api_version())],
            "observation": {
                "test_clock_id": clock["id"], "frozen_time": clock.get("frozen_time"),
                "renewal_invoice_id": invoice["id"], "reconciled": True,
            },
        }
