"""Control-plane dispatcher for webhooks: checkpoint + enqueue (metadata only).

Okta is webhook-only (``POST /api/v1/webhooks/okta`` -> ``sync_okta_license_usage``
worker task); Okta has no pull-sync endpoint. Pull sync exists only for Ramp
(``POST /api/v1/sync/ramp``) and Google Drive (``POST /api/v1/sync/google-drive``,
see ``sync_dispatcher.dispatch_drive_sync``).
"""

from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession
from zellovest_shared.db.models import EntityType, SyncMode
from zellovest_shared.db.repository import acreate_pending_checkpoint
from zellovest_shared.logging_conf import get_logger
from zellovest_shared.schemas.webhooks import OktaSignal

from zellovest_ingestion.services.task_queue import enqueue_task

logger = get_logger(__name__)


def _enqueue(task_name: str, kwargs: dict) -> str:
    """Send webhook tasks by name without importing the worker package."""
    registry = {
        "ramp_webhook": "zellovest.workers.tasks.ingestion.handle_ramp_webhook_event",
        "ramp_card_transactions": "zellovest.workers.tasks.ingestion.sync_ramp_card_transactions",
        "ramp_bills": "zellovest.workers.tasks.ingestion.sync_ramp_bills",
        "okta_license_usage": "zellovest.workers.tasks.ingestion.sync_okta_license_usage",
    }
    return enqueue_task(registry[task_name], kwargs, queue="ingestion_tasks")


async def dispatch_ramp_webhook(
    session: AsyncSession,
    *,
    tenant_id: str,
    event_id: str,
    event_type: str,
    object_id: str | None,
) -> tuple[UUID, str, bool]:
    """Write a PENDING event checkpoint and enqueue the Ramp webhook handler."""
    checkpoint, created = await acreate_pending_checkpoint(
        session,
        tenant_id=tenant_id,
        entity=EntityType.EVENTS,
        mode=SyncMode.EVENT_TRIGGERED,
        event_id=event_id,
    )
    if not created:
        logger.info("dispatch_ramp_webhook_deduped", tenant_id=tenant_id, event_id=event_id)
        return checkpoint.sync_id, f"existing:{checkpoint.sync_id}", False

    task_id = _enqueue(
        "ramp_webhook",
        {
            "tenant_id": tenant_id,
            "event_id": event_id,
            "event_type": event_type,
            "object_id": object_id,
            "sync_id": str(checkpoint.sync_id),
        },
    )
    logger.info(
        "dispatch_ramp_webhook_enqueued", tenant_id=tenant_id, event_id=event_id, task_id=task_id
    )
    return checkpoint.sync_id, task_id, True


async def dispatch_okta_signal(session: AsyncSession, *, tenant_id: str,
    signal: OktaSignal) -> tuple[UUID, str, bool]:
    """One checkpoint per event.uuid — preserves idempotency on batched retries."""
    checkpoint, created = await acreate_pending_checkpoint(
        session, tenant_id=tenant_id, entity=EntityType.EVENTS,
        mode=SyncMode.EVENT_TRIGGERED, event_id=f"okta:{signal.event_uuid}",
    )
    if not created:
        return checkpoint.sync_id, f"existing:{checkpoint.sync_id}", False
    task_id = _enqueue("okta_license_usage", {
        "tenant_id": tenant_id,
        "payload": signal.model_dump_json(),  # normalized, not raw blob
        "sync_id": str(checkpoint.sync_id),
    })
    return checkpoint.sync_id, task_id, True
