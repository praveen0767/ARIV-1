"""Tenant-scoped, read-only view of outcome-based Stripe usage billing."""

from __future__ import annotations

from fastapi import APIRouter, Depends
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.recovery import get_current_tenant
from app.domain.recovery.recovery_measurement import RecoveryMeasurement
from app.domain.recovery.recovery_outcome import RecoveryOutcome, RecoveryOutcomeStatus, RecoverySource
from app.domain.recovery.usage_ledger import UsageLedger
from app.domain.recovery.usage_outbox import UsageOutbox
from app.domain.tenant import Tenant
from app.infrastructure.database import get_db_session

router = APIRouter(prefix="/v1/usage-billing", tags=["usage-billing"])


@router.get("/ledger")
async def list_usage_billing(
    session: AsyncSession = Depends(get_db_session),
    tenant: Tenant = Depends(get_current_tenant),
) -> dict:
    """Return the tenant's outcomes with their ledger and Stripe delivery state.

    Incremental recovery is deliberately omitted. The current measurement
    pipeline can contain heuristic counterfactuals and is not experiment proof.
    """
    rows = (await session.execute(
        select(RecoveryOutcome, RecoveryMeasurement, UsageLedger, UsageOutbox)
        .outerjoin(RecoveryMeasurement, RecoveryMeasurement.outcome_id == RecoveryOutcome.id)
        .outerjoin(UsageLedger, UsageLedger.recovery_outcome_id == RecoveryOutcome.id)
        .outerjoin(UsageOutbox, UsageOutbox.usage_ledger_id == UsageLedger.id)
        .where(RecoveryOutcome.tenant_id == tenant.id)
        .order_by(RecoveryOutcome.created_at.desc())
        .limit(200)
    )).all()

    expected_billing_customer = (tenant.config or {}).get("ariv_billing_customer_id")
    confirmed_statuses = {
        RecoveryOutcomeStatus.RECOVERED,
        RecoveryOutcomeStatus.PARTIALLY_RECOVERED,
    }
    items = []
    for outcome, measurement, ledger, outbox in rows:
        status = outcome.outcome_status
        source = outcome.recovery_source
        provider_confirmed = status in confirmed_statuses and bool(outcome.provider_reference)
        eligible = bool(
            status in confirmed_statuses
            and outcome.recovered_amount > 0
            and source == RecoverySource.ACTION_ATTRIBUTED
            and outcome.action_id
            and outcome.provider_reference
            and outcome.currency == "USD"
            and expected_billing_customer
            and ledger
            and ledger.ariv_billing_customer_id == expected_billing_customer
        )
        items.append({
            "outcome_id": str(outcome.id),
            "outcome_status": status.value,
            "provider_confirmed": provider_confirmed,
            "recovered_amount_minor": outcome.recovered_amount,
            "currency": outcome.currency,
            "attribution_source": source.value,
            "action_id": str(outcome.action_id) if outcome.action_id else None,
            "billable_eligible": eligible,
            "baseline_status": "Not experimentally validated",
            "ledger_id": str(ledger.id) if ledger else None,
            "meter_event_identifier": ledger.meter_event_identifier if ledger else None,
            "reporting_status": ledger.reporting_status.value if ledger else None,
            "outbox_status": outbox.status.value if outbox else None,
            "outbox_attempt_count": outbox.attempt_count if outbox else None,
            "stripe_meter_event_id": (
                outbox.stripe_meter_event_id or ledger.stripe_meter_event_id
                if outbox or ledger else None
            ),
            "created_at": outcome.created_at.isoformat() if outcome.created_at else None,
        })
    return {"items": items, "total": len(items)}
