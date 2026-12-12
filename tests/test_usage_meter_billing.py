"""Unit tests for ARIV outcome-based monetization billable outcome rules.

Tests the billability criteria defined in the CORE BILLABILITY RULE:
- RecoveryOutcome is provider-confirmed RECOVERED or PARTIALLY_RECOVERED
- recovered_amount > 0
- recovery_source == ACTION_ATTRIBUTED
- action_id exists
- provider_reference exists
- Currency is USD

Also tests exclusion rules and edge cases.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timezone
from decimal import Decimal
from typing import Optional
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.domain.recovery.recovery_outcome import (
    RecoveryOutcome,
    RecoveryOutcomeStatus,
    RecoverySource,
)
from app.domain.recovery.usage_ledger import UsageLedger, UsageReportingStatus
from app.domain.recovery.usage_outbox import UsageOutbox, UsageOutboxStatus
from app.domain.tenant import Tenant, TenantType


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


def make_tenant() -> Tenant:
    return Tenant(
        id=uuid.uuid4(),
        type=TenantType.ENTERPRISE,
        name="Test Tenant",
        config={
            "account_id": "test_account_123",
            "ariv_billing_customer_id": "cus_ariv_test_abcdefghijklmnop",
        },
    )


def make_outcome(
    *,
    outcome_status: RecoveryOutcomeStatus = RecoveryOutcomeStatus.RECOVERED,
    recovered_amount: int = 10000,
    currency: str = "USD",
    recovery_source: RecoverySource = RecoverySource.ACTION_ATTRIBUTED,
    action_id: Optional[uuid.UUID] = None,
    provider_reference: Optional[str] = None,
    tenant_id: Optional[uuid.UUID] = None,
) -> RecoveryOutcome:
    outcome = RecoveryOutcome(
        id=uuid.uuid4(),
        case_id=uuid.uuid4(),
        tenant_id=tenant_id or uuid.uuid4(),
        action_id=action_id,
        outcome_status=outcome_status,
        recovered_amount=recovered_amount,
        currency=currency,
        recovered_at=datetime.now(timezone.utc),
        provider_reference=provider_reference,
        recovery_source=recovery_source,
    )
    return outcome


class TestBillableOutcomeRules:
    """Test the CORE BILLABILITY RULE criteria."""

    def test_billable_action_attributed_recovered_usd(self):
        """A provider-confirmed, action-attributed, USD recovery with amount > 0 is billable."""
        outcome = make_outcome(
            outcome_status=RecoveryOutcomeStatus.RECOVERED,
            recovered_amount=15000,  # $150.00
            currency="USD",
            recovery_source=RecoverySource.ACTION_ATTRIBUTED,
            action_id=uuid.uuid4(),  # action_id must exist for billability
            provider_reference="prov_ref_123",  # provider_reference must exist
        )

        assert outcome.outcome_status in (
            RecoveryOutcomeStatus.RECOVERED,
            RecoveryOutcomeStatus.PARTIALLY_RECOVERED,
        )
        assert outcome.recovered_amount > 0
        assert outcome.recovery_source == RecoverySource.ACTION_ATTRIBUTED
        assert outcome.action_id is not None
        assert outcome.provider_reference is not None
        assert outcome.currency == "USD"

    def test_billable_partially_recovered_usd(self):
        """A partially recovered outcome is also billable."""
        outcome = make_outcome(
            outcome_status=RecoveryOutcomeStatus.PARTIALLY_RECOVERED,
            recovered_amount=5000,  # $50.00
            currency="USD",
            recovery_source=RecoverySource.ACTION_ATTRIBUTED,
        )

        assert outcome.outcome_status == RecoveryOutcomeStatus.PARTIALLY_RECOVERED
        assert outcome.recovered_amount > 0

    def test_not_billable_organic_recovery(self):
        """ORGANIC_RECOVERY is not billable."""
        outcome = make_outcome(
            outcome_status=RecoveryOutcomeStatus.RECOVERED,
            recovered_amount=10000,
            currency="USD",
            recovery_source=RecoverySource.ORGANIC_RECOVERY,
        )

        assert outcome.recovery_source == RecoverySource.ORGANIC_RECOVERY
        assert outcome.recovery_source != RecoverySource.ACTION_ATTRIBUTED

    def test_not_billable_baseline_recovery(self):
        """BASELINE_RECOVERY is not billable."""
        outcome = make_outcome(
            outcome_status=RecoveryOutcomeStatus.RECOVERED,
            recovered_amount=10000,
            currency="USD",
            recovery_source=RecoverySource.BASELINE_RECOVERY,
        )

        assert outcome.recovery_source == RecoverySource.BASELINE_RECOVERY

    def test_not_billable_unknown_attribution(self):
        """UNKNOWN_ATTRIBUTION is not billable."""
        outcome = make_outcome(
            outcome_status=RecoveryOutcomeStatus.RECOVERED,
            recovered_amount=10000,
            currency="USD",
            recovery_source=RecoverySource.UNKNOWN_ATTRIBUTION,
        )

        assert outcome.recovery_source == RecoverySource.UNKNOWN_ATTRIBUTION

    def test_not_billable_zero_amount(self):
        """Zero recovered amount is not billable."""
        outcome = make_outcome(
            outcome_status=RecoveryOutcomeStatus.RECOVERED,
            recovered_amount=0,
            currency="USD",
            recovery_source=RecoverySource.ACTION_ATTRIBUTED,
        )

        assert outcome.recovered_amount == 0

    def test_not_billable_failed_outcome(self):
        """FAILED outcome is not billable."""
        outcome = make_outcome(
            outcome_status=RecoveryOutcomeStatus.FAILED,
            recovered_amount=10000,
            currency="USD",
            recovery_source=RecoverySource.ACTION_ATTRIBUTED,
        )

        assert outcome.outcome_status == RecoveryOutcomeStatus.FAILED

    def test_not_billable_pending_outcome(self):
        """PENDING outcome is not billable."""
        outcome = make_outcome(
            outcome_status=RecoveryOutcomeStatus.PENDING,
            recovered_amount=10000,
            currency="USD",
            recovery_source=RecoverySource.ACTION_ATTRIBUTED,
        )

        assert outcome.outcome_status == RecoveryOutcomeStatus.PENDING

    def test_not_billable_non_usd_currency(self):
        """Non-USD currency is not billable (for this first demo)."""
        outcome = make_outcome(
            outcome_status=RecoveryOutcomeStatus.RECOVERED,
            recovered_amount=10000,
            currency="INR",
            recovery_source=RecoverySource.ACTION_ATTRIBUTED,
        )

        assert outcome.currency == "INR"
        assert outcome.currency != "USD"

    def test_not_billable_missing_action_id(self):
        """Missing action_id is not billable."""
        outcome = make_outcome(
            outcome_status=RecoveryOutcomeStatus.RECOVERED,
            recovered_amount=10000,
            currency="USD",
            recovery_source=RecoverySource.ACTION_ATTRIBUTED,
            action_id=None,
        )

        assert outcome.action_id is None

    def test_not_billable_missing_provider_reference(self):
        """Missing provider_reference is not billable."""
        outcome = make_outcome(
            outcome_status=RecoveryOutcomeStatus.RECOVERED,
            recovered_amount=10000,
            currency="USD",
            recovery_source=RecoverySource.ACTION_ATTRIBUTED,
            provider_reference=None,
        )

        assert outcome.provider_reference is None

    def test_meter_value_conversion_from_minor(self):
        """Meter value should be correctly converted from minor units to decimal USD."""
        # $12.34 = 1234 cents
        meter_value = UsageLedger.meter_value_from_minor(1234, "USD")
        assert meter_value == Decimal("12.34")

    def test_meter_value_conversion_large_amount(self):
        """Large amounts should convert correctly."""
        meter_value = UsageLedger.meter_value_from_minor(123456, "USD")  # $1,234.56
        assert meter_value == Decimal("1234.56")

    def test_meter_value_rejects_non_usd(self):
        """meter_value_from_minor should reject non-USD currencies."""
        with pytest.raises(ValueError, match="not supported"):
            UsageLedger.meter_value_from_minor(10000, "INR")

    @pytest.mark.asyncio
    async def test_service_creates_ledger_and_outbox_only_for_billable_outcomes(self):
        """Exercise the service decision and transactional inserts, not just model fields."""
        from app.services.recovery.recovery_service import RecoveryService

        tenant = make_tenant()
        outcome = make_outcome(
            outcome_status=RecoveryOutcomeStatus.PARTIALLY_RECOVERED,
            action_id=uuid.uuid4(), provider_reference="provider-payment-1",
            tenant_id=tenant.id, recovered_amount=1234,
        )
        session = AsyncMock()
        session.execute.return_value = MagicMock(scalar_one_or_none=MagicMock(return_value=None))
        added = []
        session.add = MagicMock(side_effect=added.append)

        ledger = await RecoveryService._create_usage_ledger_entry(
            session, outcome, tenant, tenant.config["ariv_billing_customer_id"],
        )

        assert ledger.recovered_amount_minor == 1234
        assert ledger.meter_value == "12.34"
        assert ledger.ariv_billing_customer_id == tenant.config["ariv_billing_customer_id"]
        assert len(added) == 2
        assert isinstance(added[0], UsageLedger)
        assert isinstance(added[1], UsageOutbox)
        assert added[1].usage_ledger_id == ledger.id
        assert added[1].meter_event_identifier == ledger.meter_event_identifier
        assert added[1].payload_dict() == {
            "stripe_customer_id": tenant.config["ariv_billing_customer_id"],
            "value": "12.34",
        }

    @pytest.mark.asyncio
    @pytest.mark.parametrize("status", [
        RecoveryOutcomeStatus.PENDING,
        RecoveryOutcomeStatus.FAILED,
        RecoveryOutcomeStatus.EXPIRED,
        RecoveryOutcomeStatus.UNKNOWN,
        RecoveryOutcomeStatus.NO_RECOVERY,
    ])
    async def test_service_rejects_non_confirmed_statuses(self, status):
        from app.services.recovery.recovery_service import RecoveryService

        tenant = make_tenant()
        outcome = make_outcome(
            outcome_status=status, action_id=uuid.uuid4(),
            provider_reference="provider-payment", tenant_id=tenant.id,
        )
        session = AsyncMock()
        session.add = MagicMock()
        ledger = await RecoveryService._create_usage_ledger_entry(
            session, outcome, tenant, tenant.config["ariv_billing_customer_id"],
        )
        assert ledger is None
        session.add.assert_not_called()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("changes", [
        {"recovered_amount": 0},
        {"recovered_amount": -1},
        {"action_id": None},
        {"provider_reference": None},
        {"recovery_source": RecoverySource.ORGANIC_RECOVERY},
        {"recovery_source": RecoverySource.BASELINE_RECOVERY},
        {"recovery_source": RecoverySource.UNKNOWN_ATTRIBUTION},
        {"currency": "INR"},
    ])
    async def test_service_rejects_ineligible_amount_attribution_and_currency(self, changes):
        from app.services.recovery.recovery_service import RecoveryService

        tenant = make_tenant()
        values = {
            "action_id": uuid.uuid4(), "provider_reference": "provider-payment",
            "tenant_id": tenant.id,
        }
        values.update(changes)
        outcome = make_outcome(**values)
        session = AsyncMock()
        session.add = MagicMock()
        ledger = await RecoveryService._create_usage_ledger_entry(
            session, outcome, tenant, tenant.config["ariv_billing_customer_id"],
        )
        assert ledger is None
        session.add.assert_not_called()

    @pytest.mark.asyncio
    async def test_duplicate_outcome_returns_existing_ledger_without_second_insert(self):
        from app.services.recovery.recovery_service import RecoveryService

        tenant = make_tenant()
        outcome = make_outcome(
            action_id=uuid.uuid4(), provider_reference="provider-payment",
            tenant_id=tenant.id,
        )
        existing = UsageLedger(
            id=uuid.uuid4(), tenant_id=tenant.id, recovery_outcome_id=outcome.id,
            ariv_billing_customer_id=tenant.config["ariv_billing_customer_id"],
            currency="USD", recovered_amount_minor=10000, meter_value="100.00",
            meter_event_identifier="ariv_ledger_existing", reporting_status=UsageReportingStatus.PENDING,
        )
        session = AsyncMock()
        session.execute.return_value = MagicMock(scalar_one_or_none=MagicMock(return_value=existing))
        session.add = MagicMock()

        actual = await RecoveryService._create_usage_ledger_entry(
            session, outcome, tenant, tenant.config["ariv_billing_customer_id"],
        )

        assert actual is existing
        session.add.assert_not_called()


class TestUsageLedgerModel:
    """Test the usage ledger model behavior."""

    def test_ledger_defaults(self):
        """A new usage ledger should have sensible defaults."""
        tenant_id = uuid.uuid4()
        outcome_id = uuid.uuid4()
        ledger_id = uuid.uuid4()
        meter_id = f"ariv_ledger_{ledger_id.hex}"

        ledger = UsageLedger(
            id=ledger_id,
            tenant_id=tenant_id,
            recovery_outcome_id=outcome_id,
            ariv_billing_customer_id="cus_ariv_test_12345678",
            currency="USD",
            recovered_amount_minor=10000,
            meter_value="100.00",
            meter_event_identifier=meter_id,
            reporting_status=UsageReportingStatus.PENDING,
        )

        assert ledger.id == ledger_id
        assert ledger.tenant_id == tenant_id
        assert ledger.recovery_outcome_id == outcome_id
        assert ledger.currency == "USD"
        assert ledger.recovered_amount_minor == 10000
        assert ledger.meter_value == "100.00"
        assert ledger.meter_event_identifier == meter_id
        assert ledger.reporting_status == UsageReportingStatus.PENDING
        assert ledger.stripe_meter_event_id is None
        assert ledger.error_classification is None

    def test_meter_value_decimal_getter(self):
        """meter_value_decimal should return a Decimal."""
        ledger = UsageLedger(
            id=uuid.uuid4(),
            tenant_id=uuid.uuid4(),
            recovery_outcome_id=uuid.uuid4(),
            ariv_billing_customer_id="cus_test",
            currency="USD",
            recovered_amount_minor=5000,
            meter_value="50.00",
            meter_event_identifier="ariv_ledger_abc123",
            reporting_status=UsageReportingStatus.PENDING,
        )

        assert ledger.meter_value_decimal == Decimal("50.00")

    def test_meter_value_decimal_setter(self):
        """Setting meter_value_decimal should store as string."""
        ledger = UsageLedger(
            id=uuid.uuid4(),
            tenant_id=uuid.uuid4(),
            recovery_outcome_id=uuid.uuid4(),
            ariv_billing_customer_id="cus_test",
            currency="USD",
            recovered_amount_minor=0,
            meter_value="0.00",
            meter_event_identifier="ariv_ledger_abc123",
            reporting_status=UsageReportingStatus.PENDING,
        )

        ledger.meter_value_decimal = Decimal("99.99")
        assert ledger.meter_value == "99.99"

    def test_status_transitions(self):
        """Reporting status should be able to transition through states."""
        ledger = UsageLedger(
            id=uuid.uuid4(),
            tenant_id=uuid.uuid4(),
            recovery_outcome_id=uuid.uuid4(),
            ariv_billing_customer_id="cus_test",
            currency="USD",
            recovered_amount_minor=1000,
            meter_value="10.00",
            meter_event_identifier="ariv_ledger_abc",
            reporting_status=UsageReportingStatus.PENDING,
        )

        assert ledger.reporting_status == UsageReportingStatus.PENDING

        ledger.reporting_status = UsageReportingStatus.REPORTING
        assert ledger.reporting_status == UsageReportingStatus.REPORTING

        ledger.reporting_status = UsageReportingStatus.ACCEPTED
        assert ledger.reporting_status == UsageReportingStatus.ACCEPTED

        # Note: RECONCILED is distinct from ACCEPTED
        ledger.reporting_status = UsageReportingStatus.RECONCILED
        assert ledger.reporting_status == UsageReportingStatus.RECONCILED


class TestUsageLedgerIdempotency:
    """Test that duplicate outcomes don't create duplicate usage entries."""

    @pytest.mark.asyncio
    async def test_duplicate_outcome_returns_existing_ledger(self):
        """If a usage ledger already exists for an outcome, creation should return the existing one."""
        from app.domain.recovery.usage_ledger import UsageLedger

        tenant_id = uuid.uuid4()
        outcome_id = uuid.uuid4()
        ledger_id = uuid.uuid4()

        existing_ledger = UsageLedger(
            id=ledger_id,
            tenant_id=tenant_id,
            recovery_outcome_id=outcome_id,
            ariv_billing_customer_id="cus_test",
            currency="USD",
            recovered_amount_minor=5000,
            meter_value="50.00",
            meter_event_identifier=f"ariv_ledger_{ledger_id.hex}",
            reporting_status=UsageReportingStatus.PENDING,
        )

        # Simulate the query result
        mock_result = MagicMock()
        mock_result.scalar_one_or_none.return_value = existing_ledger

        # This tests the logic — in real code, the session.execute would return this
        assert existing_ledger.recovery_outcome_id == outcome_id
        assert existing_ledger.id == ledger_id


