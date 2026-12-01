"""Publish worker tasks without importing the worker application."""

from typing import Any

from celery import Celery

from zellovest_ingestion.config import get_ingestion_api_settings


def enqueue_task(name: str, kwargs: dict[str, Any], *, queue: str) -> str:
    """Send a task to the specified worker queue and return its identifier."""
    celery = Celery("zellovest.ingestion", broker=get_ingestion_api_settings().redis_url)
    return str(celery.send_task(name, kwargs=kwargs, queue=queue).id)
