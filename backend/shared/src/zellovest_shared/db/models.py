"""PostgreSQL operational schema (SQLAlchemy 2.0 typed ORM).

Tables live in split modules re-exported here so ``alembic/env.py`` keeps a
single ``Base.metadata`` import:
- ``core`` (migration 0006): tenants, departments, locations,
  business_entities, merchants, vendors, employees, ramp_cards,
  software_catalog.
- ``transact`` (migration 0007): documents, contracts, POs, invoices,
  card transactions.
- ``intelligence`` (migration 0008): Okta apps/groups, licenses, usage,
  reconciliation, maverick alerts, forecasts, workflows, savings, audit.
- Below (migrations 0001-0005): tenant_integrations,
  ingestion_sync_checkpoints, users, invitations, uploads.

Single-tenant isolation: each deployment owns its database; every table
leads with ``tenant_id`` (see ``PRD.md`` 28.1/28.2).
"""

import enum
import uuid
from datetime import datetime

from sqlalchemy import (
    BigInteger,
    Boolean,
    DateTime,
    Enum,
    ForeignKey,
    Index,
    LargeBinary,
    Numeric,
    String,
    Text,
    UniqueConstraint,
    func,
)
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column
from sqlalchemy.types import JSON

from zellovest_shared.db.base import Base


class DocumentIndexRequest(Base):
    """Durable, coalesced request to synchronize one document's search index."""

    __tablename__ = "document_index_requests"

    document_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("documents.id", ondelete="CASCADE"), primary_key=True
    )
    tenant_id: Mapped[str] = mapped_column(String(128), nullable=False, index=True)
    revision: Mapped[int] = mapped_column(BigInteger, nullable=False, default=1)
    requested_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    next_attempt_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class DocumentSearchIndexState(Base):
    """Last published or independently verified source generation."""

    __tablename__ = "document_search_index_state"

    document_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("documents.id", ondelete="CASCADE"), primary_key=True
    )
    tenant_id: Mapped[str] = mapped_column(String(128), nullable=False, index=True)
    source_version: Mapped[str] = mapped_column(String(64), nullable=False)
    indexed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    verified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class ConnectionStatus(str, enum.Enum):
    """OAuth connection lifecycle state."""

    ACTIVE = "ACTIVE"
    EXPIRED = "EXPIRED"
    REVOKED = "REVOKED"


def is_integration_token_expired(
    token_expires_at: datetime | None, *, skew_seconds: int = 60
) -> bool:
    """Return True when a stored OAuth access-token expiry has passed.

    Args:
        token_expires_at: Stored expiry (naive assumed UTC); None means unknown.
        skew_seconds: Clock-skew grace window before treating as expired.

    Returns:
        True when the token should be treated as expired and the user
        prompted to reconnect (or a refresh attempted first).
    """
    from datetime import UTC, timedelta

    if token_expires_at is None:
        return False
    aware = token_expires_at if token_expires_at.tzinfo else token_expires_at.replace(
        tzinfo=UTC
    )
    return aware <= datetime.now(UTC) + timedelta(seconds=skew_seconds)


def effective_connection_status(
    stored: ConnectionStatus | str,
    token_expires_at: datetime | None,
    refresh_token_available: bool = False,
) -> ConnectionStatus:
    """Derive the user-facing status, folding wall-clock expiry over storage.

    The DB row is only flipped to EXPIRED/REVOKED when a worker observes an
    auth failure. An expired access token remains ACTIVE when a usable
    refresh token is available; the provider token can be renewed silently.

    Args:
        stored: Persisted connection status value.
        token_expires_at: Stored access-token expiry, if known.
        refresh_token_available: Whether the encrypted refresh credential
            can be decrypted and is non-empty.

    Returns:
        Effective status for API responses and UI gating.
    """
    raw = stored.value if isinstance(stored, ConnectionStatus) else str(stored).upper()
    if raw == ConnectionStatus.REVOKED.value:
        return ConnectionStatus.REVOKED
    if raw == ConnectionStatus.EXPIRED.value:
        return ConnectionStatus.EXPIRED
    if raw == ConnectionStatus.ACTIVE.value and refresh_token_available:
        return ConnectionStatus.ACTIVE
    if is_integration_token_expired(token_expires_at):
        return ConnectionStatus.EXPIRED
    return ConnectionStatus.ACTIVE


