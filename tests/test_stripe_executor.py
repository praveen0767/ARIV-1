"""Mocked Stripe driver tests (Task 004). Default suite never calls Stripe."""
import json
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest

from app.domain.billing_reliability.schemas import (
    Action,
    ContractDefinition,
    ScenarioDefinition,
)
from app.services.billing_reliability.billing_worker import (
    ExternalResourceRecord,
    LocalTestStepExecutor,
    StepContext,
    _redact,
    executor_from_settings,
)
from app.services.billing_reliability.demo_merchant import DemoMerchantApp
from app.services.billing_reliability.scenario_compiler import compile_scenario
from app.services.billing_reliability.stripe_executor import StripeTestStepExecutor
from app.services.billing_reliability.stripe_fixtures import (
    StripeFixtureError,
    ensure_price,
    ensure_pro_monthly_prices,
)
from app.services.billing_reliability.stripe_gateway import (
    StripeApiFailure,
    StripeLiveModeError,
    StripeValidationError,
    validate_test_secret_key,
)
from app.services.billing_reliability.stripe_preflight import run_preflight
from fake_stripe import FakeCrash, FakeStripeGateway


FIXTURES = Path(__file__).parent / "fixtures" / "billing_reliability"


def make_plan():
    contract = ContractDefinition.model_validate(
        json.loads((FIXTURES / "pro_monthly.json").read_text()))
    scenario = ScenarioDefinition.model_validate(
        json.loads((FIXTURES / "pro_monthly_renewal.json").read_text()))
    return compile_scenario(scenario, contract)


class StepRunner:
    """Simulates the worker's prior-resource carrying between steps."""

    def __init__(self, plan, run_id=None):
        self.plan = plan
        self.run_id = run_id or uuid4()
        self.records: list[ExternalResourceRecord] = []

    async def _record(self, resource_type, external_id, metadata=None):
        self.records = [
            r for r in self.records
            if not (r.resource_type == resource_type and r.external_id == external_id)
        ]
        self.records.append(ExternalResourceRecord(
            resource_type=resource_type, external_id=external_id,
            metadata=dict(metadata or {}),
        ))

    def ctx_for(self, planned, *, prior=None, record=True) -> StepContext:
        return StepContext(
            tenant_id=self.plan.tenant_id,
            run_id=self.run_id,
            step_id=uuid4(),
            step_order=1,
            action=planned.action,
            operation_identity=f"billing-run:{self.run_id}:step:1:{planned.action.value}",
            attempt_number=1,
            plan_sha256=self.plan.sha256(),
            compiled_plan=self.plan,
            expected=planned.expected,
            prior_external_resources=tuple(
                self.records if prior is None else prior),
            record_external_resource=self._record if record else None,
        )

    async def run_all(self, executor):
        outcomes = {}
        for planned in self.plan.steps:
            outcome = await executor.execute(self.ctx_for(planned))
            outcomes[planned.action] = outcome
            if outcome.status.value != "SUCCEEDED":
                break
        return outcomes


async def make_executor(amount=4900, **kwargs):
    gateway = FakeStripeGateway()
    prices = await ensure_pro_monthly_prices(gateway)
    merchant = DemoMerchantApp(
        gateway, price_mapping={"pro_monthly": prices[amount].price_id})
    executor = StripeTestStepExecutor(
        gateway, merchant_app=merchant,
        poll_interval_seconds=0.01, advance_timeout_seconds=5.0, **kwargs)
    return gateway, merchant, executor


# --- key & config safety -------------------------------------------------------


def test_key_validation_accepts_only_test_keys():
    assert validate_test_secret_key("sk_test_4eC39HqLyjWDarjtT1zdp7dc") == "sk_test"
    assert validate_test_secret_key("rk_test_4eC39HqLyjWDarjtT1zdp7dc") == "rk_test"
    with pytest.raises(StripeLiveModeError):
        validate_test_secret_key("sk_live_4eC39HqLyjWDarjtT1zdp7dc")
    with pytest.raises(StripeLiveModeError):
        validate_test_secret_key("rk_live_whatever123456")
    with pytest.raises(StripeValidationError):
        validate_test_secret_key("pk_test_4eC39HqLyjWDarjtT1zdp7dc")
    with pytest.raises(StripeValidationError):
        validate_test_secret_key("")
    with pytest.raises(StripeValidationError):
        validate_test_secret_key("not-a-key")


