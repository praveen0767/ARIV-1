"""Unit tests for durable billing runs (no database required)."""
import json
from pathlib import Path
from uuid import uuid4

import pytest
from pydantic import ValidationError

from app.api.billing_runs import RunCreateRequest
from app.domain.billing_reliability.models import BillingContractVersion, TestRun
from app.domain.billing_reliability.schemas import (
    Action,
    ContractDefinition,
    ExecutionStatus,
)
from app.services.billing_reliability.billing_worker import (
    LocalTestStepExecutor,
    StepContext,
    content_hash_for,
)
from app.services.billing_reliability.run_orchestrator import (
    InvalidStateTransition,
    transition_run,
)
from app.services.billing_reliability.scenario_compiler import compile_scenario


FIXTURES = Path(__file__).parent / "fixtures" / "billing_reliability"


def load(name):
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


def make_plan():
    contract = ContractDefinition.model_validate(load("pro_monthly.json"))
    scenario_data = load("pro_monthly_renewal.json")
    from app.domain.billing_reliability.schemas import ScenarioDefinition

    return compile_scenario(ScenarioDefinition.model_validate(scenario_data), contract)


def make_ctx(action: Action, expected=None, plan=None) -> StepContext:
    plan = plan or make_plan()
    return StepContext(
        tenant_id=plan.tenant_id,
        run_id=uuid4(),
        step_id=uuid4(),
        step_order=1,
        action=action,
        operation_identity=f"billing-run:test:step:1:{action.value}",
        attempt_number=1,
        plan_sha256=plan.sha256(),
        compiled_plan=plan,
        expected=expected,
    )


def make_run(status=ExecutionStatus.QUEUED) -> TestRun:
    return TestRun(execution_status=status)


# --- state transitions -------------------------------------------------------


def test_valid_forward_transitions():
    run = make_run()
    transition_run(run, ExecutionStatus.PROVISIONING)
    transition_run(run, ExecutionStatus.ADVANCING_CLOCK)
    transition_run(run, ExecutionStatus.AWAITING_STRIPE)
    transition_run(run, ExecutionStatus.COLLECTING_EVIDENCE)
    transition_run(run, ExecutionStatus.VALIDATING)
    transition_run(run, ExecutionStatus.COMPLETED)
    assert run.execution_status == ExecutionStatus.COMPLETED
    assert run.finished_at is not None


def test_same_status_transition_is_noop_for_resume():
    run = make_run(ExecutionStatus.VALIDATING)
    transition_run(run, ExecutionStatus.VALIDATING)
    assert run.execution_status == ExecutionStatus.VALIDATING


@pytest.mark.parametrize(("start", "target"), [
    (ExecutionStatus.QUEUED, ExecutionStatus.COMPLETED),
    (ExecutionStatus.QUEUED, ExecutionStatus.VALIDATING),
    (ExecutionStatus.VALIDATING, ExecutionStatus.QUEUED),
    (ExecutionStatus.VALIDATING, ExecutionStatus.PROVISIONING),
    (ExecutionStatus.COMPLETED, ExecutionStatus.QUEUED),
    (ExecutionStatus.COMPLETED, ExecutionStatus.INFRA_ERROR),
    (ExecutionStatus.INFRA_ERROR, ExecutionStatus.COMPLETED),
    (ExecutionStatus.TIMED_OUT, ExecutionStatus.PROVISIONING),
    (ExecutionStatus.CANCELLED, ExecutionStatus.QUEUED),
])
def test_invalid_transitions_rejected(start, target):
    run = make_run(start)
    with pytest.raises(InvalidStateTransition):
        transition_run(run, target)
    assert run.execution_status == start


# --- local executor ----------------------------------------------------------


@pytest.mark.asyncio
async def test_local_executor_passes_assertions_by_default():
    plan = make_plan()
    executor = LocalTestStepExecutor()
    for planned in plan.steps:
        outcome = await executor.execute(
            make_ctx(planned.action, expected=planned.expected, plan=plan)
        )
        assert outcome.status.value == "SUCCEEDED"
        if planned.expected is not None:
            assert outcome.assertion_passed is True
            assert outcome.observation == planned.expected


@pytest.mark.asyncio
async def test_local_executor_amount_mismatch_is_defect_not_infra_failure():
    plan = make_plan()
    amount_step = next(s for s in plan.steps if s.action == Action.AMOUNT)
    executor = LocalTestStepExecutor(observed_overrides={Action.AMOUNT: 2900})
    outcome = await executor.execute(
        make_ctx(Action.AMOUNT, expected=amount_step.expected, plan=plan)
    )
    assert outcome.status.value == "SUCCEEDED"
    assert outcome.assertion_passed is False
    assert outcome.observation == 2900
    assert outcome.error_classification is None


@pytest.mark.asyncio
async def test_local_executor_failure_is_infrastructure_not_defect():
    executor = LocalTestStepExecutor(fail_on={Action.AMOUNT})
    outcome = await executor.execute(make_ctx(Action.AMOUNT, expected=4900))
    assert outcome.status.value == "FAILED"
    assert outcome.error_classification.value == "EXECUTOR_ERROR"
    assert outcome.assertion_passed is None


@pytest.mark.asyncio
async def test_local_executor_unknown_preserves_ambiguous_outcome():
    executor = LocalTestStepExecutor(unknown_on={Action.ADVANCE})
    outcome = await executor.execute(make_ctx(Action.ADVANCE))
    assert outcome.status.value == "UNKNOWN"
    assert outcome.error_classification.value == "UNKNOWN_OPERATION"


@pytest.mark.asyncio
async def test_local_executor_timeout_classification():
    executor = LocalTestStepExecutor(timeout_on={Action.ADVANCE})
    outcome = await executor.execute(make_ctx(Action.ADVANCE))
    assert outcome.status.value == "FAILED"
    assert outcome.error_classification.value == "TIMEOUT"


# --- approval cannot be client-supplied --------------------------------------


@pytest.mark.parametrize("extra", [
    {"approval": "approved"},
    {"terms": {"unit_amount_minor": 1}},
    {"unit_amount_minor": 1},
    {"expected_amount": 2900},
    {"compiled_plan": {}},
    {"tenant_id": "00000000-0000-4000-8000-000000000001"},
])
def test_run_creation_request_rejects_server_controlled_fields(extra):
    payload = {"scenario_id": "pro_monthly_renewal", "scenario_version": 1, **extra}
    with pytest.raises(ValidationError):
        RunCreateRequest.model_validate(payload)


def test_from_definition_server_approval_overrides_client_claim():
    definition = ContractDefinition.model_validate(load("pro_monthly.json"))
    assert definition.approval.value == "approved"  # client-claimed in fixture
    draft_row = BillingContractVersion.from_definition(definition, approved=False)
    assert draft_row.approval == "draft"
    approved_row = BillingContractVersion.from_definition(definition, approved=True)
    assert approved_row.approval == "approved"


# --- evidence hashing ----------------------------------------------------------


def test_content_hash_is_canonical_and_stable():
    snapshot = {"b": 1, "a": {"d": [1, 2], "c": "x"}}
    reordered = {"a": {"c": "x", "d": [1, 2]}, "b": 1}
    assert content_hash_for(snapshot) == content_hash_for(reordered)
    assert len(content_hash_for(snapshot)) == 64
    assert content_hash_for(snapshot) != content_hash_for({**snapshot, "b": 2})
