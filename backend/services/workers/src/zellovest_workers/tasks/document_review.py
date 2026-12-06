"""Persist visible review state for incomplete structured processing."""

from __future__ import annotations

from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from zellovest_shared.db.models import Document, ExtractionArtifact
from zellovest_shared.logging_conf import get_logger

logger = get_logger(__name__)


def mark_review_needed(
    session: Session,
    document: Document,
    reason: str,
    *,
    data: dict[str, Any] | None = None,
    in_progress: bool = False,
) -> None:
    """Record an actionable review outcome in the document and its artifact."""
    artifact = None
    if document.upload_id is not None:
        artifact = session.execute(
            select(ExtractionArtifact).where(
                ExtractionArtifact.upload_id == document.upload_id,
                ExtractionArtifact.tenant_id == document.tenant_id,
            ).with_for_update().execution_options(populate_existing=True)
        ).scalar_one_or_none()
    if artifact is None:
        raise ValueError("Cannot record review without an extraction artifact")
    if artifact.review_status == "committed":
        return
    if not in_progress:
        document.status = "review_needed"
    review_data = dict(artifact.review_data or {})
    review_data.update({
        "status": "pending", "reason": reason,
        "document_type": document.document_type,
    })
    if data is not None:
        review_data["data"] = data
    artifact.review_status = "pending"
    artifact.review_data = review_data
    log = logger.info if in_progress else logger.warning
    log(
        "document_structured_pending" if in_progress else "document_structured_review_needed",
        tenant_id=document.tenant_id,
        document_id=str(document.id),
        document_type=document.document_type,
        reason=reason,
        outcome="pending" if in_progress else "review_needed",
    )
