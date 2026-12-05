"""Maintenance tasks: expired upload-lease janitor.

Two-phase cleanup lifecycle:
1. Mark expired pending leases as ``failed`` (Celery Beat, every 1 min):
   When ``expires_at < now()``, pending leases are updated to ``status = 'failed'``
   with ``error = 'lease expired before complete'``. This ensures the UI and queries
   immediately reflect that the signed-URL has expired.
2. Purge expired leases (Celery Beat, every 15 min):
   Deletes abandoned upload leases whose signed-URL expired more than one hour ago
   (``expires_at < now() - INTERVAL '1 hour'`` and ``status IN ('pending', 'failed')``),
   including best-effort removal of their orphaned GCS blobs. Staged, processing,
   and completed rows (as well as pipeline documents where expires_at is None)
   are never touched.

DELETE is idempotent, so Beat redelivery and task retries are safe.
"""

from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

from sqlalchemy import or_, select, text
from sqlalchemy.orm import Session
from zellovest_shared.db.models import Upload as UploadRow
from zellovest_shared.db.session import get_sync_engine
from zellovest_shared.logging_conf import get_logger
from zellovest_shared.workers.gcs_client import GcsStorageReader

from zellovest_workers.celery_app import QUEUE_INGESTION, celery_app

logger = get_logger(__name__)
_DELETE_TOMBSTONE_GRACE = timedelta(hours=24)


def _refresh_contract_product_catalog(tenant_id: str) -> dict[str, int]:
    """Rebuild tenant contract search vectors from the remaining ledger rows."""
    from zellovest_shared.maverick.catalog_matcher import sync_active_contract_products

    with Session(get_sync_engine()) as session:
        return sync_active_contract_products(session, tenant_id)

MARK_EXPIRED_UPLOADS_SQL = (
    "UPDATE uploads "
    "SET status = 'failed', "
    "    error = 'lease expired before complete', "
    "    updated_at = now() "
    "WHERE status = 'pending' AND deletion_requested_at IS NULL AND expires_at < now()"
)

SELECT_EXPIRED_UPLOADS_SQL = (
    "SELECT gcs_key FROM uploads "
    "WHERE expires_at IS NOT NULL "
    "  AND deletion_requested_at IS NULL "
    "  AND expires_at < now() - INTERVAL '1 hour' "
    "  AND status IN ('pending', 'failed') "
    "LIMIT :batch_size"
)

PURGE_EXPIRED_UPLOADS_SQL = (
    "DELETE FROM uploads "
    "WHERE ctid IN ("
    "SELECT ctid FROM uploads "
    "WHERE expires_at IS NOT NULL "
    "  AND deletion_requested_at IS NULL "
    "  AND expires_at < now() - INTERVAL '1 hour' "
    "  AND status IN ('pending', 'failed') "
    "LIMIT :batch_size)"
)


def mark_expired_upload_rows() -> int:
    """Mark any pending upload lease whose expires_at has passed as failed.

    Returns:
        Count of rows marked failed.
    """
    engine = get_sync_engine()
    with engine.begin() as conn:
        result = conn.execute(text(MARK_EXPIRED_UPLOADS_SQL))
        marked = result.rowcount or 0
    return marked


@celery_app.task(
    name="zellovest.workers.tasks.maintenance.mark_expired_uploads",
    queue=QUEUE_INGESTION,
    max_retries=3,
)
def mark_expired_uploads() -> dict[str, Any]:
    """Celery Beat entrypoint: mark expired pending uploads as failed.

    Returns:
        Dict with marked row count.
    """
    try:
        marked = mark_expired_upload_rows()
    except Exception as exc:
        logger.error(
            "uploads_mark_expired_failed",
            error_class=type(exc).__name__,
        )
        raise
    if marked > 0:
        logger.info("uploads_mark_expired_complete", marked=marked)
    return {"marked": marked}


