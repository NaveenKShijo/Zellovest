"""Expose forecast method and input quality to downstream consumers.

Revision ID: 0027_seat_forecast_quality_metadata
Revises: 0026_cancel_inflight_document_deletion
"""

from alembic import op
import sqlalchemy as sa


revision = "0027_seat_forecast_quality_metadata"
down_revision = "0026_cancel_inflight_document_deletion"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Add tenant-owned inference provenance and backfill existing forecasts."""
    op.add_column(
        "seat_forecasts",
        sa.Column(
            "data_quality",
            sa.String(length=128),
            nullable=False,
            server_default="unknown",
        ),
    )
    op.add_column(
        "seat_forecasts",
        sa.Column(
            "method",
            sa.String(length=48),
            nullable=False,
            server_default="lightgbm",
        ),
    )
    op.add_column(
        "seat_forecasts",
        sa.Column(
            "forecast_confidence_tier",
            sa.String(length=16),
            nullable=False,
            server_default="medium",
        ),
    )
    op.execute(
        """
        UPDATE seat_forecasts
        SET forecast_confidence_tier = CASE
            WHEN confidence IS NULL THEN 'medium'
            WHEN confidence >= 0.8 THEN 'high'
            WHEN confidence >= 0.5 THEN 'medium'
            ELSE 'low'
        END
        """
    )


def downgrade() -> None:
    """Remove provenance columns after forecast consumers are rolled back."""
    op.drop_column("seat_forecasts", "forecast_confidence_tier")
    op.drop_column("seat_forecasts", "method")
    op.drop_column("seat_forecasts", "data_quality")
