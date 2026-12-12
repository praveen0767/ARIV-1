"""Stripe Meter Event adapter for ARIV Platform Billing.

This adapter sends usage meter events to Stripe Billing Meters for
outcome-based monetization. It deliberately does NOT use the merchant's
Stripe customer ID or credentials — it uses the ARIV platform billing
customer configured for this purpose.

Key safety properties:
- Uses the SDK's ``MeterEvent.create`` via the resource class directly,
  passing ``api_key`` and ``api_version`` explicitly to avoid mutating
  process-global Stripe state.
- Only accepts sandbox test keys (sk_test_ / rk_test_).
- Rejects live-mode keys and live-mode responses.
- Uses the official endpoint: POST /v1/billing/meter_events
- event_name = "ariv_recovered_usd"
- identifier = stable identity derived from usage ledger ID
- payload[stripe_customer_id] = ARIV platform billing customer
- payload[value] = recovered USD units as a decimal string

The Stripe SDK version 17.1.0 exposes MeterEvent through
``stripe.billing._meter_event.MeterEvent``. The create method accepts
keyword params unpacked from MeterEventCreateParams (event_name,
idempotency_key, stripe_account, etc.) and the payload is passed as
the ``payload`` keyword argument.

API version pinned to 2026-11-18.endive (the SDK default for 17.1.0).
"""

from __future__ import annotations

import logging
from typing import Any, Optional

from app.domain.recovery.usage_ledger import UsageLedger, UsageReportingStatus
from app.services.billing_reliability.stripe_gateway import (
    PINNED_STRIPE_API_VERSION,
    StripeAmbiguousOutcome,
    StripeApiFailure,
    StripeGatewayError,
    StripeLiveModeError,
    StripeValidationError,
    require_test_mode,
    validate_test_secret_key,
)

logger = logging.getLogger("ariv.services.usage_stripe_adapter")

EVENT_NAME = "ariv_recovered_usd"


class MeterEventSubmissionError(StripeGatewayError):
    """Raised when a meter event submission fails and cannot be retried."""