class SyncStatus(str, enum.Enum):
    """Sync execution state machine."""

    PENDING = "PENDING"
    RUNNING = "RUNNING"
    SUCCESS = "SUCCESS"
    FAILED = "FAILED"


class EntityType(str, enum.Enum):
    """External entity under ingestion."""

    CARD_TRANSACTIONS = "card_transactions"
    BILLS = "bills"
    EVENTS = "events"
    INVOICES = "invoices"
    CONTRACTS = "contracts"
    DOCUMENTS = "documents"
    RAMP_USERS = "ramp_users"
    RAMP_DEPARTMENTS = "ramp_departments"
    RAMP_MERCHANTS = "ramp_merchants"
    RAMP_VENDORS = "ramp_vendors"
    OKTA_APPS = "okta_apps"
    OKTA_GROUPS = "okta_groups"


class SyncMode(str, enum.Enum):
    """How the sync was triggered."""

    EVENT_TRIGGERED = "event_triggered"
    INCREMENTAL = "incremental"
    SCHEDULED = "scheduled"
    BACKFILL = "backfill"


class TenantIntegration(Base):
    """Encrypted OAuth credentials for one tenant deployment.

    One row per (tenant, provider): ``tenant_id`` alone is NOT unique so a
    single-tenant deployment can hold both ``ramp`` and ``google_drive``
    credentials side by side (see ``uq_integrations_tenant_provider``).
    """

    __tablename__ = "tenant_integrations"
    __table_args__ = (
        UniqueConstraint("tenant_id", "provider", name="uq_integrations_tenant_provider"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[str] = mapped_column(String(128), nullable=False, index=True)
    provider: Mapped[str] = mapped_column(String(64), nullable=False, default="ramp")
    encrypted_access_token: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)
    encrypted_refresh_token: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)
    # 12-byte GCM nonce for the ACCESS token (column renamed from
    # encryption_nonce in migration 0009). The refresh token has its own
    # nonce (refresh_nonce): pre-0009 rows stored only one nonce, so their
    # refresh ciphertext is undecryptable and those tenants must Reconnect
    # once the access token expires.
    access_nonce: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)
    refresh_nonce: Mapped[bytes | None] = mapped_column(LargeBinary, nullable=True)
    token_expires_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    connection_status: Mapped[ConnectionStatus] = mapped_column(
        Enum(ConnectionStatus, name="connection_status"),
        nullable=False,
        default=ConnectionStatus.ACTIVE,
    )
    scopes: Mapped[list[str] | None] = mapped_column(JSON, nullable=True)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()
    )


class IngestionSyncCheckpoint(Base):
    """Sync execution checkpoint with cursor pagination and audit trail."""

    __tablename__ = "ingestion_sync_checkpoints"
    __table_args__ = (UniqueConstraint("event_id", name="uq_checkpoints_event_id"),)

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    sync_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), unique=True, nullable=False, default=uuid.uuid4, index=True
    )
    tenant_id: Mapped[str] = mapped_column(String(128), nullable=False, index=True)
    entity_type: Mapped[EntityType] = mapped_column(
        Enum(EntityType, name="entity_type", values_callable=lambda x: [e.value for e in x]),
        nullable=False,
    )
    mode: Mapped[SyncMode] = mapped_column(
        Enum(SyncMode, name="sync_mode", values_callable=lambda x: [e.value for e in x]),
        nullable=False,
        default=SyncMode.INCREMENTAL,
    )
    status: Mapped[SyncStatus] = mapped_column(
        Enum(SyncStatus, name="sync_status"), nullable=False, default=SyncStatus.PENDING, index=True
    )
    cursor_token: Mapped[str | None] = mapped_column(Text, nullable=True)
    last_success_cursor: Mapped[str | None] = mapped_column(Text, nullable=True)
    # Webhook idempotency: external event id; NULL for polling/manual syncs.
    event_id: Mapped[str | None] = mapped_column(String(256), nullable=True)
    date_from: Mapped[str | None] = mapped_column(String(32), nullable=True)
    date_to: Mapped[str | None] = mapped_column(String(32), nullable=True)
    error_log: Mapped[str | None] = mapped_column(Text, nullable=True)
    attempt_count: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()
    )


