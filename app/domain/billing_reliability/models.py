"""Composite identities keep version references inside the owning tenant.

Task 002 contract/scenario versions live at the top of this module. Task 003
durable run models (TestRun, RunStep, RunAttempt, EvidenceObject, RunOutbox)
follow them and are re-exported from ``run_models`` for convenience.
"""
import uuid as _uuid

from sqlalchemy import (
    CheckConstraint, Column, DateTime, Enum as SAEnum, ForeignKey,
    ForeignKeyConstraint, Index, Integer, String, Text, UniqueConstraint, func,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import relationship

from app.domain.base import Base
from .schemas import (
    Approval, AttemptStatus, BillingStatus, ContractDefinition, ExecutionStatus,
    FailureClassification, OutboxStatus, ScenarioDefinition, StepExecutionStatus,
    Verdict,
)

_STEP_TYPE_CHECK = (
    "step_type IN ('merchant_subscription_signup', 'advance_clock_to_next_renewal', "
    "'observe_subscription', 'collect_invoice_evidence', 'assert_invoice_amount', "
    "'assert_invoice_currency', 'assert_payment_status', 'assert_entitlement_status')"
)


class BillingContract(Base):
    __tablename__ = "billing_contract"

    tenant_id = Column(UUID(as_uuid=True), ForeignKey("tenant.id"), primary_key=True)
    contract_id = Column(String(64), primary_key=True)
    created_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())


class BillingContractVersion(Base):
    __tablename__ = "billing_contract_version"
    __table_args__ = (
        ForeignKeyConstraint(["tenant_id", "contract_id"],
                             ["billing_contract.tenant_id", "billing_contract.contract_id"]),
        CheckConstraint("version > 0", name="ck_billing_contract_version_positive"),
        CheckConstraint("approval IN ('approved', 'draft')", name="ck_billing_contract_approval"),
    )

    tenant_id = Column(UUID(as_uuid=True), primary_key=True)
    contract_id = Column(String(64), primary_key=True)
    version = Column(Integer, primary_key=True)
    approval = Column(String(8), nullable=False)
    terms = Column(JSONB, nullable=False)
    created_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())

    @classmethod
    def from_definition(cls, definition: ContractDefinition, *, approved: bool | None = None):
        """Build a version row from a definition.

        Approval hardening (Task 003 review): contract approval is a
        server-controlled decision, not a client-supplied field. When the
        trusted server-side registration path passes ``approved`` explicitly
        (see ``contract_engine.register_contract_version``), that decision
        overrides whatever ``approval`` value the supplied definition carries.
        ``approved=None`` preserves the original Task 002 behaviour for
        trusted internal seeders/tests only; no HTTP client can reach this
        helper, and run creation never accepts an approval field.
        """
        if approved is None:
            approval = definition.approval.value
        else:
            approval = Approval.APPROVED.value if approved else Approval.DRAFT.value
        return cls(
            tenant_id=definition.tenant_id,
            contract_id=definition.contract_id,
            version=definition.version,
            approval=approval,
            terms=definition.terms.model_dump(mode="json"),
        )

    def definition(self) -> ContractDefinition:
        return ContractDefinition.model_validate(self, from_attributes=True)


class BillingScenario(Base):
    __tablename__ = "billing_scenario"

    tenant_id = Column(UUID(as_uuid=True), ForeignKey("tenant.id"), primary_key=True)
    scenario_id = Column(String(64), primary_key=True)
    created_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())


class BillingScenarioVersion(Base):
    __tablename__ = "billing_scenario_version"
    __table_args__ = (
        ForeignKeyConstraint(["tenant_id", "scenario_id"],
                             ["billing_scenario.tenant_id", "billing_scenario.scenario_id"]),
        ForeignKeyConstraint(["tenant_id", "contract_id", "contract_version"],
                             ["billing_contract_version.tenant_id", "billing_contract_version.contract_id",
                              "billing_contract_version.version"]),
        CheckConstraint("version > 0", name="ck_billing_scenario_version_positive"),
        Index("ix_billing_scenario_version_contract", "tenant_id", "contract_id", "contract_version"),
    )

    tenant_id = Column(UUID(as_uuid=True), primary_key=True)
    scenario_id = Column(String(64), primary_key=True)
    version = Column(Integer, primary_key=True)
    contract_id = Column(String(64), nullable=False)
    contract_version = Column(Integer, nullable=False)
    steps = Column(JSONB, nullable=False)
    created_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())

    @classmethod
    def from_definition(cls, definition: ScenarioDefinition):
        return cls(
            tenant_id=definition.tenant_id,
            scenario_id=definition.scenario_id,
            version=definition.version,
            contract_id=definition.contract.contract_id,
            contract_version=definition.contract.version,
            steps=[step.value for step in definition.steps],
        )

    def definition(self) -> ScenarioDefinition:
        return ScenarioDefinition(
            tenant_id=self.tenant_id,
            scenario_id=self.scenario_id,
            version=self.version,
            steps=self.steps,
            contract={"contract_id": self.contract_id, "version": self.contract_version},
        )


