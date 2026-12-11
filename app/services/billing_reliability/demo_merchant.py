"""Isolated demo merchant application (Task 004).

This stands in for a real merchant's signup/plan-selection flow. It is a
separate code path from ARIV: it owns its own plan-to-Stripe-Price mapping
(configurable, so both the correct $49 mapping and a deliberately stale $29
mapping can be exercised) and it creates the subscription through the Stripe
gateway. ARIV's driver provisions the Test Clock/customer, hands them to this
adapter, then independently observes and evaluates the result. The merchant
adapter never reads or modifies ARIV's expected contract.
"""
from __future__ import annotations

from typing import Any

from app.services.billing_reliability.stripe_gateway import StripeBillingGateway


class DemoMerchantApp:
    def __init__(
        self,
        gateway: StripeBillingGateway,
        *,
        price_mapping: dict[str, str],
        merchant_name: str = "Demo Merchant (ARIV test fixture)",
    ):
        self.gateway = gateway
        self.price_mapping = dict(price_mapping)  # plan_key -> Stripe price id
        self.merchant_name = merchant_name
        self.create_subscription_calls: list[dict[str, Any]] = []

    async def create_subscription(
        self,
        *,
        customer_id: str,
        plan_key: str,
        idempotency_key: str,
        metadata: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        """Merchant signup: subscribe the given customer to the selected plan."""
        if plan_key not in self.price_mapping:
            raise KeyError(f"demo merchant has no price mapping for plan {plan_key!r}")
        price_id = self.price_mapping[plan_key]
        self.create_subscription_calls.append(
            {"customer_id": customer_id, "plan_key": plan_key, "price_id": price_id}
        )
        merchant_metadata = {
            "merchant_app": "ariv_demo_merchant",
            **(metadata or {}),
        }
        return await self.gateway.create_subscription(
            customer_id=customer_id,
            price_id=price_id,
            metadata=merchant_metadata,
            idempotency_key=idempotency_key,
        )