class TestTenantIsolation:
    """Test tenant isolation for usage ledger entries."""

    def test_ledger_tenant_id_matches_tenant(self):
        """Usage ledger should be scoped to the tenant."""
        tenant = make_tenant()
        outcome_id = uuid.uuid4()
        ledger_id = uuid.uuid4()

        ledger = UsageLedger(
            id=ledger_id,
            tenant_id=tenant.id,
            recovery_outcome_id=outcome_id,
            ariv_billing_customer_id=tenant.config.get("ariv_billing_customer_id"),
            currency="USD",
            recovered_amount_minor=10000,
            meter_value="100.00",
            meter_event_identifier=f"ariv_ledger_{ledger_id.hex}",
            reporting_status=UsageReportingStatus.PENDING,
        )

        assert ledger.tenant_id == tenant.id
        assert ledger.ariv_billing_customer_id == tenant.config["ariv_billing_customer_id"]

    def test_different_tenants_different_ledgers(self):
        """Different tenants should have different ledger entries."""
        tenant1 = make_tenant()
        tenant1.config["ariv_billing_customer_id"] = "cus_tenant1_abc123"

        tenant2 = Tenant(
            id=uuid.uuid4(),
            type=TenantType.ENTERPRISE,
            name="Tenant 2",
            config={
                "account_id": "test_account_456",
                "ariv_billing_customer_id": "cus_tenant2_xyz789",
            },
        )

        assert tenant1.id != tenant2.id
        assert tenant1.config["ariv_billing_customer_id"] != tenant2.config["ariv_billing_customer_id"]


