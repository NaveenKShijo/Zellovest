"""Vertex AI custom-training pipeline: priors to published model (stages 4-9).

One job executes the whole modelling chain so no stage can run against a stale
upstream artifact:

4. fetch and validate the prior bundle published by the extraction job;
5. generate the synthetic relational tables from those priors;
6. engineer the point-in-time feature frame and validate it;
7. train, calibrate, gate, and evaluate the challenger;
8. record the run in Vertex AI Experiments;
9. persist the dataset and model artifacts to GCS.

Every result carries the SHA-256 of the prior bundle and the object-store
manifest of the generated dataset, so a deployed model can always be traced back
to the exact parameters and bytes that produced it.
"""

from __future__ import annotations

import argparse
import json
import sys
import tempfile
import uuid
from dataclasses import asdict, replace
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

import pandas as pd
from zellovest_shared.logging_conf import get_logger

from zellovest_workers.ml.benchmark_generator import generate_multi_cohort_benchmark
from zellovest_workers.ml.dataset import (
    assert_valid_dataset,
    build_training_dataset,
    validate_dataset,
)
from zellovest_workers.ml.experiments import log_run
from zellovest_workers.ml.gcs_artifacts import (
    BlobStore,
    GcsStore,
    LocalStore,
    PipelineLayout,
    StorageError,
    fetch_priors,
    publish_dataset,
    validate_identifier,
)
from zellovest_workers.ml.priors.registry import load_priors
from zellovest_workers.ml.priors.schema import PriorBundle
from zellovest_workers.ml.train_vertex import (
    TrainingConfig,
    train_and_publish,
    train_challenger,
    validate_challenger,
)

logger = get_logger(__name__)


def _resolve_priors(
    store: BlobStore,
    layout: PipelineLayout,
    dataset_id: str,
    workdir: Path,
    explicit_path: Path | None,
    allow_default_priors: bool = False,
) -> tuple[PriorBundle, str]:
    """Load the prior bundle from an explicit path or from object storage."""
    if explicit_path is not None:
        bundle = load_priors(explicit_path, strict=not allow_default_priors)
        logger.info(
            "pipeline_priors_loaded",
            source="explicit_path",
            path=str(explicit_path),
            sha256=bundle.sha256(),
        )
        return bundle, bundle.sha256()

    try:
        local_path, file_sha = fetch_priors(store, layout, dataset_id, workdir / "priors.json")
    except (StorageError, OSError, json.JSONDecodeError, UnicodeError) as exc:
        if not allow_default_priors:
            raise
        logger.error("pipeline_priors_fetch_failed", error=str(exc), strict=False)
        bundle = PriorBundle.defaults()
        return bundle, bundle.sha256()
    bundle = load_priors(local_path, strict=not allow_default_priors)
    logger.info(
        "pipeline_priors_loaded",
        source="object_store",
        sha256=bundle.sha256(),
        file_sha256=file_sha,
        kind=bundle.provenance_kind,
    )
    return bundle, bundle.sha256()


