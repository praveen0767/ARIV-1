"""Durable usage outbox worker for ARIV meter event delivery.

Processes UsageOutbox records with database-backed claiming, bounded retries,
and stable identifiers for retry-safe delivery. Does not claim exactly-once
delivery — database uniqueness and a stable Stripe meter event identifier keep
one logical billable usage entry per recovery outcome.

Key properties:
- DB-backed claiming via lease (status = CLAIMED + lease_expires_at).
- Bounded exponential backoff with jitter.
- Stable meter_event_identifier ensures idempotency even on retries.
- Reconciliation: ACCEPTED remains distinct until a separate aggregation or
  invoice evidence source is implemented.
- Never loses the usage ledger even if Stripe fails — the outbox retains the
  record and the worker retries.
- Tenant isolation: only processes outbox records for the configured tenant.
"""

from __future__ import annotations

import asyncio
import logging
import random
import uuid
from datetime import datetime, timezone, timedelta
from typing import Optional

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.domain.recovery.usage_ledger import UsageLedger, UsageReportingStatus
from app.domain.recovery.usage_outbox import UsageOutbox, UsageOutboxStatus
from app.services.billing_reliability.stripe_gateway import (
    StripeAmbiguousOutcome,
    StripeApiFailure,
    StripeLiveModeError,
)

logger = logging.getLogger("ariv.services.usage_outbox_worker")

# Configuration
CLAIM_LEASE_SECONDS = 30
MAX_BACKOFF_SECONDS = 300
MIN_BACKOFF_SECONDS = 1
MAX_RETRIES = 5
BATCH_SIZE = 50


class UsageOutboxWorker:
    """Processes usage outbox records and delivers meter events to Stripe."""

    def __init__(
        self,
        session_factory,
        stripe_adapter,
        *,
        worker_id: Optional[str] = None,
        tenant_id: Optional[uuid.UUID] = None,
    ):
        """Initialize the worker.

        Args:
            session_factory: Async session factory for database access.
            stripe_adapter: UsageStripeAdapter for submitting meter events.
            worker_id: Unique ID for this worker instance.
            tenant_id: Optional tenant to process. If None, processes all.
        """
        self.session_factory = session_factory
        self.stripe_adapter = stripe_adapter
        self.worker_id = worker_id or str(uuid.uuid4())
        self.tenant_id = tenant_id
        logger.info(
            "UsageOutboxWorker initialized: worker_id=%s, tenant_id=%s",
            self.worker_id, self.tenant_id,
        )

    async def claim_outbox_record(self, session: AsyncSession) -> Optional[UsageOutbox]:
        """Claim the next available outbox record under a DB lease."""
        now = datetime.now(timezone.utc)
        lease_expires = now + timedelta(seconds=CLAIM_LEASE_SECONDS)

        stmt = (
            select(UsageOutbox)
            .join(UsageLedger, UsageOutbox.usage_ledger_id == UsageLedger.id)
            .options(selectinload(UsageOutbox.ledger))
            .where(
                or_(
                    (UsageOutbox.status == UsageOutboxStatus.PENDING)
                    & or_(
                        UsageOutbox.next_retry_at.is_(None),
                        UsageOutbox.next_retry_at <= now,
                    ),
                    (UsageOutbox.status == UsageOutboxStatus.CLAIMED)
                    & (UsageOutbox.lease_expires_at <= now),
                )
            )
        )
        if self.tenant_id:
            stmt = stmt.where(UsageLedger.tenant_id == self.tenant_id)

        stmt = stmt.order_by(UsageOutbox.created_at).limit(1).with_for_update(skip_locked=True)

        result = await session.execute(stmt)
        record = result.scalar_one_or_none()

        if record is None:
            return None

        # Claim the record.
        record.status = UsageOutboxStatus.CLAIMED
        record.claimed_by = self.worker_id
        record.claimed_at = now
        record.lease_expires_at = lease_expires
        record.next_retry_at = None

        logger.info(
            "Claimed outbox record %s (ledger=%s) for processing",
            record.id, record.usage_ledger_id,
        )
        return record

    async def process_outbox_record(self, session: AsyncSession, record: UsageOutbox) -> bool:
        """Process a single outbox record.

        Returns True if the record was completed, False if it should be
        retried later.
        """
        ledger = record.ledger
        if ledger is None:
            logger.error(
                "Outbox record %s has no associated ledger — marking failed",
                record.id,
            )
            record.status = UsageOutboxStatus.FAILED
            record.error_classification = "no_ledger"
            return False

        # Build idempotency key from stable identifier.
        idempotency_key = f"ariv_meter_{record.meter_event_identifier}"

        try:
            # Submit the meter event to Stripe.
            result = await self._submit_meter_event(
                ledger, record, idempotency_key,
            )

            # Update ledger and outbox after acceptance.
            self.stripe_adapter.update_ledger_after_accept(ledger, result)
            record.status = UsageOutboxStatus.COMPLETED
            record.last_error = None
            record.error_classification = None
            record.stripe_meter_event_id = result.get("id")

            logger.info(
                "Meter event submitted successfully for ledger %s",
                ledger.id,
            )
            return True

        except AmbiguousOutcome as exc:
            # No API acknowledgement was received, so this is not ACCEPTED.
            # Retry with the same stable identifier/idempotency key to make an
            # already-accepted event safe to submit again.
            logger.warning(
                "Ambiguous outcome for ledger %s: %s — retrying with the same identifier",
                ledger.id, exc,
            )
            record.attempt_count += 1
            record.error_classification = "ambiguous"
            record.last_error = str(exc)
            if record.attempt_count >= record.max_attempts:
                record.status = UsageOutboxStatus.FAILED
                record.error_classification = "max_retries_exceeded"
                logger.error(
                    "Outbox record %s exhausted retries after %d ambiguous attempts",
                    record.id, record.attempt_count,
                )
                return False

            backoff = self._calculate_backoff(record.attempt_count)
            record.next_retry_at = datetime.now(timezone.utc) + timedelta(seconds=backoff)
            record.status = UsageOutboxStatus.PENDING
            return False

        except RetryableError as exc:
            # Retryable failure — increment attempt count and schedule retry.
            record.attempt_count += 1
            record.last_error = str(exc)
            record.error_classification = type(exc).__name__

            if record.attempt_count >= record.max_attempts:
                record.status = UsageOutboxStatus.FAILED
                record.error_classification = "max_retries_exceeded"
                logger.error(
                    "Outbox record %s exhausted retries after %d attempts",
                    record.id, record.attempt_count,
                )
                return False

            # Schedule next retry with bounded backoff.
            backoff = self._calculate_backoff(record.attempt_count)
            record.next_retry_at = datetime.now(timezone.utc) + timedelta(seconds=backoff)
            record.status = UsageOutboxStatus.PENDING
            logger.info(
                "Retryable failure for ledger %s (attempt %d/%d), retrying in %ds",
                ledger.id, record.attempt_count, record.max_attempts, backoff,
            )
            return False

        except Exception as exc:
            # Unexpected error — treat as retryable.
            record.attempt_count += 1
            record.last_error = str(exc)
            record.error_classification = "unexpected"

            if record.attempt_count >= record.max_attempts:
                record.status = UsageOutboxStatus.FAILED
                record.error_classification = "max_retries_exceeded"
                return False

            backoff = self._calculate_backoff(record.attempt_count)
            record.next_retry_at = datetime.now(timezone.utc) + timedelta(seconds=backoff)
            record.status = UsageOutboxStatus.PENDING
            logger.warning(
                "Unexpected error for ledger %s (attempt %d/%d): %s",
                ledger.id, record.attempt_count, record.max_attempts, exc,
            )
            return False

    async def _submit_meter_event(
        self,
        ledger: UsageLedger,
        record: UsageOutbox,
        idempotency_key: str,
    ) -> dict[str, Any]:
        """Submit the meter event, handling Stripe API errors."""
        try:
            result = self.stripe_adapter.create_meter_event(
                ledger,
                idempotency_key=idempotency_key,
            )
            return result
        except StripeAmbiguousOutcome as exc:
            raise AmbiguousOutcome(
                f"Stripe meter event submission may have succeeded: {exc}"
            ) from exc
        except StripeLiveModeError as exc:
            raise RetryableError(
                f"Live mode error (should not happen): {exc}"
            ) from exc
        except StripeApiFailure as exc:
            raise RetryableError(
                f"Stripe API failure: {exc}"
            ) from exc
        except MeterEventSubmissionError as exc:
            raise RetryableError(
                f"Meter event submission error: {exc}"
            ) from exc

    def _calculate_backoff(self, attempt: int) -> int:
        """Calculate bounded exponential backoff with jitter."""
        base = min(MAX_BACKOFF_SECONDS, MIN_BACKOFF_SECONDS * (2 ** (attempt - 1)))
        jitter = random.uniform(0, min(base * 0.25, 1))
        return int(base + jitter)

    async def reconcile_accepted_events(self, session: AsyncSession) -> int:
        """Keep ACCEPTED distinct until Stripe aggregation/invoice evidence exists.

        The meter-event acknowledgement and retrieval APIs do not establish
        invoice inclusion. This worker therefore never upgrades ACCEPTED to
        RECONCILED based only on API receipt or elapsed time.
        """
        return 0