def purge_expired_upload_rows(batch_size: int = 1000) -> dict[str, int]:
    """Delete one bounded batch of expired pending/failed leases + orphan blobs.

    Leases must have expired more than 1 hour ago.
    Blob cleanup is best-effort: GCS failures are logged and counted,
    never fail the purge.

    Args:
        batch_size: Maximum rows to delete in this run.

    Returns:
        Dict with deleted row count and removed orphan blob count.
    """
    from zellovest_shared.config import get_settings

    # Mark any newly expired leases first
    mark_expired_upload_rows()

    engine = get_sync_engine()
    with engine.begin() as conn:
        keys = [
            row[0]
            for row in conn.execute(text(SELECT_EXPIRED_UPLOADS_SQL), {"batch_size": batch_size})
        ]
        result = conn.execute(
            text(PURGE_EXPIRED_UPLOADS_SQL),
            {"batch_size": batch_size},
        )
        deleted = result.rowcount or 0
    orphans_removed = 0
    if keys:
        bucket = get_settings().gcs_raw_bucket
        reader = GcsStorageReader()
        for key in keys:
            try:
                if reader.delete_object(bucket=bucket, key=key):
                    orphans_removed += 1
            except Exception as exc:
                logger.warning(
                    "purge_orphan_delete_failed",
                    key=key,
                    error_class=type(exc).__name__,
                )
    return {"deleted": deleted, "orphans_removed": orphans_removed}


def _finalize_deleted_upload(tenant_id: str, upload_id: str) -> bool:
    """Remove a cancellation tombstone after cleanup and signed-URL expiry."""
    try:
        key = UUID(upload_id)
    except ValueError:
        logger.warning("deleted_upload_bad_id", tenant_id=tenant_id, upload_id=upload_id)
        return True
    with Session(get_sync_engine()) as session:
        row = session.execute(
            select(UploadRow)
            .where(
                UploadRow.id == key,
                UploadRow.tenant_id == tenant_id,
                UploadRow.deletion_requested_at.is_not(None),
            )
            .with_for_update()
        ).scalar_one_or_none()
        if row is None:
            return True
        expires_at = row.expires_at
        if expires_at is not None and expires_at.tzinfo is None:
            expires_at = expires_at.replace(tzinfo=UTC)
        deletion_at = row.deletion_requested_at
        if deletion_at is None:
            return True
        if deletion_at.tzinfo is None:
            deletion_at = deletion_at.replace(tzinfo=UTC)
        deletion_ready_at = deletion_at + _DELETE_TOMBSTONE_GRACE
        if expires_at is not None:
            deletion_ready_at = max(deletion_ready_at, expires_at)
        if deletion_ready_at > datetime.now(UTC):
            return False
        session.delete(row)
        session.commit()
    logger.info(
        "deleted_upload_tombstone_removed",
        tenant_id=tenant_id,
        upload_id=upload_id,
    )
    return True


