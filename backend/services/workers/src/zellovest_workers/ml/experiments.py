"""Vertex AI Experiments tracking for pipeline and training runs (stage 8).

Tracking is deliberately off the critical path: a failure to reach Vertex
Experiments logs a warning and returns ``False`` rather than aborting a training
run. Losing a lineage record is bad; losing a successfully trained model because
the tracking backend was briefly unavailable is worse.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from typing import Any

from zellovest_shared.logging_conf import get_logger

logger = get_logger(__name__)


def normalise_run_id(value: str) -> str:
    """Normalise an arbitrary label into a Vertex-compatible run resource ID."""
    run_id = re.sub(r"[^a-z0-9-]+", "-", value.lower()).strip("-")
    if not run_id or not run_id[0].isalnum():
        run_id = f"run-{run_id}"
    return run_id[:128].rstrip("-")


def _flatten(parameters: Mapping[str, Any]) -> dict[str, Any]:
    """Convert nested parameter values into Vertex-acceptable scalars."""
    flattened: dict[str, Any] = {}
    for key, value in parameters.items():
        if isinstance(value, (list, dict, tuple)):
            flattened[key] = json.dumps(value, sort_keys=True, default=str)
        elif value is None:
            flattened[key] = "null"
        else:
            flattened[key] = value
    return flattened


def log_run(
    *,
    project_id: str,
    region: str,
    staging_bucket: str,
    experiment: str,
    run_name: str,
    parameters: Mapping[str, Any],
    metrics: Mapping[str, float],
) -> bool:
    """Record one run in Vertex AI Experiments.

    Args:
        project_id: GCP project that owns the experiment.
        region: Vertex AI region.
        staging_bucket: Bucket URI used for experiment staging artifacts.
        experiment: Experiment display name.
        run_name: Human-readable run label, normalised to a resource ID.
        parameters: Run parameters; nested values are JSON-encoded.
        metrics: Numeric metrics to log.

    Returns:
        ``True`` when the run was recorded, ``False`` when tracking was skipped.
    """
    try:
        from google.cloud import aiplatform
    except ImportError:
        logger.warning("vertex_experiment_skipped", reason="aiplatform_unavailable")
        return False

    try:
        aiplatform.init(
            project=project_id,
            location=region,
            staging_bucket=staging_bucket,
            experiment=experiment,
        )
        with aiplatform.start_run(run=normalise_run_id(run_name)) as run:
            run.log_params(_flatten(parameters))
            numeric = {
                key: float(value)
                for key, value in metrics.items()
                if isinstance(value, (int, float)) and value is not None
            }
            if numeric:
                run.log_metrics(numeric)
    except Exception as exc:
        logger.warning(
            "vertex_experiment_log_failed",
            experiment=experiment,
            run=run_name,
            error=str(exc),
        )
        return False

    logger.info("vertex_experiment_logged", experiment=experiment, run=run_name)
    return True
