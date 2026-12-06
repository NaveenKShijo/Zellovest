"""Asynchronous indexing of extracted document passages into Qdrant."""

from __future__ import annotations

import hashlib
import json
import uuid
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from typing import Any

from celery import Task
from sqlalchemy import delete, or_, select, text
from sqlalchemy.orm import Session
from zellovest_shared.db.models import Document as DocumentRow
from zellovest_shared.db.models import DocumentIndexRequest, DocumentSearchIndexState
from zellovest_shared.db.models import UploadStatus as DbUploadStatus
from zellovest_shared.db.session import get_sync_engine
from zellovest_shared.logging_conf import get_logger
from zellovest_shared.rag import VoyageRateLimitError, index_document
from zellovest_shared.workers.gcs_client import GcsStorageReader
from zellovest_workers.tasks.document_lifecycle import get_active_upload

from zellovest_workers.celery_app import QUEUE_DOCUMENTS, celery_app

logger = get_logger(__name__)


@contextmanager
def _document_index_lock(tenant_id: str, document_id: str):
    """Serialize all worker generations for a document across processes."""
    engine = get_sync_engine()
    if engine is None or engine.dialect.name != "postgresql":
        yield
        return
    key = int.from_bytes(hashlib.sha256(
        f"document-index:{tenant_id}:{document_id}".encode()
    ).digest()[:8], "big", signed=True)
    with engine.connect() as connection:
        connection.execute(text("SELECT pg_advisory_lock(:key)"), {"key": key})
        try:
            yield
        finally:
            connection.execute(text("SELECT pg_advisory_unlock(:key)"), {"key": key})


@contextmanager
def _publication_guard(
    tenant_id: str, document_id: uuid.UUID, upload_id: uuid.UUID, source_version: str,
):
    """Fence publication against edits or deletion after embeddings were made."""
    from zellovest_shared.db.core import Vendor
    from zellovest_shared.db.models import ExtractionArtifact

    with Session(get_sync_engine()) as session:
        upload = get_active_upload(session, tenant_id=tenant_id, upload_id=upload_id, lock=True)
        artifact = session.execute(select(ExtractionArtifact).where(
            ExtractionArtifact.tenant_id == tenant_id, ExtractionArtifact.upload_id == upload_id,
        ).with_for_update()).scalar_one_or_none()
        document = session.execute(select(DocumentRow).where(
            DocumentRow.id == document_id, DocumentRow.tenant_id == tenant_id,
        ).with_for_update()).scalar_one_or_none()
        vendor = (
            session.get(Vendor, document.vendor_id) if document and document.vendor_id else None
        )
        vendor_name = vendor.name if vendor and vendor.tenant_id == tenant_id else None
        if (upload is None or document is None or artifact is None
                or document.upload_id != upload_id
                or document_source_version(document, artifact, vendor_name) != source_version):
            raise RuntimeError("document changed during indexing; retry required")
        yield
        session.commit()


def _can_retry_index_failure(upload: Any, retry_failed: bool) -> bool:
    """Allow explicit recovery only for uploads failed by the indexer itself."""
    return bool(
        retry_failed
        and upload is not None
        and upload.status == DbUploadStatus.FAILED
        and str(upload.error or "").startswith("RAG indexing failed (")
    )


def document_source_version(document: Any, artifact: Any, vendor_name: str | None) -> str:
    """Fingerprint index-relevant database metadata for backfill reconciliation."""
    values = {
        "document_id": str(document.id), "tenant_id": document.tenant_id,
        "vendor_id": str(document.vendor_id) if document.vendor_id else None,
        "vendor_name": vendor_name, "filename": document.filename,
        "document_type": str(getattr(document.document_type, "value", document.document_type)),
        "created_at": str(document.created_at), "document_updated_at": str(document.updated_at),
        "artifact_key": artifact.artifact_gcs_key, "artifact_updated_at": str(artifact.updated_at),
        "pipeline_version": 3,
    }
    return hashlib.sha256(json.dumps(values, sort_keys=True).encode("utf-8")).hexdigest()


class _DocumentIndexTask(Task):
    """Set the upload lease to failed when all Qdrant retries are exhausted."""

    def on_failure(
        self,
        exc: Exception,
        task_id: str,
        args: tuple[Any, ...],
        kwargs: dict[str, Any],
        einfo: Any,
    ) -> None:
        """Expose a terminal indexing error through the existing upload status API."""
        tenant_id = kwargs.get("tenant_id") or (args[0] if args else None)
        document_id = kwargs.get("document_id") or (args[1] if len(args) > 1 else None)
        target_collection = kwargs.get("collection") or (args[2] if len(args) > 2 else None)
        if target_collection:
            logger.error("rag_backfill_document_failed", tenant_id=tenant_id,
                         document_id=str(document_id), error_class=type(exc).__name__)
            return
        if not tenant_id or not document_id:
            return
        try:
            document_uuid = uuid.UUID(str(document_id))
            with Session(get_sync_engine()) as session:
                document = session.get(DocumentRow, document_uuid)
                if (
                    document is None
                    or document.tenant_id != tenant_id
                    or document.upload_id is None
                ):
                    return
                upload = get_active_upload(
                    session,
                    tenant_id=tenant_id,
                    upload_id=document.upload_id,
                    lock=True,
                )
                if upload is not None and upload.status != DbUploadStatus.COMPLETED:
                    upload.status = DbUploadStatus.FAILED
                    upload.error = f"RAG indexing failed ({type(exc).__name__})"
                    session.commit()
        except Exception as status_error:
            logger.error(
                "rag_index_failure_status_update_failed",
                tenant_id=tenant_id,
                document_id=str(document_id),
                error_class=type(status_error).__name__,
            )
        logger.error(
            "rag_index_task_failed",
            tenant_id=tenant_id,
            document_id=str(document_id),
            task_id=task_id,
            error_class=type(exc).__name__,
        )