class UsageOutboxWorkerError(Exception):
    """Base exception for worker errors."""


class AmbiguousOutcome(UsageOutboxWorkerError):
    """The meter event submission may have succeeded but we didn't get a response."""


class RetryableError(UsageOutboxWorkerError):
    """A retryable error occurred during meter event submission."""


async def run_usage_outbox_worker(
    session_factory,
    stripe_adapter,
    *,
    worker_id: Optional[str] = None,
    tenant_id: Optional[uuid.UUID] = None,
    poll_interval_seconds: float = 5.0,
    max_iterations: Optional[int] = None,
) -> None:
    """Run the usage outbox worker loop.

    Claims and processes outbox records in a continuous loop.
    """
    worker = UsageOutboxWorker(
        session_factory, stripe_adapter,
        worker_id=worker_id, tenant_id=tenant_id,
    )

    iteration = 0
    while max_iterations is None or iteration < max_iterations:
        iteration += 1
        try:
            async with worker.session_factory() as session:
                # Claim and process records.
                processed = 0
                while True:
                    record = await worker.claim_outbox_record(session)
                    if record is None:
                        break

                    success = await worker.process_outbox_record(session, record)
                    await session.commit()

                    if success:
                        processed += 1

                # Reconcile accepted events.
                reconciled = await worker.reconcile_accepted_events(session)
                await session.commit()

                if processed > 0 or reconciled > 0:
                    logger.info(
                        "Worker %s: processed %d, reconciled %d",
                        worker.worker_id, processed, reconciled,
                    )

        except Exception as exc:
            logger.error(
                "Worker %s error in iteration %d: %s",
                worker.worker_id, iteration, exc,
                exc_info=True,
            )

        await asyncio.sleep(poll_interval_seconds)

    logger.info("Usage outbox worker %s shutting down after %d iterations", worker.worker_id, iteration)
