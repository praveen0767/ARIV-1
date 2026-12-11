"""Stripe sandbox executor for billing-reliability runs (Task 004).

Executes the eight compiled renewal steps against a real Stripe sandbox
account through :class:`StripeBillingGateway`, using each step's persisted
``operation_identity`` as the source of Stripe idempotency and metadata
identity. Business expectations always come from the compiled plan /
approved contract — never reconstructed from Stripe responses.

Durability contract (with Task 003 worker checkpoints):
- The worker commits the RUNNING attempt before ``execute`` is called.
- After every successful Stripe POST the executor immediately persists the
  returned external ID via ``ctx.record_external_resource``.
- Before creating anything, the executor first checks previously recorded
  resources, then searches Stripe by deterministic name/email/metadata and
  adopts a single unambiguous match. Ambiguous POST outcomes (timeout /
  connection loss / 5xx / lost response) return UNKNOWN and are never
  blindly replayed; see ``stripe_reconciliation`` for operator resolution.
"""
from __future__ import annotations

import asyncio
import logging
import time
from typing import Any, Awaitable, Callable
from uuid import UUID

from app.domain.billing_reliability.schemas import (
    Action,
    AttemptStatus,
    FailureClassification,
)
from app.services.billing_reliability.billing_worker import (
    EvidenceSpec,
    ExternalResourceRecord,
    StepContext,
    StepOutcome,
)
from app.services.billing_reliability.demo_merchant import DemoMerchantApp
from app.services.billing_reliability.stripe_fixtures import ensure_price
from app.services.billing_reliability.stripe_gateway import (
    PINNED_STRIPE_API_VERSION,
    StripeAmbiguousOutcome,
    StripeApiFailure,
    StripeBillingGateway,
    StripeGatewayError,
    StripeLiveModeError,
    StripeSdkGateway,
    require_test_mode,
    resolve_stripe_api_version,
    stripe_snapshot,
)

logger = logging.getLogger("ariv.services.stripe_executor")


class _AmbiguousReconciliation(Exception):
    """Search found zero-or-multiple matches where exactly one was required
    to safely adopt an existing resource (mapped to UNKNOWN outcome)."""


class _IncompleteEvidence(Exception):
    """Required Stripe evidence does not exist yet (infra failure, never DEFECT)."""


def _run_metadata(ctx: StepContext) -> dict[str, str]:
    return {
        "ariv_run_id": str(ctx.run_id),
        "ariv_operation_identity": ctx.operation_identity,
        "ariv_plan_sha256": ctx.plan_sha256,
    }


def _matches_run(obj: dict[str, Any], run_id: UUID) -> bool:
    return (obj.get("metadata") or {}).get("ariv_run_id") == str(run_id)


def _clock_matches_run(obj: dict[str, Any], run_id: UUID) -> bool:
    """Test Clocks cannot carry metadata via the live API (verified 400
    parameter_unknown), so adoption keys on the deterministic clock name
    (already unique per run). A clock whose metadata names a *different*
    run never matches; absent run metadata (live clocks) matches by name."""
    metadata = obj.get("metadata") or {}
    owner = metadata.get("ariv_run_id")
    return owner is None or owner == str(run_id)


def _prior(ctx: StepContext, resource_type: str) -> ExternalResourceRecord | None:
    found = [r for r in ctx.prior_external_resources if r.resource_type == resource_type]
    return found[-1] if found else None


async def _record(ctx: StepContext, resource_type: str, external_id: str,
                  metadata: dict[str, Any] | None = None) -> None:
    if ctx.record_external_resource is not None:
        await ctx.record_external_resource(resource_type, external_id, metadata or {})


def _clock_name(run_id: UUID) -> str:
    return f"ariv-billing-run-{run_id}"


def _customer_email(run_id: UUID) -> str:
    return f"ariv-billing-{run_id}@example.test"