def test_executor_factory_fail_closed():
    local = executor_from_settings(SimpleNamespace(BILLING_RELIABILITY_EXECUTOR="local"))
    assert isinstance(local, LocalTestStepExecutor)
    with pytest.raises(StripeLiveModeError):
        executor_from_settings(SimpleNamespace(
            BILLING_RELIABILITY_EXECUTOR="stripe",
            STRIPE_SECRET_KEY="sk_live_whatever123456",
            STRIPE_API_VERSION="2026-11-18.endive",
        ))
    with pytest.raises(StripeValidationError):
        executor_from_settings(SimpleNamespace(
            BILLING_RELIABILITY_EXECUTOR="stripe",
            STRIPE_SECRET_KEY="",
            STRIPE_API_VERSION="2026-11-18.endive",
        ))
    with pytest.raises(ValueError):
        executor_from_settings(SimpleNamespace(BILLING_RELIABILITY_EXECUTOR="bogus"))


@pytest.mark.asyncio
async def test_preflight_reports_only_safe_fields():
    report = await run_preflight(None, api_version="2026-11-18.endive", key_class=None)
    assert report["test_key_configured"] is False
    assert report["connectivity"] == "skipped_no_key"
    assert "sk_" not in json.dumps(report)

    gateway = FakeStripeGateway()
    report = await run_preflight(
        gateway, api_version="2026-11-18.endive", key_class="sk_test")
    assert report["test_key_configured"] is True
    assert report["connectivity"] == "ok"
    assert report["test_clock_api_available"] is True
    assert report["permissions"]["create"] == "unknown"  # not probed by default

    probe = await run_preflight(
        gateway, api_version="2026-11-18.endive", key_class="sk_test", probe=True)
    assert probe["permissions"] == {"create": "ok", "retrieve": "ok", "advance": "ok"}


# --- fixtures --------------------------------------------------------------------


@pytest.mark.asyncio
async def test_price_fixtures_idempotent_and_verified():
    gateway = FakeStripeGateway()
    first = await ensure_pro_monthly_prices(gateway)
    second = await ensure_pro_monthly_prices(gateway)
    assert first[4900].price_id == second[4900].price_id
    assert first[2900].amount_minor == 2900
    assert gateway.created["price"] == 2
    assert gateway.created["product"] == 2

    gateway.prices[first[4900].price_id]["unit_amount"] = 1234
    with pytest.raises(StripeFixtureError):
        await ensure_price(
            gateway, lookup_key=first[4900].lookup_key,
            product_name="x", amount_minor=4900)


# --- full step flows ---------------------------------------------------------------


@pytest.mark.asyncio
async def test_signup_creates_clock_customer_via_merchant():
    gateway, merchant, executor = await make_executor()
    runner = StepRunner(make_plan())
    outcome = await executor.execute(runner.ctx_for(runner.plan.steps[0]))
    assert outcome.status.value == "SUCCEEDED"
    assert len(merchant.create_subscription_calls) == 1
    clock = next(iter(gateway.clocks.values()))
    customer = next(iter(gateway.customers.values()))
    assert customer["test_clock"] == clock["id"]
    assert customer["invoice_settings"]["default_payment_method"]
    subscription = next(iter(gateway.subscriptions.values()))
    assert subscription["customer"] == customer["id"]
    assert {s.object_type for s in outcome.evidence_objects} == {
        "test_clock", "customer", "payment_method", "subscription"}
    assert all(s.source_system == "stripe" for s in outcome.evidence_objects)
    assert all(s.api_version == "2026-11-18.endive" for s in outcome.evidence_objects)


@pytest.mark.asyncio
async def test_correct_mapping_passes_all_steps():
    gateway, merchant, executor = await make_executor(amount=4900)
    runner = StepRunner(make_plan())
    outcomes = await runner.run_all(executor)
    assert len(outcomes) == 8
    assert outcomes[Action.AMOUNT].observation == 4900
    assert outcomes[Action.AMOUNT].assertion_passed is True
    assert outcomes[Action.CURRENCY].assertion_passed is True
    assert outcomes[Action.PAYMENT].observation == "paid"
    assert outcomes[Action.ENTITLEMENT].assertion_passed is True
    assert outcomes[Action.OBSERVE].assertion_passed is True


