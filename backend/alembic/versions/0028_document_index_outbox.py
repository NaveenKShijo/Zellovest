"""Persist document index requests alongside authoritative metadata changes.

Revision ID: 0028_document_index_outbox
Revises: 0027_seat_forecast_quality_metadata
"""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "0028_document_index_outbox"
down_revision = "0027_seat_forecast_quality_metadata"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Install a coalescing outbox and transactional metadata triggers."""
    op.create_table(
        "document_index_requests",
        sa.Column("document_id", postgresql.UUID(as_uuid=True),
                  sa.ForeignKey("documents.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("tenant_id", sa.String(128), nullable=False),
        sa.Column("revision", sa.BigInteger(), nullable=False, server_default="1"),
        sa.Column("requested_at", sa.DateTime(timezone=True), nullable=False,
                  server_default=sa.func.now()),
        sa.Column("next_attempt_at", sa.DateTime(timezone=True)),
    )
    op.create_index("ix_document_index_requests_tenant_id", "document_index_requests",
                    ["tenant_id"])
    op.create_table(
        "document_search_index_state",
        sa.Column("document_id", postgresql.UUID(as_uuid=True),
                  sa.ForeignKey("documents.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("tenant_id", sa.String(128), nullable=False),
        sa.Column("source_version", sa.String(64), nullable=False),
        sa.Column("indexed_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_document_search_index_state_tenant_id", "document_search_index_state",
                    ["tenant_id"])
    op.execute("""
        CREATE FUNCTION request_document_index(p_tenant text, p_document uuid)
        RETURNS void LANGUAGE plpgsql AS $$
        BEGIN
          INSERT INTO document_index_requests(document_id, tenant_id, revision, requested_at)
          VALUES (p_document, p_tenant, 1, now())
          ON CONFLICT (document_id) DO UPDATE SET
            tenant_id = EXCLUDED.tenant_id,
            revision = document_index_requests.revision + 1,
            requested_at = now(), next_attempt_at = NULL;
        END $$;
    """)
    op.execute("""
        CREATE FUNCTION document_index_changed() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
          PERFORM request_document_index(NEW.tenant_id, NEW.id);
          RETURN NEW;
        END $$;
        CREATE TRIGGER document_index_changed AFTER INSERT OR UPDATE ON documents
        FOR EACH ROW EXECUTE FUNCTION document_index_changed();
    """)
    op.execute("""
        CREATE FUNCTION artifact_index_changed() RETURNS trigger LANGUAGE plpgsql AS $$
        DECLARE doc record;
        BEGIN
          FOR doc IN SELECT id, tenant_id FROM documents
                     WHERE upload_id = NEW.upload_id AND tenant_id = NEW.tenant_id LOOP
            PERFORM request_document_index(doc.tenant_id, doc.id);
          END LOOP;
          RETURN NEW;
        END $$;
        CREATE TRIGGER artifact_index_changed AFTER INSERT OR UPDATE ON extraction_artifacts
        FOR EACH ROW EXECUTE FUNCTION artifact_index_changed();
    """)
    op.execute("""
        CREATE FUNCTION vendor_index_changed() RETURNS trigger LANGUAGE plpgsql AS $$
        DECLARE doc record;
        BEGIN
          IF OLD.name IS DISTINCT FROM NEW.name THEN
            FOR doc IN SELECT id, tenant_id FROM documents
                       WHERE vendor_id = NEW.id AND tenant_id = NEW.tenant_id LOOP
              PERFORM request_document_index(doc.tenant_id, doc.id);
            END LOOP;
          END IF;
          RETURN NEW;
        END $$;
        CREATE TRIGGER vendor_index_changed AFTER UPDATE OF name ON vendors
        FOR EACH ROW EXECUTE FUNCTION vendor_index_changed();
    """)


def downgrade() -> None:
    """Remove the indexing outbox and its triggers."""
    op.execute("DROP TRIGGER vendor_index_changed ON vendors")
    op.execute("DROP FUNCTION vendor_index_changed()")
    op.execute("DROP TRIGGER artifact_index_changed ON extraction_artifacts")
    op.execute("DROP FUNCTION artifact_index_changed()")
    op.execute("DROP TRIGGER document_index_changed ON documents")
    op.execute("DROP FUNCTION document_index_changed()")
    op.execute("DROP FUNCTION request_document_index(text, uuid)")
    op.drop_index("ix_document_index_requests_tenant_id", table_name="document_index_requests")
    op.drop_table("document_index_requests")
    op.drop_index("ix_document_search_index_state_tenant_id",
                  table_name="document_search_index_state")
    op.drop_table("document_search_index_state")
