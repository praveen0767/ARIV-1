"""Tests for safe Stripe error classification and redaction in the preflight path.

These tests verify that diagnostic output is correctly classified and that
secret-shaped values are redacted without ever exposing a real key.
"""
from __future__ import annotations

import re
from typing import Any

import pytest
from stripe import error as stripe_error

from app.services.billing_reliability.stripe_gateway import (
    StripeSdkGateway,
)


# ---------------------------------------------------------------------------
# Redaction helpers
# ---------------------------------------------------------------------------

# Tests call the unbound class method directly; it accepts self explicitly.
_is_secret_shaped = StripeSdkGateway._is_secret_shaped
_redact_if_secret = StripeSdkGateway._redact_if_secret


class TestSecretShapeDetection:
    @pytest.mark.parametrize("value", ["sk_test_fakekey", "sk_test_abc-123_xy", "sk_test_12345678"])
    def test_sk_test_reported_as_secret_shaped(self, value: str) -> None:
        assert _is_secret_shaped(value) is True

    @pytest.mark.parametrize("value", ["sk_live_12345678", "rk_test_12345678", "rk_live_12345678"])
    def test_live_and_rk_shapes_reported(self, value: str) -> None:
        assert _is_secret_shaped(value) is True

    @pytest.mark.parametrize("value", ["pk_test_12345678", "pk_live_12345678", "whsec_abcdef12"])
    def test_standard_publishable_webhook_keys(self, value: str) -> None:
        assert _is_secret_shaped(value) is True


class TestRedaction:
    def test_redacts_full_key_but_keeps_prefix(self) -> None:
        raw = "sk_test_abcdefghijklmnop"
        redacted = _redact_if_secret(raw)
        assert redacted.startswith("sk_test_")
        assert "abcdefghijklmnop" not in redacted
        assert raw not in redacted

    def test_redacts_whsec_short_prefix(self) -> None:
        raw = "whsec_abcdef"
        redacted = _redact_if_secret(raw)
        assert redacted.startswith("whsec_")
        assert "abcdef" not in redacted

    def test_preserves_non_secret_message(self) -> None:
        msg = "Invalid API Key provided"
        assert _redact_if_secret(msg) == msg

    def test_leave_unknown_shapes_alone(self) -> None:
        assert _redact_if_secret("pk_test_12345") == "pk_test_12345"


# ---------------------------------------------------------------------------
# Minimal fake Stripe error objects that only wire the attributes the SDK\[N\[instantiated]
# exposes on a real error (http_status, request_id, code, error, user_message).
# We never rely on the real SDK to build these in tests.
# ---------------------------------------------------------------------------


class _FakeStripeError:
    def __init__(
        self,
        *,
        message: str = "test error",
        http_status: int = 400,
        code: str = "test_code",
        param: str | None = None,
        request_id: str = "req_test123",
        error_code_in_obj: str | None = None,
    ):
        self._message = message
        self.http_status = http_status
        self.code = code
        self.request_id = request_id
        self.headers = {"request-id": request_id}
        self.error = {"code": error_code_in_obj} if error_code_in_obj else None
        self.user_message = message
        self.param = param


class _FakeInvalidRequestError(_FakeStripeError):
    pass


class _FakeAuthenticationError(_FakeStripeError):
    pass


class _FakeRateLimitError(_FakeStripeError):
    pass

class TestSecretShapeDetection:
    @pytest.mark.parametrize("value", ["sk_test_fakekey", "sk_test_abc-123_xy", "sk_test_12345678"])
    def test_sk_test_reported_as_secret_shaped(self, value: str) -> None:
        assert _is_secret_shaped(value) is True

    @pytest.mark.parametrize("value", ["sk_live_12345678", "rk_test_12345678", "rk_live_12345678"])
    def test_live_and_rk_shapes_reported(self, value: str) -> None:
        assert _is_secret_shaped(value) is True

    @pytest.mark.parametrize("value", ["pk_test_12345678", "pk_live_12345678", "whsec_abcdef12"])
    def test_standard_publishable_webhook_keys(self, value: str) -> None:
        assert _is_secret_shaped(value) is True

    def test_normal_message_not_secret_shaped(self) -> None:
        assert _is_secret_shaped("Invalid API Key provided") is False
        assert _is_secret_shaped("Request req_abc123 failed") is False
        assert _is_secret_shaped("") is False

    def test_non_string_values_safe(self) -> None:
        assert _is_secret_shaped(123) is False
        assert _is_secret_shaped(None) is False
        assert _is_secret_shaped(object()) is False


