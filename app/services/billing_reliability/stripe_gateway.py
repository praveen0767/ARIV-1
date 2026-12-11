"""Stripe sandbox gateway for the billing-reliability driver (Task 004).

Narrow async abstraction over the Stripe API surface the driver needs, plus
a concrete implementation on the official ``stripe`` Python SDK (pinned
``17.1.0``; its bundled current API version is ``2026-11-18.endive``, which
is the pinned default — verified against the installed SDK).

Safety invariants, enforced fail-closed:
- Only explicitly recognized *test* secret-key formats are accepted
  (``sk_test_…`` / ``rk_test_…``). Live keys and anything else are rejected
  before any API call. Secret values are never logged or included in errors.
- Every object returned by the gateway is checked for ``livemode=true``;
  a live-mode object raises :class:`StripeLiveModeError` immediately.
- Mutation timeouts/connection failures/5xx are mapped to
  :class:`StripeAmbiguousOutcome` (the request may have been processed);
  definitive failures map to :class:`StripeApiFailure`.
"""
from __future__ import annotations

import re
from abc import ABC, abstractmethod
from typing import Any

PINNED_STRIPE_API_VERSION = "2026-11-18.endive"

_TEST_KEY_RE = re.compile(r"^(sk_test_|rk_test_)[A-Za-z0-9_\-]{8,}$")
_LIVE_KEY_PREFIXES = ("sk_live_", "rk_live_", "pk_live_", "whsec_")


class StripeGatewayError(Exception):
    """Base for gateway failures surfaced to the executor as infra outcomes."""
    stripe_diagnostics: dict[str, Any] | None = None


class StripeLiveModeError(StripeGatewayError):
    """A live-mode key or object was encountered. Always fail closed."""


class StripeApiFailure(StripeGatewayError):
    """Definitive Stripe failure (request was rejected / read failed)."""


class StripeAmbiguousOutcome(StripeGatewayError):
    """A mutation may have been processed but no response was received."""


class StripeValidationError(ValueError):
    """Configuration validation failed (message never contains key material)."""


def validate_test_secret_key(key: str | None) -> str:
    """Return the key class (``sk_test``/``rk_test``) or raise safely.

    Error messages never echo any part of the supplied value.
    """
    if not key:
        raise StripeValidationError("Stripe secret key is not configured")
    if key.startswith(_LIVE_KEY_PREFIXES):
        raise StripeLiveModeError(
            "live-mode Stripe keys are rejected; configure a sandbox test key"
        )
    match = _TEST_KEY_RE.match(key)
    if not match:
        raise StripeValidationError(
            "unrecognized Stripe key format; only sk_test_/rk_test_ keys are supported"
        )
    return match.group(1).rstrip("_")


def resolve_stripe_api_version(configured: str | None) -> str:
    return configured or PINNED_STRIPE_API_VERSION


def require_test_mode(obj: dict[str, Any]) -> dict[str, Any]:
    if isinstance(obj, dict) and obj.get("livemode") is True:
        raise StripeLiveModeError("Stripe object reported livemode=true; refusing to use it")
    return obj


# ---------------------------------------------------------------------------
# Evidence snapshots: allowlisted, redacted views of Stripe objects.
# Card numbers/CVC/email/name and any credential-shaped fields are excluded
# by construction (allowlist), then the worker's generic redactor re-checks.
# ---------------------------------------------------------------------------

def _pick(obj: dict, *keys: str) -> dict[str, Any]:
    return {key: obj[key] for key in keys if key in obj}


def _price_summary(price: Any) -> Any:
    if not isinstance(price, dict):
        return price
    return _pick(price, "id", "unit_amount", "currency", "recurring", "lookup_key", "active", "product")