@celery_app.task(
    name="zellovest.workers.tasks.document_index.index_document",
    queue=QUEUE_DOCUMENTS,
    base=_DocumentIndexTask,
    bind=True,
    max_retries=4,
    autoretry_for=(Exception,),
    retry_backoff=True,
    retry_jitter=True,
)
def index_document_task(
    self: Task, tenant_id: str, document_id: str, collection: str | None = None,
    retry_failed: bool = False,
) -> dict[str, Any]:
    """Index extracted passages for any uploaded document, retrying failures."""
    with _document_index_lock(tenant_id, document_id):
        return _index_document_locked(self, tenant_id, document_id, collection, retry_failed)


def _index_document_locked(
    task: Task, tenant_id: str, document_id: str, collection: str | None, retry_failed: bool,
) -> dict[str, Any]:
    """Read and publish a document while holding its worker serialization lock."""
    try:
        doc_uuid = uuid.UUID(document_id)
    except ValueError as exc:
        raise ValueError("document_id must be a UUID") from exc

    from zellovest_shared.db.core import Vendor
    from zellovest_shared.db.models import ExtractionArtifact

    with Session(get_sync_engine()) as session:
        pending = session.get(DocumentIndexRequest, doc_uuid) if collection is None else None
        pending_revision = pending.revision if pending and pending.tenant_id == tenant_id else None
        document = session.get(DocumentRow, doc_uuid)
        if document is None or document.tenant_id != tenant_id:
            logger.warning(
                "rag_index_document_missing",
                tenant_id=tenant_id,
                document_id=document_id,
            )
            return {"status": "skipped", "reason": "document not found"}
        upload_id = document.upload_id
        vendor_id = str(document.vendor_id) if document.vendor_id else None
        filename = document.filename
        doc_type = str(getattr(document.document_type, "value", document.document_type))
        if upload_id is None:
            return {"status": "skipped", "reason": "document has no extraction artifact"}
        upload_check = get_active_upload(
            session, tenant_id=tenant_id, upload_id=upload_id
        )
        if upload_check is None:
            logger.info("rag_index_skip_deleted", tenant_id=tenant_id, upload_id=str(upload_id))
            return {"status": "skipped", "reason": "upload was deleted"}
        if (upload_check is not None and upload_check.status == DbUploadStatus.FAILED
                and not _can_retry_index_failure(upload_check, retry_failed)):
            logger.info("rag_index_skip_failed", upload_id=str(upload_id))
            return {"status": "skipped", "reason": "upload already marked failed"}
        artifact_row = session.execute(
            select(ExtractionArtifact).where(
                ExtractionArtifact.tenant_id == tenant_id,
                ExtractionArtifact.upload_id == upload_id,
            )
        ).scalar_one_or_none()
        artifact_key = artifact_row.artifact_gcs_key if artifact_row else None
        if not artifact_key:
            raise RuntimeError("document extraction artifact is not available")
        vendor = session.get(Vendor, document.vendor_id) if document.vendor_id else None
        vendor_name = vendor.name if vendor is not None and vendor.tenant_id == tenant_id else None
        source_version = document_source_version(document, artifact_row, vendor_name)
        created_at = document.created_at
        from zellovest_shared.config import get_settings

        settings = get_settings()
        payload_bytes = GcsStorageReader().download_bytes(
            bucket=settings.gcs_raw_bucket, key=artifact_key
        )
        if not payload_bytes:
            raise RuntimeError("extraction artifact could not be read from object storage")
        artifact = json.loads(payload_bytes.decode("utf-8"))
    try:
        count = index_document(
            tenant_id=tenant_id,
            document_id=document_id,
            vendor_id=vendor_id,
            vendor_name=vendor_name,
            document_type=doc_type,
            filename=filename,
            created_at=created_at,
            source_version=source_version,
            artifact=artifact,
            collection=collection,
            publication_guard=lambda: _publication_guard(
                tenant_id, doc_uuid, upload_id, source_version,
            ),
        )
    except VoyageRateLimitError as exc:
        raise task.retry(exc=exc, countdown=exc.retry_after_seconds) from exc

    deleted_during_index = False
    with Session(get_sync_engine()) as session:
        upload_check = get_active_upload(
            session,
            tenant_id=tenant_id,
            upload_id=upload_id,
            lock=True,
        )
        document = session.get(DocumentRow, doc_uuid)
        if upload_check is None or document is None or document.tenant_id != tenant_id:
            deleted_during_index = True
            session.rollback()
        elif (
            collection is None
            and (upload_check.status != DbUploadStatus.FAILED
                 or _can_retry_index_failure(upload_check, retry_failed))
        ):
            upload_check.status = DbUploadStatus.COMPLETED
            upload_check.error = None
            state = session.get(DocumentSearchIndexState, doc_uuid)
            if state is None:
                state = DocumentSearchIndexState(document_id=doc_uuid, tenant_id=tenant_id,
                                                 source_version=source_version,
                                                 indexed_at=datetime.now(UTC),
                                                 verified_at=datetime.now(UTC))
                session.add(state)
            else:
                state.source_version = source_version
                state.indexed_at = datetime.now(UTC)
                state.verified_at = state.indexed_at
            if pending_revision is not None:
                session.execute(delete(DocumentIndexRequest).where(
                    DocumentIndexRequest.document_id == doc_uuid,
                    DocumentIndexRequest.tenant_id == tenant_id,
                    DocumentIndexRequest.revision == pending_revision,
                ))
            session.commit()
        else:
            session.commit()

    if deleted_during_index:
        from zellovest_shared.rag import delete_document_points

        delete_document_points(tenant_id=tenant_id, document_id=document_id, collection=collection)
        logger.info(
            "rag_index_output_removed_after_deletion",
            tenant_id=tenant_id,
            document_id=document_id,
        )
        return {"status": "skipped", "reason": "document was deleted during indexing"}
    logger.info(
        "rag_index_task_completed",
        tenant_id=tenant_id,
        document_id=document_id,
        passage_count=count,
    )
    return {"status": "indexed", "document_id": document_id, "passages": count}