# ---------------------------------------------------------------------------
# Task 003 durable billing runs
#
# Identity design: single-column UUID primary keys everywhere. Tenant
# boundaries are enforced with composite foreign keys into
# ``(tenant_id, id)`` unique keys on the parent table, plus explicit
# ``tenant_id`` columns on every tenant-owned row.
# ---------------------------------------------------------------------------


def _enum(enum_cls, type_name):
    return SAEnum(enum_cls, name=type_name, create_type=False)


class TestRun(Base):
    """One persistent, resumable execution of a compiled billing scenario.

    The compiled plan snapshot (``compiled_plan`` + ``compiled_plan_sha256``)
    is immutable after creation; a database trigger enforces this.
    """

    __tablename__ = "billing_run"
    __test__ = False  # not a pytest test class despite the "Test" prefix
    __table_args__ = (
        ForeignKeyConstraint(
            ["tenant_id", "contract_id", "contract_version"],
            ["billing_contract_version.tenant_id", "billing_contract_version.contract_id",
             "billing_contract_version.version"],
            name="fk_billing_run_contract_version",
        ),
        ForeignKeyConstraint(
            ["tenant_id", "scenario_id", "scenario_version"],
            ["billing_scenario_version.tenant_id", "billing_scenario_version.scenario_id",
             "billing_scenario_version.version"],
            name="fk_billing_run_scenario_version",
        ),
        UniqueConstraint("tenant_id", "id", name="uq_billing_run_tenant_id"),
        UniqueConstraint("tenant_id", "creation_id", name="uq_billing_run_tenant_creation"),
        CheckConstraint("length(compiled_plan_sha256) = 64",
                        name="ck_billing_run_plan_sha256_length"),
        Index("ix_billing_run_tenant_status", "tenant_id", "execution_status"),
        Index("ix_billing_run_tenant_created", "tenant_id", "created_at"),
    )

    id = Column(UUID(as_uuid=True), primary_key=True, default=_uuid.uuid4)
    tenant_id = Column(UUID(as_uuid=True), ForeignKey("tenant.id"), nullable=False)
    creation_id = Column(String(128), nullable=False)
    contract_id = Column(String(64), nullable=False)
    contract_version = Column(Integer, nullable=False)
    scenario_id = Column(String(64), nullable=False)
    scenario_version = Column(Integer, nullable=False)
    compiled_plan = Column(JSONB, nullable=False)
    compiled_plan_sha256 = Column(String(64), nullable=False)
    execution_status = Column(_enum(ExecutionStatus, "billing_run_execution_status"),
                              nullable=False, default=ExecutionStatus.QUEUED)
    verdict = Column(_enum(Verdict, "billing_run_verdict"),
                     nullable=False, default=Verdict.NOT_EVALUATED)
    billing_status = Column(_enum(BillingStatus, "billing_run_billing_status"),
                            nullable=False, default=BillingStatus.NOT_ELIGIBLE)
    failure_classification = Column(String(64), nullable=True)
    created_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())
    updated_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())
    started_at = Column(DateTime(timezone=True), nullable=True)
    finished_at = Column(DateTime(timezone=True), nullable=True)

    steps = relationship("RunStep", back_populates="run", cascade="all, delete-orphan",
                         order_by="RunStep.step_order")
    attempts = relationship("RunAttempt", back_populates="run", cascade="all, delete-orphan",
                            order_by="RunAttempt.attempt_number")
    evidence = relationship("EvidenceObject", back_populates="run", cascade="all, delete-orphan")
    outboxes = relationship("RunOutbox", back_populates="run", cascade="all, delete-orphan",
                            order_by="RunOutbox.created_at")

    @property
    def latest_outbox(self):
        return self.outboxes[-1] if self.outboxes else None