def run_pipeline(
    config: TrainingConfig,
    *,
    store: BlobStore | None = None,
    layout: PipelineLayout | None = None,
    dataset_id: str | None = None,
    priors_path: Path | None = None,
    reference_today: date | None = None,
    training_tenants: int = 6,
    seed: int = 47,
    shadow_only: bool = False,
    publish_model: bool = True,
    workdir: Path | None = None,
    run_id: str | None = None,
    expected_priors_sha256: str | None = None,
    allow_default_priors: bool = False,
) -> dict[str, Any]:
    """Execute stages 4-9 and return a lineage-complete run summary.

    Args:
        config: Cloud locations and training quality limits.
        store: Object store override; defaults to the configured GCS bucket.
        layout: Object-key layout override.
        dataset_id: Dataset identity used for prior and dataset keys.
        priors_path: Explicit prior bundle, bypassing object storage.
        reference_today: Override for the simulation date (tests and backfills).
        training_tenants: Number of synthetic organisations to generate.
        seed: Deterministic generation seed.
        shadow_only: Publish a versioned challenger without updating ``latest``.
        publish_model: When ``False``, train and gate without uploading artifacts.
        workdir: Scratch directory for staged artifacts.

    Returns:
        A summary containing the dataset manifest, validation report, priors
        lineage, and either the published model summary or held-out metrics.

    Raises:
        DatasetValidationError: When the generated dataset fails validation.
        PriorBundleError: When the prior bundle is missing or invalid.
        ModelRejectedError: When the challenger fails a production gate.
    """
    resolved_dataset_id = validate_identifier(dataset_id or config.dataset_id)
    resolved_run_id = validate_identifier(
        run_id or (datetime.now(UTC).strftime("run-%Y%m%dT%H%M%S-") + uuid.uuid4().hex[:8])
    )
    config = replace(config, dataset_id=resolved_dataset_id, random_state=seed)
    resolved_store: BlobStore = store or GcsStore(
        bucket=config.ml_bucket, project=config.project_id
    )
    resolved_layout = layout or PipelineLayout(
        priors_prefix=config.priors_prefix, dataset_prefix=config.dataset_prefix
    )
    resolved_today = reference_today or datetime.now(UTC).date()
    if allow_default_priors:
        logger.warning("default_priors_explicitly_allowed", dataset_id=resolved_dataset_id)

    temporary = None
    if workdir is None:
        temporary = tempfile.TemporaryDirectory(prefix="zellovest-pipeline-")
        workdir = Path(temporary.name)

    try:
        # Stage 4: load and validate priors.
        priors, priors_sha = _resolve_priors(
            resolved_store, resolved_layout, resolved_dataset_id, workdir, priors_path,
            allow_default_priors=allow_default_priors,
        )
        if expected_priors_sha256 and expected_priors_sha256 != priors_sha:
            raise ValueError("prior bundle does not match --priors-sha256")
        prior_location = resolved_store.upload_bytes(
            resolved_layout.dataset_key(
                resolved_dataset_id, "priors", suffix="json", run_id=resolved_run_id
            ),
            priors.to_json().encode(),
            content_type="application/json",
        )

        # Stage 5: generate synthetic relational tables.
        train_bundle, inference_bundle = generate_multi_cohort_benchmark(
            num_training_tenants=training_tenants,
            seed=seed,
            reference_today=resolved_today,
            priors=priors,
        )
        logger.info(
            "pipeline_synthetic_data_generated",
            dataset_id=resolved_dataset_id,
            training_tenants=training_tenants,
            rows={name: len(frame) for name, frame in train_bundle.items()},
        )

        # Stage 6: feature engineering and dataset validation.
        frame = build_training_dataset(train_bundle, reference_today=resolved_today)
        report = validate_dataset(frame)
        resolved_store.upload_bytes(
            resolved_layout.dataset_key(
                resolved_dataset_id, "validation", suffix="json", run_id=resolved_run_id
            ),
            json.dumps(report.to_dict(), indent=2, sort_keys=True).encode(),
            content_type="application/json",
        )
        assert_valid_dataset(report)
        inference_features = build_training_dataset(
            inference_bundle, reference_today=resolved_today, horizons=(90,)
        )
        logger.info(
            "pipeline_dataset_ready",
            rows=report.rows,
            labeled_rows=report.labeled_rows,
            label_rate=report.label_rate,
            inference_rows=len(inference_features),
        )

        # Stage 9a: persist the generated dataset and its validation report.
        dataset_manifest = publish_dataset(
            resolved_store,
            resolved_layout,
            resolved_dataset_id,
            {
                **train_bundle,
                "features_train": frame,
                "features_inference": inference_features,
                **{f"inference_{name}": table for name, table in inference_bundle.items()},
            },
            run_id=resolved_run_id,
            metadata={
                "priors_sha256": priors_sha,
                "priors_kind": priors.provenance_kind,
                "priors_location": prior_location,
                "seed": seed,
                "reference_date": resolved_today.isoformat(),
                "training_tenants": training_tenants,
                "label_definition": "active_hris_at_renewal AND final_30d_logins >= 2",
                "feature_columns": list(frame.columns),
                "evaluation_scope": "synthetic_holdout_only",
            },
        )

        # Stage 7: train, calibrate, gate, and evaluate.
        if publish_model:
            model_summary: dict[str, Any] = train_and_publish(
                frame.loc[frame["retained_label"].notna()].copy(),
                config=config,
                priors_sha256=priors_sha,
                priors_kind=priors.provenance_kind,
                dataset_manifest=dataset_manifest,
                shadow_only=shadow_only,
            )
        else:
            model_summary = _train_without_publishing(frame, config)

        # Stage 8: record the pipeline-level run for lineage.
        metrics = model_summary.get("metrics", {})
        if not publish_model and config.project_id != "local":
            log_run(
                project_id=config.project_id,
                region=config.region,
                staging_bucket=f"gs://{config.ml_bucket}" if config.ml_bucket else "",
                experiment=config.experiment_name,
                run_name=resolved_run_id,
                parameters={
                    "dataset_id": resolved_dataset_id,
                    "priors_sha256": priors_sha,
                    "priors_kind": priors.provenance_kind,
                    "training_tenants": training_tenants,
                    "seed": seed,
                    "rows": report.rows,
                    "labeled_rows": report.labeled_rows,
                    "horizons": report.horizons,
                    "dataset_manifest_uri": dataset_manifest["manifest_location"],
                    "dataset_manifest_sha256": dataset_manifest["manifest_sha256"],
                },
                metrics={
                    "label_rate": report.label_rate,
                    **{
                        key: float(value)
                        for key, value in metrics.items()
                        if isinstance(value, (int, float))
                    },
                },
            )

        return {
            "status": model_summary.get("status", "trained"),
            "dataset_id": resolved_dataset_id,
            "run_id": resolved_run_id,
            "priors_sha256": priors_sha,
            "priors_kind": priors.provenance_kind,
            "rows": report.rows,
            "labeled_rows": report.labeled_rows,
            "label_rate": report.label_rate,
            "validation": report.to_dict(),
            "dataset_manifest": dataset_manifest,
            "inference_rows": len(inference_features),
            "model": model_summary,
        }
    finally:
        if temporary is not None:
            temporary.cleanup()


