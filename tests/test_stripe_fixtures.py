"""Offline unit tests for Stripe price verification and currency normalization."""
from __future__ import annotations

import pytest

from app.services.billing_reliability.stripe_fixtures import (
    StripeFixtureError,
    _verify_price,
)


def test_verify_price_currency_normalization():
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
