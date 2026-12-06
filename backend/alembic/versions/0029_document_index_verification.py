"""Track verified legacy generations without inventing their indexing time.

Revision ID: 0029_document_index_verification
Revises: 0028_document_index_outbox
"""

from alembic import op
import sqlalchemy as sa

revision = "0029_document_index_verification"
down_revision = "0028_document_index_outbox"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Allow a generation to be verified when its original index time is unknown."""
    op.alter_column("document_search_index_state", "indexed_at",
                    existing_type=sa.DateTime(timezone=True), nullable=True)
    op.add_column("document_search_index_state",
                  sa.Column("verified_at", sa.DateTime(timezone=True)))
    op.execute("UPDATE document_search_index_state SET verified_at = indexed_at")


def downgrade() -> None:
    """Remove verification-only records before restoring the old schema."""
    op.execute("DELETE FROM document_search_index_state WHERE indexed_at IS NULL")
    op.drop_column("document_search_index_state", "verified_at")
    op.alter_column("document_search_index_state", "indexed_at",
                    existing_type=sa.DateTime(timezone=True), nullable=False)
