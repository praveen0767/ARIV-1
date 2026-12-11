"""Commercial expectations derived solely from an approved tenant contract."""
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from app.domain.billing_reliability.models import BillingContractVersion
from app.domain.billing_reliability.schemas import Approval, ContractDefinition, ContractRef


def expected_renewal_amount(contract: ContractDefinition) -> int:
    if contract.approval != Approval.APPROVED:
        raise ValueError("contract version requires approval")
    return contract.terms.unit_amount_minor * contract.terms.quantity


async def resolve_contract(
    session: AsyncSession, tenant_id: UUID, reference: ContractRef
) -> ContractDefinition:
    row = await session.get(
        BillingContractVersion, (tenant_id, reference.contract_id, reference.version)
    )
    if row is None:
        raise LookupError("referenced contract version does not exist for this tenant")
    contract = row.definition()
    if contract.approval != Approval.APPROVED:
        raise ValueError("contract version requires approval")
    return contract