class User(Base):
    """Local user identity for custom email/password authentication.

    Replaces the outsourced WSO2/Asgardeo user store. V1 is deliberately
    minimal: single-tenant deployment, single role
    (``procurement_member``) for every row. Passwords are never stored —
    only the bcrypt PHC hash (salt + cost embedded).
    """

    __tablename__ = "users"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    tenant_id: Mapped[str] = mapped_column(
        String(128), nullable=False, default="default-org", index=True
    )
    email: Mapped[str] = mapped_column(String(320), nullable=False, unique=True, index=True)
    name: Mapped[str] = mapped_column(String(256), nullable=False, default="")
    password_hash: Mapped[str] = mapped_column(Text, nullable=False)
    role: Mapped[str] = mapped_column(String(64), nullable=False, default="procurement_member")
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    # Sandbox flag: the public demo account explores but may not invite.
    is_demo: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()
    )


class Invitation(Base):
    """Single-use invitation for onboarding without public signup.

    Flow: an authenticated member creates an invite for an email; the
    server generates a 256-bit random token, stores only its SHA-256
    hash, and returns one invite link. The invitee opens the link and
    sets name + password, which creates their ``users`` row and marks
    the invite accepted. Expiry + single-use bound the window.
    """

    __tablename__ = "invitations"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[str] = mapped_column(
        String(128), nullable=False, default="default-org", index=True
    )
    email: Mapped[str] = mapped_column(String(320), nullable=False, index=True)
    token_hash: Mapped[str] = mapped_column(String(64), nullable=False, unique=True, index=True)
    invited_by_user_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), nullable=True
    )
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    accepted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class PasswordResetToken(Base):
    """Single-use, expiring credential reset token; only its digest is stored."""

    __tablename__ = "password_reset_tokens"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    token_hash: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class UploadStatus(enum.StrEnum):
    """Manual-upload staging lifecycle for direct-to-GCS flow."""

    PENDING = "pending"        # init signed, PUT not yet verified
    STAGED = "staged"          # complete verified, Celery enqueued
    PROCESSING = "processing"  # worker picked up
    COMPLETED = "completed"
    FAILED = "failed"


class Upload(Base):
    """Staging lease for one direct-to-GCS manual upload.

    One row per file: frontend calls one ``POST /uploads/init`` per
    ``File`` (see ``UploadProvider.tsx``), so 10 simultaneous drops =
    10 rows, no locking — uniqueness comes from server-generated
    ``id`` + ``gcs_key`` (uuid embedded in path).
    ``complete`` must look up this row and use *its* ``gcs_key``/
    ``tenant_id`` — never a client-supplied key.
    """

    __tablename__ = "uploads"
    __table_args__ = (
        UniqueConstraint("gcs_key", name="uq_uploads_gcs_key"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    tenant_id: Mapped[str] = mapped_column(String(128), nullable=False, index=True)
    vendor_id: Mapped[str | None] = mapped_column(String(128), nullable=True, index=True)
    filename: Mapped[str] = mapped_column(String(255), nullable=False)
    gcs_key: Mapped[str] = mapped_column(Text, nullable=False, unique=True)
    mime_type: Mapped[str] = mapped_column(String(128), nullable=False)
    size_expected: Mapped[int] = mapped_column(BigInteger, nullable=False)
    document_type: Mapped[str] = mapped_column(String(32), nullable=False, default="other")
    document_type_confidence: Mapped[float | None] = mapped_column(
        Numeric(5, 4), nullable=True
    )
    classification_method: Mapped[str | None] = mapped_column(String(32), nullable=True)
    status: Mapped[UploadStatus] = mapped_column(
        Enum(UploadStatus, name="upload_status",
             values_callable=lambda x: [e.value for e in x]),
        nullable=False, default=UploadStatus.PENDING, index=True,
    )
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    expires_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    deletion_requested_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True, index=True
    )
    deletion_cleanup_gcs_keys: Mapped[list[str] | None] = mapped_column(JSON, nullable=True)
    deletion_cleanup_document_ids: Mapped[list[str] | None] = mapped_column(JSON, nullable=True)
    deletion_refresh_contract_products: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default="false"
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False,
        server_default=func.now(), onupdate=func.now(),
    )