class RunStep(Base):
    """One ordered step of a run, with a stable operation identity."""

    __tablename__ = "billing_run_step"
    __table_args__ = (
        ForeignKeyConstraint(
            ["tenant_id", "run_id"],
            ["billing_run.tenant_id", "billing_run.id"],
            name="fk_billing_run_step_run",
        ),
        UniqueConstraint("tenant_id", "run_id", "id", name="uq_billing_run_step_tenant_run_id"),
        UniqueConstraint("run_id", "step_order", name="uq_billing_run_step_run_order"),
        UniqueConstraint("operation_identity", name="uq_billing_run_step_operation_identity"),
        CheckConstraint("step_order > 0", name="ck_billing_run_step_positive_order"),
        CheckConstraint("attempt_count >= 0", name="ck_billing_run_step_attempt_count"),
        CheckConstraint(_STEP_TYPE_CHECK, name="ck_billing_run_step_type"),
        Index("ix_billing_run_step_tenant_run", "tenant_id", "run_id"),
    )

    id = Column(UUID(as_uuid=True), primary_key=True, default=_uuid.uuid4)
    tenant_id = Column(UUID(as_uuid=True), nullable=False)
    run_id = Column(UUID(as_uuid=True), nullable=False)
    step_order = Column(Integer, nullable=False)
    step_type = Column(String(64), nullable=False)
    operation_identity = Column(String(255), nullable=False)
    execution_status = Column(_enum(StepExecutionStatus, "billing_run_step_status"),
                              nullable=False, default=StepExecutionStatus.PENDING)
    attempt_count = Column(Integer, nullable=False, default=0)
    last_error_classification = Column(String(64), nullable=True)
    last_error = Column(Text, nullable=True)
    created_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())
    updated_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())
    started_at = Column(DateTime(timezone=True), nullable=True)
    finished_at = Column(DateTime(timezone=True), nullable=True)

    run = relationship("TestRun", back_populates="steps")
    attempts = relationship("RunAttempt", back_populates="step", cascade="all, delete-orphan",
                            order_by="RunAttempt.attempt_number", overlaps="attempts")
    evidence = relationship("EvidenceObject", back_populates="step", cascade="all, delete-orphan",
                            overlaps="evidence")

    @property
    def evidence_refs(self) -> list[str]:
        """Evidence references for this step, derived from evidence rows."""
        return [str(item.id) for item in self.evidence]


class RunAttempt(Base):
    """One execution attempt of a run step and its recorded outcome."""

    __tablename__ = "billing_run_attempt"
    __table_args__ = (
        ForeignKeyConstraint(
            ["tenant_id", "run_id"],
            ["billing_run.tenant_id", "billing_run.id"],
            name="fk_billing_run_attempt_run",
        ),
        ForeignKeyConstraint(
            ["tenant_id", "run_id", "step_id"],
            ["billing_run_step.tenant_id", "billing_run_step.run_id", "billing_run_step.id"],
            name="fk_billing_run_attempt_step",
        ),
        UniqueConstraint("tenant_id", "id", name="uq_billing_run_attempt_tenant_id"),
        UniqueConstraint("step_id", "attempt_number", name="uq_billing_run_attempt_step_number"),
        CheckConstraint("attempt_number > 0", name="ck_billing_run_attempt_positive_number"),
        Index("ix_billing_run_attempt_tenant_run", "tenant_id", "run_id"),
    )

    id = Column(UUID(as_uuid=True), primary_key=True, default=_uuid.uuid4)
    tenant_id = Column(UUID(as_uuid=True), nullable=False)
    run_id = Column(UUID(as_uuid=True), nullable=False)
    step_id = Column(UUID(as_uuid=True), nullable=False)
    attempt_number = Column(Integer, nullable=False)
    status = Column(_enum(AttemptStatus, "billing_run_attempt_status"), nullable=False)
    worker_id = Column(String(128), nullable=True)
    operation_identity = Column(String(255), nullable=False)
    error_classification = Column(String(64), nullable=True)
    error_message = Column(Text, nullable=True)
    details = Column(JSONB, nullable=True)
    started_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())
    finished_at = Column(DateTime(timezone=True), nullable=True)

    run = relationship("TestRun", back_populates="attempts", overlaps="attempts")
    step = relationship("RunStep", back_populates="attempts", overlaps="attempts,run")
    evidence = relationship("EvidenceObject", back_populates="attempt",
                            overlaps="evidence,run,step")