@pytest.mark.asyncio
async def test_stale_mapping_amount_defect_others_pass():
    gateway, merchant, executor = await make_executor(amount=2900)
    runner = StepRunner(make_plan())
    outcomes = await runner.run_all(executor)
    assert len(outcomes) == 8
    assert outcomes[Action.AMOUNT].status.value == "SUCCEEDED"
    assert outcomes[Action.AMOUNT].observation == 2900
    assert outcomes[Action.AMOUNT].assertion_passed is False
    assert outcomes[Action.PAYMENT].assertion_passed is True
    assert outcomes[Action.ENTITLEMENT].assertion_passed is True


@pytest.mark.asyncio
async def test_advance_polls_until_ready():
    gateway, merchant, executor = await make_executor()
    gateway.clock_ready_after_retrieves = 3
    runner = StepRunner(make_plan())
    signup = await executor.execute(runner.ctx_for(runner.plan.steps[0]))
    assert signup.status.value == "SUCCEEDED"
    before = gateway.calls.count("retrieve_test_clock")
    advance = await executor.execute(runner.ctx_for(runner.plan.steps[1]))
    assert advance.status.value == "SUCCEEDED"
    assert advance.observation["frozen_time"] > advance.observation["advance_target"] - 1
    assert gateway.calls.count("retrieve_test_clock") - before >= 3
    assert "advance_test_clock" in gateway.calls


@pytest.mark.asyncio
async def test_clock_internal_failure_is_infra_not_defect():
    gateway, merchant, executor = await make_executor()
    runner = StepRunner(make_plan())
    await executor.execute(runner.ctx_for(runner.plan.steps[0]))
    gateway.clock_internal_failure = True
    outcome = await executor.execute(runner.ctx_for(runner.plan.steps[1]))
    assert outcome.status.value == "FAILED"
    assert outcome.error_classification.value == "EXECUTOR_ERROR"
    assert outcome.assertion_passed is None


@pytest.mark.asyncio
async def test_clock_polling_timeout_is_timeout_not_defect():
    gateway, merchant, executor = await make_executor()
    executor.advance_timeout_seconds = 0.05
    gateway.clock_never_ready = True
    runner = StepRunner(make_plan())
    await executor.execute(runner.ctx_for(runner.plan.steps[0]))
    outcome = await executor.execute(runner.ctx_for(runner.plan.steps[1]))
    assert outcome.status.value == "FAILED"
    assert outcome.error_classification.value == "TIMEOUT"


@pytest.mark.asyncio
async def test_collect_aggregates_all_invoice_lines():
    gateway, merchant, executor = await make_executor()
    runner = StepRunner(make_plan())
    outcomes = {}
    for planned in runner.plan.steps[:3]:  # signup, advance, observe
        outcomes[planned.action] = await executor.execute(runner.ctx_for(planned))
    renewal = [i for i in gateway.invoices.values()
               if i["billing_reason"] == "subscription_cycle"][0]
    gateway.add_extra_lines(renewal["id"], 2)
    collect = await executor.execute(runner.ctx_for(runner.plan.steps[3]))
    assert collect.status.value == "SUCCEEDED"
    assert len(collect.observation["line_ids"]) == 3
    assert len(collect.evidence_objects) == 4  # invoice + 3 lines
    assert collect.observation["test_clock_id"]
    assert collect.observation["total"] == 4900


# --- failure classification ---------------------------------------------------------


@pytest.mark.asyncio
async def test_api_failure_is_infrastructure_failure():
    gateway, merchant, executor = await make_executor()
    gateway.fail_before["create_customer"] = StripeApiFailure("definitive 400")
    runner = StepRunner(make_plan())
    outcome = await executor.execute(runner.ctx_for(runner.plan.steps[0]))
    assert outcome.status.value == "FAILED"
    assert outcome.error_classification.value == "EXECUTOR_ERROR"


@pytest.mark.asyncio
async def test_ambiguous_subscription_creation_then_adopt_on_retry():
    gateway, merchant, executor = await make_executor()
    gateway.ambiguous_after_once.add("create_subscription")
    runner = StepRunner(make_plan())
    first = await executor.execute(runner.ctx_for(runner.plan.steps[0]))
    assert first.status.value == "UNKNOWN"
    assert first.error_classification.value == "UNKNOWN_OPERATION"
    assert gateway.created["subscription"] == 1

    retry = await executor.execute(runner.ctx_for(runner.plan.steps[0]))
    assert retry.status.value == "SUCCEEDED"
    assert gateway.created["subscription"] == 1  # adopted, not duplicated
    assert gateway.created["customer"] == 1
    assert gateway.created["test_clock"] == 1


