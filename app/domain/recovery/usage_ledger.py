"""ARIV outcome-based monetization usage ledger.

Stores billable recovery usage derived from provider-confirmed, action-attributed
recovers. Each ledger row is the authoritative record of one logical billable
usage entry keyed on recovery_outcome_id.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timezone
from decimal import Decimal
from enum import Enum
from typing import Optional

try:
    from sqlalchemy import (
        Column, DateTime, Enum as SAEnum, ForeignKey, Index, Integer, String,
        UniqueConstraint, func,
    )
    from sqlalchemy.dialects.postgresql import UUID
    from sqlalchemy.orm import relationship
except Exception as e:
    import logging, uuid as _uuid
    logging.getLogger("ariv.domain.usage_ledger").warning(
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
    UniqueConstraint = lambda *args, **kwargs: None
    func = type("func", (), {"now": staticmethod(lambda: None)})()
    UUID = _DummyColumn
    relationship = lambda *args, **kwargs: None

from app.domain.base import Base


class UsageReportingStatus(str, Enum):
    """Honest reporting states for ARIV platform meter events.

    ACCEPTED: we submitted the meter event to Stripe and received an ACK.
        Stripe meter aggregation is asynchronous; the event may not yet be
        aggregated into the meter.
    REPORTING: the outbox worker is actively retrying delivery.
    PENDING: the outbox record has been written but the worker has not claimed it.
    FAILED: all retry attempts are exhausted and the event was not accepted.
    RECONCILED: separate aggregation or invoice evidence confirmed usage was
        applied. A meter event ID or HTTP acceptance alone does not qualify.
    """

    PENDING = "PENDING"
    REPORTING = "REPORTING"
    ACCEPTED = "ACCEPTED"
    FAILED = "FAILED"
    RECONCILED = "RECONCILED"


class UsageLedger(Base):
    __tablename__ = "usage_ledger"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    tenant_id = Column(UUID(as_uuid=True), ForeignKey("tenant.id"), nullable=False)
    recovery_outcome_id = Column(
        UUID(as_uuid=True), ForeignKey("recovery_outcome.id"), nullable=False,
    )
    ariv_billing_customer_id = Column(
        String(255), nullable=False,
        doc="ARIV platform billing customer ID (not the merchant's Stripe customer ID).",
    )
    currency = Column(String(3), nullable=False)
    recovered_amount_minor = Column(Integer, nullable=False)
    meter_value = Column(
        # Decimal(USD units) stored as a numeric string to avoid float issues.
        # PostgreSQL stores this as NUMERIC/DECIMAL.
        String(32), nullable=False,
        doc="Meter value in decimal USD units (e.g. '12.34').",
    )
    meter_event_identifier = Column(
        String(255), nullable=False,
        doc="Stable identity derived from the usage ledger ID for the Stripe meter event.",
    )
    reporting_status = Column(
        SAEnum(UsageReportingStatus, name="usage_reporting_status"),
        nullable=False, default=UsageReportingStatus.PENDING,
    )
    stripe_meter_event_id = Column(
        String(255), nullable=True,
        doc="Stripe meter event ID when available (after ACCEPTED or RECONCILED).",
    )
    error_classification = Column(
        String(64), nullable=True,
        doc="Sanitized error classification when delivery fails (never contains secrets).",
    )
    error_message = Column(
        String(512), nullable=True,
        doc="Sanitized error message (redacted, never contains credential material).",
    )
    created_at = Column(
        DateTime(timezone=True), nullable=False, server_default=func.now(),
    )
    updated_at = Column(
        DateTime(timezone=True), nullable=False, server_default=func.now(),
    )
    last_retry_at = Column(DateTime(timezone=True), nullable=True)

    __table_args__ = (
        UniqueConstraint(
            "recovery_outcome_id", name="uq_usage_ledger_recovery_outcome",
        ),
        Index("ix_usage_ledger_tenant_status", "tenant_id", "reporting_status"),
        Index("ix_usage_ledger_tenant_created", "tenant_id", "created_at"),
        Index("ix_usage_ledger_stripe_meter_id", "stripe_meter_event_id"),
    )

    @property
    def meter_value_decimal(self) -> Decimal:
        """Return the meter value as a Decimal."""
        return Decimal(self.meter_value)

    @meter_value_decimal.setter
    def meter_value_decimal(self, value: Decimal):
        """Store the meter value as a string to preserve precision."""
        self.meter_value = format(value, "f")

    @classmethod
    def meter_value_from_minor(cls, amount_minor: int, currency: str) -> Decimal:
        """Convert minor units to decimal USD meter value.

        For USD, 1 USD = 100 cents (minor units). This returns the decimal
        representation suitable for Stripe meter event values.
        """
        if currency != "USD":
            raise ValueError(f"Currency {currency} is not supported for meter billing")
        return Decimal(amount_minor) / Decimal(100)