class TestRedaction:
    def test_redacts_full_key_but_keeps_prefix(self) -> None:
        raw = "sk_test_abcdefghijklmnop"
        redacted = _redact_if_secret(raw)
        assert redacted.startswith("sk_test_")
        assert "abcdefghijklmnop" not in redacted
        assert raw not in redacted

    def test_redacts_whsec_short_prefix(self) -> None:
        raw = "whsec_abcdef"
        redacted = _redact_if_secret(raw)
        assert redacted.startswith("whsec_")
        assert "abcdef" not in redacted

    def test_preserves_non_secret_message(self) -> None:
        msg = "Invalid API Key provided"
        assert _redact_if_secret(msg) == msg

    def test_leave_unknown_shapes_alone(self) -> None:
        assert _redact_if_secret("pk_test_12345") == "pk_test_12345"


# ---------------------------------------------------------------------------
# Error classification
# ---------------------------------------------------------------------------

def _make_stripe_error(
    *,
    klass: type[stripe_error.StripeError] | None = None,
    message: str = "test error",
    http_status: int = 400,
    code: str = "test_code",
    request_id: str = "req_test123",
    headers: dict[str, str] | None = None,
) -> stripe_error.StripeError:
    """Build a real stripe error object for diagnostic testing.

    Built by calling the real ``StripeError.__init__`` so exposed attributes
    (``http_status``, ``request_id``, ``code``, ``error``, ``user_message``,
    ``param``) match real SDK behaviour.
    """
    if klass is None:
        klass = stripe_error.InvalidRequestError
        instance: stripe_error.StripeError = object.__new__(klass)
    klass.__init__(
        instance,
        message=message,
        http_status=http_status,
        json_body={"error": {"code": code}},
        headers=headers or {"request-id": request_id},
        code=code,
    )
    if klass is stripe_error.InvalidRequestError:
        object.__setattr__(instance, "param", "test_param")
        return instance


