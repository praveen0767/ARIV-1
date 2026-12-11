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


# ---------------------------------------------------------------------------
# Durable billing-run status dimensions (Task 003)
#
# Execution status, verdict, and billing status are three independent
# dimensions and are never combined into a single status. A completed run can
# carry verdict DEFECT and still be eligible for billing later.
# ---------------------------------------------------------------------------


class ExecutionStatus(str, Enum):
    """Lifecycle of a billing run's execution, independent of verdict/billing."""

    QUEUED = "QUEUED"
    PROVISIONING = "PROVISIONING"
    DRIVING_APP = "DRIVING_APP"
    ADVANCING_CLOCK = "ADVANCING_CLOCK"
    AWAITING_STRIPE = "AWAITING_STRIPE"
    COLLECTING_EVIDENCE = "COLLECTING_EVIDENCE"
    VALIDATING = "VALIDATING"
    COMPLETED = "COMPLETED"
    INFRA_ERROR = "INFRA_ERROR"
    TIMED_OUT = "TIMED_OUT"
    CANCELLED = "CANCELLED"


class Verdict(str, Enum):
    """Evaluative outcome of a run. Independent of execution and billing status."""

    NOT_EVALUATED = "NOT_EVALUATED"
    PASS = "PASS"
    DEFECT = "DEFECT"
    INCONCLUSIVE = "INCONCLUSIVE"


class BillingStatus(str, Enum):
    """Billing-eligibility/reporting dimension. Task 003 only sets ELIGIBLE;
    it does not implement any actual meter reporting (later phase)."""

    NOT_ELIGIBLE = "NOT_ELIGIBLE"
    ELIGIBLE = "ELIGIBLE"
    LEDGERED = "LEDGERED"
    REPORT_PENDING = "REPORT_PENDING"
    REPORTED = "REPORTED"
    RECONCILED = "RECONCILED"
    BILLING_EXCEPTION = "BILLING_EXCEPTION"


class StepExecutionStatus(str, Enum):
    """Execution state of one ordered run step."""

    PENDING = "PENDING"
    RUNNING = "RUNNING"
    SUCCEEDED = "SUCCEEDED"
    FAILED = "FAILED"
    UNKNOWN = "UNKNOWN"
    CANCELLED = "CANCELLED"


class AttemptStatus(str, Enum):
    """Outcome of one execution attempt of a run step."""

    RUNNING = "RUNNING"
    SUCCEEDED = "SUCCEEDED"
    FAILED = "FAILED"
    UNKNOWN = "UNKNOWN"
    CANCELLED = "CANCELLED"


class OutboxStatus(str, Enum):
    """Lifecycle of a durable run command in the billing run outbox."""

    PENDING = "PENDING"
    CLAIMED = "CLAIMED"
    COMPLETED = "COMPLETED"
    FAILED = "FAILED"
    UNKNOWN = "UNKNOWN"
    DEAD_LETTERED = "DEAD_LETTERED"


class FailureClassification(str, Enum):
    """Why an execution did not complete normally. Never used for verdicts:
    a DEFECT verdict is an evaluation outcome, not a failure classification."""

    INFRASTRUCTURE_ERROR = "INFRASTRUCTURE_ERROR"
    EXECUTOR_ERROR = "EXECUTOR_ERROR"
    TIMEOUT = "TIMEOUT"
    UNKNOWN_OPERATION = "UNKNOWN_OPERATION"
    WORKER_INTERRUPTED = "WORKER_INTERRUPTED"
    ATTEMPTS_EXHAUSTED = "ATTEMPTS_EXHAUSTED"


# Friendly aliases matching the "run" terminology of the task specification.
RunExecutionStatus = ExecutionStatus
RunVerdict = Verdict
RunBillingStatus = BillingStatus
