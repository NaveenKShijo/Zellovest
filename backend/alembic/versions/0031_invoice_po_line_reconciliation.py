"""Support reviewer mappings and audit findings for PO line items.

Revision ID: 0031_invoice_po_line_reconciliation
Revises: 0030_synthetic_product_forecasts
"""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


revision = "0031_invoice_po_line_reconciliation"
down_revision = "0030_synthetic_product_forecasts"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Add a PO-line exception type and preserve the linked PO line per finding."""
    op.execute("ALTER TYPE exception_rule ADD VALUE IF NOT EXISTS 'po_line'")
    op.add_column(
        "reconciliation_exceptions",
        sa.Column("po_line_id", postgresql.UUID(as_uuid=True), nullable=True),
    )
    op.create_foreign_key(
        "fk_reconciliation_exceptions_po_line",
        "reconciliation_exceptions",
        "po_line_items",
        ["po_line_id"],
        ["id"],
    )
    op.create_index(
        "ix_rec_po_line",
        "reconciliation_exceptions",
        ["tenant_id", "po_line_id"],
    )


def downgrade() -> None:
    """Remove PO-line exception references while keeping the additive enum value."""
    op.drop_index("ix_rec_po_line", table_name="reconciliation_exceptions")
    op.drop_constraint(
        "fk_reconciliation_exceptions_po_line",
        "reconciliation_exceptions",
        type_="foreignkey",
    )
    op.drop_column("reconciliation_exceptions", "po_line_id")
