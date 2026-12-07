"""Celery application entry point (broker + backend = Redis).

Control plane enqueues lightweight ticket metadata only
(``tenant_id``, ``cursor``, ``event_id``, ``sync_id``) — raw API payloads
never touch Redis.
"""

import os

from celery import Celery
from kombu import Queue
from zellovest_shared.logging_conf import configure_logging, get_logger

configure_logging()
logger = get_logger(__name__)

QUEUE_INGESTION = "ingestion_tasks"
QUEUE_DOCUMENTS = "document_tasks"
QUEUE_ANALYTICS = "analytics_tasks"

TASK_MODULES = tuple(
    f"zellovest_workers.tasks.{name}"
    for name in (
        "ap_audit",
        "decision_packets",
        "document_classify",
        "document_index",
        "document_ocr",
        "document_promote",
        "document_structured_extract",
        "document_verify",
        "ingestion",
        "maintenance",
        "maverick_spend",
        "ml_ops",
        "renewal_reminders",
        "seat_forecasting",
        "synthetic_product_forecasting",
        "zombie_license",
    )
)


def make_celery(broker_url: str = "redis://localhost:6379/0") -> Celery:
    """Build the Celery app with JSON serialization and bounded retries."""
    app = Celery("zellovest.workers", broker=broker_url, backend=broker_url)
    app.conf.update(
        imports=TASK_MODULES,
        task_serializer="json",
        result_serializer="json",
        accept_content=["json"],
        timezone="UTC",
        enable_utc=True,
        task_acks_late=True,
        worker_prefetch_multiplier=1,
        task_reject_on_worker_lost=True,
        task_queues=(
            Queue(QUEUE_INGESTION, routing_key=QUEUE_INGESTION),
            Queue(QUEUE_DOCUMENTS, routing_key=QUEUE_DOCUMENTS),
            Queue(QUEUE_ANALYTICS, routing_key=QUEUE_ANALYTICS),
        ),
        task_routes={
            "zellovest.workers.tasks.ingestion.*": {"queue": QUEUE_INGESTION},
            "zellovest.workers.tasks.document_ocr.stage_document": {"queue": QUEUE_INGESTION},
            "zellovest.workers.tasks.document_ocr.*": {"queue": QUEUE_DOCUMENTS},
            "zellovest.workers.tasks.document_classify.*": {"queue": QUEUE_DOCUMENTS},
            "zellovest.workers.tasks.ap_audit.*": {"queue": QUEUE_ANALYTICS},
            "zellovest.workers.tasks.maverick_spend.*": {"queue": QUEUE_ANALYTICS},
            "zellovest.workers.tasks.zombie_license.*": {"queue": QUEUE_ANALYTICS},
            "zellovest.workers.tasks.forecasting.*": {"queue": QUEUE_ANALYTICS},
            "zellovest.workers.tasks.mlops.*": {"queue": QUEUE_ANALYTICS},
            "zellovest.workers.tasks.renewal_reminders.*": {"queue": QUEUE_ANALYTICS},
            "zellovest.workers.tasks.decision_packets.*": {"queue": QUEUE_ANALYTICS},
            "zellovest.workers.tasks.maintenance.*": {"queue": QUEUE_INGESTION},
        },
        task_default_queue=QUEUE_INGESTION,
        beat_schedule={
            "dispatch-document-index-requests": {
                "task": "zellovest.workers.tasks.document_index.dispatch_pending",
                "schedule": 60.0,
                "options": {"queue": QUEUE_DOCUMENTS},
            },
            "reconcile-document-index-daily": {
                "task": "zellovest.workers.tasks.document_index.reconcile_index",
                "schedule": 86400.0,
                "options": {"queue": QUEUE_DOCUMENTS},
            },
            "mark-expired-uploads": {
                "task": "zellovest.workers.tasks.maintenance.mark_expired_uploads",
                "schedule": 60.0,
                "options": {"queue": QUEUE_INGESTION},
            },
            "purge-expired-uploads": {
                "task": "zellovest.workers.tasks.maintenance.purge_expired_uploads",
                "schedule": 900.0,
                "options": {"queue": QUEUE_INGESTION},
            },
            "purge-cancelled-document-uploads": {
                "task": "zellovest.workers.tasks.maintenance.purge_cancelled_uploads",
                "schedule": 300.0,
                "options": {"queue": QUEUE_INGESTION},
            },
            "scheduled-integrations-sync": {
                "task": "zellovest.workers.tasks.ingestion.scheduled_integrations_sync",
                "schedule": 3600.0,
                "options": {"queue": QUEUE_INGESTION},
            },
            "renew-expiring-drive-watches": {
                "task": "zellovest.workers.tasks.ingestion.renew_expiring_drive_watches",
                "schedule": 43200.0,
                "options": {"queue": QUEUE_INGESTION},
            },
            "scan-renewal-notice-deadlines": {
                "task": "zellovest.workers.tasks.renewal_reminders.scan_renewal_notice_deadlines",
                "schedule": 86400.0,  # daily scan
                "options": {"queue": QUEUE_ANALYTICS},
            },
            "refresh-decision-packets-hourly": {
                "task": "zellovest.workers.tasks.decision_packets.refresh_all_tenant_decision_packets",
                "schedule": 3600.0,
                "options": {"queue": QUEUE_ANALYTICS},
            },
            "run-ml-drift-monitoring-weekly": {
                "task": "zellovest.workers.tasks.mlops.run_drift_monitoring",
                "schedule": 604800.0,  # weekly MLOps drift & evaluation check
                "options": {"queue": QUEUE_ANALYTICS},
            },
        },
    )
    return app


celery_app = make_celery(os.getenv("REDIS_URL", "redis://localhost:6379/0"))
