"""Version AP audit results and separate reconciliation from invoice lifecycle.

Revision ID: 0025_versioned_ap_reconciliation
Revises: 0024_decision_packets
"""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


revision = "0025_versioned_ap_reconciliation"
down_revision = "0024_decision_packets"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Add reconciliation run history, state, and non-monetary measurements."""
    op.execute("ALTER TYPE exception_rule ADD VALUE IF NOT EXISTS 'line_amount'")
    op.execute("ALTER TYPE exception_rule ADD VALUE IF NOT EXISTS 'subtotal'")
    op.execute("ALTER TYPE exception_rule ADD VALUE IF NOT EXISTS 'invoice_total'")

    op.add_column(
        "invoices",
        sa.Column(
            "reconciliation_status",
            sa.String(length=24),
            nullable=False,
            server_default="pending",
        ),
    )
    op.create_index(
        "ix_invoices_reconciliation_status", "invoices", ["reconciliation_status"]
    )
    op.add_column(
        "contract_terms_versioned",
        sa.Column("escalation_mode", sa.String(length=16), nullable=False, server_default="cap"),
    )
    op.alter_column("reconciliation_exceptions", "contract_id", nullable=True)
    op.alter_column("reconciliation_exceptions", "contract_version_id", nullable=True)
    op.alter_column("reconciliation_exceptions", "contract_term_id", nullable=True)
    op.execute(
        """
        UPDATE invoices
        SET reconciliation_status = CASE
            WHEN metadata->>'commercial_review_reason' IS NOT NULL THEN 'needs_review'
            WHEN metadata->>'commercial_reconciled_at' IS NOT NULL THEN 'completed'
            ELSE 'pending'
        END
        """
    )

    op.create_table(
        "reconciliation_audit_runs",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("tenant_id", sa.String(length=128), nullable=False),
        sa.Column(
            "invoice_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("invoices.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("input_fingerprint", sa.String(length=64), nullable=False),
        sa.Column("rule_version", sa.String(length=32), nullable=False),
        sa.Column("status", sa.String(length=24), nullable=False),
        sa.Column("review_reason", sa.Text(), nullable=True),
        sa.Column("rule_results", sa.JSON(), nullable=True),
        sa.Column("exception_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column(
            "total_discrepancy_amount",
            sa.Numeric(14, 2),
            nullable=False,
            server_default="0",
        ),
        sa.Column(
            "started_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
    )
    op.create_index(
        "ix_reconciliation_audit_runs_tenant_id",
        "reconciliation_audit_runs",
        ["tenant_id"],
    )
    op.create_index(
        "ix_recon_runs_invoice_created",
        "reconciliation_audit_runs",
        ["tenant_id", "invoice_id", "created_at"],
    )
    op.create_index(
        "ix_recon_runs_fingerprint",
        "reconciliation_audit_runs",
        ["tenant_id", "invoice_id", "input_fingerprint"],
    )
    op.add_column(
        "invoices",
        sa.Column("current_reconciliation_run_id", postgresql.UUID(as_uuid=True), nullable=True),
    )
    op.create_foreign_key(
        "fk_invoices_current_reconciliation_run",
        "invoices",
        "reconciliation_audit_runs",
        ["current_reconciliation_run_id"],
        ["id"],
    )
    op.create_index(
        "ix_invoices_current_reconciliation_run_id",
        "invoices",
        ["current_reconciliation_run_id"],
    )

    op.add_column(
        "reconciliation_exceptions",
        sa.Column(
            "audit_run_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("reconciliation_audit_runs.id"),
            nullable=True,
        ),
    )
    op.add_column(
        "reconciliation_exceptions",
        sa.Column("measurement_variance", sa.Numeric(14, 2), nullable=True),
    )
    op.add_column(
        "reconciliation_exceptions", sa.Column("variance_unit", sa.String(length=16), nullable=True)
    )
    op.create_index(
        "ix_rec_audit_run", "reconciliation_exceptions", ["tenant_id", "audit_run_id"]
    )


def downgrade() -> None:
    """Remove empty audit-run schema while retaining additive enum labels."""
    op.execute(
        """
        DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM reconciliation_audit_runs) THEN
                RAISE EXCEPTION 'Cannot downgrade while reconciliation audit history exists';
            END IF;
            IF EXISTS (
                SELECT 1 FROM reconciliation_exceptions
                WHERE contract_id IS NULL
                   OR contract_version_id IS NULL
                   OR contract_term_id IS NULL
            ) THEN
                RAISE EXCEPTION 'Cannot downgrade while exceptions lack contract links';
            END IF;
        END $$;
        """
    )
    op.drop_index("ix_rec_audit_run", table_name="reconciliation_exceptions")
    op.drop_column("reconciliation_exceptions", "variance_unit")
    op.drop_column("reconciliation_exceptions", "measurement_variance")
    op.drop_column("reconciliation_exceptions", "audit_run_id")
    op.drop_index("ix_invoices_current_reconciliation_run_id", table_name="invoices")
    op.drop_constraint(
        "fk_invoices_current_reconciliation_run", "invoices", type_="foreignkey"
    )
    op.drop_column("invoices", "current_reconciliation_run_id")
    op.drop_index("ix_recon_runs_fingerprint", table_name="reconciliation_audit_runs")
    op.drop_index("ix_recon_runs_invoice_created", table_name="reconciliation_audit_runs")
    op.drop_index("ix_reconciliation_audit_runs_tenant_id", table_name="reconciliation_audit_runs")
    op.drop_table("reconciliation_audit_runs")
    op.drop_index("ix_invoices_reconciliation_status", table_name="invoices")
    op.drop_column("invoices", "reconciliation_status")
    op.drop_column("contract_terms_versioned", "escalation_mode")
    op.alter_column("reconciliation_exceptions", "contract_id", nullable=False)
    op.alter_column("reconciliation_exceptions", "contract_version_id", nullable=False)
    op.alter_column("reconciliation_exceptions", "contract_term_id", nullable=False)
