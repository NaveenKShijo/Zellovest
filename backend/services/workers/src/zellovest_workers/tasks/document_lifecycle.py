"""Shared cancellation checks for asynchronous document pipeline tasks."""

from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from zellovest_shared.db.models import Upload as UploadRow


def get_active_upload(
    session: Session,
    *,
    tenant_id: str,
    upload_id: UUID | str,
    lock: bool = False,
) -> UploadRow | None:
    """Load a live upload lease, optionally locking it against deletion.

    A deletion request leaves a hidden lease tombstone until remote cleanup is
    complete. Pipeline writers lock the same row while persisting so deletion
    either observes their committed output or prevents them from writing it.
    """
    try:
        key = upload_id if isinstance(upload_id, UUID) else UUID(str(upload_id))
    except ValueError:
        return None
    query = select(UploadRow).where(
        UploadRow.id == key,
        UploadRow.tenant_id == tenant_id,
        UploadRow.deletion_requested_at.is_(None),
    )
    if lock:
        query = query.with_for_update()
    return session.execute(query).scalar_one_or_none()
