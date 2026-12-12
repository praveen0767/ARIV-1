"""Demo/verification command for ARIV outcome-based monetization.

Accepts an existing eligible outcome ID and reports:
- recovery outcome ID
- attribution source
- observed recovered amount
- ARIV billing customer ID (redacted/truncated if required)
- meter identifier
- usage reporting status

Does NOT manufacture a provider-confirmed recovery or label synthetic test
data as real money.
"""

from __future__ import annotations

import argparse
import logging
import sys
import uuid

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.domain.recovery.recovery_outcome import RecoveryOutcome
from app.domain.recovery.usage_ledger import UsageLedger, UsageReportingStatus

logger = logging.getLogger("ariv.cli.usage_report")


def _redact_customer_id(customer_id: str, show_prefix: bool = True) -> str:
    """Redact/truncate a customer ID for safe display.

    Shows the prefix (e.g., 'cus_' or 'acct_') and the last 4 characters,
    with the middle redacted.
    """
    if not customer_id:
        return "(none)"

    # Show first 8 chars + last 4, redact middle
    if len(customer_id) <= 12:
        return customer_id[:4] + "..." + customer_id[-4:]

    prefix_len = min(8, len(customer_id) - 4)
    return customer_id[:prefix_len] + "..." + customer_id[-4:]


async def report_usage_for_outcome(
    session: AsyncSession,
    outcome_id: uuid.UUID,
) -> dict:
    """Report usage metering info for a recovery outcome.

    Args:
        session: Async database session.
        outcome_id: The recovery outcome ID to look up.

    Returns:
        Dict with reporting info, or raises if not found.
    """
    # Look up the recovery outcome.
    outcome_result = await session.execute(
        select(RecoveryOutcome).where(RecoveryOutcome.id == outcome_id)
    )
    outcome = outcome_result.scalar_one_or_none()

    if outcome is None:
        raise ValueError(f"RecoveryOutcome {outcome_id} not found")

    # Look up the usage ledger entry.
    ledger_result = await session.execute(
        select(UsageLedger).where(UsageLedger.recovery_outcome_id == outcome_id)
    )
    ledger = ledger_result.scalar_one_or_none()

    result = {
        "recovery_outcome_id": str(outcome.id),
        "attribution_source": outcome.recovery_source.value,
        "observed_recovered_amount_minor": outcome.recovered_amount,
        "currency": outcome.currency,
        "outcome_status": outcome.outcome_status.value,
        "action_id": str(outcome.action_id) if outcome.action_id else None,
        "provider_reference": outcome.provider_reference,
        "provider_confirmed": outcome.outcome_status in (
            outcome.outcome_status.RECOVERED,
            outcome.outcome_status.PARTIALLY_RECOVERED,
        ),
        "action_attributed": outcome.recovery_source == outcome.recovery_source.ACTION_ATTRIBUTED,
        "billable_criteria": {
            "status_ok": outcome.outcome_status in (
                outcome.outcome_status.RECOVERED,
                outcome.outcome_status.PARTIALLY_RECOVERED,
            ),
            "amount_positive": outcome.recovered_amount > 0,
            "source_action_attributed": outcome.recovery_source
            == outcome.recovery_source.ACTION_ATTRIBUTED,
            "has_action_id": outcome.action_id is not None,
            "has_provider_reference": bool(outcome.provider_reference),
            "currency_usd": outcome.currency == "USD",
        },
        "usage_ledger": None,
    }

    if ledger:
        result["usage_ledger"] = {
            "ledger_id": str(ledger.id),
            "meter_event_identifier": ledger.meter_event_identifier,
            "ariv_billing_customer_id": _redact_customer_id(
                ledger.ariv_billing_customer_id
            ),
            "meter_value": ledger.meter_value,
            "recovered_amount_minor": ledger.recovered_amount_minor,
            "reporting_status": ledger.reporting_status.value,
            "stripe_meter_event_id": ledger.stripe_meter_event_id,
            "error_classification": ledger.error_classification,
            "created_at": (
                ledger.created_at.isoformat()
                if ledger.created_at
                else None
            ),
        }

    return result