class EvidenceObject(Base):
    """A run-scoped observation linked to its run, step, and attempt.

    ``content_hash`` is a SHA-256 integrity check over the canonical redacted
    snapshot. A hash alone is not tamper-proof storage; it only detects
    changes to the stored snapshot after the fact.
    """

    __tablename__ = "billing_run_evidence"
    __table_args__ = (
        ForeignKeyConstraint(
            ["tenant_id", "run_id"],
            ["billing_run.tenant_id", "billing_run.id"],
            name="fk_billing_run_evidence_run",
        ),
        ForeignKeyConstraint(
            ["tenant_id", "run_id", "step_id"],
            ["billing_run_step.tenant_id", "billing_run_step.run_id", "billing_run_step.id"],
            name="fk_billing_run_evidence_step",
        ),
        ForeignKeyConstraint(
            ["tenant_id", "attempt_id"],
            ["billing_run_attempt.tenant_id", "billing_run_attempt.id"],
            name="fk_billing_run_evidence_attempt",
        ),
        CheckConstraint("length(content_hash) = 64", name="ck_billing_run_evidence_hash_length"),
        CheckConstraint("snapshot IS NOT NULL OR storage_reference IS NOT NULL",
                        name="ck_billing_run_evidence_has_content"),
        Index("ix_billing_run_evidence_tenant_run", "tenant_id", "run_id"),
        Index("ix_billing_run_evidence_tenant_step", "tenant_id", "step_id"),
    )

    id = Column(UUID(as_uuid=True), primary_key=True, default=_uuid.uuid4)
    tenant_id = Column(UUID(as_uuid=True), nullable=False)
    run_id = Column(UUID(as_uuid=True), nullable=False)
    step_id = Column(UUID(as_uuid=True), nullable=False)
    attempt_id = Column(UUID(as_uuid=True), nullable=True)
    source_system = Column(String(64), nullable=False)
    object_type = Column(String(64), nullable=False)
    external_id = Column(String(255), nullable=True)
    observed_at = Column(DateTime(timezone=True), nullable=False)
    api_version = Column(String(64), nullable=True)
    snapshot = Column(JSONB, nullable=True)
    storage_reference = Column(String(512), nullable=True)
    content_hash = Column(String(64), nullable=False)
    created_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())

    run = relationship("TestRun", back_populates="evidence", overlaps="evidence")
    step = relationship("RunStep", back_populates="evidence", overlaps="evidence,run")
    attempt = relationship("RunAttempt", back_populates="evidence",
                           overlaps="evidence,run,step")


class RunOutbox(Base):
    """A durable command to drive a billing run, claimed under a DB lease."""

    __tablename__ = "billing_run_outbox"
    __table_args__ = (
        ForeignKeyConstraint(
            ["tenant_id", "run_id"],
            ["billing_run.tenant_id", "billing_run.id"],
            name="fk_billing_run_outbox_run",
        ),
        ForeignKeyConstraint(
            ["tenant_id", "run_id", "step_id"],
            ["billing_run_step.tenant_id", "billing_run_step.run_id", "billing_run_step.id"],
            name="fk_billing_run_outbox_step",
        ),
        UniqueConstraint("command_identity", name="uq_billing_run_outbox_command_identity"),
        CheckConstraint("attempt_count >= 0", name="ck_billing_run_outbox_attempt_count"),
        CheckConstraint("max_attempts > 0", name="ck_billing_run_outbox_max_attempts"),
        Index("ix_billing_run_outbox_status_lease", "status", "lease_expires_at"),
        Index("ix_billing_run_outbox_status_retry", "status", "next_retry_at"),
        Index("ix_billing_run_outbox_tenant_run", "tenant_id", "run_id"),
    )

    id = Column(UUID(as_uuid=True), primary_key=True, default=_uuid.uuid4)
    command_identity = Column(String(255), nullable=False)
    tenant_id = Column(UUID(as_uuid=True), nullable=False)
    run_id = Column(UUID(as_uuid=True), nullable=False)
    step_id = Column(UUID(as_uuid=True), nullable=False)
    payload = Column(JSONB, nullable=False)
    status = Column(_enum(OutboxStatus, "billing_run_outbox_status"),
                    nullable=False, default=OutboxStatus.PENDING)
    claimed_by = Column(String(128), nullable=True)
    claimed_at = Column(DateTime(timezone=True), nullable=True)
    lease_expires_at = Column(DateTime(timezone=True), nullable=True)
    attempt_count = Column(Integer, nullable=False, default=0)
    max_attempts = Column(Integer, nullable=False, default=3)
    next_retry_at = Column(DateTime(timezone=True), nullable=True)
    last_error = Column(Text, nullable=True)
    created_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())
    updated_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())

    run = relationship("TestRun", back_populates="outboxes")
    step = relationship("RunStep", overlaps="outboxes,run")


# Re-exported here so callers can ask whether a stored failure classification
# is one of the closed Task 003 values without importing schemas directly.
__all__ = [
    "BillingContract", "BillingContractVersion", "BillingScenario",
    "BillingScenarioVersion", "TestRun", "RunStep", "RunAttempt",
    "EvidenceObject", "RunOutbox", "FailureClassification",
]
