"""Keep a hidden cancellation tombstone while document cleanup completes.

Revision ID: 0026_cancel_inflight_document_deletion
Revises: 0025_versioned_ap_reconciliation
"""

from alembic import op
import sqlalchemy as sa


revision = "0026_cancel_inflight_document_deletion"
down_revision = "0025_versioned_ap_reconciliation"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Add deletion state and durable remote-cleanup identifiers to uploads."""
    op.add_column(
        "uploads",
        sa.Column("deletion_requested_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        "uploads",
        sa.Column("deletion_cleanup_gcs_keys", sa.JSON(), nullable=True),
    )
    op.add_column(
        "uploads",
        sa.Column("deletion_cleanup_document_ids", sa.JSON(), nullable=True),
    )
    op.add_column(
        "uploads",
        sa.Column(
            "deletion_refresh_contract_products",
            sa.Boolean(),
            nullable=False,
            server_default=sa.false(),
        ),
    )
    op.create_index(
        "ix_uploads_deletion_requested_at",
        "uploads",
        ["deletion_requested_at"],
    )


def downgrade() -> None:
    """Remove deletion metadata only when no cleanup tombstones remain."""
    op.execute(
        """
        DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM uploads WHERE deletion_requested_at IS NOT NULL) THEN
                RAISE EXCEPTION 'Cannot downgrade while document cleanup is pending';
            END IF;
        END $$;
        """
    )
    op.drop_index("ix_uploads_deletion_requested_at", table_name="uploads")
    op.drop_column("uploads", "deletion_cleanup_document_ids")
    op.drop_column("uploads", "deletion_cleanup_gcs_keys")
    op.drop_column("uploads", "deletion_refresh_contract_products")
    op.drop_column("uploads", "deletion_requested_at")
