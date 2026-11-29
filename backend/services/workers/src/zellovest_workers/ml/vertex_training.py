"""Submit the prior-driven synthetic training pipeline to Vertex AI.

The submitted job runs :mod:`zellovest_workers.ml.pipeline`, which fetches the
published prior bundle, generates the synthetic dataset, validates it, trains and
gates a challenger, records the run, and publishes artifacts.
"""

from __future__ import annotations

import argparse
import json
import os
from datetime import date
from typing import Any

from zellovest_shared.config import MLRuntimeSettings
from zellovest_shared.logging_conf import get_logger

from zellovest_workers.ml.gcs_artifacts import validate_identifier

logger = get_logger(__name__)


def submit_vertex_training(
    dataset_id: str,
    *,
    wait: bool = False,
    seed: int = 47,
    training_tenants: int = 6,
    reference_date: date | None = None,
    shadow_only: bool = False,
    priors_sha256: str | None = None,
) -> str:
    """Submit one custom-container pipeline job to Vertex AI.

    Args:
        dataset_id: Dataset identity whose priors and artifacts the job uses.

    Returns:
        The Vertex custom job resource name.

    Raises:
        ValueError: When the project, bucket, or container image is not configured.
    """
    settings = MLRuntimeSettings()
    validate_identifier(dataset_id)
    if training_tenants < 1 or seed < 0:
        raise ValueError("positive training_tenants and non-negative seed are required")
    project_id = settings.google_cloud_project.strip()
    bucket = settings.gcs_ml_bucket.removeprefix("gs://").rstrip("/")
    image_uri = settings.vertex_training_image_uri.strip()
    if not project_id or not bucket or not image_uri:
        raise ValueError(
            "GOOGLE_CLOUD_PROJECT, GCS_ML_BUCKET, and VERTEX_TRAINING_IMAGE_URI "
            "are required to submit a training job"
        )

    from google.cloud import aiplatform

    arguments = [
        "--dataset-id",
        dataset_id,
        "--seed",
        str(seed),
        "--training-tenants",
        str(training_tenants),
    ]
    if reference_date:
        arguments.extend(["--reference-date", reference_date.isoformat()])
    if shadow_only:
        arguments.append("--shadow-only")
    if priors_sha256:
        arguments.extend(["--priors-sha256", priors_sha256])

    aiplatform.init(
        project=project_id,
        location=settings.vertex_ai_region,
        staging_bucket=f"gs://{bucket}",
    )
    training_job = aiplatform.CustomJob(
        display_name=f"seat-pipeline-{dataset_id}",
        worker_pool_specs=[
            {
                "machine_spec": {
                    "machine_type": os.getenv("VERTEX_TRAINING_MACHINE_TYPE", "n1-standard-8"),
                },
                "replica_count": 1,
                "container_spec": {
                    "image_uri": image_uri,
                    "command": ["python", "-m", "zellovest_workers.ml.pipeline"],
                    "args": arguments,
                    "env": [
                        {"name": "GOOGLE_CLOUD_PROJECT", "value": project_id},
                        {"name": "GCS_ML_BUCKET", "value": bucket},
                        {
                            "name": "GCS_RAW_BUCKET",
                            "value": settings.gcs_raw_bucket.removeprefix("gs://").rstrip("/"),
                        },
                        {"name": "SEAT_DATASET_ID", "value": dataset_id},
                        {"name": "ML_PRIORS_PREFIX", "value": settings.ml_priors_prefix},
                        {"name": "ML_DATASET_PREFIX", "value": settings.ml_dataset_prefix},
                        {"name": "VERTEX_AI_REGION", "value": settings.vertex_ai_region},
                        {
                            "name": "VERTEX_SEAT_EXPERIMENT",
                            "value": os.getenv("VERTEX_SEAT_EXPERIMENT", "seat-retention-training"),
                        },
                        *[
                            {"name": name, "value": os.environ[name]}
                            for name in (
                                "SEAT_MODEL_BRIER_LIMIT",
                                "SEAT_MODEL_ECE_LIMIT",
                                "SEAT_MODEL_MIN_AUC",
                            )
                            if name in os.environ
                        ],
                    ],
                },
            }
        ],
        base_output_dir=f"gs://{bucket}/vertex-output/{dataset_id}",
    )
    service_account = (
        os.getenv("VERTEX_TRAINING_SERVICE_ACCOUNT") or os.getenv("GCP_SERVICE_ACCOUNT") or None
    )
    if wait:
        training_job.run(service_account=service_account, sync=True)
    else:
        training_job.submit(service_account=service_account)
    resource_name = str(training_job.resource_name)
    logger.info(
        "seat_pipeline_job_submitted",
        dataset_id=dataset_id,
        resource_name=resource_name,
        image_uri=image_uri,
    )
    return resource_name


def run_training(dataset_id: str | None = None) -> dict[str, Any]:
    """Submit the training pipeline for a dataset identity.

    Args:
        dataset_id: Dataset identity; defaults to ``SEAT_DATASET_ID``.

    Returns:
        A summary containing the dataset identity and the submitted job name.
    """
    resolved = (dataset_id or MLRuntimeSettings().seat_dataset_id).strip()
    if not resolved:
        raise ValueError("a dataset id is required to submit training")
    resource_name = submit_vertex_training(resolved)
    return {"dataset_id": resolved, "training_job": resource_name}


def main() -> None:
    """Submit the training pipeline from an operator shell or CI workflow."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--dataset-id",
        default=os.getenv("SEAT_DATASET_ID"),
        help="Dataset identity whose priors and artifacts the job uses.",
    )
    parser.add_argument("--seed", type=int, default=47)
    parser.add_argument("--training-tenants", type=int, default=6)
    parser.add_argument("--reference-date", type=date.fromisoformat)
    parser.add_argument("--priors-sha256")
    parser.add_argument("--shadow-only", action="store_true")
    parser.add_argument("--wait", action="store_true", help="Fail if the training job fails.")
    args = parser.parse_args()
    dataset_id = str(args.dataset_id or "").strip()
    if not dataset_id:
        parser.error("--dataset-id or SEAT_DATASET_ID is required")
    resource = submit_vertex_training(
        dataset_id,
        wait=args.wait,
        seed=args.seed,
        training_tenants=args.training_tenants,
        reference_date=args.reference_date,
        shadow_only=args.shadow_only,
        priors_sha256=args.priors_sha256,
    )
    print(json.dumps({"dataset_id": dataset_id, "training_job": resource}))


if __name__ == "__main__":
    main()
