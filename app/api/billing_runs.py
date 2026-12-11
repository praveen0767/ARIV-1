"""Billing reliability run API.

Dedicated router for durable billing-run lifecycle. Tenant authorization
reuses the recovery router's HMAC mechanism (``get_current_tenant``) without
modifying any recovery endpoint. Run creation accepts only exact version
references and an optional creation identity — approval state, commercial
terms, expected amounts, and compiled plans are server-derived, never
client-supplied (``extra="forbid"``).
"""
from __future__ import annotations

import logging
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.recovery import get_current_tenant
from app.domain.billing_reliability.models import (
    EvidenceObject,
    RunAttempt,
    RunOutbox,
    RunStep,
    TestRun,
)
from app.domain.billing_reliability.schemas import Key, Version
from app.domain.tenant import Tenant
from app.infrastructure.database import get_db_session
from app.services.billing_reliability.run_orchestrator import (
    CreationIdentityConflict,
    InvalidStateTransition,
    RunOrchestrator,
)

logger = logging.getLogger("ariv.api.billing_runs")

router = APIRouter(prefix="/v1/billing-reliability", tags=["billing-reliability"])


class RunCreateRequest(BaseModel):
    """Exact references only. Any approval/terms/amount/plan field is a 422."""

    model_config = ConfigDict(extra="forbid")

    scenario_id: Key
    scenario_version: Version
    contract_id: Key | None = None
    contract_version: Version | None = None
    creation_id: str | None = Field(default=None, max_length=128)
    creation_identity: str | None = Field(default=None, max_length=128)

    @property
    def effective_creation_id(self) -> str | None:
        if (
            self.creation_id is not None
            and self.creation_identity is not None
            and self.creation_id != self.creation_identity
        ):
            raise ValueError("creation_id and creation_identity disagree")
        return self.creation_id or self.creation_identity


class RunCreateResponse(BaseModel):
    id: str
    run_id: str
    tenant_id: str
    contract_id: str
    contract_version: int
    scenario_id: str
    scenario_version: int
    compiled_plan_sha256: str
    execution_status: str
    verdict: str
    billing_status: str
    failure_classification: str | None = None
    creation_id: str
    created_at: str | None = None


class RunResponse(RunCreateResponse):
    compiled_plan: dict
    started_at: str | None = None
    finished_at: str | None = None
    steps: list[dict]
    attempts: list[dict]
    outbox: dict | None = None
    latest_outbox: dict | None = None


class EvidenceItem(BaseModel):
    id: str
    evidence_id: str
    step_id: str
    attempt_id: str | None = None
    source_system: str
    object_type: str
    external_id: str | None = None
    observed_at: str
    api_version: str | None = None
    content_hash: str
    snapshot: dict | None = None
    storage_reference: str | None = None


class EvidenceResponse(BaseModel):
    run_id: str
    total: int
    evidence: list[EvidenceItem]


def _enum_value(value) -> str:
    return value.value if hasattr(value, "value") else str(value)


def _create_response(run: TestRun) -> RunCreateResponse:
    return RunCreateResponse(
        id=str(run.id),
        run_id=str(run.id),
        tenant_id=str(run.tenant_id),
        contract_id=run.contract_id,
        contract_version=run.contract_version,
        scenario_id=run.scenario_id,
        scenario_version=run.scenario_version,
        compiled_plan_sha256=run.compiled_plan_sha256,
        execution_status=_enum_value(run.execution_status),
        verdict=_enum_value(run.verdict),
        billing_status=_enum_value(run.billing_status),
        failure_classification=run.failure_classification,
        creation_id=run.creation_id,
        created_at=run.created_at.isoformat() if run.created_at else None,
    )


def _outbox_dict(outbox: RunOutbox | None) -> dict | None:
    if outbox is None:
        return None
    return {
        "id": str(outbox.id),
        "command_identity": outbox.command_identity,
        "step_id": str(outbox.step_id),
        "status": _enum_value(outbox.status),
        "attempt_count": outbox.attempt_count,
        "max_attempts": outbox.max_attempts,
        "claimed_by": outbox.claimed_by,
        "lease_expires_at": (
            outbox.lease_expires_at.isoformat() if outbox.lease_expires_at else None
        ),
        "next_retry_at": (
            outbox.next_retry_at.isoformat() if outbox.next_retry_at else None
        ),
        "last_error": outbox.last_error,
    }


async def _load_run(session: AsyncSession, tenant_id: UUID, run_id: UUID) -> TestRun:
    run = await RunOrchestrator.get_run(session, tenant_id, run_id)
    if run is None:
        raise HTTPException(status_code=404, detail="Billing run not found")
    return run


@router.post("/runs", status_code=201, response_model=RunCreateResponse)
async def create_run(
    body: RunCreateRequest,
    session: AsyncSession = Depends(get_db_session),
    tenant: Tenant = Depends(get_current_tenant),
):
    """Create a durable run (or return the existing run for a creation identity)."""
    try:
        run = await RunOrchestrator.create_run(
            session,
            tenant.id,
            body.scenario_id,
            body.scenario_version,
            body.effective_creation_id,
            contract_id=body.contract_id,
            contract_version=body.contract_version,
        )
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    except CreationIdentityConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc))
    await session.commit()
    return _create_response(run)