def purge_cancelled_upload_rows(batch_size: int = 250) -> dict[str, int]:
    """Retry GCS/vector cleanup after signed URLs expire, then remove tombstones."""
    from zellovest_shared.config import get_settings

    now = datetime.now(UTC)
    retention_cutoff = now - _DELETE_TOMBSTONE_GRACE
    with Session(get_sync_engine()) as session:
        rows = session.execute(
            select(UploadRow)
            .where(
                UploadRow.deletion_requested_at.is_not(None),
                UploadRow.deletion_requested_at <= retention_cutoff,
                or_(UploadRow.expires_at.is_(None), UploadRow.expires_at <= now),
            )
            .order_by(UploadRow.deletion_requested_at)
            .limit(batch_size)
        ).scalars().all()
        work = [
            (
                row.tenant_id,
                str(row.id),
                list(row.deletion_cleanup_gcs_keys or []),
                list(row.deletion_cleanup_document_ids or []),
                bool(row.deletion_refresh_contract_products),
            )
            for row in rows
        ]

    settings = get_settings()
    bucket = settings.gcs_raw_bucket
    reader = GcsStorageReader()
    deleted_rows = 0
    failed_rows = 0
    for tenant_id, upload_id, gcs_keys, structured_ids, refresh_contract_products in work:
        cleanup_failed = False
        if gcs_keys and not bucket:
            cleanup_failed = True
            logger.error(
                "deleted_upload_blob_cleanup_unconfigured",
                tenant_id=tenant_id,
                upload_id=upload_id,
                gcs_keys_count=len(gcs_keys),
            )
        elif bucket:
            for key in sorted(set(gcs_keys)):
                try:
                    reader.delete_object(bucket=bucket, key=key)
                except Exception as exc:
                    cleanup_failed = True
                    logger.warning(
                        "deleted_upload_blob_retry_failed",
                        tenant_id=tenant_id,
                        upload_id=upload_id,
                        gcs_key=key,
                        error_class=type(exc).__name__,
                    )
        if structured_ids:
            try:
                from zellovest_shared.rag import delete_document_points

                for document_id in structured_ids:
                    try:
                        delete_document_points(tenant_id=tenant_id, document_id=document_id)
                    except Exception as exc:
                        cleanup_failed = True
                        logger.warning(
                            "deleted_upload_vector_retry_failed",
                            tenant_id=tenant_id,
                            upload_id=upload_id,
                            document_id=document_id,
                            error_class=type(exc).__name__,
                        )
            except Exception as exc:
                cleanup_failed = True
                logger.warning(
                    "deleted_upload_vector_cleanup_unavailable",
                    tenant_id=tenant_id,
                    upload_id=upload_id,
                    error_class=type(exc).__name__,
                )
        if refresh_contract_products:
            try:
                summary = _refresh_contract_product_catalog(tenant_id)
                logger.info(
                    "deleted_upload_contract_product_refresh_complete",
                    tenant_id=tenant_id,
                    upload_id=upload_id,
                    **summary,
                )
            except Exception as exc:
                cleanup_failed = True
                logger.warning(
                    "deleted_upload_contract_product_refresh_failed",
                    tenant_id=tenant_id,
                    upload_id=upload_id,
                    error_class=type(exc).__name__,
                )
        if cleanup_failed:
            failed_rows += 1
            continue
        if _finalize_deleted_upload(tenant_id, upload_id):
            deleted_rows += 1

    return {"deleted_tombstones": deleted_rows, "cleanup_failures": failed_rows}


@celery_app.task(
    name="zellovest.workers.tasks.maintenance.purge_cancelled_uploads",
    queue=QUEUE_INGESTION,
    max_retries=3,
)
def purge_cancelled_uploads(batch_size: int = 250) -> dict[str, Any]:
    """Beat entrypoint for durable cleanup of user-deleted document uploads."""
    try:
        counts = purge_cancelled_upload_rows(batch_size=batch_size)
    except Exception as exc:
        logger.exception(
            "deleted_upload_cleanup_sweep_failed",
            error_class=type(exc).__name__,
        )
        raise
    logger.info("deleted_upload_cleanup_sweep_complete", **counts, batch_size=batch_size)
    return {**counts, "batch_size": batch_size}


@celery_app.task(
    name="zellovest.workers.tasks.maintenance.purge_expired_uploads",
    queue=QUEUE_INGESTION,
    max_retries=3,
)
def purge_expired_uploads(batch_size: int = 1000) -> dict[str, Any]:
    """Celery Beat entrypoint: purge expired pending uploads (every 15 min).

    Args:
        batch_size: Maximum rows to delete per run.

    Returns:
        Dict with deleted row and orphan blob counts.
    """
    try:
        counts = purge_expired_upload_rows(batch_size=batch_size)
    except Exception as exc:
        logger.error(
            "uploads_purge_failed",
            error_class=type(exc).__name__,
        )
        raise
    logger.info("uploads_purge_complete", **counts, batch_size=batch_size)
    return {**counts, "batch_size": batch_size}


