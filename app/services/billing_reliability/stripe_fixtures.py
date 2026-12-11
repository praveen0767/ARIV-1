"""Sandbox Stripe fixtures for Task 004 (idempotent product/price setup).

Repeated setup must not create unbounded duplicates: prices are keyed by a
stable Stripe ``lookup_key`` and verified (amount/currency/interval/active)
before use. A mismatch is a hard fixture error — never silently substitute a
different price.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from app.services.billing_reliability.stripe_gateway import (
    StripeApiFailure,
    StripeBillingGateway,
    require_test_mode,
)


class StripeFixtureError(StripeApiFailure):
    """An existing fixture does not match the required sandbox fixture."""


@dataclass(frozen=True)
class PriceFixture:
    price_id: str
    product_id: str
    lookup_key: str
    amount_minor: int
    currency: str
    interval: str


def _verify_price(price: dict[str, Any], *, amount_minor: int, currency: str,
                  interval: str) -> None:
    require_test_mode(price)
    recurring = price.get("recurring") or {}
    problems = []
    if price.get("unit_amount") != amount_minor:
        problems.append(f"amount {price.get('unit_amount')} != {amount_minor}")
    
    observed_currency = price.get("currency")
    if not isinstance(observed_currency, str) or not observed_currency.strip():
        problems.append(f"invalid or missing currency: {observed_currency}")
    elif observed_currency.strip().upper() != currency.strip().upper():
        problems.append(f"currency {observed_currency} != {currency}")

    if recurring.get("interval") != interval or recurring.get("interval_count") != 1:
        problems.append(f"recurring {recurring} != {interval} x1")
    if price.get("active") is not True:
        problems.append("price is not active")
    if problems:
        raise StripeFixtureError(
            "existing Stripe price fixture mismatch: " + "; ".join(problems)
        )


async def ensure_price(
    gateway: StripeBillingGateway,
    *,
    lookup_key: str,
    product_name: str,
    amount_minor: int,
    currency: str = "USD",
    interval: str = "month",
) -> PriceFixture:
    """Return the verified fixture price for ``lookup_key``, creating if absent."""
    existing = await gateway.find_price_by_lookup_key(lookup_key)
    if existing is not None:
        _verify_price(existing, amount_minor=amount_minor, currency=currency, interval=interval)
        return PriceFixture(
            price_id=existing["id"],
            product_id=str(existing.get("product")),
            lookup_key=lookup_key,
            amount_minor=amount_minor,
            currency=currency,
            interval=interval,
        )

    product = await gateway.create_product(
        name=product_name,
        metadata={"ariv_fixture": lookup_key},
        idempotency_key=f"ariv-fixture-product:{lookup_key}",
    )
    price = await gateway.create_price(
        product_id=product["id"],
        unit_amount_minor=amount_minor,
        currency=currency,
        interval=interval,
        lookup_key=lookup_key,
        metadata={"ariv_fixture": lookup_key},
        idempotency_key=f"ariv-fixture-price:{lookup_key}",
    )
    _verify_price(price, amount_minor=amount_minor, currency=currency, interval=interval)
    retrieved = await gateway.retrieve_price(price["id"])
    _verify_price(retrieved, amount_minor=amount_minor, currency=currency, interval=interval)
    return PriceFixture(
        price_id=retrieved["id"],
        product_id=str(retrieved.get("product") or product["id"]),
        lookup_key=lookup_key,
        amount_minor=amount_minor,
        currency=currency,
        interval=interval,
    )


PRO_MONTHLY_CORRECT_LOOKUP_KEY = "ariv_test_pro_monthly_usd_4900"
PRO_MONTHLY_STALE_LOOKUP_KEY = "ariv_test_pro_monthly_usd_2900"


async def ensure_pro_monthly_prices(
    gateway: StripeBillingGateway,
) -> dict[int, PriceFixture]:
    """Ensure the correct ($49) and stale-mapping ($29) Pro Monthly prices."""
    correct = await ensure_price(
        gateway,
        lookup_key=PRO_MONTHLY_CORRECT_LOOKUP_KEY,
        product_name="ARIV Test — Pro Monthly",
        amount_minor=4900,
    )
    stale = await ensure_price(
        gateway,
        lookup_key=PRO_MONTHLY_STALE_LOOKUP_KEY,
        product_name="ARIV Test — Pro Monthly (stale mapping)",
        amount_minor=2900,
    )
    return {4900: correct, 2900: stale}


# Unit tests for price fixture verification (offline, no Stripe calls)
def test_verify_price_currency_normalization():
    import pytest

    base_price = {
        "livemode": False,
        "unit_amount": 4900,
        "recurring": {"interval": "month", "interval_count": 1},
        "active": True,
    }

    # 1. lowercase usd matches USD
    p_lower = {**base_price, "currency": "usd"}
    _verify_price(p_lower, amount_minor=4900, currency="USD", interval="month")

    # 2. uppercase USD matches USD
    p_upper = {**base_price, "currency": "USD"}
    _verify_price(p_upper, amount_minor=4900, currency="USD", interval="month")

    # 3. Different currencies rejected
    p_diff = {**base_price, "currency": "eur"}
    with pytest.raises(StripeFixtureError, match="currency eur != USD"):
        _verify_price(p_diff, amount_minor=4900, currency="USD", interval="month")

    # 4. Missing or invalid currency rejected
    p_missing = {**base_price, "currency": ""}
    with pytest.raises(StripeFixtureError, match="invalid or missing currency"):
        _verify_price(p_missing, amount_minor=4900, currency="USD", interval="month")

    p_none = {**base_price, "currency": None}
    with pytest.raises(StripeFixtureError, match="invalid or missing currency"):
        _verify_price(p_none, amount_minor=4900, currency="USD", interval="month")

    # 5. Amount, interval, and active validations remain intact
    p_bad_amount = {**base_price, "currency": "usd", "unit_amount": 2900}
    with pytest.raises(StripeFixtureError, match="amount 2900 != 4900"):
        _verify_price(p_bad_amount, amount_minor=4900, currency="USD", interval="month")

    p_bad_interval = {**base_price, "currency": "usd", "recurring": {"interval": "year", "interval_count": 1}}
    with pytest.raises(StripeFixtureError, match="recurring"):
        _verify_price(p_bad_interval, amount_minor=4900, currency="USD", interval="month")

    p_inactive = {**base_price, "currency": "usd", "active": False}
    with pytest.raises(StripeFixtureError, match="price is not active"):
        _verify_price(p_inactive, amount_minor=4900, currency="USD", interval="month")
