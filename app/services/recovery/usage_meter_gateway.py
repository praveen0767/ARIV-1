"""Fake Stripe meter event gateway for offline unit tests.

Simulates the Stripe Meter Events API surface needed for ARIV outcome-based
monetization. Supports deterministic acceptance, failure injection, ambiguous
outcomes, and crash-after-accept simulation.
"""

from __future__ import annotations

import copy
import json
from collections import Counter
from datetime import datetime, timezone
from typing import Any, Optional

from app.services.billing_reliability.stripe_gateway import (
    PINNED_STRIPE_API_VERSION,
    StripeAmbiguousOutcome,
    StripeApiFailure,
    StripeGatewayError,
    validate_test_secret_key,
)


class FakeMeterCrash(BaseException):
    """Simulates abrupt worker death after Stripe accepted a meter event."""


class FakeMeterGateway:
    """In-memory fake implementing the ARIV meter event contract.

    Does NOT implement the full StripeBillingGateway interface. Only the
    meter event creation path is needed for this vertical slice.
    """

    def __init__(self, *, api_key: Optional[str] = None):
        self.api_key = api_key
        self.api_version = PINNED_STRIPE_API_VERSION
        self.livemode = False
        self.events: dict[str, dict] = {}
        self._idempotency_events: dict[str, str] = {}
        self._seq: Counter = Counter()
        self.created: Counter = Counter()
        self.calls: list[str] = []
        self.fail_before: dict[str, Exception] = {}
        self.ambiguous_after_once: set[str] = set()
        self.crash_after_once: set[str] = set()
        self.always_fail: bool = False

    def _next_id(self, prefix: str) -> str:
        self._seq[prefix] += 1
        return f"{prefix}_{self._seq[prefix]:04d}"

    def create_meter_event(
        self,
        *,
        event_name: str,
        identifier: Optional[str] = None,
        idempotency_key: Optional[str] = None,
        stripe_account: Optional[str] = None,
        api_version: Optional[str] = None,
        params: Optional[dict[str, Any]] = None,
    ) -> dict[str, Any]:
        """Simulate POST /v1/billing/meter_events."""
        self.calls.append("create_meter_event")
        if idempotency_key:
            self.calls.append(f"idempotency_key={idempotency_key}")

        # Validate skip for fake: we don't have real key validation,
        # but we check the key class pattern for test behavior.
        if self.always_fail:
            raise StripeApiFailure("Fake gateway: always_fail configured")

        if "create_meter_event" in self.fail_before:
            raise self.fail_before["create_meter_event"]

        if idempotency_key and idempotency_key in self._idempotency_events:
            event_id = self._idempotency_events[idempotency_key]
            return copy.deepcopy(self.events[event_id])

        result_id = self._next_id("evt_meter")

        # Build the fake meter event response.
        payload = params or {}
        event = {
            "id": result_id,
            "object": "billing.meter_event",
            "livemode": self.livemode,
            "created": int(datetime.now(timezone.utc).timestamp()),
            "event_name": event_name,
            "identifier": identifier,
            "idempotency_key": idempotency_key,
            "stripe_account": stripe_account,
            "api_version": api_version or self.api_version,
            "payload": copy.deepcopy(payload),
            "status": "accepted",
        }
        self.events[result_id] = event
        if idempotency_key:
            self._idempotency_events[idempotency_key] = result_id
        self.created["meter_event"] += 1

        # Check crash / ambiguous injection AFTER accepting.
        if "create_meter_event" in self.crash_after_once:
            self.crash_after_once.discard("create_meter_event")
            raise FakeMeterCrash(f"crash after create_meter_event accepted for {result_id}")

        if "create_meter_event" in self.ambiguous_after_once:
            self.ambiguous_after_once.discard("create_meter_event")
            raise StripeAmbiguousOutcome(f"response lost after create_meter_event for {result_id}")

        return event

    def retrieve_meter_event(self, event_id: str) -> dict[str, Any]:
        """Simulate GET /v1/billing/meter_events/{id}."""
        self.calls.append(f"retrieve_meter_event={event_id}")
        if event_id not in self.events:
            raise StripeApiFailure(f"Fake gateway: meter event {event_id} not found")
        return copy.deepcopy(self.events[event_id])

    def get_event(self, event_id: str) -> Optional[dict[str, Any]]:
        """Return the stored event or None."""
        return self.events.get(event_id)