async def resolve_test_clock(gateway: StripeBillingGateway, ctx: StepContext) -> dict[str, Any]:
    """Adopt the run's clock by prior record or unique name, else create it."""
    prior = _prior(ctx, "test_clock")
    if prior is not None:
        clock = require_test_mode(await gateway.retrieve_test_clock(prior.external_id))
        return clock
    matches = [
        c for c in await gateway.list_test_clocks(name=_clock_name(ctx.run_id))
        if _clock_matches_run(c, ctx.run_id)
    ]
    if len(matches) > 1:
        raise _AmbiguousReconciliation(
            f"found {len(matches)} test clocks for run {ctx.run_id}"
        )
    if len(matches) == 1:
        await _record(ctx, "test_clock", matches[0]["id"], {"adopted": True})
        return require_test_mode(matches[0])
    created = require_test_mode(await gateway.create_test_clock(
        name=_clock_name(ctx.run_id),
        metadata=_run_metadata(ctx),
        idempotency_key=f"{ctx.operation_identity}:test_clock",
    ))
    await _record(ctx, "test_clock", created["id"], {"adopted": False})
    return created


async def resolve_customer(
    gateway: StripeBillingGateway, ctx: StepContext, clock_id: str,
) -> dict[str, Any]:
    prior = _prior(ctx, "customer")
    if prior is not None:
        return require_test_mode(await gateway.retrieve_customer(prior.external_id))
    email = _customer_email(ctx.run_id)
    matches = [
        c for c in await gateway.list_customers(email=email)
        if _matches_run(c, ctx.run_id)
    ]
    if len(matches) > 1:
        raise _AmbiguousReconciliation(
            f"found {len(matches)} customers for run {ctx.run_id}"
        )
    if len(matches) == 1:
        customer = require_test_mode(matches[0])
        if customer.get("test_clock") != clock_id:
            raise _AmbiguousReconciliation("adopted customer is attached to a different clock")
        await _record(ctx, "customer", customer["id"], {"adopted": True})
        return customer
    created = require_test_mode(await gateway.create_customer(
        test_clock_id=clock_id,
        email=email,
        metadata=_run_metadata(ctx),
        idempotency_key=f"{ctx.operation_identity}:customer",
    ))
    await _record(ctx, "customer", created["id"], {"adopted": False})
    return created


async def resolve_payment_method(
    gateway: StripeBillingGateway, ctx: StepContext, customer: dict[str, Any],
) -> dict[str, Any]:
    prior = _prior(ctx, "payment_method")
    if prior is not None:
        pm = require_test_mode(await gateway.retrieve_payment_method(prior.external_id))
    else:
        pm = require_test_mode(await gateway.create_payment_method(
            metadata=_run_metadata(ctx),
            idempotency_key=f"{ctx.operation_identity}:payment_method",
        ))
        await _record(ctx, "payment_method", pm["id"], {"adopted": False})
    customer_id = customer["id"]
    default_pm = (customer.get("invoice_settings") or {}).get("default_payment_method")
    if default_pm != pm["id"]:
        if pm.get("customer") != customer_id:
            pm = await gateway.attach_payment_method(
                pm["id"], customer_id,
                idempotency_key=f"{ctx.operation_identity}:attach_payment_method",
            )
        await gateway.set_default_payment_method(
            customer_id, pm["id"],
            idempotency_key=f"{ctx.operation_identity}:set_default_payment_method",
        )
    return pm


CreateSubscriptionFn = Callable[[], Awaitable[dict[str, Any]]]


async def resolve_subscription(
    gateway: StripeBillingGateway, ctx: StepContext, customer_id: str, *,
    create_fn: CreateSubscriptionFn | None,
) -> dict[str, Any]:
    prior = _prior(ctx, "subscription")
    if prior is not None:
        return require_test_mode(await gateway.retrieve_subscription(prior.external_id))
    matches = [
        s for s in await gateway.list_subscriptions(customer_id=customer_id)
        if _matches_run(s, ctx.run_id)
    ]
    if len(matches) > 1:
        raise _AmbiguousReconciliation(
            f"found {len(matches)} subscriptions for run {ctx.run_id}"
        )
    if len(matches) == 1:
        await _record(ctx, "subscription", matches[0]["id"], {"adopted": True})
        return require_test_mode(matches[0])
    if create_fn is None:
        raise _IncompleteEvidence("subscription not found for run")
    created = require_test_mode(await create_fn())
    await _record(ctx, "subscription", created["id"], {"adopted": False})
    return created