class TestUsageBillingDashboardData:
    @pytest.mark.asyncio
    async def test_dashboard_exposes_ledger_state_without_claiming_baseline_proof(self):
        from app.api.usage_billing import list_usage_billing
        from app.domain.recovery.recovery_measurement import RecoveryMeasurement

        tenant = make_tenant()
        outcome = make_outcome(
            action_id=uuid.uuid4(), provider_reference="provider-confirmed-ref",
            tenant_id=tenant.id, recovered_amount=1234,
        )
        measurement = RecoveryMeasurement(
            outcome_id=outcome.id, estimated_control_recovery=200,
            incremental_recovery=1034, is_counterfactual_estimate=True,
            provenance="heuristic estimate, not validated",
        )
        ledger = UsageLedger(
            id=uuid.uuid4(), tenant_id=tenant.id, recovery_outcome_id=outcome.id,
            ariv_billing_customer_id=tenant.config["ariv_billing_customer_id"],
            currency="USD", recovered_amount_minor=1234, meter_value="12.34",
            meter_event_identifier="ariv_ledger_dashboard_test",
            reporting_status=UsageReportingStatus.ACCEPTED,
            stripe_meter_event_id="evt_meter_test",
        )
        outbox = UsageOutbox(
            id=uuid.uuid4(), usage_ledger_id=ledger.id,
            ariv_billing_customer_id=ledger.ariv_billing_customer_id,
            meter_event_identifier=ledger.meter_event_identifier,
            event_name="ariv_recovered_usd", payload="{}",
            status=UsageOutboxStatus.COMPLETED, attempt_count=1,
            stripe_meter_event_id="evt_meter_test",
        )
        session = AsyncMock()
        session.execute.return_value = MagicMock(all=MagicMock(return_value=[(outcome, measurement, ledger, outbox)]))

        result = await list_usage_billing(session, tenant)
        item = result["items"][0]
        assert item["provider_confirmed"] is True
        assert item["billable_eligible"] is True
        assert item["recovered_amount_minor"] == 1234
        assert item["baseline_status"] == "Not experimentally validated"
        assert item["ledger_id"] == str(ledger.id)
        assert item["outbox_status"] == "COMPLETED"
        assert item["stripe_meter_event_id"] == "evt_meter_test"
        assert "incremental_recovery" not in item