class TestClassifyStripeError:


    def test_classifies_invalid_request_error(self) -> None:
        err = _FakeInvalidRequestError(
            message="Invalid API Key provided: sk_test_******",
            http_status=401,
            code="invalid_key",
            param="idempotency_key",
            request_id="req_abc",
            error_code_in_obj="invalid_key",
        )
        out = StripeSdkGateway.classify_stripe_error(None, err)
        assert out["stripe_exception_class"] == "_FakeInvalidRequestError"
        assert out["stripe_error_type"] == "_FakeInvalidRequestError"
        assert out["stripe_error_code"] == "invalid_key"
        assert out["stripe_error_param"] == "idempotency_key"
        assert out["stripe_http_status"] == 401
        assert out["stripe_request_id"] == "req_abc"
        assert out["stripe_error_message"] is not None
        assert "sk_test_" in out["stripe_error_message"]
        assert out["stripe_error_message"].endswith("(redacted)")
        assert "******" not in out["stripe_error_message"]

    def test_classifies_stripe_error_against_real_sdk_object(self) -> None:
        # Anchor: the diagnostic logic behaves like the real Stripe SDK object.
        real_err = stripe_error.InvalidRequestError(
            "Invalid API Key provided: sk_test_12345678",
            http_status=401,
            headers={"request-id": "req_abc"},
            code="invalid_key",
            param="idempotency_key",
        )
        out = StripeSdkGateway.classify_stripe_error(None, real_err)
        assert out["stripe_exception_class"] == "InvalidRequestError"
        assert out["stripe_error_type"] == "InvalidRequestError"
        assert out["stripe_error_code"] == "invalid_key"
        assert out["stripe_error_param"] == "idempotency_key"
        assert out["stripe_http_status"] == 401
        assert out["stripe_request_id"] == "req_abc"
        assert out["stripe_error_message"] is not None
        assert out["stripe_error_message"] == "Invalid API Key provided: sk_test_…(redacted)"

    def test_authentication_error_has_no_param(self) -> None:
        err = _FakeAuthenticationError(
            message="Invalid API Key provided",
            http_status=401,
            code="invalid_key",
            request_id="req_auth",
        )
        out = StripeSdkGateway.classify_stripe_error(None, err)
        assert out["stripe_exception_class"] == "_FakeAuthenticationError"
        assert out["stripe_error_type"] == "_FakeAuthenticationError"
        assert out["stripe_error_code"] == "invalid_key"
        assert out["stripe_error_param"] is None
        assert out["stripe_http_status"] == 401
        assert out["stripe_request_id"] == "req_auth"

    def test_rate_limit_error_kept_generic(self) -> None:
        err = _FakeRateLimitError(
            message="Too many requests",
            http_status=429,
            request_id="req_limit",
        )
        out = StripeSdkGateway.classify_stripe_error(None, err)
        assert out["stripe_exception_class"] == "_FakeRateLimitError"
        assert out["stripe_error_type"] == "_FakeRateLimitError"
        assert out["stripe_http_status"] == 429
        assert out["stripe_request_id"] == "req_limit"

    def test_non_stripe_error_still_reports_class(self) -> None:
        out = StripeSdkGateway.classify_stripe_error(None, RuntimeError("boom"))
        assert out["stripe_exception_class"] == "RuntimeError"
        assert out["stripe_error_type"] is None
        assert out["stripe_error_code"] is None
        assert out["stripe_error_param"] is None
        assert out["stripe_http_status"] is None

    def test_missing_fields_yield_none(self) -> None:
        out = StripeSdkGateway.classify_stripe_error(None, ValueError("nada"))
        for field in (
            "stripe_error_type",
            "stripe_error_code",
            "stripe_error_param",
            "stripe_http_status",
            "stripe_request_id",
            "stripe_error_message",
        ):
            assert out[field] is None
        assert out["stripe_exception_class"] == "ValueError"


class TestDiagnosticOutputDoesNotLeakSecret:
    def test_redacted_message_never_contains_full_key(self) -> None:
        err = _FakeAuthenticationError(
            message="Invalid API Key provided: sk_test_very_long_realistic_key_value",
            code="invalid_key",
            http_status=401,
            request_id="req_1",
        )
        out = StripeSdkGateway.classify_stripe_error(None, err)
        assert out["stripe_error_message"] is not None
        assert out["stripe_error_message"].startswith("Invalid API Key provided: sk_test_")
        assert "(redacted)" in out["stripe_error_message"]
        # Ensure the full raw key is absent
        raw_key = "sk_test_very_long_realistic_key_value"
        assert raw_key not in out["stripe_error_message"]

    def test_diagnostic_fields_are_only_the_defined_safe_set(self) -> None:
        err = _FakeInvalidRequestError(
            message="Invalid key",
            http_status=401,
            code="invalid_key",
            param="foo",
            request_id="req_x",
            error_code_in_obj="invalid_key",
        )
        out = StripeSdkGateway.classify_stripe_error(None, err)
        expected_keys = {
            "stripe_exception_class",
            "stripe_error_type",
            "stripe_error_code",
            "stripe_error_param",
            "stripe_http_status",
            "stripe_request_id",
            "stripe_error_message",
        }
        assert set(out.keys()) == expected_keys


class TestNoSecretEverLogged:
    def test_error_message_redacted_even_when_it_mentions_the_key_class(self) -> None:
        # Some Stripe messages embed the key prefix; that still must be redacted.
        # Build a real Stripe error so the diagnostic code follows real attribute
        # access patterns (properties, headers, etc.).
        err = stripe_error.AuthenticationError(
            "Invalid API Key provided: sk_test_12345678",
            http_status=401,
            headers={"request-id": "req_x"},
            code="invalid_key",
        )

        out = StripeSdkGateway.classify_stripe_error(None, err)
        msg = out["stripe_error_message"]
        assert msg is not None
        assert "sk_test_12345678" not in msg
        assert "(redacted)" in msg
        assert msg.startswith("Invalid API Key provided: sk_test_")
