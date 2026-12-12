"""Opt-in Stripe sandbox integration tests for ARIV meter events.

These tests require a configured Stripe sandbox API key and are marked
with @pytest.mark.stripe_integration to allow selective execution.

They test the real Stripe Meter Events API with the ARIV platform billing
customer ID configured in the environment.

NEVER runs in CI without explicit opt-in. Requires:
- ARIV_STRIPE_SANDBOX_TESTS=1
- ARIV_STRIPE_API_KEY set to a valid sk_test_ key
- ARIV_BILLING_CUSTOMER_ID set to the ARIV platform billing customer ID
"""

from __future__ import annotations

import os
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
from app.services.recovery.usage_stripe_adapter import (
    UsageStripeAdapter,
    MeterEventSubmissionError,
    EVENT_NAME,
)
from app.services.recovery.usage_outbox_worker import UsageOutboxWorker

# ---------------------------------------------------------------------------
# Environment-based opt-in
# ---------------------------------------------------------------------------


def _require_stripe_integration():
    """Require explicit opt-in, a sandbox key, and ARIV's billing customer."""
    api_key = os.environ.get("ARIV_STRIPE_API_KEY", "")
    customer_id = os.environ.get("ARIV_BILLING_CUSTOMER_ID", "")
    opted_in = os.environ.get("ARIV_STRIPE_SANDBOX_TESTS") == "1"
    if not (opted_in and api_key.startswith("sk_test_") and customer_id):
        pytest.skip(
            "Stripe sandbox test requires ARIV_STRIPE_SANDBOX_TESTS=1, "
            "ARIV_STRIPE_API_KEY=sk_test_..., and ARIV_BILLING_CUSTOMER_ID."
        )


# ---------------------------------------------------------------------------
# Fake gateway tests (always available)
# ---------------------------------------------------------------------------


class TestFakeMeterGateway:
    """Test the fake meter gateway for offline unit tests."""

    def test_create_meter_event_basic(self):
        """Basic meter event creation should succeed."""
        from app.services.recovery.usage_meter_gateway import FakeMeterGateway

        gateway = FakeMeterGateway()
        result = gateway.create_meter_event(
            event_name="ariv_recovered_usd",
            idempotency_key="test_key_123",
            params={
                "stripe_customer_id": "cus_test",
                "value": "10.00",
            },
        )

        assert result["id"].startswith("evt_meter_")
        assert result["event_name"] == "ariv_recovered_usd"
        assert result["status"] == "accepted"
        assert result["payload"]["stripe_customer_id"] == "cus_test"
        assert result["payload"]["value"] == "10.00"
        assert result["livemode"] is False

    def test_create_meter_event_idempotency_key_stored(self):
        """Idempotency key should be stored in the result."""
        from app.services.recovery.usage_meter_gateway import FakeMeterGateway

        gateway = FakeMeterGateway()
        result = gateway.create_meter_event(
            event_name="ariv_recovered_usd",
            idempotency_key="my_idempotency_key",
        )

        assert result["idempotency_key"] == "my_idempotency_key"

    def test_create_meter_event_fail_before(self):
        """Fail-before injection should raise StripeApiFailure."""
        from app.services.recovery.usage_meter_gateway import (
            FakeMeterGateway,
            FakeMeterCrash,
        )
        from app.services.billing_reliability.stripe_gateway import StripeApiFailure

        gateway = FakeMeterGateway()
        gateway.fail_before["create_meter_event"] = StripeApiFailure("test failure")

        with pytest.raises(StripeApiFailure):
            gateway.create_meter_event(event_name="ariv_recovered_usd")

    def test_create_meter_event_ambiguous_after(self):
        """Ambiguous-after injection should raise StripeAmbiguousOutcome."""
        from app.services.recovery.usage_meter_gateway import FakeMeterGateway
        from app.services.billing_reliability.stripe_gateway import StripeAmbiguousOutcome

        gateway = FakeMeterGateway()
        gateway.ambiguous_after_once.add("create_meter_event")

        with pytest.raises(StripeAmbiguousOutcome):
            gateway.create_meter_event(event_name="ariv_recovered_usd")

        # The set should be cleared after one use.
        assert "create_meter_event" not in gateway.ambiguous_after_once

    def test_create_meter_event_crash_after(self):
        """Crash-after injection should raise FakeMeterCrash."""
        from app.services.recovery.usage_meter_gateway import FakeMeterGateway, FakeMeterCrash

        gateway = FakeMeterGateway()
        gateway.crash_after_once.add("create_meter_event")

        with pytest.raises(FakeMeterCrash):
            gateway.create_meter_event(event_name="ariv_recovered_usd")

        # The set should be cleared after one use.
        assert "create_meter_event" not in gateway.crash_after_once

    def test_create_meter_event_always_fail(self):
        """Always-fail mode should raise StripeApiFailure."""
        from app.services.recovery.usage_meter_gateway import FakeMeterGateway
        from app.services.billing_reliability.stripe_gateway import StripeApiFailure

        gateway = FakeMeterGateway()
        gateway.always_fail = True

        with pytest.raises(StripeApiFailure, match="always_fail"):
            gateway.create_meter_event(event_name="ariv_recovered_usd")

    def test_retrieve_meter_event(self):
        """Retrieve should return the stored event."""
        from app.services.recovery.usage_meter_gateway import FakeMeterGateway

        gateway = FakeMeterGateway()
        created = gateway.create_meter_event(event_name="ariv_recovered_usd")
        event_id = created["id"]

        retrieved = gateway.retrieve_meter_event(event_id)
        assert retrieved["id"] == event_id
        assert retrieved["event_name"] == "ariv_recovered_usd"

    def test_retrieve_nonexistent_event(self):
        """Retrieving a nonexistent event should raise StripeApiFailure."""
        from app.services.recovery.usage_meter_gateway import FakeMeterGateway
        from app.services.billing_reliability.stripe_gateway import StripeApiFailure

        gateway = FakeMeterGateway()

        with pytest.raises(StripeApiFailure, match="not found"):
            gateway.retrieve_meter_event("nonexistent_event_id")