def stripe_snapshot(object_type: str, obj: dict[str, Any]) -> dict[str, Any]:
    """Build the redacted canonical snapshot stored as evidence."""
    snapshot: dict[str, Any] = _pick(
        obj, "id", "object", "livemode", "status", "created", "metadata",
    )
    if object_type == "test_clock":
        snapshot.update(_pick(obj, "name", "frozen_time"))
    elif object_type == "customer":
        snapshot.update(_pick(obj, "test_clock"))
        settings = obj.get("invoice_settings") or {}
        if isinstance(settings, dict) and settings.get("default_payment_method"):
            snapshot["invoice_settings"] = {
                "default_payment_method": settings["default_payment_method"],
            }
    elif object_type == "payment_method":
        snapshot.update(_pick(obj, "type", "customer"))
        card = obj.get("card") or {}
        if isinstance(card, dict):
            snapshot["card"] = _pick(card, "brand", "last4", "exp_month", "exp_year")
    elif object_type == "subscription":
        snapshot.update(_pick(
            obj, "customer", "current_period_start", "current_period_end", "test_clock",
        ))
        latest = obj.get("latest_invoice")
        snapshot["latest_invoice"] = (
            latest.get("id") if isinstance(latest, dict) else latest
        )
        items = ((obj.get("items") or {}).get("data") or []) if isinstance(obj.get("items"), dict) else []
        snapshot["items"] = [
            {
                "id": item.get("id"),
                "quantity": item.get("quantity"),
                "price": _price_summary(item.get("price") or {}),
            }
            for item in items if isinstance(item, dict)
        ]
    elif object_type == "invoice":
        snapshot.update(_pick(
            obj, "customer", "subscription", "currency", "amount_due", "amount_paid",
            "total", "subtotal", "status", "billing_reason", "period_start",
            "period_end", "test_clock", "number",
        ))
        parent = obj.get("parent") or {}
        if isinstance(parent, dict) and parent.get("subscription_details"):
            snapshot["parent_subscription_details"] = _pick(
                parent["subscription_details"], "subscription",
            )
    elif object_type == "invoice_line":
        snapshot.update(_pick(obj, "invoice", "amount", "currency", "quantity", "period", "description"))
        snapshot["price"] = _price_summary(obj.get("price") or {})
    elif object_type == "price":
        snapshot.update(_price_summary(obj))
        snapshot["type"] = obj.get("type")
    elif object_type == "product":
        snapshot.update(_pick(obj, "name", "active"))
    elif object_type == "account":
        snapshot.update(_pick(obj, "charges_enabled", "payouts_enabled"))
    return snapshot


class StripeBillingGateway(ABC):
    """Async Stripe surface required by the Task 004 driver. Dicts in/out."""

    @abstractmethod
    async def retrieve_account(self) -> dict[str, Any]: ...

    @abstractmethod
    async def create_test_clock(self, *, name: str, metadata: dict | None = None,
                                idempotency_key: str | None = None,
                                frozen_time: int | None = None) -> dict[str, Any]: ...

    @abstractmethod
    async def retrieve_test_clock(self, clock_id: str) -> dict[str, Any]: ...

    @abstractmethod
    async def list_test_clocks(self, *, name: str | None = None) -> list[dict[str, Any]]: ...

    @abstractmethod
    async def advance_test_clock(self, clock_id: str, *, frozen_time: int,
                                 idempotency_key: str | None = None) -> dict[str, Any]: ...

    @abstractmethod
    async def create_customer(self, *, test_clock_id: str, email: str,
                              metadata: dict | None = None,
                              idempotency_key: str | None = None,
                              default_payment_method_id: str | None = None) -> dict[str, Any]: ...

    @abstractmethod
    async def retrieve_customer(self, customer_id: str) -> dict[str, Any]: ...

    @abstractmethod
    async def list_customers(self, *, email: str | None = None,
                             metadata: dict[str, str] | None = None) -> list[dict[str, Any]]: ...

    @abstractmethod
    async def create_payment_method(self, *, card_number: str = "pm_card_visa",
                                    exp_month: int = 12, exp_year: int = 2034,
                                    cvc: str = "123", metadata: dict | None = None,
                                    idempotency_key: str | None = None) -> dict[str, Any]: ...

    @abstractmethod
    async def retrieve_payment_method(self, payment_method_id: str) -> dict[str, Any]: ...

    @abstractmethod
    async def attach_payment_method(self, payment_method_id: str, customer_id: str, *,
                                    idempotency_key: str | None = None) -> dict[str, Any]: ...

    @abstractmethod
    async def set_default_payment_method(self, customer_id: str, payment_method_id: str, *,
                                         idempotency_key: str | None = None) -> dict[str, Any]: ...

    @abstractmethod
    async def create_subscription(self, *, customer_id: str, price_id: str,
                                  metadata: dict | None = None,
                                  idempotency_key: str | None = None) -> dict[str, Any]: ...

    @abstractmethod
    async def retrieve_subscription(self, subscription_id: str) -> dict[str, Any]: ...

    @abstractmethod
    async def list_subscriptions(self, *, customer_id: str) -> list[dict[str, Any]]: ...

    @abstractmethod
    async def retrieve_invoice(self, invoice_id: str) -> dict[str, Any]: ...

    @abstractmethod
    async def list_invoices(self, *, customer_id: str,
                            subscription_id: str | None = None) -> list[dict[str, Any]]: ...

    @abstractmethod
    async def list_invoice_lines(self, invoice_id: str) -> list[dict[str, Any]]: ...

    @abstractmethod
    async def retrieve_price(self, price_id: str) -> dict[str, Any]: ...

    @abstractmethod
    async def find_price_by_lookup_key(self, lookup_key: str) -> dict[str, Any] | None: ...

    @abstractmethod
    async def create_product(self, *, name: str, metadata: dict | None = None,
                             idempotency_key: str | None = None) -> dict[str, Any]: ...

    @abstractmethod
    async def create_price(self, *, product_id: str, unit_amount_minor: int,
                           currency: str, interval: str, lookup_key: str,
                           metadata: dict | None = None,
                           idempotency_key: str | None = None) -> dict[str, Any]: ...


