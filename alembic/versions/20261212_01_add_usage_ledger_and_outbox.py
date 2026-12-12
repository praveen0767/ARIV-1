"""Add usage ledger and usage outbox for outcome-based monetization

Revision ID: 20261212_01
Revises: 20261211_02
Create Date: 2026-12-12

Adds:

- ``usage_ledger`` — authoritative record of one billable usage entry per
  recovery outcome (tenant-scoped, keyed on recovery_outcome_id).
- ``usage_outbox`` — durable delivery outbox for Stripe meter events,
  separate from the execution outbox and billing run outbox.

This is an additive migration. It does not touch existing Razorpay schema,
recovery tables, or billing reliability run schema.

"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import UUID

revision = "20261212_01"
down_revision = "20261211_02"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # -- usage_ledger ----------------------------------------------------------------
    op.create_table(
        "usage_ledger",
        sa.Column("id", UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "tenant_id", UUID(as_uuid=True),
            sa.ForeignKey("tenant.id"), nullable=False,
        ),
        sa.Column(
            "recovery_outcome_id", UUID(as_uuid=True),
            sa.ForeignKey("recovery_outcome.id"), nullable=False,
        ),
        sa.Column(
            "ariv_billing_customer_id", sa.String(255), nullable=False,
        ),
        sa.Column("currency", sa.String(3), nullable=False),
        sa.Column("recovered_amount_minor", sa.Integer(), nullable=False),
        sa.Column(
            "meter_value", sa.String(32), nullable=False,
            comment="Decimal USD units as a string (e.g. '12.34')",
        ),
        sa.Column(
            "meter_event_identifier", sa.String(255), nullable=False,
            comment="Stable identity derived from usage ledger ID",
        ),
        sa.Column(
            "reporting_status", sa.Enum(
                "PENDING", "REPORTING", "ACCEPTED", "FAILED", "RECONCILED",
                name="usage_reporting_status",
            ),
            nullable=False, server_default="PENDING",
        ),
        sa.Column(
            "stripe_meter_event_id", sa.String(255), nullable=True,
        ),
        sa.Column(
            "error_classification", sa.String(64), nullable=True,
        ),
        sa.Column(
            "error_message", sa.String(512), nullable=True,
        ),
        sa.Column(
            "created_at", sa.DateTime(timezone=True),
            server_default=sa.func.now(), nullable=False,
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True),
            server_default=sa.func.now(), nullable=False,
        ),
        sa.Column("last_retry_at", sa.DateTime(timezone=True), nullable=True),
        sa.UniqueConstraint(
            "recovery_outcome_id", name="uq_usage_ledger_recovery_outcome",
        ),
        sa.Index("ix_usage_ledger_tenant_status", "tenant_id", "reporting_status"),
        sa.Index("ix_usage_ledger_tenant_created", "tenant_id", "created_at"),
        sa.Index("ix_usage_ledger_stripe_meter_id", "stripe_meter_event_id"),
    )

    # -- usage_outbox ----------------------------------------------------------------
    op.create_table(
        "usage_outbox",
        sa.Column("id", UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "usage_ledger_id", UUID(as_uuid=True),
            sa.ForeignKey("usage_ledger.id"), nullable=False,
        ),
        sa.Column(
            "ariv_billing_customer_id", sa.String(255), nullable=False,
        ),
        sa.Column(
            "meter_event_identifier", sa.String(255), nullable=False,
        ),
        sa.Column(
            "event_name", sa.String(64), nullable=False,
            server_default="ariv_recovered_usd",
        ),
        sa.Column(
            "payload", sa.String(2048), nullable=False,
            comment="JSON-encoded meter event payload",
        ),
        sa.Column(
            "status", sa.Enum(
                "PENDING", "CLAIMED", "COMPLETED", "FAILED", "DEAD_LETTERED",
                name="usage_outbox_status",
            ),
            nullable=False, server_default="PENDING",
        ),
        sa.Column("claimed_by", sa.String(128), nullable=True),
        sa.Column("claimed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("lease_expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("attempt_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("max_attempts", sa.Integer(), nullable=False, server_default="5"),
        sa.Column("next_retry_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_error", sa.String(255), nullable=True),
        sa.Column(
            "error_classification", sa.String(64), nullable=True,
        ),
        sa.Column(
            "stripe_meter_event_id", sa.String(255), nullable=True,
        ),
        sa.Column(
            "created_at", sa.DateTime(timezone=True),
            server_default=sa.func.now(), nullable=False,
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True),
            server_default=sa.func.now(), nullable=False,
        ),
        sa.UniqueConstraint(
            "usage_ledger_id", name="uq_usage_outbox_ledger",
        ),
        sa.UniqueConstraint(
            "meter_event_identifier", name="uq_usage_outbox_identifier",
        ),
        sa.Index("ix_usage_outbox_status_lease", "status", "lease_expires_at"),
        sa.Index("ix_usage_outbox_status_retry", "status", "next_retry_at"),
        sa.Index(
            "ix_usage_outbox_tenant_ledger",
            "ariv_billing_customer_id", "usage_ledger_id",
        ),
    )


def downgrade() -> None:
    op.drop_table("usage_outbox")
    op.drop_table("usage_ledger")
    # Drop the enum types created by this migration.
    # Alembic may not auto-drop these; use raw SQL for safety.
    try:
        op.execute(sa.text('DROP TYPE IF EXISTS "usage_reporting_status"'))
    except Exception:
        pass
    try:
        op.execute(sa.text('DROP TYPE IF EXISTS "usage_outbox_status"'))
    except Exception:
        pass
