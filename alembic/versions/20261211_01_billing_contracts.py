"""Tenant-owned billing contracts and scenarios with append-only versions."""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql as pg


revision = "20261211_01"
down_revision = "20260904_07"
branch_labels = None
depends_on = None


def created_at():
    return sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now())


def upgrade():
    for table, key in (("billing_contract", "contract_id"), ("billing_scenario", "scenario_id")):
        op.create_table(
            table,
            sa.Column("tenant_id", pg.UUID(), sa.ForeignKey("tenant.id"), primary_key=True),
            sa.Column(key, sa.String(64), primary_key=True),
            created_at(),
        )

    op.create_table(
        "billing_contract_version",
        sa.Column("tenant_id", pg.UUID(), primary_key=True),
        sa.Column("contract_id", sa.String(64), primary_key=True),
        sa.Column("version", sa.Integer(), primary_key=True),
        sa.Column("approval", sa.String(8), nullable=False),
        sa.Column("terms", pg.JSONB(), nullable=False),
        created_at(),
        sa.ForeignKeyConstraint(["tenant_id", "contract_id"],
                                ["billing_contract.tenant_id", "billing_contract.contract_id"]),
        sa.CheckConstraint("version > 0", name="ck_billing_contract_version_positive"),
        sa.CheckConstraint("approval IN ('approved', 'draft')", name="ck_billing_contract_approval"),
    )
    op.create_table(
        "billing_scenario_version",
        sa.Column("tenant_id", pg.UUID(), primary_key=True),
        sa.Column("scenario_id", sa.String(64), primary_key=True),
        sa.Column("version", sa.Integer(), primary_key=True),
        sa.Column("contract_id", sa.String(64), nullable=False),
        sa.Column("contract_version", sa.Integer(), nullable=False),
        sa.Column("steps", pg.JSONB(), nullable=False),
        created_at(),
        sa.ForeignKeyConstraint(["tenant_id", "scenario_id"],
                                ["billing_scenario.tenant_id", "billing_scenario.scenario_id"]),
        sa.ForeignKeyConstraint(["tenant_id", "contract_id", "contract_version"],
                                ["billing_contract_version.tenant_id", "billing_contract_version.contract_id",
                                 "billing_contract_version.version"]),
        sa.CheckConstraint("version > 0", name="ck_billing_scenario_version_positive"),
    )
    op.create_index("ix_billing_scenario_version_contract", "billing_scenario_version",
                    ["tenant_id", "contract_id", "contract_version"])

    op.execute("""
        CREATE FUNCTION billing_reject_version_change() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            RAISE EXCEPTION 'Billing versions are immutable' USING ERRCODE = '23514';
        END;
        $$
    """)
    for table in ("billing_contract_version", "billing_scenario_version"):
        op.execute(f"""
            CREATE TRIGGER immutable_version BEFORE UPDATE OR DELETE OR TRUNCATE ON {table}
            FOR EACH STATEMENT EXECUTE FUNCTION billing_reject_version_change()
        """)


def downgrade():
    op.drop_table("billing_scenario_version")
    op.drop_table("billing_contract_version")
    op.drop_table("billing_scenario")
    op.drop_table("billing_contract")
    op.execute("DROP FUNCTION billing_reject_version_change()")