def _plain(obj: Any) -> Any:
    if hasattr(obj, "to_dict"):
        return obj.to_dict()
    if isinstance(obj, dict):
        return {key: _plain(value) for key, value in obj.items()}
    if isinstance(obj, list):
        return [_plain(value) for value in obj]
    return obj


class StripeSdkGateway(StripeBillingGateway):
    """Concrete gateway on the official stripe SDK (lazy import).

    Uses the SDK's native async resource methods. Pagination is followed
    with bounded page counts.
    """

    MAX_PAGES = 20

    def __init__(self, api_key: str, *, api_version: str | None = None):
        self.key_class = validate_test_secret_key(api_key)  # raises before any use
        import stripe  # lazy: local/mock flows must not require the package

        self._stripe = stripe
        stripe.api_key = api_key
        stripe.api_version = resolve_stripe_api_version(api_version)
        self.api_version = stripe.api_version

    # -- plumbing ------------------------------------------------------------
    _STRIPE_ERROR_CLASS_NAMES = {
        "AuthenticationError": "auth",
        "InvalidRequestError": "invalid_request",
        "APIConnectionError": "connection",
        "APIError": "api",
        "PermissionError": "permission",
        "RateLimitError": "rate_limit",
        "IdempotencyError": "idempotency",
        "CardError": "card",
        "StripeError": "stripe",
    }

    @staticmethod
    def _is_secret_shaped(value: str) -> bool:
        """Return True for values that look like Stripe secrets/keys.

        Used only to redact diagnostic text; never logged as the raw value.
        """
        if not isinstance(value, str):
            return False
        low = value.lower()
        if low.startswith("sk_test_") or low.startswith("sk_live_"):
            return True
        if low.startswith("rk_test_") or low.startswith("rk_live_"):
            return True
        if low.startswith("pk_test_") or low.startswith("pk_live_"):
            return True
        if low.startswith("whsec_"):
            return True
        return False

    _SECRET_TOKEN_RE = re.compile(r"(sk_test_|rk_test_|sk_live_|rk_live_|whsec_)\S*")

    @staticmethod
    def _redact_if_secret(value: str) -> str:
        """Redact secret-shaped tokens anywhere in diagnostic text.

        Keeps the recognizable prefix (``sk_test_``/``whsec_``/…) and
        replaces the credential tail with ``…(redacted)``. Publishable
        ``pk_…`` keys are not secrets and are left alone. Kept as a static
        method so the diagnostic path can still redact even when called
        with a sentinel instance that has no bound helpers.
        """
        if not isinstance(value, str):
            return value
        return StripeSdkGateway._SECRET_TOKEN_RE.sub(r"\1…(redacted)", value)


    def classify_stripe_error(
        self, exc: Exception,
    ) -> dict[str, Any]:
        """Extract safe diagnostic fields from a raised ``stripe`` exception.

        Duck-typed on the attributes the SDK exposes (``http_status``,
        ``request_id``, ``code``, ``decline_code``, ``error``, ``user_message``,
        ``param``, ``doc_url``) so real SDK errors and test doubles classify
        identically. Supports dict or object-based nested error attributes.
        """
        code: str | None = None
        decline_code: str | None = None
        error_type: str | None = None
        error_param: str | None = None
        error_message: str | None = None
        doc_url: str | None = None
        http_status: int | None = None
        request_id: str | None = None
        payment_intent_id: str | None = None
        charge_id: str | None = None
        stripe_exc_class: str = type(exc).__name__

        stripe_attrs = ("http_status", "request_id", "user_message", "code", "decline_code", "error", "param", "doc_url")
        if not any(hasattr(exc, attr) for attr in stripe_attrs):
            return {
                "stripe_exception_class": stripe_exc_class,
                "stripe_error_type": error_type,
                "stripe_error_code": code,
                "stripe_decline_code": decline_code,
                "stripe_error_param": error_param,
                "stripe_http_status": http_status,
                "stripe_request_id": request_id,
                "stripe_error_message": error_message,
                "stripe_doc_url": doc_url,
            }

        http_status = getattr(exc, "http_status", None)
        request_id = getattr(exc, "request_id", None)
        if request_id is None:
            headers = getattr(exc, "headers", None) or {}
            if isinstance(headers, dict):
                request_id = headers.get("request-id")
        error_message = getattr(exc, "user_message", None)
        if error_message is None:
            error_message = getattr(exc, "message", None) or str(exc)
        if error_message is not None:
            error_message = StripeSdkGateway._redact_if_secret(str(error_message))

        code = getattr(exc, "code", None)
        decline_code = getattr(exc, "decline_code", None)
        doc_url = getattr(exc, "doc_url", None)
        err_obj = getattr(exc, "error", None)

        def _get_nested(obj: Any, name: str) -> Any:
            if isinstance(obj, dict):
                return obj.get(name)
            return getattr(obj, name, None)

        if err_obj is not None:
            c = _get_nested(err_obj, "code")
            if c:
                code = c
            dc = _get_nested(err_obj, "decline_code")
            if dc:
                decline_code = dc
            du = _get_nested(err_obj, "doc_url")
            if du:
                doc_url = du
            pi = _get_nested(err_obj, "payment_intent")
            if isinstance(pi, dict):
                payment_intent_id = pi.get("id")
            elif isinstance(pi, str):
                payment_intent_id = pi
            elif pi is not None:
                payment_intent_id = getattr(pi, "id", str(pi))
            ch = _get_nested(err_obj, "charge")
            if isinstance(ch, dict):
                charge_id = ch.get("id")
            elif isinstance(ch, str):
                charge_id = ch
            elif ch is not None:
                charge_id = getattr(ch, "id", str(ch))

        error_type = exc.__class__.__name__
        error_param = getattr(exc, "param", None)

        return {
            "stripe_exception_class": stripe_exc_class,
            "stripe_error_type": error_type,
            "stripe_error_code": code,
            "stripe_decline_code": decline_code,
            "stripe_error_param": error_param,
            "stripe_http_status": http_status,
            "stripe_request_id": request_id,
            "stripe_error_message": error_message,
            "stripe_doc_url": doc_url,
            "stripe_payment_intent_id": payment_intent_id,
            "stripe_charge_id": charge_id,
        }



    def _map_error(self, exc: Exception, *, mutation: bool) -> StripeGatewayError:
        stripe = self._stripe
        errors = getattr(stripe, "error", None) or getattr(stripe, "_error", None)
        ambiguous_types = tuple(
            cls for cls in (
                getattr(errors, "APIConnectionError", None) if errors else None,
                getattr(errors, "APIError", None) if errors else None,
            ) if cls is not None
        )
        if ambiguous_types and isinstance(exc, ambiguous_types):
            mapped: StripeGatewayError = (
                StripeAmbiguousOutcome(
                    f"Stripe mutation outcome is ambiguous ({type(exc).__name__})"
                )
                if mutation
                else StripeApiFailure(f"Stripe read failed ({type(exc).__name__})")
            )
        elif errors is not None and isinstance(
            exc, getattr(errors, "AuthenticationError", type(None)) or ()
        ):
            mapped = StripeApiFailure("Stripe authentication failed (check sandbox key/permissions)")
        else:
            mapped = StripeApiFailure(f"Stripe API failure ({type(exc).__name__})")
        # Preserve safe classified diagnostics (redacted) for preflight/reporting.
        try:
            mapped.stripe_diagnostics = self.classify_stripe_error(exc)  # type: ignore[attr-defined]
        except Exception:
            pass
        return mapped

    async def _call(self, coro, *, mutation: bool) -> dict[str, Any]:
        try:
            result = await coro
        except Exception as exc:
            raise self._map_error(exc, mutation=mutation) from exc
        return require_test_mode(_plain(result))

    async def _list_all(self, list_coro_fn, **params) -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = []
        starting_after = None
        for _ in range(self.MAX_PAGES):
            page_params = {**params, "limit": 100}
            if starting_after:
                page_params["starting_after"] = starting_after
            try:
                page = await list_coro_fn(**page_params)
            except Exception as exc:
                raise self._map_error(exc, mutation=False) from exc
            data = list(getattr(page, "data", []) or [])
            for item in data:
                items.append(require_test_mode(_plain(item)))
            if not getattr(page, "has_more", False) or not data:
                break
            starting_after = data[-1].id
        return items

    def _opts(self, idempotency_key: str | None) -> dict[str, Any]:
        return {"idempotency_key": idempotency_key} if idempotency_key else {}


    # -- account / preflight ---------------------------------------------------
    async def retrieve_account(self) -> dict[str, Any]:
        return await self._call(
            self._stripe.Account.retrieve_async(), mutation=False,
        )

    # -- test clocks -------------------------------------------------------------
    async def create_test_clock(self, *, name, metadata=None, idempotency_key=None,
                                frozen_time=None):
        # Official endpoint: POST /v1/test_helpers/test_clocks
        # NOTE (live-verified): the Test Clock create endpoint rejects a
        # `metadata` parameter (400 parameter_unknown) and requires
        # `frozen_time`. The deterministic clock `name` (embedding the run
        # UUID) is the adoption identity; `metadata` is accepted by the
        # gateway interface for fake/other implementations but deliberately
        # not forwarded to Stripe.
        import time as _time

        return await self._call(
            self._stripe.test_helpers.TestClock.create_async(
                name=name,
                frozen_time=int(frozen_time or _time.time()),
                **self._opts(idempotency_key),
            ),
            mutation=True,
        )

    async def retrieve_test_clock(self, clock_id):
        return await self._call(
            self._stripe.test_helpers.TestClock.retrieve_async(clock_id), mutation=False,
        )

    async def list_test_clocks(self, *, name=None):
        items = await self._list_all(
            self._stripe.test_helpers.TestClock.list_async,
        )
        if name is not None:
            items = [c for c in items if c.get("name") == name]
        return items

    async def advance_test_clock(self, clock_id, *, frozen_time, idempotency_key=None):
        # Official endpoint: POST /v1/test_helpers/test_clocks/{id}/advance
        clock = self._stripe.test_helpers.TestClock.retrieve_async(clock_id)
        retrieved = await self._call(clock, mutation=False)
        instance = self._stripe.test_helpers.TestClock.construct_from(
            retrieved, self._stripe.api_key,
        )
        return await self._call(
            instance.advance_async(frozen_time=frozen_time, **self._opts(idempotency_key)),
            mutation=True,
        )

    # -- customers & payment methods ---------------------------------------------
    async def create_customer(self, *, test_clock_id, email, metadata=None,
                              idempotency_key=None, default_payment_method_id=None):
        params: dict[str, Any] = {
            "test_clock": test_clock_id,
            "email": email,
            "metadata": metadata or {},
        }
        if default_payment_method_id:
            params["invoice_settings"] = {
                "default_payment_method": default_payment_method_id,
            }
        return await self._call(
            self._stripe.Customer.create_async(**params, **self._opts(idempotency_key)),
            mutation=True,
        )

    async def retrieve_customer(self, customer_id):
        return await self._call(
            self._stripe.Customer.retrieve_async(customer_id), mutation=False,
        )

    async def list_customers(self, *, email=None, metadata=None):
        params: dict[str, Any] = {}
        if email:
            params["email"] = email
        items = await self._list_all(self._stripe.Customer.list_async, **params)
        if metadata:
            items = [
                c for c in items
                if all((c.get("metadata") or {}).get(k) == v for k, v in metadata.items())
            ]
        return items

    async def create_payment_method(self, *, card_number: str = "pm_card_visa",
                                    exp_month: int = 12, exp_year: int = 2034,
                                    cvc: str = "123", metadata: dict | None = None,
                                    idempotency_key: str | None = None) -> dict[str, Any]:
        """Create or reference a payment method.

        - If ``card_number`` starts with ``pm_``, it is treated as an existing
          Stripe PaymentMethod fixture ID (e.g. ``pm_card_visa``). In Stripe's
          API model, existing payment methods are retrieved or attached directly
          rather than re-created via PaymentMethod.create.
        - If ``card_number`` starts with ``tok_``, it uses the legacy token creation form.
        - Otherwise, it creates a card payment method from raw details.
        """
        if card_number.startswith("pm_"):
            return await self.retrieve_payment_method(card_number)

        if card_number.startswith("tok_"):
            create_params: dict[str, Any] = {
                "type": "card",
                "card": {"token": card_number},
                "metadata": metadata or {},
            }
        else:
            create_params = {
                "type": "card",
                "card": {
                    "number": card_number,
                    "exp_month": exp_month,
                    "exp_year": exp_year,
                    "cvc": cvc,
                },
                "metadata": metadata or {},
            }
        return await self._call(
            self._stripe.PaymentMethod.create_async(
                **create_params,
                **self._opts(idempotency_key),
            ),
            mutation=True,
        )

    async def retrieve_payment_method(self, payment_method_id):
        return await self._call(
            self._stripe.PaymentMethod.retrieve_async(payment_method_id), mutation=False,
        )

    async def attach_payment_method(self, payment_method_id, customer_id, *, idempotency_key=None):
        return await self._call(
            self._stripe.PaymentMethod.attach_async(
                payment_method_id, customer=customer_id, **self._opts(idempotency_key),
            ),
            mutation=True,
        )

    async def set_default_payment_method(self, customer_id, payment_method_id, *, idempotency_key=None):
        return await self._call(
            self._stripe.Customer.modify_async(
                customer_id,
                invoice_settings={"default_payment_method": payment_method_id},
                **self._opts(idempotency_key),
            ),
            mutation=True,
        )

    # -- subscriptions & invoices --------------------------------------------------
    async def create_subscription(self, *, customer_id, price_id, metadata=None, idempotency_key=None):
        return await self._call(
            self._stripe.Subscription.create_async(
                customer=customer_id,
                items=[{"price": price_id}],
                collection_method="charge_automatically",
                payment_behavior="allow_incomplete",
                metadata=metadata or {},
                **self._opts(idempotency_key),
            ),
            mutation=True,
        )

    async def retrieve_subscription(self, subscription_id):
        return await self._call(
            self._stripe.Subscription.retrieve_async(subscription_id), mutation=False,
        )

    async def list_subscriptions(self, *, customer_id):
        return await self._list_all(
            self._stripe.Subscription.list_async, customer=customer_id,
        )

    async def retrieve_invoice(self, invoice_id):
        return await self._call(
            self._stripe.Invoice.retrieve_async(invoice_id), mutation=False,
        )

    async def list_invoices(self, *, customer_id, subscription_id=None):
        params: dict[str, Any] = {"customer": customer_id}
        if subscription_id:
            params["subscription"] = subscription_id
        return await self._list_all(self._stripe.Invoice.list_async, **params)

    async def list_invoice_lines(self, invoice_id):
        return await self._list_all(self._stripe.Invoice.list_lines_async, invoice_id)

    # -- prices/products (fixtures) -------------------------------------------------
    async def retrieve_price(self, price_id):
        return await self._call(
            self._stripe.Price.retrieve_async(price_id), mutation=False,
        )

    async def find_price_by_lookup_key(self, lookup_key):
        items = await self._list_all(
            self._stripe.Price.list_async, lookup_keys=[lookup_key],
        )
        return items[0] if items else None

    async def create_product(self, *, name, metadata=None, idempotency_key=None):
        return await self._call(
            self._stripe.Product.create_async(
                name=name, metadata=metadata or {}, **self._opts(idempotency_key),
            ),
            mutation=True,
        )

    async def create_price(self, *, product_id, unit_amount_minor, currency, interval,
                           lookup_key, metadata=None, idempotency_key=None):
        return await self._call(
            self._stripe.Price.create_async(
                product=product_id,
                unit_amount=unit_amount_minor,
                currency=currency,
                recurring={"interval": interval, "interval_count": 1},
                lookup_key=lookup_key,
                metadata=metadata or {},
                **self._opts(idempotency_key),
            ),
            mutation=True,
        )