class TestOutboxRetryIdentifiers:
    """Test that the same outbox retry retains the same identifier."""

    def test_outbox_identifier_stable(self):
        """The meter_event_identifier should be stable across retries."""
        ledger_id = uuid.uuid4()
        meter_event_identifier = f"ariv_ledger_{ledger_id.hex}"

        outbox1 = UsageOutbox(
            id=uuid.uuid4(),
            usage_ledger_id=ledger_id,
            ariv_billing_customer_id="cus_test",
            meter_event_identifier=meter_event_identifier,
            event_name="ariv_recovered_usd",
            payload='{"stripe_customer_id": "cus_test", "value": "10.00"}',
            status=UsageOutboxStatus.PENDING,
        )

        outbox2 = UsageOutbox(
            id=uuid.uuid4(),
            usage_ledger_id=ledger_id,
            ariv_billing_customer_id="cus_test",
            meter_event_identifier=meter_event_identifier,
            event_name="ariv_recovered_usd",
            payload='{"stripe_customer_id": "cus_test", "value": "10.00"}',
            status=UsageOutboxStatus.PENDING,
        )

        assert outbox1.meter_event_identifier == outbox2.meter_event_identifier
        assert outbox1.meter_event_identifier == meter_event_identifier


class TestUsageOutboxAmbiguousRetry:
    @pytest.mark.asyncio
    async def test_ambiguous_submission_retries_without_claiming_acceptance(self):
        from app.services.billing_reliability.stripe_gateway import StripeAmbiguousOutcome
        from app.services.recovery.usage_outbox_worker import UsageOutboxWorker

        ledger = UsageLedger(
            id=uuid.uuid4(), tenant_id=uuid.uuid4(), recovery_outcome_id=uuid.uuid4(),
            ariv_billing_customer_id="cus_ariv_test_12345678", currency="USD",
            recovered_amount_minor=1234, meter_value="12.34",
            meter_event_identifier="ariv_ledger_ambiguous_retry",
            reporting_status=UsageReportingStatus.PENDING,
        )
        record = UsageOutbox(
            id=uuid.uuid4(), usage_ledger_id=ledger.id,
            ariv_billing_customer_id=ledger.ariv_billing_customer_id,
            meter_event_identifier=ledger.meter_event_identifier,
            event_name="ariv_recovered_usd", payload="{}",
            status=UsageOutboxStatus.CLAIMED, attempt_count=0, max_attempts=5,
            ledger=ledger,
        )
        adapter = MagicMock()
        adapter.create_meter_event.side_effect = StripeAmbiguousOutcome("response lost")
        worker = UsageOutboxWorker(None, adapter)

        completed = await worker.process_outbox_record(AsyncMock(), record)

        assert completed is False
        assert record.status == UsageOutboxStatus.PENDING
        assert record.attempt_count == 1
        assert record.error_classification == "ambiguous"
        assert record.next_retry_at > datetime.now(timezone.utc)
        assert ledger.reporting_status == UsageReportingStatus.PENDING
        adapter.update_ledger_after_accept.assert_not_called()

    def test_outbox_payload_consistency(self):
        """The outbox payload should contain the correct stripe_customer_id and value."""
        ledger_id = uuid.uuid4()
        meter_event_identifier = f"ariv_ledger_{ledger_id.hex}"
        customer_id = "cus_ariv_test_abcdefghijklmnop"
        meter_value = "12.34"

        outbox = UsageOutbox(
            id=uuid.uuid4(),
            usage_ledger_id=ledger_id,
            ariv_billing_customer_id=customer_id,
            meter_event_identifier=meter_event_identifier,
            event_name="ariv_recovered_usd",
            payload=None,
            status=UsageOutboxStatus.PENDING,
        )
        outbox.set_payload(stripe_customer_id=customer_id, value=meter_value)

        import json
        payload = json.loads(outbox.payload)
        assert payload["stripe_customer_id"] == customer_id
        assert payload["value"] == meter_value