class ExtractionArtifact(Base):
    """Persisted extraction output metadata for one processed upload.

    The bulky extraction payload (full text, pages, blocks, tables,
    provenance chain) lives in GCS under ``artifact_gcs_key`` (PRD §27.5.4
    "Extracted OCR artifacts"); this row stores the queryable metadata plus
    the first ~4k chars of extracted text as the Stage-2 Jev classification
    working set (so classification is a pure Postgres read).

    One row per upload: the row is upserted by the document worker when
    ``process_document`` finishes extraction, then updated in place by
    ``classify_upload`` when Stage-2 classification lands.
    """

    __tablename__ = "extraction_artifacts"
    __table_args__ = (
        UniqueConstraint("upload_id", name="uq_extraction_artifacts_upload_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    tenant_id: Mapped[str] = mapped_column(String(128), nullable=False, index=True)
    upload_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("uploads.id", ondelete="CASCADE"),
        nullable=False,
    )
    source_gcs_key: Mapped[str] = mapped_column(Text, nullable=False)
    artifact_gcs_key: Mapped[str | None] = mapped_column(Text, nullable=True)
    route: Mapped[str | None] = mapped_column(String(32), nullable=True)
    file_type: Mapped[str | None] = mapped_column(String(32), nullable=True)
    text_chars: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    extraction_method: Mapped[str] = mapped_column(
        String(64), nullable=False, default="unknown"
    )
    extraction_confidence: Mapped[float | None] = mapped_column(
        Numeric(5, 4), nullable=True
    )
    text_snippet: Mapped[str] = mapped_column(Text, nullable=False, default="")
    classification: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    review_status: Mapped[str | None] = mapped_column(String(16), nullable=True)
    review_data: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False,
        server_default=func.now(), onupdate=func.now(),
    )


class RAGEvaluationRecord(Base):
    """Stored LLM-judge metrics for comparing RAG runs without retaining content."""

    __tablename__ = "rag_evaluation_results"
    __table_args__ = (
        UniqueConstraint("tenant_id", "run_id", "question_hash", name="uq_rag_eval_run_question"),
        Index("ix_rag_eval_tenant_created", "tenant_id", "created_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[str] = mapped_column(String(128), nullable=False, index=True)
    run_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    evaluator_model: Mapped[str] = mapped_column(String(256), nullable=False)
    question_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    source_document_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    scores: Mapped[dict] = mapped_column(JSON, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


# --- Split modules (migrations 0006-0008). Imported for side effect so the
# tables register on Base.metadata; re-exported for convenient imports. ---
from zellovest_shared.db.core import (  # noqa: E402,F401
    BusinessEntity,
    Department,
    Employee,
    Location,
    Merchant,
    RampCard,
    SoftwareCatalog,
    Tenant,
    Vendor,
)
from zellovest_shared.db.intelligence import (  # noqa: E402,F401
    AlertStatus,
    AuditEvent,
    ContractProductProfile,
    ExceptionRule,
    ExceptionStatus,
    LicenseAssignment,
    MaverickAlert,
    OktaApp,
    OktaGroup,
    OktaGroupMembership,
    ReconciliationException,
    ReconciliationAuditRun,
    RiskClass,
    SavingsKind,
    SavingsLedgerEntry,
    SavingsStatus,
    SeatForecast,
    UsageEvent,
    Workflow,
    WorkflowStatus,
    WorkflowType,
)
from zellovest_shared.db.conversations import (  # noqa: E402,F401
    AskAiConversation,
    AskAiMessage,
)
from zellovest_shared.db.transact import (  # noqa: E402,F401
    CardTransaction,
    Contract,
    ContractChangeType,
    ContractLine,
    ContractStatus,
    ContractTermsVersion,
    ContractVersion,
    DocStatus,
    DocType,
    Document,
    ExtractionProvenance,
    Invoice,
    InvoiceLineItem,
    InvoiceStatus,
    POLineItem,
    POStatus,
    PurchaseOrder,
    TxnSource,
)
