"""Cloud Run extraction job: raw datasets to published priors (stages 1-3).

Stage 1 raw datasets are read from the raw bucket, stage 2 fits every parameter
in :mod:`zellovest_workers.ml.priors.extract`, and stage 3 publishes the
resulting bundle to the ML bucket. Only fitted aggregates leave this job; raw
rows are never copied into the ML bucket or into the repository.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import tempfile
from datetime import date
from pathlib import Path
from typing import Any

from zellovest_shared.config import MLRuntimeSettings
from zellovest_shared.logging_conf import get_logger

from zellovest_workers.ml.gcs_artifacts import (
    BlobStore,
    GcsStore,
    LocalStore,
    PipelineLayout,
    publish_priors,
    stage_raw_datasets,
)
from zellovest_workers.ml.priors import extract

logger = get_logger(__name__)


def run_extraction(
    *,
    dataset_id: str,
    raw_store: BlobStore,
    ml_store: BlobStore,
    layout: PipelineLayout | None = None,
    workdir: Path | None = None,
    snapshot_date: date | None = None,
    target_retention_rate: float = 0.70,
) -> dict[str, Any]:
    """Stage raw datasets, fit priors, and publish the bundle.

    Args:
        dataset_id: Identity of the raw dataset collection to fit.
        raw_store: Store holding the raw upstream CSV files.
        ml_store: Store that receives the published prior bundle.
        layout: Object-key layout override.
        workdir: Scratch directory for staged inputs.

    Returns:
        A summary containing the manifest, bundle digest, and provenance kind.

    Raises:
        StorageError: When a required raw dataset is missing from ``raw_store``.
        FileNotFoundError: When extraction inputs disappear after staging.
        ColumnMismatchError: When an upstream header does not match the contract.
        SourceDataError: When an upstream dataset is statistically unusable.
    """
    resolved_layout = layout or PipelineLayout()
    temporary = None
    if workdir is None:
        temporary = tempfile.TemporaryDirectory(prefix="zellovest-extract-")
        workdir = Path(temporary.name)

    try:
        manifest = stage_raw_datasets(raw_store, resolved_layout, dataset_id, workdir)
        logger.info(
            "extraction_inputs_staged",
            dataset_id=dataset_id,
            files=sorted(manifest["files"]),
        )

        bundle = extract.build_bundle(
            hr_csv=workdir / "hr" / "human_resources.csv",
            churn_csv=workdir / "churn" / "customer_churn.csv",
            subscriptions_csv=workdir / "saas" / "subscriptions.csv",
            usage_csv=workdir / "saas" / "feature_usage.csv",
            churn_events_csv=(
                workdir / "saas" / "churn_events.csv"
                if (workdir / "saas" / "churn_events.csv").exists()
                else None
            ),
            snapshot_date=snapshot_date,
            target_retention_rate=target_retention_rate,
        )
        source_hashes = manifest["files"]
        entries = []
        for entry, filenames in zip(
            bundle.provenance,
            (
                ["hr/human_resources.csv"],
                ["churn/customer_churn.csv"],
                ["saas/subscriptions.csv", "saas/feature_usage.csv", "saas/churn_events.csv"],
            ),
            strict=True,
        ):
            digest = hashlib.sha256(
                json.dumps(
                    {name: source_hashes[name] for name in filenames if name in source_hashes},
                    sort_keys=True,
                ).encode()
            ).hexdigest()
            entries.append(
                entry.model_copy(
                    update={
                        "sha256": digest,
                        "snapshot_date": str(snapshot_date) if snapshot_date else None,
                    }
                )
            )
        bundle = bundle.model_copy(update={"provenance": entries})
        published = publish_priors(
            ml_store, resolved_layout, dataset_id, bundle, input_manifest=manifest
        )
        summary = {
            "status": "published",
            "dataset_id": dataset_id,
            "input_files": manifest["files"],
            "priors": published,
            "provenance_kind": bundle.provenance_kind,
            "validation": bundle.validation,
        }
        logger.info(
            "extraction_completed", **{k: v for k, v in summary.items() if k != "validation"}
        )
        return summary
    finally:
        if temporary is not None:
            temporary.cleanup()


def publish_packaged_priors(
    *,
    dataset_id: str,
    ml_store: BlobStore,
    layout: PipelineLayout | None = None,
) -> dict[str, Any]:
    """Publish the prior bundle packaged with the worker image.

    This is the bootstrap path: it makes a fresh environment trainable before
    the first measured extraction has ever run, and it is the only way to seed
    an isolated synthetic bucket. The bundle is still validated strictly, so a
    broken packaged file fails here rather than at training time.

    Args:
        dataset_id: Dataset identity that the bundle is published under.
        ml_store: Store that receives the bundle.
        layout: Object-key layout override.

    Returns:
        A summary containing the published location, digest, and provenance kind.
    """
    from zellovest_workers.ml.priors.registry import load_priors

    resolved_layout = layout or PipelineLayout()
    bundle = load_priors(strict=True)
    published = publish_priors(ml_store, resolved_layout, dataset_id, bundle)
    summary = {
        "status": "published",
        "dataset_id": dataset_id,
        "priors": published,
        "provenance_kind": bundle.provenance_kind,
        "validation": bundle.validation,
        "source": "packaged_bundle",
    }
    logger.info(
        "packaged_priors_published",
        dataset_id=dataset_id,
        location=published["location"],
        sha256=published["sha256"],
        kind=bundle.provenance_kind,
    )
    return summary


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    """Parse the Cloud Run job command line."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--dataset-id",
        default=os.getenv("SEAT_DATASET_ID", "benchmark-v1"),
        help="Raw dataset collection to fit.",
    )
    parser.add_argument(
        "--local-raw-dir",
        type=Path,
        help="Read raw datasets from a local directory instead of GCS.",
    )
    parser.add_argument(
        "--local-ml-dir",
        type=Path,
        help="Publish priors to a local directory instead of GCS.",
    )
    parser.add_argument(
        "--publish-packaged",
        action="store_true",
        help="Publish the bundle shipped with the image instead of fitting raw data.",
    )
    parser.add_argument("--work-dir", type=Path)
    parser.add_argument("--snapshot-date", type=date.fromisoformat)
    parser.add_argument("--target-retention-rate", type=float, default=0.70)
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    """Run the extraction job and report the published bundle."""
    args = _parse_args(argv)
    settings = MLRuntimeSettings()

    if args.local_ml_dir is not None:
        ml_store: BlobStore = LocalStore(args.local_ml_dir)
        ml_layout: PipelineLayout | None = None
    else:
        ml_bucket = settings.gcs_ml_bucket.strip().removeprefix("gs://").rstrip("/")
        if not ml_bucket:
            logger.error("extraction_failed", error="GCS_ML_BUCKET is not configured")
            return 1
        ml_store = GcsStore(bucket=ml_bucket, project=settings.google_cloud_project)
        ml_layout = None

    layout = PipelineLayout(
        raw_prefix=settings.ml_raw_prefix,
        priors_prefix=settings.ml_priors_prefix,
        dataset_prefix=settings.ml_dataset_prefix,
    )
    ml_layout = layout

    if args.publish_packaged:
        try:
            summary = publish_packaged_priors(
                dataset_id=args.dataset_id, ml_store=ml_store, layout=ml_layout
            )
        except Exception as exc:
            logger.error("packaged_priors_failed", error=str(exc), error_type=type(exc).__name__)
            return 1
        logger.info("extraction_published", priors=summary["priors"])
        return 0

    if args.local_raw_dir is not None:
        raw_store: BlobStore = LocalStore(args.local_raw_dir)
    else:
        raw_bucket = settings.gcs_raw_bucket.strip().removeprefix("gs://").rstrip("/")
        if not raw_bucket:
            logger.error("extraction_failed", error="GCS_RAW_BUCKET is not configured")
            return 1
        raw_store = GcsStore(bucket=raw_bucket, project=settings.google_cloud_project)

    try:
        summary = run_extraction(
            dataset_id=args.dataset_id,
            raw_store=raw_store,
            ml_store=ml_store,
            layout=layout,
            workdir=args.work_dir,
            snapshot_date=args.snapshot_date,
            target_retention_rate=args.target_retention_rate,
        )
    except Exception as exc:
        logger.error("extraction_failed", error=str(exc), error_type=type(exc).__name__)
        return 1

    logger.info("extraction_published", priors=summary["priors"])
    return 0


if __name__ == "__main__":
    sys.exit(main())
