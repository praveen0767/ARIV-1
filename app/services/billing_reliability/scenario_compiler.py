"""Compile a validated renewal sequence without performing its actions."""
import hashlib
import json
from typing import Literal
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from app.domain.billing_reliability.models import BillingScenarioVersion
from app.domain.billing_reliability.schemas import (
    Action, CommercialTerms, ContractDefinition, ContractRef, Definition, Key,
    ScenarioDefinition, Version,
)
from .contract_engine import expected_renewal_amount, resolve_contract


class PlannedStep(Definition):
    action: Action
    expected: int | str | None = None


class CompiledPlan(Definition):
    format_version: Literal[1] = 1
    tenant_id: UUID
    scenario_id: Key
    scenario_version: Version
    contract: ContractRef
    terms: CommercialTerms
    steps: tuple[PlannedStep, ...]

    def canonical_bytes(self) -> bytes:
        data = self.model_dump(mode="json", exclude_none=True)
        return json.dumps(data, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")

    def sha256(self) -> str:
        return hashlib.sha256(self.canonical_bytes()).hexdigest()


def compile_scenario(scenario: ScenarioDefinition, contract: ContractDefinition) -> CompiledPlan:
    scenario = ScenarioDefinition.model_validate(scenario)
    contract = ContractDefinition.model_validate(contract)
    if (scenario.tenant_id != contract.tenant_id
            or scenario.contract.contract_id != contract.contract_id
            or scenario.contract.version != contract.version):
        raise ValueError("contract reference or tenant does not match the supplied version")

    expectations = {
        Action.OBSERVE: contract.terms.subscription_state,
        Action.AMOUNT: expected_renewal_amount(contract),
        Action.CURRENCY: contract.terms.currency,
        Action.PAYMENT: contract.terms.payment_state,
        Action.ENTITLEMENT: contract.terms.entitlement_state,
    }
    return CompiledPlan(
        tenant_id=scenario.tenant_id, scenario_id=scenario.scenario_id,
        scenario_version=scenario.version, contract=scenario.contract, terms=contract.terms,
        steps=tuple(PlannedStep(action=step, expected=expectations.get(step)) for step in scenario.steps),
    )


async def compile_stored_scenario(
    session: AsyncSession, tenant_id: UUID, scenario_id: str, version: int
) -> CompiledPlan:
    row = await session.get(BillingScenarioVersion, (tenant_id, scenario_id, version))
    if row is None:
        raise LookupError("scenario version does not exist for this tenant")
    scenario = row.definition()
    contract = await resolve_contract(session, tenant_id, scenario.contract)
    return compile_scenario(scenario, contract)