class TestUsageStripeAdapter:
    """Test the Stripe meter event adapter (with fake gateway)."""

    def test_adapter_initialization(self):
        """Adapter should be initialized with required parameters."""
        from app.services.recovery.usage_stripe_adapter import UsageStripeAdapter

        adapter = UsageStripeAdapter(
            api_key=os.getenv("STRIPE_SECRET_KEY", "sk_test_placeholder"),
            ariv_billing_customer_id="cus_ariv_test_abc123",
        )

        assert adapter.ariv_billing_customer_id == "cus_ariv_test_abc123"
        assert adapter.api_version == "2026-11-18.endive"
        assert adapter.key_class == "sk_test"

    def test_adapter_rejects_live_key(self):
        """Adapter should reject live-mode keys."""
        from app.services.recovery.usage_stripe_adapter import UsageStripeAdapter
        from app.services.billing_reliability.stripe_gateway import StripeLiveModeError

        with pytest.raises(StripeLiveModeError):
            UsageStripeAdapter(
                api_key="sk_" + "live_" + "test_fixture_not_a_credential",
                ariv_billing_customer_id="cus_test",
            )

    def test_adapter_rejects_invalid_key(self):
        """Adapter should reject invalid key formats."""
        from app.services.recovery.usage_stripe_adapter import UsageStripeAdapter
        from app.services.billing_reliability.stripe_gateway import StripeValidationError

        with pytest.raises(StripeValidationError):
            UsageStripeAdapter(
                api_key="not_a_valid_key",
                ariv_billing_customer_id="cus_test",
            )

    def test_build_params(self):
        """Build params should create the correct parameters."""
        from app.services.recovery.usage_stripe_adapter import UsageStripeAdapter

        adapter = UsageStripeAdapter(
            api_key="sk_test_testkey1234567890",
            ariv_billing_customer_id="cus_ariv_test_abc",
        )

        ledger_id = uuid.uuid4()
        ledger = UsageLedger(
            id=ledger_id,
            tenant_id=uuid.uuid4(),
            recovery_outcome_id=uuid.uuid4(),
            ariv_billing_customer_id="cus_ariv_test_abc",
            currency="USD",
            recovered_amount_minor=1234,
            meter_value="12.34",
            meter_event_identifier=f"ariv_ledger_{ledger_id.hex}",
            reporting_status=UsageReportingStatus.PENDING,
        )

        params = adapter._build_params(ledger, idempotency_key="my_key")

        assert params["event_name"] == "ariv_recovered_usd"
        assert params["identifier"] == f"ariv_ledger_{ledger_id.hex}"
        assert params["idempotency_key"] == "my_key"
        assert params["payload"]["stripe_customer_id"] == "cus_ariv_test_abc"
        assert params["payload"]["value"] == "12.34"

    def test_build_params_without_idempotency(self):
        """Build params without idempotency key should not include it."""
        from app.services.recovery.usage_stripe_adapter import UsageStripeAdapter

        adapter = UsageStripeAdapter(
            api_key="sk_test_testkey1234567890",
            ariv_billing_customer_id="cus_ariv_test_abc",
        )

        ledger = UsageLedger(
            id=uuid.uuid4(),
            tenant_id=uuid.uuid4(),
            recovery_outcome_id=uuid.uuid4(),
            ariv_billing_customer_id="cus_ariv_test_abc",
            currency="USD",
            recovered_amount_minor=1000,
            meter_value="10.00",
            meter_event_identifier="ariv_ledger_abc123",
            reporting_status=UsageReportingStatus.PENDING,
        )

        params = adapter._build_params(ledger)

        assert "idempotency_key" not in params