@celery_app.task(
    name="zellovest.workers.tasks.document_index.dispatch_pending", queue=QUEUE_DOCUMENTS,
)
def dispatch_pending() -> dict[str, int]:
    """Retry durable requests until a matching index generation is published."""
    now = datetime.now(UTC)
    dispatched = 0
    with Session(get_sync_engine()) as session:
        requests = session.execute(select(DocumentIndexRequest).where(or_(
            DocumentIndexRequest.next_attempt_at.is_(None),
            DocumentIndexRequest.next_attempt_at <= now,
        )).order_by(DocumentIndexRequest.requested_at).limit(50).with_for_update(
            skip_locked=True
        )).scalars().all()
        for request in requests:
            try:
                index_document_task.delay(
                    tenant_id=request.tenant_id, document_id=str(request.document_id),
                    retry_failed=True,
                )
            except Exception as exc:
                logger.warning("rag_index_dispatch_failed", tenant_id=request.tenant_id,
                               document_id=str(request.document_id), error_class=type(exc).__name__)
                continue
            request.next_attempt_at = now + timedelta(minutes=5)
            dispatched += 1
        session.commit()
    return {"dispatched": dispatched}


@celery_app.task(
    name="zellovest.workers.tasks.document_index.reconcile_index", queue=QUEUE_DOCUMENTS,
)
def reconcile_index() -> dict[str, int]:
    """Find missing or stale generations and request a durable refresh."""
    from sqlalchemy.dialects.postgresql import insert
    from zellovest_shared.config import get_settings

    from rag_reindex import compare_index, expected_documents, target_status

    with Session(get_sync_engine()) as session:
        tenants = session.scalars(select(DocumentRow.tenant_id).distinct()).all()
    queued = 0
    failures = 0
    for tenant_id in tenants:
        try:
            expected = expected_documents(tenant_id)
            actual = target_status(tenant_id, get_settings().qdrant_collection)
            comparison = compare_index(expected, actual)
            doc_ids = comparison["missing"] + comparison["stale"]
            healthy_ids = expected.keys() - set(doc_ids)
            with Session(get_sync_engine()) as session:
                for document_id in doc_ids:
                    # A concurrent mutation already has a request with a newer
                    # revision; do not disturb its lease or acknowledgement.
                    session.execute(insert(DocumentIndexRequest).values(
                        document_id=uuid.UUID(document_id), tenant_id=tenant_id, revision=1,
                    ).on_conflict_do_nothing(index_elements=["document_id"]))
                for document_id in healthy_ids:
                    # Never overwrite a newer worker publication with an older
                    # reconciliation snapshot. Pending requests take priority.
                    session.execute(insert(DocumentSearchIndexState).values(
                        document_id=uuid.UUID(document_id), tenant_id=tenant_id,
                        source_version=expected[document_id], verified_at=datetime.now(UTC),
                    ).on_conflict_do_nothing(index_elements=["document_id"]))
                session.commit()
            queued += len(doc_ids)
            logger.info("rag_index_reconciled", tenant_id=tenant_id,
                        missing=len(comparison["missing"]), stale=len(comparison["stale"]),
                        orphans=len(comparison["orphan"]))
        except Exception as exc:
            failures += 1
            logger.warning("rag_index_reconciliation_failed", tenant_id=tenant_id,
                           error_class=type(exc).__name__)
    return {"requests_found": queued, "tenants_failed": failures}
