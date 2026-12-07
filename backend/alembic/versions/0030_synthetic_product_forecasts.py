"""Persist product-level forecasts generated from synthetic scenarios.

Revision ID: 0030_synthetic_product_forecasts
Revises: 0029_document_index_verification
"""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import UUID

revision = "0030_synthetic_product_forecasts"
down_revision = "0029_document_index_verification"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Create a separate store for simulated product recommendations."""
    op.create_table(
        "synthetic_product_forecasts",
        sa.Column("id", UUID(as_uuid=True), primary_key=True),
        sa.Column("tenant_id", sa.String(128), nullable=False),
        sa.Column("contract_id", UUID(as_uuid=True),
                  sa.ForeignKey("contracts.id", ondelete="CASCADE"), nullable=False),
        sa.Column("contract_line_id", UUID(as_uuid=True),
                  sa.ForeignKey("contract_lines.id", ondelete="CASCADE"), nullable=False),
        sa.Column("contract_term_id", UUID(as_uuid=True),
                  sa.ForeignKey("contract_terms_versioned.id", ondelete="CASCADE"), nullable=False),
        sa.Column("renewal_date", sa.Date(), nullable=False),
        sa.Column("forecast_date", sa.Date(), nullable=False),
        sa.Column("horizon_days", sa.Integer(), nullable=False),
        sa.Column("current_seats", sa.Integer(), nullable=False),
        sa.Column("recommended_seats", sa.Integer(), nullable=False),
        sa.Column("model_version", sa.String(128), nullable=False),
        sa.Column("scenario_seed", sa.BigInteger(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True),
                  server_default=sa.func.now(), nullable=False),
        sa.UniqueConstraint("tenant_id", "contract_line_id", name="uq_synthetic_forecast_line"),
    )
    op.create_index(
        "ix_synthetic_forecast_tenant_contract", "synthetic_product_forecasts",
        ["tenant_id", "contract_id"],
    )


def downgrade() -> None:
    """Remove simulated forecasts."""
    op.drop_index("ix_synthetic_forecast_tenant_contract", table_name="synthetic_product_forecasts")
    op.drop_table("synthetic_product_forecasts")