class TestStripeAdapterWithFakeGateway:
    """Test the Stripe adapter using the fake gateway."""

    @pytest.fixture
    def fake_gateway(self):
        from app.services.recovery.usage_meter_gateway import FakeMeterGateway
        return FakeMeterGateway()

    @pytest.fixture
    def adapter_with_fake(self, fake_gateway):
        from app.services.recovery.usage_stripe_adapter import UsageStripeAdapter

        adapter = UsageStripeAdapter(
            api_key="sk_test_testkey1234567890",
            ariv_billing_customer_id="cus_ariv_test_fake",
        )
        # Monkey-patch the meter event class to use the fake gateway.
        original_create = adapter.meter_event_class.create

        def fake_create(**kwargs):
            return fake_gateway.create_meter_event(
                event_name=kwargs["event_name"],
                identifier=kwargs.get("identifier"),
                idempotency_key=kwargs.get("idempotency_key"),
                stripe_account=kwargs.get("stripe_account"),
                api_version=kwargs.get("stripe_version"),
                params=kwargs.get("payload"),
            )

        adapter.meter_event_class.create = fake_create
        return adapter

    def test_submit_meter_event_to_fake(self, adapter_with_fake):
        """Submitting a meter event should work with the fake gateway."""
        ledger_id = uuid.uuid4()
        ledger = UsageLedger(
            id=ledger_id,
            tenant_id=uuid.uuid4(),
            recovery_outcome_id=uuid.uuid4(),
            ariv_billing_customer_id="cus_ariv_test_fake",
            currency="USD",
            recovered_amount_minor=5000,
            meter_value="50.00",
            meter_event_identifier=f"ariv_ledger_{ledger_id.hex}",
            reporting_status=UsageReportingStatus.PENDING,
        )

        # Monkey-patch the create method to use fake gateway
        from app.services.recovery.usage_meter_gateway import FakeMeterGateway
        fake_gw = FakeMeterGateway()
        adapter_with_fake._api_key = "sk_test_testkey1234567890"  # type: ignore
        original_create = adapter_with_fake.meter_event_class.create
        adapter_with_fake.meter_event_class.create = lambda **kw: fake_gw.create_meter_event(
            event_name=kw.get("event_name"),
            identifier=kw.get("identifier"),
            idempotency_key=kw.get("idempotency_key"),
            stripe_account=kw.get("stripe_account"),
            api_version=kw.get("stripe_version"),
            params=kw.get("payload"),
        )  # type: ignore

        retry_key = f"ariv_meter_{ledger.meter_event_identifier}"
        result = adapter_with_fake.create_meter_event(ledger, idempotency_key=retry_key)

        assert result["id"].startswith("evt_meter_")
        assert result["status"] == "accepted"
        assert result["event_name"] == "ariv_recovered_usd"
        assert result["identifier"] == ledger.meter_event_identifier
        assert result["api_version"] == adapter_with_fake.api_version
        assert result["payload"] == {
            "stripe_customer_id": "cus_ariv_test_fake",
            "value": "50.00",
        }
        assert result["payload"]["stripe_customer_id"] == ledger.ariv_billing_customer_id
        retry = adapter_with_fake.create_meter_event(ledger, idempotency_key=retry_key)
        assert retry["id"] == result["id"]
        assert len(fake_gw.events) == 1
        adapter_with_fake.update_ledger_after_accept(ledger, result)
        assert ledger.reporting_status == UsageReportingStatus.ACCEPTED
        assert ledger.stripe_meter_event_id == result["id"]

        # Restore
        adapter_with_fake.meter_event_class.create = original_create  # type: ignore

    def test_submit_fails_with_error_classification(self, adapter_with_fake):
        """Failed submission should set error classification on ledger."""
        from app.services.recovery.usage_meter_gateway import FakeMeterGateway
        from app.services.billing_reliability.stripe_gateway import StripeApiFailure

        fake_gateway = FakeMeterGateway()
        fake_gateway.fail_before["create_meter_event"] = StripeApiFailure("test error")

        adapter = UsageStripeAdapter(
            api_key="sk_test_testkey1234567890",
            ariv_billing_customer_id="cus_ariv_test_fake",
        )

        original_create = adapter.meter_event_class.create
        adapter.meter_event_class.create = lambda **kw: fake_gateway.create_meter_event(
            event_name=kw.get("event_name"),
            identifier=kw.get("identifier"),
            idempotency_key=kw.get("idempotency_key"),
            stripe_account=kw.get("stripe_account"),
            api_version=kw.get("stripe_version"),
            params=kw.get("payload"),
        )  # type: ignore

        ledger_id = uuid.uuid4()
        ledger = UsageLedger(
            id=ledger_id,
            tenant_id=uuid.uuid4(),
            recovery_outcome_id=uuid.uuid4(),
            ariv_billing_customer_id="cus_ariv_test_fake",
            currency="USD",
            recovered_amount_minor=1000,
            meter_value="10.00",
            meter_event_identifier=f"ariv_ledger_{ledger_id.hex}",
            reporting_status=UsageReportingStatus.PENDING,
        )

        with pytest.raises(StripeApiFailure):
            adapter.create_meter_event(ledger)

        # Error classification should be set.
        assert ledger.error_classification is not None
        assert ledger.error_message is not None
        assert ledger.reporting_status == UsageReportingStatus.PENDING
        assert ledger.stripe_meter_event_id is None

        # Restore
        adapter.meter_event_class.create = original_create  # type: ignore


