"""Composite identities keep version references inside the owning tenant."""
from sqlalchemy import (
    CheckConstraint, Column, DateTime, ForeignKey, ForeignKeyConstraint,
    Index, Integer, String, func,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID

from app.domain.base import Base
from .schemas import ContractDefinition, ScenarioDefinition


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
    def from_definition(cls, definition: ContractDefinition):
        return cls(
            tenant_id=definition.tenant_id,
            contract_id=definition.contract_id,
            version=definition.version,
            approval=definition.approval.value,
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