async def resolve_renewal_invoice(
    gateway: StripeBillingGateway, *, customer_id: str, subscription_id: str,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Strict renewal invoice resolution: strictly requires billing_reason == 'subscription_cycle'.

    Supports both legacy top-level subscription field and parent.subscription_details.subscription.
    Never falls back to subscription_create or arbitrary invoices.
    """
    invoices = await gateway.list_invoices(
        customer_id=customer_id, subscription_id=subscription_id,
    )
    candidates = []
    for i in invoices:
        if i.get("billing_reason") != "subscription_cycle":
            continue
        cust_ref = i.get("customer")
        if isinstance(cust_ref, dict):
            cust_ref = cust_ref.get("id")
        if cust_ref and cust_ref != customer_id:
            continue

        sub_ref = i.get("subscription")
        if isinstance(sub_ref, dict):
            sub_ref = sub_ref.get("id")
        if not sub_ref:
            parent = i.get("parent") or {}
            if isinstance(parent, dict):
                details = parent.get("subscription_details") or {}
                if isinstance(details, dict):
                    sub_ref = details.get("subscription")
                    if isinstance(sub_ref, dict):
                        sub_ref = sub_ref.get("id")
        if sub_ref == subscription_id:
            candidates.append(i)

    if not candidates:
        raise _IncompleteEvidence(
            f"no subscription_cycle renewal invoice found for subscription {subscription_id} "
            f"(available invoices: {[(i.get('id'), i.get('billing_reason'), i.get('status')) for i in invoices]})"
        )
    candidates.sort(key=lambda i: (i.get("created") or 0, i.get("id") or ""), reverse=True)
    invoice = require_test_mode(await gateway.retrieve_invoice(candidates[0]["id"]))
    if invoice.get("billing_reason") != "subscription_cycle":
        raise _IncompleteEvidence("selected invoice is not a subscription_cycle renewal")
    lines = [require_test_mode(line) for line in await gateway.list_invoice_lines(invoice["id"])]
    return invoice, lines


class StripeTestStepExecutor:
    """Real sandbox executor implementing the Task 003 step interface."""

    def __init__(
        self,
        gateway: StripeBillingGateway,
        *,
        merchant_app: DemoMerchantApp | None = None,
        merchant_price_amount_minor: int = 4900,
        poll_interval_seconds: float = 1.0,
        poll_max_interval_seconds: float = 30.0,
        advance_timeout_seconds: float = 120.0,
    ):
        self.gateway = gateway
        self.merchant_app = merchant_app
        self.merchant_price_amount_minor = merchant_price_amount_minor
        self.poll_interval_seconds = poll_interval_seconds
        self.poll_max_interval_seconds = poll_max_interval_seconds
        self.advance_timeout_seconds = advance_timeout_seconds
        self._merchant_by_plan: dict[str, DemoMerchantApp] = {}

    # -- helpers ---------------------------------------------------------------
    def _api_version(self) -> str:
        return getattr(self.gateway, "api_version", None) or PINNED_STRIPE_API_VERSION

    def _spec(self, object_type: str, obj: dict[str, Any]) -> EvidenceSpec:
        require_test_mode(obj)
        return EvidenceSpec(
            source_system="stripe",
            object_type=str(obj.get("object") or object_type),
            external_id=obj.get("id"),
            snapshot=stripe_snapshot(object_type, obj),
            api_version=self._api_version(),
        )

    def _failed(self, classification: FailureClassification, message: str) -> StepOutcome:
        return StepOutcome(
            status=AttemptStatus.FAILED,
            error_classification=classification,
            error_message=message,
            source_system="stripe",
        )

    def _unknown(self, ctx: StepContext, message: str) -> StepOutcome:
        return StepOutcome(
            status=AttemptStatus.UNKNOWN,
            observation={"ambiguous_outcome": True, "step": ctx.action.value},
            error_classification=FailureClassification.UNKNOWN_OPERATION,
            error_message=message,
            source_system="stripe",
        )

    async def _merchant_for(self, ctx: StepContext) -> DemoMerchantApp:
        if self.merchant_app is not None:
            return self.merchant_app
        plan_key = ctx.compiled_plan.terms.plan_key
        if plan_key not in self._merchant_by_plan:
            amount = self.merchant_price_amount_minor
            lookup = {
                4900: "ariv_test_pro_monthly_usd_4900",
                2900: "ariv_test_pro_monthly_usd_2900",
            }.get(amount, f"ariv_test_{plan_key}_usd_{amount}")
            fixture = await ensure_price(
                self.gateway,
                lookup_key=lookup,
                product_name=f"ARIV Test — {plan_key}",
                amount_minor=amount,
                currency=ctx.compiled_plan.terms.currency,
            )
            self._merchant_by_plan[plan_key] = DemoMerchantApp(
                self.gateway, price_mapping={plan_key: fixture.price_id},
            )
        return self._merchant_by_plan[plan_key]

    async def _subscription_for(self, ctx: StepContext, customer: dict[str, Any], *,
                                create: bool) -> dict[str, Any]:
        async def _create() -> dict[str, Any]:
            merchant = await self._merchant_for(ctx)
            return await merchant.create_subscription(
                customer_id=customer["id"],
                plan_key=ctx.compiled_plan.terms.plan_key,
                idempotency_key=f"{ctx.operation_identity}:subscription",
                metadata=_run_metadata(ctx),
            )

        return await resolve_subscription(
            self.gateway, ctx, customer["id"],
            create_fn=_create if create else None,
        )

    async def _clock_and_customer(self, ctx: StepContext):
        clock = await resolve_test_clock(self.gateway, ctx)
        customer = await resolve_customer(self.gateway, ctx, clock["id"])
        return clock, customer

    async def _invoice_context(self, ctx: StepContext):
        clock, customer = await self._clock_and_customer(ctx)
        subscription = await self._subscription_for(ctx, customer, create=False)
        invoice, lines = await resolve_renewal_invoice(
            self.gateway, customer_id=customer["id"],
            subscription_id=subscription["id"],
        )
        return clock, customer, subscription, invoice, lines

    # -- main entry ------------------------------------------------------------
    async def execute(self, ctx: StepContext) -> StepOutcome:
        try:
            handler = {
                Action.SIGNUP: self._signup,
                Action.ADVANCE: self._advance,
                Action.OBSERVE: self._observe,
                Action.COLLECT: self._collect,
                Action.AMOUNT: self._assert_amount,
                Action.CURRENCY: self._assert_currency,
                Action.PAYMENT: self._assert_payment,
                Action.ENTITLEMENT: self._assert_entitlement,
            }[ctx.action]
            return await handler(ctx)
        except StripeAmbiguousOutcome as exc:
            return self._unknown(ctx, str(exc))
        except _AmbiguousReconciliation as exc:
            return self._unknown(ctx, str(exc))
        except StripeLiveModeError as exc:
            return self._failed(FailureClassification.EXECUTOR_ERROR, str(exc))
        except _IncompleteEvidence as exc:
            return self._failed(FailureClassification.EXECUTOR_ERROR, str(exc))
        except StripeApiFailure as exc:
            return self._failed(FailureClassification.EXECUTOR_ERROR, str(exc))
        except StripeGatewayError as exc:
            return self._failed(FailureClassification.EXECUTOR_ERROR, str(exc))

    # -- steps -------------------------------------------------------------------
    async def _signup(self, ctx: StepContext) -> StepOutcome:
        clock, customer = await self._clock_and_customer(ctx)
        payment_method = await resolve_payment_method(self.gateway, ctx, customer)
        customer = require_test_mode(await self.gateway.retrieve_customer(customer["id"]))
        subscription = await self._subscription_for(ctx, customer, create=True)
        return StepOutcome(
            status=AttemptStatus.SUCCEEDED,
            observation={
                "test_clock_id": clock["id"],
                "customer_id": customer["id"],
                "payment_method_id": payment_method["id"],
                "subscription_id": subscription["id"],
                "subscription_status": subscription.get("status"),
            },
            source_system="stripe",
            evidence_objects=(
                self._spec("test_clock", clock),
                self._spec("customer", customer),
                self._spec("payment_method", payment_method),
                self._spec("subscription", subscription),
            ),
        )

    async def _advance(self, ctx: StepContext) -> StepOutcome:
        clock, customer = await self._clock_and_customer(ctx)
        subscription = await self._subscription_for(ctx, customer, create=False)
        target = subscription.get("current_period_end")
        if not isinstance(target, int):
            target = int(clock.get("frozen_time") or 0) + 32 * 86400
        if clock.get("status") == "ready" and int(clock.get("frozen_time") or 0) >= target:
            return StepOutcome(
                status=AttemptStatus.SUCCEEDED,
                observation={"already_advanced": True, "frozen_time": clock.get("frozen_time")},
                source_system="stripe",
                evidence_objects=(self._spec("test_clock", clock),),
            )

        # Stage 1: Advance clock to subscription current_period_end (triggers draft renewal invoice generation)
        await self.gateway.advance_test_clock(
            clock["id"],
            frozen_time=target,
            idempotency_key=f"{ctx.operation_identity}:advance:{target}",
        )
        deadline = time.monotonic() + self.advance_timeout_seconds
        interval = self.poll_interval_seconds
        while True:
            current = require_test_mode(await self.gateway.retrieve_test_clock(clock["id"]))
            status = current.get("status")
            if status == "internal_failure":
                return self._failed(
                    FailureClassification.EXECUTOR_ERROR,
                    "Stripe test clock reported internal_failure during advance",
                )
            if status == "ready":
                if int(current.get("frozen_time") or 0) < target:
                    return self._failed(
                        FailureClassification.EXECUTOR_ERROR,
                        "test clock ready but frozen_time did not reach advance target",
                    )
                break
            if time.monotonic() >= deadline:
                return self._failed(
                    FailureClassification.TIMEOUT,
                    "timed out waiting for Stripe test clock to become ready",
                )
            await asyncio.sleep(interval)
            interval = min(interval * 1.5, self.poll_max_interval_seconds)

        # Stage 2: Per Stripe advanced test-clock documentation, draft renewal invoices
        # remain in draft for 1 hour before finalisation/payment collection. Advance clock +3600s.
        finalization_target = target + 3600
        await self.gateway.advance_test_clock(
            clock["id"],
            frozen_time=finalization_target,
            idempotency_key=f"{ctx.operation_identity}:advance_finalization:{finalization_target}",
        )
        deadline = time.monotonic() + self.advance_timeout_seconds
        interval = self.poll_interval_seconds
        while True:
            current = require_test_mode(await self.gateway.retrieve_test_clock(clock["id"]))
            status = current.get("status")
            if status == "internal_failure":
                return self._failed(
                    FailureClassification.EXECUTOR_ERROR,
                    "Stripe test clock reported internal_failure during finalization advance",
                )
            if status == "ready":
                if int(current.get("frozen_time") or 0) < finalization_target:
                    return self._failed(
                        FailureClassification.EXECUTOR_ERROR,
                        "test clock ready but frozen_time did not reach finalization target",
                    )
                return StepOutcome(
                    status=AttemptStatus.SUCCEEDED,
                    observation={
                        "test_clock_id": current["id"],
                        "frozen_time": current.get("frozen_time"),
                        "advance_target": finalization_target,
                    },
                    source_system="stripe",
                    evidence_objects=(self._spec("test_clock", current),),
                )
            if time.monotonic() >= deadline:
                return self._failed(
                    FailureClassification.TIMEOUT,
                    "timed out waiting for Stripe test clock finalization ready state",
                )
            await asyncio.sleep(interval)
            interval = min(interval * 1.5, self.poll_max_interval_seconds)

    async def _observe(self, ctx: StepContext) -> StepOutcome:
        _, customer = await self._clock_and_customer(ctx)
        subscription = await self._subscription_for(ctx, customer, create=False)
        observed = subscription.get("status")
        return StepOutcome(
            status=AttemptStatus.SUCCEEDED,
            observation=observed,
            assertion_passed=None if ctx.expected is None else observed == ctx.expected,
            source_system="stripe",
            evidence_objects=(self._spec("subscription", subscription),),
        )

    async def _collect(self, ctx: StepContext) -> StepOutcome:
        clock, customer, subscription, invoice, lines = await self._invoice_context(ctx)
        if customer.get("test_clock") != clock["id"]:
            raise _IncompleteEvidence("customer is not attached to the run test clock")
        specs = [self._spec("invoice", invoice)]
        specs.extend(self._spec("invoice_line", line) for line in lines)
        return StepOutcome(
            status=AttemptStatus.SUCCEEDED,
            observation={
                "invoice_id": invoice["id"],
                "customer_id": customer["id"],
                "subscription_id": subscription["id"],
                "test_clock_id": clock["id"],
                "status": invoice.get("status"),
                "currency": invoice.get("currency"),
                "total": invoice.get("total"),
                "amount_paid": invoice.get("amount_paid"),
                "line_ids": [line.get("id") for line in lines],
            },
            source_system="stripe",
            evidence_objects=tuple(specs),
        )

    async def _assert_amount(self, ctx: StepContext) -> StepOutcome:
        _, _, _, invoice, _ = await self._invoice_context(ctx)
        observed = invoice.get("total")
        if not isinstance(observed, int):
            raise _IncompleteEvidence("renewal invoice has no integer total")
        return StepOutcome(
            status=AttemptStatus.SUCCEEDED,
            observation=observed,
            assertion_passed=observed == ctx.expected,
            source_system="stripe",
            evidence_objects=(self._spec("invoice", invoice),),
        )

    async def _assert_currency(self, ctx: StepContext) -> StepOutcome:
        _, _, _, invoice, _ = await self._invoice_context(ctx)
        observed = invoice.get("currency")
        return StepOutcome(
            status=AttemptStatus.SUCCEEDED,
            observation=observed,
            assertion_passed=observed == ctx.expected,
            source_system="stripe",
            evidence_objects=(self._spec("invoice", invoice),),
        )

    async def _assert_payment(self, ctx: StepContext) -> StepOutcome:
        _, _, _, invoice, _ = await self._invoice_context(ctx)
        observed = invoice.get("status")
        return StepOutcome(
            status=AttemptStatus.SUCCEEDED,
            observation=observed,
            assertion_passed=observed == ctx.expected,
            source_system="stripe",
            evidence_objects=(self._spec("invoice", invoice),),
        )

    async def _assert_entitlement(self, ctx: StepContext) -> StepOutcome:
        _, customer = await self._clock_and_customer(ctx)
        subscription = await self._subscription_for(ctx, customer, create=False)
        observed = (
            "granted" if subscription.get("status") == "active"
            else f"subscription_{subscription.get('status')}"
        )
        return StepOutcome(
            status=AttemptStatus.SUCCEEDED,
            observation=observed,
            assertion_passed=observed == ctx.expected,
            source_system="stripe",
            evidence_objects=(self._spec("subscription", subscription),),
        )


def build_stripe_executor(
    settings_obj: Any,
    *,
    merchant_app: DemoMerchantApp | None = None,
    merchant_price_amount_minor: int = 4900,
    poll_interval_seconds: float = 1.0,
    advance_timeout_seconds: float = 120.0,
) -> StripeTestStepExecutor:
    """Build a Stripe executor from application settings (fail-closed)."""
    api_version = resolve_stripe_api_version(
        getattr(settings_obj, "STRIPE_API_VERSION", None),
    )
    gateway = StripeSdkGateway(
        getattr(settings_obj, "STRIPE_SECRET_KEY", "") or "",
        api_version=api_version,
    )
    return StripeTestStepExecutor(
        gateway,
        merchant_app=merchant_app,
        merchant_price_amount_minor=merchant_price_amount_minor,
        poll_interval_seconds=poll_interval_seconds,
        advance_timeout_seconds=advance_timeout_seconds,
    )


# Friendly alias.
build_executor_from_settings = build_stripe_executor