@celery_app.task(
    name="zellovest.workers.tasks.maintenance.purge_document_artifacts",
    queue=QUEUE_INGESTION,
    max_retries=3,
    autoretry_for=(Exception,),
    retry_backoff=True,
    retry_jitter=True,
)
def purge_document_artifacts(
    tenant_id: str,
    upload_id: str,
    gcs_keys: list[str],
    structured_ids: list[str],
    refresh_contract_products: bool = False,
) -> dict[str, Any]:
    """Asynchronously purge raw/extracted GCS blobs and Qdrant RAG points.

    Offloaded from DELETE /api/v1/documents/{document_id} so the HTTP response
    returns to the user immediately rather than waiting seconds for remote storage I/O.

    Args:
        tenant_id: Owning tenant.
        upload_id: Upload lease id.
        gcs_keys: List of GCS object keys to delete.
        structured_ids: List of structured document UUID strings to purge from Qdrant.
        refresh_contract_products: Rebuild contract search vectors when this
            upload contributed commercial terms.

    Returns:
        Summary dict of cleaned resources.
    """
    from zellovest_shared.config import get_settings

    settings = get_settings()
    bucket = settings.gcs_raw_bucket
    deleted_blobs = 0
    failed_blobs = 0

    if bucket and gcs_keys:
        reader = GcsStorageReader()
        for key in sorted(gcs_keys):
            try:
                if reader.delete_object(bucket=bucket, key=key):
                    deleted_blobs += 1
            except Exception as exc:
                failed_blobs += 1
                logger.warning(
                    "document_async_blob_cleanup_failed",
                    tenant_id=tenant_id,
                    upload_id=upload_id,
                    gcs_key=key,
                    error_class=type(exc).__name__,
                )
    elif gcs_keys:
        failed_blobs = len(gcs_keys)
        logger.error(
            "document_async_blob_cleanup_unconfigured",
            tenant_id=tenant_id,
            upload_id=upload_id,
            gcs_keys_count=len(gcs_keys),
        )

    deleted_vectors = 0
    failed_vectors = 0
    if structured_ids:
        from zellovest_shared.rag import delete_document_points

        for structured_id in structured_ids:
            try:
                delete_document_points(
                    tenant_id=tenant_id,
                    document_id=str(structured_id),
                )
                deleted_vectors += 1
            except Exception as exc:
                failed_vectors += 1
                logger.warning(
                    "document_async_vector_cleanup_failed",
                    tenant_id=tenant_id,
                    upload_id=upload_id,
                    structured_document_id=str(structured_id),
                    error_class=type(exc).__name__,
                )

    refreshed_contract_products = False
    failed_contract_product_refresh = False
    if refresh_contract_products:
        try:
            summary = _refresh_contract_product_catalog(tenant_id)
            refreshed_contract_products = True
            logger.info(
                "document_async_contract_product_refresh_complete",
                tenant_id=tenant_id,
                upload_id=upload_id,
                **summary,
            )
        except Exception as exc:
            failed_contract_product_refresh = True
            logger.warning(
                "document_async_contract_product_refresh_failed",
                tenant_id=tenant_id,
                upload_id=upload_id,
                error_class=type(exc).__name__,
            )

    logger.info(
        "document_artifacts_purged",
        tenant_id=tenant_id,
        upload_id=upload_id,
        deleted_blobs=deleted_blobs,
        failed_blobs=failed_blobs,
        deleted_vectors=deleted_vectors,
        failed_vectors=failed_vectors,
    )
    if failed_blobs or failed_vectors or failed_contract_product_refresh:
        # The operation is idempotent: Celery can retry the whole batch safely.
        # Never report a cleanup as complete while an index still contains data.
        raise RuntimeError("document artifact cleanup incomplete; retry required")
    tombstone_removed = _finalize_deleted_upload(tenant_id, upload_id)
    return {
        "status": "completed" if tombstone_removed else "awaiting_cleanup_grace_period",
        "deleted_blobs": deleted_blobs,
        "failed_blobs": failed_blobs,
        "deleted_vectors": deleted_vectors,
        "failed_vectors": failed_vectors,
        "refreshed_contract_products": refreshed_contract_products,
        "tombstone_removed": tombstone_removed,
    }

