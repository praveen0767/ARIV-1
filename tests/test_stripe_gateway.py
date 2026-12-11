"""Offline unit tests for Stripe gateway error classification and payment method handling."""
from __future__ import annotations

import pytest
from unittest.mock import AsyncMock, MagicMock

from app.services.billing_reliability.stripe_gateway import (
    StripeSdkGateway,
    validate_test_secret_key,
    StripeValidationError,
    StripeLiveModeError,
)


def test_validate_test_secret_key():
    assert validate_test_secret_key("sk_test_12345678") == "sk_test"
    assert validate_test_secret_key("rk_test_12345678") == "rk_test"

    with pytest.raises(StripeValidationError):
        validate_test_secret_key("")

    with pytest.raises(StripeLiveModeError):
        validate_test_secret_key("sk_live_12345678")

    with pytest.raises(StripeValidationError):
        validate_test_secret_key("invalid_key")


class DummyStripeError(Exception):
    def __init__(self, message="Card declined", code="card_declined", decline_code="generic_decline", http_status=402, request_id="req_123", err_dict=None):
        super().__init__(message)
        self.message = message
        self.code = code
        self.decline_code = decline_code
        self.http_status = http_status
        self.request_id = request_id
        self.error = err_dict


def test_classify_stripe_error_card_error():
    gateway = object.__new__(StripeSdkGateway)
    exc = DummyStripeError()
    diag = gateway.classify_stripe_error(exc)

    assert diag["stripe_exception_class"] == "DummyStripeError"
    assert diag["stripe_http_status"] == 402
    assert diag["stripe_request_id"] == "req_123"
    assert diag["stripe_error_code"] == "card_declined"
    assert diag["stripe_decline_code"] == "generic_decline"


def test_classify_stripe_error_nested_stripe_object():
    gateway = object.__new__(StripeSdkGateway)

    class NestedErrorObj:
        def __init__(self):
            self.code = "insufficient_funds"
            self.decline_code = "insufficient_funds"
            self.doc_url = "https://stripe.com/docs/error"
            self.payment_intent = "pi_123"
            self.charge = "ch_456"

    exc = DummyStripeError()
    exc.error = NestedErrorObj()
    diag = gateway.classify_stripe_error(exc)

    assert diag["stripe_error_code"] == "insufficient_funds"
    assert diag["stripe_decline_code"] == "insufficient_funds"
    assert diag["stripe_payment_intent_id"] == "pi_123"
    assert diag["stripe_charge_id"] == "ch_456"
    assert diag["stripe_doc_url"] == "https://stripe.com/docs/error"


@pytest.mark.asyncio
async def test_create_payment_method_pm_fixture():
    gateway = object.__new__(StripeSdkGateway)
    gateway.retrieve_payment_method = AsyncMock(return_value={"id": "pm_card_visa", "object": "payment_method"})

    res = await gateway.create_payment_method(card_number="pm_card_visa")
    gateway.retrieve_payment_method.assert_awaited_once_with("pm_card_visa")
    assert res["id"] == "pm_card_visa"


@pytest.mark.asyncio
async def test_create_payment_method_token():
    gateway = object.__new__(StripeSdkGateway)
    gateway._stripe = MagicMock()
    gateway._stripe.PaymentMethod.create_async = AsyncMock(return_value={"id": "pm_tok", "object": "payment_method"})
    gateway._call = AsyncMock(return_value={"id": "pm_tok", "object": "payment_method"})

    res = await gateway.create_payment_method(card_number="tok_visa")
    assert res["id"] == "pm_tok"