def _train_without_publishing(frame: pd.DataFrame, config: TrainingConfig) -> dict[str, Any]:
    """Train and gate a challenger without writing model artifacts."""
    trained = train_challenger(frame, random_state=config.random_state, return_artifacts=False)
    _, _, metrics, hyperparameters = trained
    validate_challenger(
        metrics,
        None,
        brier_score_limit=config.brier_score_limit,
        ece_limit=config.ece_limit,
        min_roc_auc=config.min_roc_auc,
        require_positive_backtest=True,
    )
    logger.info(
        "pipeline_model_trained_locally",
        roc_auc=metrics.roc_auc,
        brier_score=metrics.brier_score,
        ece=metrics.ece,
    )
    return {
        "status": "trained",
        "metrics": asdict(metrics),
        "hyperparameters": hyperparameters,
    }


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    """Parse the Vertex custom-training container command line."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dataset-id", help="Dataset identity for prior and artifact keys.")
    parser.add_argument("--priors-path", type=Path, help="Explicit prior bundle path.")
    parser.add_argument("--priors-sha256", help="Require this canonical prior-bundle digest.")
    parser.add_argument("--run-id", help="Unique dataset artifact run identifier.")
    parser.add_argument("--allow-default-priors", action="store_true",
                        help="Explicitly permit unmeasured defaults if loading fails.")
    parser.add_argument(
        "--local-dir",
        type=Path,
        help="Run against a local object store and skip model publishing.",
    )
    parser.add_argument("--reference-date", type=date.fromisoformat)
    parser.add_argument("--training-tenants", type=int, default=6)
    parser.add_argument("--seed", type=int, default=47)
    parser.add_argument(
        "--shadow-only",
        action="store_true",
        help="Upload versioned challenger artifacts without overwriting models/latest.",
    )
    parser.add_argument(
        "--skip-model-publish",
        action="store_true",
        help="Train and gate only, without uploading model artifacts.",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    """Run the Vertex pipeline job and print the lineage summary."""
    args = _parse_args(argv)
    local_dir: Path | None = args.local_dir
    priors_path: Path | None = args.priors_path
    if local_dir is not None:
        config = TrainingConfig(
            project_id="local",
            region="local",
            ml_bucket="local",
            dataset_id=args.dataset_id or "benchmark-local",
        )
        local_store = LocalStore(local_dir)
        store: BlobStore | None = local_store
        publish_model = False
        if priors_path is None:
            # Prefer priors already published into the local store; otherwise
            # start from the bundle shipped with the package so a fresh
            # directory can still run the whole pipeline.
            resolved_id = args.dataset_id or config.dataset_id
            if local_store.exists(PipelineLayout().priors_key(resolved_id)):
                logger.info("pipeline_local_priors_from_store", dataset_id=resolved_id)
            else:
                from zellovest_workers.ml.priors.registry import default_priors_path

                priors_path = default_priors_path()
                logger.info("pipeline_local_priors_defaulted", path=str(priors_path))
    else:
        config = TrainingConfig.from_environment()
        if args.dataset_id:
            config = TrainingConfig(**{**asdict(config), "dataset_id": args.dataset_id})
        store = None
        publish_model = not args.skip_model_publish

    try:
        summary = run_pipeline(
            config,
            store=store,
            dataset_id=args.dataset_id,
            priors_path=priors_path,
            reference_today=args.reference_date,
            training_tenants=args.training_tenants,
            seed=args.seed,
            shadow_only=args.shadow_only,
            publish_model=publish_model,
            run_id=args.run_id,
            expected_priors_sha256=args.priors_sha256,
            allow_default_priors=args.allow_default_priors,
        )
    except Exception as exc:
        logger.error("pipeline_failed", error=str(exc), error_type=type(exc).__name__)
        return 1

    print(json.dumps(summary, indent=2, sort_keys=True, default=str))
    return 0


if __name__ == "__main__":
    sys.exit(main())