def print_report(result: dict) -> None:
    """Print the usage report in a readable format."""
    print("\n" + "=" * 60)
    print("ARIV Outcome-Based Monetization — Usage Report")
    print("=" * 60)
    print(f"\nRecovery Outcome ID: {result['recovery_outcome_id']}")
    print(f"Attribution Source:  {result['attribution_source']}")
    print(f"Outcome Status:      {result['outcome_status']}")
    print(f"\nObserved Recovered Amount: {result['observed_recovered_amount_minor']} {result['currency']} minor units")
    print(f"  ({(result['observed_recovered_amount_minor'] / 100):.2f} {result['currency']} if cents)")
    print(f"\nHas Action ID:           {result['action_id'] or 'None'}")
    print(f"Has Provider Reference:  {result['provider_reference'] or 'None'}")
    print(f"Provider Confirmed:      {result['provider_confirmed']}")
    print(f"Action Attributed:       {result['action_attributed']}")

    print("\n--- Billability Check ---")
    criteria = result["billable_criteria"]
    for key, value in criteria.items():
        status = "✓" if value else "✗"
        print(f"  {status} {key.replace('_', ' ')}: {value}")

    all_pass = all(criteria.values())
    print(f"\nBillable: {'YES' if all_pass else 'NO'}")

    if result["usage_ledger"]:
        ledger = result["usage_ledger"]
        print("\n--- Usage Ledger ---")
        print(f"  Ledger ID:             {ledger['ledger_id']}")
        print(f"  Meter Event Identifier: {ledger['meter_event_identifier']}")
        print(f"  ARIV Billing Customer:  {ledger['ariv_billing_customer_id']}")
        print(f"  Meter Value:           {ledger['meter_value']} USD")
        print(f"  Recovered Amount:      {ledger['recovered_amount_minor']} minor units")
        print(f"  Reporting Status:      {ledger['reporting_status']}")
        print(f"  Stripe Meter Event ID: {ledger['stripe_meter_event_id'] or 'None'}")
        if ledger['error_classification']:
            print(f"  Error Classification:  {ledger['error_classification']}")
        print(f"  Created At:            {ledger['created_at'] or 'None'}")
    else:
        print("\n--- Usage Ledger ---")
        print("  No usage ledger entry found for this outcome.")
        print("  This outcome was not billable (see billability check above).")

    print("\n" + "=" * 60)
    print("NOTE: This report reflects local database state.")
    print("Stripe sandbox evidence requires live API verification.")
    print("=" * 60 + "\n")


def main() -> int:
    """Main entry point for the usage report command."""
    parser = argparse.ArgumentParser(
        description="Report ARIV outcome-based monetization usage for a recovery outcome."
    )
    parser.add_argument(
        "outcome_id",
        type=uuid.UUID,
        help="The recovery outcome ID to look up.",
    )
    parser.add_argument(
        "--dsn",
        default="postgresql+asyncpg://postgres:postgres@localhost:5432/ariv",
        help="Database DSN (default: postgresql+asyncpg://postgres:postgres@localhost:5432/ariv)",
    )
    parser.add_argument(
        "--log-level",
        default="INFO",
        choices=["DEBUG", "INFO", "WARNING", "ERROR"],
        help="Logging level (default: INFO)",
    )

    args = parser.parse_args()

    logging.basicConfig(level=getattr(logging, args.log_level))

    import asyncio

    async def _run() -> int:
        try:
            import asyncpg
            from sqlalchemy.ext.asyncio import create_async_engine, async_sessionmaker
        except ImportError as e:
            print(f"Error: Required dependency not installed: {e}")
            print("Install with: pip install asyncpg sqlalchemy[asyncio]")
            return 1

        engine = create_async_engine(args.dsn, echo=False)
        async_session_maker = async_sessionmaker(engine, expire_on_commit=False)

        try:
            async with async_session_maker() as session:
                result = await report_usage_for_outcome(session, args.outcome_id)
                print_report(result)
                return 0
        except ValueError as e:
            print(f"Error: {e}", file=sys.stderr)
            return 1
        except Exception as e:
            logger.error("Failed to generate report: %s", e, exc_info=True)
            print(f"Error: Failed to generate report: {e}", file=sys.stderr)
            return 1
        finally:
            await engine.dispose()

    return asyncio.run(_run())


if __name__ == "__main__":
    sys.exit(main())
