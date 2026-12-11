"""Durable billing-run tables: runs, steps, attempts, evidence, and outbox.

Additive migration after 20261211_01. Adds only billing run domain objects;
existing recovery and Task 002 contract objects are untouched. The original
audit identified schema drift in existing recovery objects — this migration
does not claim to fix that drift.
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql as pg


revision = "20261211_02"
down_revision = "20261211_01"
branch_labels = None
depends_on = None


def _status_enum(name, labels):
    return sa.Enum(*labels, name=name, create_type=False)


def _enums():
    return [
        _status_enum("billing_run_execution_status", [
            "QUEUED", "PROVISIONING", "DRIVING_APP", "ADVANCING_CLOCK",
            "AWAITING_STRIPE", "COLLECTING_EVIDENCE", "VALIDATING",
            "COMPLETED", "INFRA_ERROR", "TIMED_OUT", "CANCELLED",
        ]),
        _status_enum("billing_run_verdict", [
            "NOT_EVALUATED", "PASS", "DEFECT", "INCONCLUSIVE",
        ]),
        _status_enum("billing_run_billing_status", [
            "NOT_ELIGIBLE", "ELIGIBLE", "LEDGERED", "REPORT_PENDING",
            "REPORTED", "RECONCILED", "BILLING_EXCEPTION",
        ]),
        _status_enum("billing_run_step_status", [
            "PENDING", "RUNNING", "SUCCEEDED", "FAILED", "UNKNOWN", "CANCELLED",
        ]),
        _status_enum("billing_run_attempt_status", [
            "RUNNING", "SUCCEEDED", "FAILED", "UNKNOWN", "CANCELLED",
        ]),
        _status_enum("billing_run_outbox_status", [
            "PENDING", "CLAIMED", "COMPLETED", "FAILED", "UNKNOWN", "DEAD_LETTERED",
        ]),
    ]


def _created_at():
    return sa.Column("created_at", sa.DateTime(timezone=True), nullable=False,
                     server_default=sa.func.now())


def _updated_at():
    return sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False,
                     server_default=sa.func.now())


def upgrade():
    # Enum types are created by CREATE TABLE for the first column using each
    # type (generic sa.Enum ignores create_type in SQLAlchemy 2.0), so no
    # separate CREATE TYPE step is needed here.

    def enum_col(name, enum_name, labels, **kwargs):
        return sa.Column(name, _status_enum(enum_name, labels), **kwargs)

    execution_labels = _enums()[0].enums
    verdict_labels = _enums()[1].enums
    billing_labels = _enums()[2].enums
    step_labels = _enums()[3].enums
    attempt_labels = _enums()[4].enums
    outbox_labels = _enums()[5].enums

    op.create_table(
        "billing_run",
        sa.Column("id", pg.UUID(as_uuid=True), primary_key=True),
        sa.Column("tenant_id", pg.UUID(as_uuid=True), sa.ForeignKey("tenant.id"), nullable=False),
        sa.Column("creation_id", sa.String(128), nullable=False),
        sa.Column("contract_id", sa.String(64), nullable=False),
        sa.Column("contract_version", sa.Integer(), nullable=False),
        sa.Column("scenario_id", sa.String(64), nullable=False),
        sa.Column("scenario_version", sa.Integer(), nullable=False),
        sa.Column("compiled_plan", pg.JSONB(), nullable=False),
        sa.Column("compiled_plan_sha256", sa.String(64), nullable=False),
        enum_col("execution_status", "billing_run_execution_status", execution_labels, nullable=False),
        enum_col("verdict", "billing_run_verdict", verdict_labels, nullable=False),
        enum_col("billing_status", "billing_run_billing_status", billing_labels, nullable=False),
        sa.Column("failure_classification", sa.String(64), nullable=True),
        _created_at(),
        _updated_at(),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        sa.ForeignKeyConstraint(
            ["tenant_id", "contract_id", "contract_version"],
            ["billing_contract_version.tenant_id", "billing_contract_version.contract_id",
             "billing_contract_version.version"],
            name="fk_billing_run_contract_version"),
        sa.ForeignKeyConstraint(
            ["tenant_id", "scenario_id", "scenario_version"],
            ["billing_scenario_version.tenant_id", "billing_scenario_version.scenario_id",
             "billing_scenario_version.version"],
            name="fk_billing_run_scenario_version"),
        sa.UniqueConstraint("tenant_id", "id", name="uq_billing_run_tenant_id"),
        sa.UniqueConstraint("tenant_id", "creation_id", name="uq_billing_run_tenant_creation"),
        sa.CheckConstraint("length(compiled_plan_sha256) = 64",
                           name="ck_billing_run_plan_sha256_length"),
    )
    op.create_index("ix_billing_run_tenant_status", "billing_run",
                    ["tenant_id", "execution_status"])
    op.create_index("ix_billing_run_tenant_created", "billing_run",
                    ["tenant_id", "created_at"])

    op.execute("""
        CREATE FUNCTION billing_reject_run_plan_change() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            IF NEW.tenant_id IS DISTINCT FROM OLD.tenant_id
               OR NEW.creation_id IS DISTINCT FROM OLD.creation_id
               OR NEW.contract_id IS DISTINCT FROM OLD.contract_id
               OR NEW.contract_version IS DISTINCT FROM OLD.contract_version
               OR NEW.scenario_id IS DISTINCT FROM OLD.scenario_id
               OR NEW.scenario_version IS DISTINCT FROM OLD.scenario_version
               OR NEW.compiled_plan IS DISTINCT FROM OLD.compiled_plan
               OR NEW.compiled_plan_sha256 IS DISTINCT FROM OLD.compiled_plan_sha256 THEN
                RAISE EXCEPTION 'Compiled billing run plan is immutable' USING ERRCODE = '23514';
            END IF;
            RETURN NEW;
        END;
        $$
    """)
    op.execute("""
        CREATE TRIGGER immutable_compiled_plan BEFORE UPDATE ON billing_run
        FOR EACH ROW EXECUTE FUNCTION billing_reject_run_plan_change()
    """)

    op.create_table(
        "billing_run_step",
        sa.Column("id", pg.UUID(as_uuid=True), primary_key=True),
        sa.Column("tenant_id", pg.UUID(as_uuid=True), nullable=False),
        sa.Column("run_id", pg.UUID(as_uuid=True), nullable=False),
        sa.Column("step_order", sa.Integer(), nullable=False),
        sa.Column("step_type", sa.String(64), nullable=False),
        sa.Column("operation_identity", sa.String(255), nullable=False),
        enum_col("execution_status", "billing_run_step_status", step_labels, nullable=False),
        sa.Column("attempt_count", sa.Integer(), nullable=False),
        sa.Column("last_error_classification", sa.String(64), nullable=True),
        sa.Column("last_error", sa.Text(), nullable=True),
        _created_at(),
        _updated_at(),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        sa.ForeignKeyConstraint(
            ["tenant_id", "run_id"], ["billing_run.tenant_id", "billing_run.id"],
            name="fk_billing_run_step_run"),
        sa.UniqueConstraint("tenant_id", "run_id", "id",
                            name="uq_billing_run_step_tenant_run_id"),
        sa.UniqueConstraint("run_id", "step_order", name="uq_billing_run_step_run_order"),
        sa.UniqueConstraint("operation_identity",
                            name="uq_billing_run_step_operation_identity"),
        sa.CheckConstraint("step_order > 0", name="ck_billing_run_step_positive_order"),
        sa.CheckConstraint("attempt_count >= 0", name="ck_billing_run_step_attempt_count"),
        sa.CheckConstraint(
            "step_type IN ('merchant_subscription_signup', "
            "'advance_clock_to_next_renewal', 'observe_subscription', "
            "'collect_invoice_evidence', 'assert_invoice_amount', "
            "'assert_invoice_currency', 'assert_payment_status', "
            "'assert_entitlement_status')",
            name="ck_billing_run_step_type"),
    )
    op.create_index("ix_billing_run_step_tenant_run", "billing_run_step",
                    ["tenant_id", "run_id"])

    op.create_table(
        "billing_run_attempt",
        sa.Column("id", pg.UUID(as_uuid=True), primary_key=True),
        sa.Column("tenant_id", pg.UUID(as_uuid=True), nullable=False),
        sa.Column("run_id", pg.UUID(as_uuid=True), nullable=False),
        sa.Column("step_id", pg.UUID(as_uuid=True), nullable=False),
        sa.Column("attempt_number", sa.Integer(), nullable=False),
        enum_col("status", "billing_run_attempt_status", attempt_labels, nullable=False),
        sa.Column("worker_id", sa.String(128), nullable=True),
        sa.Column("operation_identity", sa.String(255), nullable=False),
        sa.Column("error_classification", sa.String(64), nullable=True),
        sa.Column("error_message", sa.Text(), nullable=True),
        sa.Column("details", pg.JSONB(), nullable=True),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=False,
                  server_default=sa.func.now()),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        sa.ForeignKeyConstraint(
            ["tenant_id", "run_id"], ["billing_run.tenant_id", "billing_run.id"],
            name="fk_billing_run_attempt_run"),
        sa.ForeignKeyConstraint(
            ["tenant_id", "run_id", "step_id"],
            ["billing_run_step.tenant_id", "billing_run_step.run_id", "billing_run_step.id"],
            name="fk_billing_run_attempt_step"),
        sa.UniqueConstraint("tenant_id", "id", name="uq_billing_run_attempt_tenant_id"),
        sa.UniqueConstraint("step_id", "attempt_number",
                            name="uq_billing_run_attempt_step_number"),
        sa.CheckConstraint("attempt_number > 0",
                           name="ck_billing_run_attempt_positive_number"),
    )
    op.create_index("ix_billing_run_attempt_tenant_run", "billing_run_attempt",
                    ["tenant_id", "run_id"])

    op.create_table(
        "billing_run_evidence",
        sa.Column("id", pg.UUID(as_uuid=True), primary_key=True),
        sa.Column("tenant_id", pg.UUID(as_uuid=True), nullable=False),
        sa.Column("run_id", pg.UUID(as_uuid=True), nullable=False),
        sa.Column("step_id", pg.UUID(as_uuid=True), nullable=False),
        sa.Column("attempt_id", pg.UUID(as_uuid=True), nullable=True),
        sa.Column("source_system", sa.String(64), nullable=False),
        sa.Column("object_type", sa.String(64), nullable=False),
        sa.Column("external_id", sa.String(255), nullable=True),
        sa.Column("observed_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("api_version", sa.String(64), nullable=True),
        sa.Column("snapshot", pg.JSONB(), nullable=True),
        sa.Column("storage_reference", sa.String(512), nullable=True),
        sa.Column("content_hash", sa.String(64), nullable=False),
        _created_at(),
        sa.ForeignKeyConstraint(
            ["tenant_id", "run_id"], ["billing_run.tenant_id", "billing_run.id"],
            name="fk_billing_run_evidence_run"),
        sa.ForeignKeyConstraint(
            ["tenant_id", "run_id", "step_id"],
            ["billing_run_step.tenant_id", "billing_run_step.run_id", "billing_run_step.id"],
            name="fk_billing_run_evidence_step"),
        sa.ForeignKeyConstraint(
            ["tenant_id", "attempt_id"],
            ["billing_run_attempt.tenant_id", "billing_run_attempt.id"],
            name="fk_billing_run_evidence_attempt"),
        sa.CheckConstraint("length(content_hash) = 64",
                           name="ck_billing_run_evidence_hash_length"),
        sa.CheckConstraint("snapshot IS NOT NULL OR storage_reference IS NOT NULL",
                           name="ck_billing_run_evidence_has_content"),
    )
    op.create_index("ix_billing_run_evidence_tenant_run", "billing_run_evidence",
                    ["tenant_id", "run_id"])
    op.create_index("ix_billing_run_evidence_tenant_step", "billing_run_evidence",
                    ["tenant_id", "step_id"])

    op.create_table(
        "billing_run_outbox",
        sa.Column("id", pg.UUID(as_uuid=True), primary_key=True),
        sa.Column("command_identity", sa.String(255), nullable=False),
        sa.Column("tenant_id", pg.UUID(as_uuid=True), nullable=False),
        sa.Column("run_id", pg.UUID(as_uuid=True), nullable=False),
        sa.Column("step_id", pg.UUID(as_uuid=True), nullable=False),
        sa.Column("payload", pg.JSONB(), nullable=False),
        enum_col("status", "billing_run_outbox_status", outbox_labels, nullable=False),
        sa.Column("claimed_by", sa.String(128), nullable=True),
        sa.Column("claimed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("lease_expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("attempt_count", sa.Integer(), nullable=False),
        sa.Column("max_attempts", sa.Integer(), nullable=False),
        sa.Column("next_retry_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_error", sa.Text(), nullable=True),
        _created_at(),
        _updated_at(),
        sa.ForeignKeyConstraint(
            ["tenant_id", "run_id"], ["billing_run.tenant_id", "billing_run.id"],
            name="fk_billing_run_outbox_run"),
        sa.ForeignKeyConstraint(
            ["tenant_id", "run_id", "step_id"],
            ["billing_run_step.tenant_id", "billing_run_step.run_id", "billing_run_step.id"],
            name="fk_billing_run_outbox_step"),
        sa.UniqueConstraint("command_identity",
                            name="uq_billing_run_outbox_command_identity"),
        sa.CheckConstraint("attempt_count >= 0",
                           name="ck_billing_run_outbox_attempt_count"),
        sa.CheckConstraint("max_attempts > 0", name="ck_billing_run_outbox_max_attempts"),
    )
    op.create_index("ix_billing_run_outbox_status_lease", "billing_run_outbox",
                    ["status", "lease_expires_at"])
    op.create_index("ix_billing_run_outbox_status_retry", "billing_run_outbox",
                    ["status", "next_retry_at"])
    op.create_index("ix_billing_run_outbox_tenant_run", "billing_run_outbox",
                    ["tenant_id", "run_id"])


def downgrade():
    op.drop_table("billing_run_outbox")
    op.drop_table("billing_run_evidence")
    op.drop_table("billing_run_attempt")
    op.drop_table("billing_run_step")
    op.drop_table("billing_run")
    op.execute("DROP FUNCTION IF EXISTS billing_reject_run_plan_change()")
    for enum in _enums():
        op.execute(f"DROP TYPE IF EXISTS {enum.name}")