class TestUsageOutboxWorker:
    """Test the usage outbox worker logic."""

    def test_backoff_calculation(self):
        """Backoff should be bounded exponential with jitter."""
        from app.services.recovery.usage_outbox_worker import UsageOutboxWorker

        worker = UsageOutboxWorker.__new__(UsageOutboxWorker)

        # First attempt: small backoff
        backoff1 = worker._calculate_backoff(1)
        assert 1 <= backoff1 <= 2  # 1 * 2^0 = 1, plus jitter up to 0.25

        # Second attempt: larger backoff
        backoff2 = worker._calculate_backoff(2)
        assert 2 <= backoff2 <= 5  # 1 * 2^1 = 2, plus jitter up to 0.5

        # Later attempts: capped at MAX_BACKOFF_SECONDS
        backoff5 = worker._calculate_backoff(10)
        assert backoff5 <= 300  # MAX_BACKOFF_SECONDS

    def test_worker_initialization(self):
        """Worker should be initialized with required parameters."""
        from app.services.recovery.usage_outbox_worker import UsageOutboxWorker
        from unittest.mock import MagicMock

        session_factory = MagicMock()
        stripe_adapter = MagicMock()

        worker = UsageOutboxWorker(
            session_factory,
            stripe_adapter,
            worker_id="test_worker_123",
            tenant_id=uuid.uuid4(),
        )

        assert worker.worker_id == "test_worker_123"
        assert worker.session_factory == session_factory
        assert worker.stripe_adapter == stripe_adapter


class TestStripeIntegrationOptIn:
    """Tests that verify opt-in behavior for Stripe integration."""

    def test_stripe_integration_skipped_when_no_key(self, monkeypatch):
        """Stripe integration tests should be skipped when no API key is configured."""
        monkeypatch.delenv("ARIV_STRIPE_API_KEY", raising=False)
        monkeypatch.delenv("ARIV_BILLING_CUSTOMER_ID", raising=False)
        monkeypatch.delenv("ARIV_STRIPE_SANDBOX_TESTS", raising=False)
        with pytest.raises(pytest.skip.Exception):
            _require_stripe_integration()

    def test_stripe_integration_available_with_key(self, monkeypatch):
        """Stripe integration should be detected when valid keys are present."""
        monkeypatch.setenv("ARIV_STRIPE_API_KEY", "sk_test_validkey12345678901234567890")
        monkeypatch.setenv("ARIV_BILLING_CUSTOMER_ID", "cus_ariv_test_abc123")
        monkeypatch.setenv("ARIV_STRIPE_SANDBOX_TESTS", "1")
        _require_stripe_integration()


@pytest.mark.stripe_integration
def test_real_stripe_meter_event_sandbox_opt_in():
    """Send a uniquely identified event only under explicit sandbox opt-in."""
    _require_stripe_integration()
    api_key = os.environ["ARIV_STRIPE_API_KEY"]
    customer_id = os.environ["ARIV_BILLING_CUSTOMER_ID"]
    adapter = UsageStripeAdapter(api_key=api_key, ariv_billing_customer_id=customer_id)
    ledger_id = uuid.uuid4()
    ledger = UsageLedger(
        id=ledger_id, tenant_id=uuid.uuid4(), recovery_outcome_id=uuid.uuid4(),
        ariv_billing_customer_id=customer_id, currency="USD",
        recovered_amount_minor=1, meter_value="0.01",
        meter_event_identifier=f"ariv_sandbox_test_{ledger_id.hex}",
        reporting_status=UsageReportingStatus.PENDING,
    )
    response = adapter.create_meter_event(
        ledger, idempotency_key=f"ariv_meter_{ledger.meter_event_identifier}",
    )
    assert response["event_name"] == EVENT_NAME
    assert response["livemode"] is False