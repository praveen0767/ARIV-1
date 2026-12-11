import hashlib
import json
from pathlib import Path
from uuid import uuid4

import pytest
from pydantic import ValidationError

from app.domain.billing_reliability.schemas import Action, ContractDefinition, ScenarioDefinition
from app.services.billing_reliability.contract_engine import expected_renewal_amount
from app.services.billing_reliability.scenario_compiler import compile_scenario


FIXTURES = Path(__file__).parent / "fixtures" / "billing_reliability"


def load(name):
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


@pytest.fixture
def contract():
    return ContractDefinition.model_validate(load("pro_monthly.json"))


@pytest.fixture
def scenario():
    return ScenarioDefinition.model_validate(load("pro_monthly_renewal.json"))


def test_contract_version_is_frozen(contract):
    assert expected_renewal_amount(contract) == 4900
    with pytest.raises(ValidationError):
        contract.version = 2
    with pytest.raises(ValidationError):
        contract.terms.unit_amount_minor = 2900


@pytest.mark.parametrize(("field", "bad"), [
    ("currency", "ZZZ"), ("currency", "usd"), ("unit_amount_minor", 0),
    ("unit_amount_minor", -1), ("unit_amount_minor", 49.0), ("unit_amount_minor", True),
    ("quantity", 0), ("quantity", "1"), ("interval", "week"), ("interval_count", 2),
    ("interval_count", True), ("trial", "7_days"), ("tax", 100), ("discount", 1),
    ("credit", 1), ("proration", "complex"),
])
def test_reject_unsupported_terms(field, bad):
    data = load("pro_monthly.json")
    data["terms"][field] = bad
    with pytest.raises(ValidationError):
        ContractDefinition.model_validate(data)


def test_exact_integer_arithmetic():
    data = load("pro_monthly.json")
    data["terms"].update(currency="JPY", unit_amount_minor=9007199254740993, quantity=3)
    assert expected_renewal_amount(ContractDefinition.model_validate(data)) == 27021597764222979


def test_golden_plan_and_canonical_hash(scenario, contract):
    plan = compile_scenario(scenario, contract)
    golden = load("expected_plan.json")
    canonical = json.dumps(golden, sort_keys=True, separators=(",", ":")).encode("utf-8")
    assert plan.model_dump(mode="json", exclude_none=True) == golden
    assert plan.canonical_bytes() == canonical
    assert plan.sha256() == hashlib.sha256(canonical).hexdigest()

    reordered = dict(reversed(list(load("pro_monthly.json").items())))
    assert compile_scenario(scenario, ContractDefinition(**reordered)).canonical_bytes() == canonical


def test_observation_is_independent(scenario, contract):
    observation = load("observed_29_usd.json")
    assert observation == {"amount_minor": 2900, "currency": "USD"}
    plan = compile_scenario(scenario, contract)
    amount = next(s.expected for s in plan.steps if s.action == Action.AMOUNT)
    assert contract.terms.unit_amount_minor == amount == 4900
    data = load("pro_monthly_renewal.json")
    data["observation"] = observation
    with pytest.raises(ValidationError):
        ScenarioDefinition(**data)


@pytest.mark.parametrize("steps", [
    [], ["execute_shell"], [{"action": "merchant_subscription_signup", "url": "untrusted"}],
    list(reversed([a.value for a in Action])), [a.value for a in Action][1:],
    [a.value for a in Action] + ["collect_invoice_evidence"],
])
def test_reject_invalid_steps(steps):
    data = load("pro_monthly_renewal.json")
    data["steps"] = steps
    with pytest.raises(ValidationError):
        ScenarioDefinition(**data)


@pytest.mark.parametrize("ref", [None, {}, {"contract_id": "pro_monthly"},
                                 {"contract_id": "../bad", "version": 1},
                                 {"contract_id": "pro_monthly", "version": 0}])
def test_reject_missing_or_malformed_reference(ref):
    data = load("pro_monthly_renewal.json")
    if ref is None:
        del data["contract"]
    else:
        data["contract"] = ref
    with pytest.raises(ValidationError):
        ScenarioDefinition(**data)


@pytest.mark.parametrize("change", [
    {"version": 2}, {"contract_id": "other_plan"}, {"tenant_id": str(uuid4())}, {"approval": "draft"},
])
def test_require_exact_approved_contract(scenario, change):
    data = load("pro_monthly.json")
    data.update(change)
    with pytest.raises(ValueError):
        compile_scenario(scenario, ContractDefinition(**data))