class UsageStripeAdapter:
    """Sends usage meter events to Stripe for ARIV platform billing.

    Each submission is for a single UsageLedger row. The adapter does not
    claim exactly-once delivery — idempotency is handled by the outbox worker
    via the stable meter_event_identifier and Stripe's idempotency_key.
    """

    def __init__(
        self,
        api_key: str,
        *,
        ariv_billing_customer_id: Optional[str] = None,
        api_version: Optional[str] = None,
        stripe_account: Optional[str] = None,
    ):
        """Initialize the adapter.

        Args:
            api_key: ARIV platform billing Stripe secret key (must be
                sk_test_ or rk_test_).
            ariv_billing_customer_id: Optional expected ARIV platform billing
                customer ID. When omitted, each ledger's persisted ARIV
                customer mapping is used. This is never the merchant's ID.
            api_version: Stripe API version to use. Defaults to the pinned
                version for SDK 17.1.0 (2026-11-18.endive).
            stripe_account: Optional connected account for cross-account
                meter events.
        """
        self.key_class = validate_test_secret_key(api_key)
        self.ariv_billing_customer_id = ariv_billing_customer_id
        self.api_version = api_version or PINNED_STRIPE_API_VERSION
        self.stripe_account = stripe_account
        self._api_key = api_key
        self._meter_event_class = None

    @property
    def meter_event_class(self):
        """Lazy-load the MeterEvent resource class.

        We use the class directly with explicit api_key to avoid mutating
        the process-global stripe.api_key. This is important because other
        parts of the system may be using the Stripe SDK concurrently.
        """
        if self._meter_event_class is None:
            from stripe.billing._meter_event import MeterEvent
            self._meter_event_class = MeterEvent
        return self._meter_event_class

    def _build_params(
        self,
        usage_ledger: UsageLedger,
        *,
        idempotency_key: Optional[str] = None,
    ) -> dict[str, Any]:
        """Build the parameters for a MeterEvent.create call.

        Stripe MeterEvent.create expects:
        - event_name: the meter event name
        - identifier: stable identity for deduplication
        - idempotency_key: optional idempotency key
        - stripe_account: optional connected account
        - payload: dict with stripe_customer_id and value (decimal string)
        """
        params: dict[str, Any] = {
            "event_name": EVENT_NAME,
            "identifier": usage_ledger.meter_event_identifier,
        }
        if idempotency_key:
            params["idempotency_key"] = idempotency_key

        ledger_customer_id = usage_ledger.ariv_billing_customer_id
        if not ledger_customer_id:
            raise StripeValidationError("Usage ledger has no ARIV billing customer mapping")
        if self.ariv_billing_customer_id and ledger_customer_id != self.ariv_billing_customer_id:
            raise StripeValidationError("Usage ledger customer does not match configured ARIV billing customer")

        payload = {
            "stripe_customer_id": ledger_customer_id,
            "value": usage_ledger.meter_value,
        }
        params["payload"] = payload

        if self.stripe_account:
            params["stripe_account"] = self.stripe_account

        return params

    def create_meter_event(
        self,
        usage_ledger: UsageLedger,
        *,
        idempotency_key: Optional[str] = None,
    ) -> dict[str, Any]:
        """Submit a meter event to Stripe for the given usage ledger.

        Uses explicit api_key to avoid mutating process-global state.
        The MeterEvent resource class is used directly with its own API key.
        """
        params = self._build_params(usage_ledger, idempotency_key=idempotency_key)

        meter_cls = self.meter_event_class

        try:
            result = meter_cls.create(
                api_key=self._api_key,
                stripe_version=self.api_version,
                **params,
            )
        except Exception as exc:
            self._handle_error(exc, usage_ledger)
            raise

        # Verify the response is not livemode.
        require_test_mode(result)

        return result

    def _handle_error(self, exc: Exception, usage_ledger: UsageLedger) -> None:
        """Classify and log a Stripe error.

        Sets the usage ledger error_classification and error_message with
        sanitized values (never containing credential material).
        """
        from app.services.billing_reliability.stripe_gateway import (
            StripeSdkGateway,
        )

        # Use the existing StripeSdkGateway error classifier infrastructure
        # by creating a temporary instance just for classification.
        # We don't actually use it to make calls — just for error classification.
        classification_gateway = StripeSdkGateway.__new__(StripeSdkGateway)
        stripe_diagnostics = classification_gateway.classify_stripe_error(exc)
        logger.debug("Stripe diagnostics for ledger %s: %s", usage_ledger.id, stripe_diagnostics)

        # Set sanitized error info on the ledger.
        error_classification = stripe_diagnostics.get("stripe_error_type", "unknown")
        if not error_classification:
            error_classification = stripe_diagnostics.get("stripe_exception_class", "unknown")
        if not error_classification:
            error_classification = type(exc).__name__
        error_message = stripe_diagnostics.get("stripe_error_message") or str(exc)

        # Redact any remaining secret-shaped values in the error message.
        if error_message is not None:
            error_message = self._redact_secrets(error_message)

        usage_ledger.error_classification = error_classification
        usage_ledger.error_message = error_message

        logger.warning(
            "Meter event submission failed for ledger %s: %s (%s)",
            usage_ledger.id, error_message, error_classification,
        )

    @staticmethod
    def _redact_secrets(value: Optional[str]) -> Optional[str]:
        """Redact any secret-shaped tokens in the value."""
        import re
        secret_re = re.compile(
            r"(sk_test_|rk_test_|sk_live_|rk_live_|pk_test_|pk_live_|whsec_)\S*"
        )
        if not value or not isinstance(value, str):
            return value
        return secret_re.sub(r"\1…(redacted)", value)

    def update_ledger_after_accept(
        self,
        usage_ledger: UsageLedger,
        stripe_response: dict[str, Any],
    ) -> None:
        """Update the usage ledger after a successful (accepted) submission.

        Sets:
        - reporting_status = ACCEPTED (not RECONCILED — aggregation is async)
        - stripe_meter_event_id from the response
        """
        usage_ledger.stripe_meter_event_id = stripe_response.get("id")
        usage_ledger.reporting_status = UsageReportingStatus.ACCEPTED
        logger.info(
            "Meter event accepted for ledger %s, Stripe event ID: %s",
            usage_ledger.id, usage_ledger.stripe_meter_event_id,
        )

    def update_ledger_after_reconcile(
        self,
        usage_ledger: UsageLedger,
    ) -> None:
        """Update the usage ledger after reconciliation confirms aggregation.

        This is called when we verify the meter event has been aggregated
        into the meter, not just accepted by the API.
        """
        usage_ledger.reporting_status = UsageReportingStatus.RECONCILED
        logger.info(
            "Meter event reconciled for ledger %s", usage_ledger.id,
        )
