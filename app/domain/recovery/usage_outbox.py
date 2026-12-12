"""Durable usage outbox for ARIV meter event delivery.

Separate from the existing execution outbox and billing run outbox.
This outbox drives delivery of Stripe meter events for billable recovery usage.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timezone
from enum import Enum
from typing import Optional

try:
    from sqlalchemy import (
        Column, DateTime, Enum as SAEnum, ForeignKey, Index, Integer, String,
        Text, UniqueConstraint, func,
    )
    from sqlalchemy.dialects.postgresql import UUID
    from sqlalchemy.orm import relationship
except Exception as e:
    import logging, uuid as _uuid
    logging.getLogger("ariv.domain.usage_outbox").warning(
        "SQLAlchemy not available (%s); using dummy placeholders.", e
    )
    class _DummyColumn:
        def __init__(self, *args, **kwargs):
            pass
    Column = _DummyColumn
    DateTime = _DummyColumn
    SAEnum = _DummyColumn
    ForeignKey = _DummyColumn
    Index = lambda *args, **kwargs: None
    Integer = _DummyColumn
    String = _DummyColumn
    Text = _DummyColumn
    UniqueConstraint = lambda *args, **kwargs: None
    func = type("func", (), {"now": staticmethod(lambda: None)})()
    UUID = _DummyColumn
    relationship = lambda *args, **kwargs: None

from app.domain.base import Base
from app.domain.recovery.usage_ledger import UsageReportingStatus


class UsageOutboxStatus(str, Enum):
    """Delivery states for the usage outbox.

    PENDING: outbox record written, not yet claimed by a worker.
    CLAIMED: a worker has claimed this record and is processing it.
    COMPLETED: the meter event was accepted by Stripe.
    FAILED: all retry attempts exhausted, delivery failed.
    DEAD_LETTERED: unrecoverable failure after max retries.
    """

    PENDING = "PENDING"
    CLAIMED = "CLAIMED"
    COMPLETED = "COMPLETED"
    FAILED = "FAILED"
    DEAD_LETTERED = "DEAD_LETTERED"


class UsageOutbox(Base):
    __tablename__ = "usage_outbox"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    usage_ledger_id = Column(
        UUID(as_uuid=True), ForeignKey("usage_ledger.id"), nullable=False,
    )
    ariv_billing_customer_id = Column(
        String(255), nullable=False,
        doc="ARIV platform billing customer ID.",
    )
    meter_event_identifier = Column(
        String(255), nullable=False,
        doc="Stable meter event identifier derived from usage ledger ID.",
    )
    event_name = Column(String(64), nullable=False, default="ariv_recovered_usd")
    payload = Column(
        # Stored as JSON for the meter event payload.
        String(2048), nullable=False,
        doc="JSON-encoded meter event payload: stripe_customer_id + value.",
    )
    status = Column(
        SAEnum(UsageOutboxStatus, name="usage_outbox_status"),
        nullable=False, default=UsageOutboxStatus.PENDING,
    )
    claimed_by = Column(String(128), nullable=True)
    claimed_at = Column(DateTime(timezone=True), nullable=True)
    lease_expires_at = Column(DateTime(timezone=True), nullable=True)
    attempt_count = Column(Integer, nullable=False, default=0)
    max_attempts = Column(Integer, nullable=False, default=5)
    next_retry_at = Column(DateTime(timezone=True), nullable=True)
    last_error = Column(String(255), nullable=True)
    error_classification = Column(
        String(64), nullable=True,
        doc="Sanitized error classification.",
    )
    stripe_meter_event_id = Column(
        String(255), nullable=True,
        doc="Stripe meter event ID when the event is accepted.",
    )
    created_at = Column(
        DateTime(timezone=True), nullable=False, server_default=func.now(),
    )
    updated_at = Column(
        DateTime(timezone=True), nullable=False, server_default=func.now(),
    )

    __table_args__ = (
        UniqueConstraint(
            "usage_ledger_id", name="uq_usage_outbox_ledger",
        ),
        UniqueConstraint(
            "meter_event_identifier", name="uq_usage_outbox_identifier",
        ),
        Index("ix_usage_outbox_status_lease", "status", "lease_expires_at"),
        Index("ix_usage_outbox_status_retry", "status", "next_retry_at"),
        Index("ix_usage_outbox_tenant_ledger", "ariv_billing_customer_id", "usage_ledger_id"),
    )

    ledger = relationship(
        "UsageLedger", backref="outbox", overlaps="outboxes",
    )

    def payload_dict(self) -> dict:
        """Return the decoded payload dict."""
        import json
        return json.loads(self.payload)

    def set_payload(self, stripe_customer_id: str, value: str):
        """Encode the payload from stripe_customer_id and value."""
        import json
        self.payload = json.dumps({
            "stripe_customer_id": stripe_customer_id,
            "value": value,
        })