@router.get("/runs/{run_id}", response_model=RunResponse)
async def get_run(
    run_id: UUID,
    session: AsyncSession = Depends(get_db_session),
    tenant: Tenant = Depends(get_current_tenant),
):
    """Get a billing run with its compiled plan, steps, attempts, and outbox."""
    run = await _load_run(session, tenant.id, run_id)

    steps = list((await session.execute(
        select(RunStep)
        .where(RunStep.tenant_id == tenant.id, RunStep.run_id == run.id)
        .order_by(RunStep.step_order)
    )).scalars().all())
    attempts = list((await session.execute(
        select(RunAttempt)
        .where(RunAttempt.tenant_id == tenant.id, RunAttempt.run_id == run.id)
        .order_by(RunAttempt.step_id, RunAttempt.attempt_number)
    )).scalars().all())
    evidence_rows = list((await session.execute(
        select(EvidenceObject).where(
            EvidenceObject.tenant_id == tenant.id, EvidenceObject.run_id == run.id,
        )
    )).scalars().all())
    outboxes = list((await session.execute(
        select(RunOutbox)
        .where(RunOutbox.tenant_id == tenant.id, RunOutbox.run_id == run.id)
        .order_by(RunOutbox.created_at)
    )).scalars().all())

    refs_by_step: dict[str, list[str]] = {}
    for item in evidence_rows:
        refs_by_step.setdefault(str(item.step_id), []).append(str(item.id))

    base = _create_response(run)
    return RunResponse(
        **base.model_dump(),
        compiled_plan=run.compiled_plan,
        started_at=run.started_at.isoformat() if run.started_at else None,
        finished_at=run.finished_at.isoformat() if run.finished_at else None,
        steps=[
            {
                "id": str(step.id),
                "step_id": str(step.id),
                "step_order": step.step_order,
                "step_type": step.step_type,
                "operation_identity": step.operation_identity,
                "execution_status": _enum_value(step.execution_status),
                "attempt_count": step.attempt_count,
                "evidence_refs": refs_by_step.get(str(step.id), []),
                "last_error_classification": step.last_error_classification,
                "last_error": step.last_error,
                "started_at": step.started_at.isoformat() if step.started_at else None,
                "finished_at": step.finished_at.isoformat() if step.finished_at else None,
            }
            for step in steps
        ],
        attempts=[
            {
                "id": str(attempt.id),
                "step_id": str(attempt.step_id),
                "attempt_number": attempt.attempt_number,
                "status": _enum_value(attempt.status),
                "worker_id": attempt.worker_id,
                "operation_identity": attempt.operation_identity,
                "error_classification": attempt.error_classification,
                "error_message": attempt.error_message,
                "details": attempt.details,
                "started_at": (
                    attempt.started_at.isoformat() if attempt.started_at else None
                ),
                "finished_at": (
                    attempt.finished_at.isoformat() if attempt.finished_at else None
                ),
            }
            for attempt in attempts
        ],
        outbox=_outbox_dict(outboxes[-1] if outboxes else None),
        latest_outbox=_outbox_dict(outboxes[-1] if outboxes else None),
    )


@router.get("/runs/{run_id}/evidence", response_model=EvidenceResponse)
async def get_run_evidence(
    run_id: UUID,
    session: AsyncSession = Depends(get_db_session),
    tenant: Tenant = Depends(get_current_tenant),
):
    """List evidence objects linked to a run and its steps, tenant-scoped."""
    run = await _load_run(session, tenant.id, run_id)
    rows = list((await session.execute(
        select(EvidenceObject)
        .where(EvidenceObject.tenant_id == tenant.id, EvidenceObject.run_id == run.id)
        .order_by(EvidenceObject.observed_at, EvidenceObject.created_at)
    )).scalars().all())
    return EvidenceResponse(
        run_id=str(run.id),
        total=len(rows),
        evidence=[
            EvidenceItem(
                id=str(item.id),
                evidence_id=str(item.id),
                step_id=str(item.step_id),
                attempt_id=str(item.attempt_id) if item.attempt_id else None,
                source_system=item.source_system,
                object_type=item.object_type,
                external_id=item.external_id,
                observed_at=item.observed_at.isoformat(),
                api_version=item.api_version,
                content_hash=item.content_hash,
                snapshot=item.snapshot,
                storage_reference=item.storage_reference,
            )
            for item in rows
        ],
    )


@router.post("/runs/{run_id}/retry", response_model=RunCreateResponse)
async def retry_run(
    run_id: UUID,
    session: AsyncSession = Depends(get_db_session),
    tenant: Tenant = Depends(get_current_tenant),
):
    """Retry the same run in place: same identity and compiled plan.

    Completed steps are not re-executed. UNKNOWN outcomes are rejected with
    409 because they require reconciliation before any further mutation.
    """
    try:
        run = await RunOrchestrator.retry_run(session, tenant.id, run_id)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    except InvalidStateTransition as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    await session.commit()
    return _create_response(run)