@pytest.mark.asyncio
async def test_crash_after_clock_accept_adopted_by_name_on_retry():
    gateway, merchant, executor = await make_executor()
    gateway.crash_after_once.add("create_test_clock")
    runner = StepRunner(make_plan())
    with pytest.raises(FakeCrash):
        await executor.execute(runner.ctx_for(runner.plan.steps[0]))
    assert gateway.created["test_clock"] == 1
    assert runner.records == []  # response lost: nothing was recorded

    retry = await executor.execute(runner.ctx_for(runner.plan.steps[0]))
    assert retry.status.value == "SUCCEEDED"
    assert gateway.created["test_clock"] == 1  # adopted by deterministic name


@pytest.mark.asyncio
async def test_multiple_matching_clocks_block_as_unknown():
    gateway, merchant, executor = await make_executor()
    runner = StepRunner(make_plan())
    metadata = {"ariv_run_id": str(runner.run_id)}
    for _ in range(2):
        await gateway.create_test_clock(
            name=f"ariv-billing-run-{runner.run_id}", metadata=metadata)
    outcome = await executor.execute(runner.ctx_for(runner.plan.steps[0]))
    assert outcome.status.value == "UNKNOWN"


@pytest.mark.asyncio
async def test_idempotent_retry_uses_same_operation_identity():
    gateway, merchant, executor = await make_executor()
    gateway.fail_before["create_subscription"] = StripeApiFailure("definitive")
    runner = StepRunner(make_plan())
    first = await executor.execute(runner.ctx_for(runner.plan.steps[0]))
    assert first.status.value == "FAILED"

    gateway.fail_before.pop("create_subscription")
    retry = await executor.execute(runner.ctx_for(runner.plan.steps[0]))
    assert retry.status.value == "SUCCEEDED"
    sub_keys = [key for method, key in zip(gateway.calls, gateway.idempotency_keys)
                if method == "create_subscription"]
    assert len(sub_keys) == 2 and sub_keys[0] == sub_keys[1]
    assert gateway.created["test_clock"] == 1
    assert gateway.created["customer"] == 1


@pytest.mark.asyncio
async def test_live_mode_object_fails_closed():
    gateway, merchant, executor = await make_executor()
    gateway.livemode = True
    runner = StepRunner(make_plan())
    outcome = await executor.execute(runner.ctx_for(runner.plan.steps[0]))
    assert outcome.status.value == "FAILED"
    assert "livemode" in (outcome.error_message or "")


# --- redaction -----------------------------------------------------------------------


@pytest.mark.asyncio
async def test_stripe_evidence_excludes_email_and_card_secrets():
    gateway, merchant, executor = await make_executor()
    runner = StepRunner(make_plan())
    outcome = await executor.execute(runner.ctx_for(runner.plan.steps[0]))
    snapshots = [spec.snapshot for spec in outcome.evidence_objects]
    blob = json.dumps(snapshots)
    assert "example.test" not in blob  # customer email excluded
    pm_snapshot = next(s.snapshot for s in outcome.evidence_objects
                       if s.object_type == "payment_method")
    assert pm_snapshot["card"] == {
        "brand": "visa", "last4": "4242", "exp_month": 12, "exp_year": 2034}
    assert "number" not in json.dumps(pm_snapshot)


def test_worker_redact_strips_secret_keys():
    redacted = _redact({
        "api_key": "sk_test_should_not_persist",
        "nested": {"secret_token": "x", "keep": 1},
        "list": [{"password": "y", "ok": True}],
    })
    blob = json.dumps(redacted)
    assert "sk_test_should_not_persist" not in blob
    assert redacted["nested"] == {"keep": 1}
    assert redacted["list"] == [{"ok": True}]


@pytest.mark.asyncio
async def test_local_executor_never_contacts_stripe():
    plan = make_plan()
    executor = LocalTestStepExecutor()
    runner = StepRunner(plan)
    outcome = await executor.execute(runner.ctx_for(plan.steps[0]))
    assert outcome.source_system == "local_test_executor"
    assert outcome.evidence_objects is None
