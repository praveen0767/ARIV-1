"""The closed input language for one fixed-price monthly renewal."""
from enum import Enum
from typing import Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.domain.money import CURRENCY_PRECISION


Key = Annotated[str, Field(pattern=r"^[a-z][a-z0-9_]{0,63}$")]
PositiveInteger = Annotated[int, Field(strict=True, gt=0)]
Version = Annotated[int, Field(strict=True, gt=0, le=2147483647)]


class Definition(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, revalidate_instances="always")


class Approval(str, Enum):
    DRAFT = "draft"
    APPROVED = "approved"


class CommercialTerms(Definition):
    plan_key: Key
    currency: str
    unit_amount_minor: PositiveInteger
    quantity: PositiveInteger
    interval: Literal["month"]
    interval_count: PositiveInteger
    trial: Literal["none"]
    subscription_state: Literal["active"]
    payment_state: Literal["paid"]
    entitlement_state: Literal["granted"]

    @field_validator("currency")
    @classmethod
    def require_supported_currency(cls, value: str) -> str:
        if value not in CURRENCY_PRECISION:
            raise ValueError("unsupported currency; use a supported uppercase ISO code")
        return value

    @field_validator("interval_count")
    @classmethod
    def require_monthly(cls, value: int) -> int:
        if value != 1:
            raise ValueError("only one-month billing intervals are supported")
        return value


class ContractRef(Definition):
    contract_id: Key
    version: Version


class ContractDefinition(ContractRef):
    tenant_id: UUID
    approval: Approval
    terms: CommercialTerms


class Action(str, Enum):
    SIGNUP = "merchant_subscription_signup"
    ADVANCE = "advance_clock_to_next_renewal"
    OBSERVE = "observe_subscription"
    COLLECT = "collect_invoice_evidence"
    AMOUNT = "assert_invoice_amount"
    CURRENCY = "assert_invoice_currency"
    PAYMENT = "assert_payment_status"
    ENTITLEMENT = "assert_entitlement_status"


RENEWAL_STEPS = (
    Action.SIGNUP, Action.ADVANCE, Action.OBSERVE, Action.COLLECT,
    Action.AMOUNT, Action.CURRENCY, Action.PAYMENT, Action.ENTITLEMENT,
)


class ScenarioDefinition(Definition):
    tenant_id: UUID
    scenario_id: Key
    version: Version
    contract: ContractRef
    steps: tuple[Action, ...]

    @field_validator("steps")
    @classmethod
    def require_renewal_sequence(cls, value: tuple[Action, ...]) -> tuple[Action, ...]:
        if value != RENEWAL_STEPS:
            raise ValueError("monthly renewal requires all eight steps in the specified order")
        return value
