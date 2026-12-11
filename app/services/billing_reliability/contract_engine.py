"""Commercial expectations derived solely from an approved tenant contract."""
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from app.domain.billing_reliability.models import BillingContract, BillingContractVersion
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


async def register_contract_version(
    session: AsyncSession, definition: ContractDefinition, *, approved: bool
) -> BillingContractVersion:
    """Persist a contract version under a server-controlled approval decision.

    This is the trusted registration path (Task 003 approval-hardening fix):
    the ``approved`` argument is decided by server-side code/policy and
    overrides any ``approval`` value carried by the supplied definition, so
    a client-supplied definition claiming ``approved`` is stored as a draft
    unless the server explicitly approves it. Flushes only; the caller owns
    the transaction commit. No HTTP route exposes this function.
    """
    parent = await session.get(
        BillingContract, (definition.tenant_id, definition.contract_id)
    )
    if parent is None:
        session.add(BillingContract(
            tenant_id=definition.tenant_id, contract_id=definition.contract_id,
        ))
        await session.flush()
    row = BillingContractVersion.from_definition(definition, approved=approved)
    session.add(row)
    await session.flush()
    return row
