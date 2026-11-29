"""Stage-level tests for object storage, extraction bootstrap, and dataset validation.

The 11-stage pipeline is covered end to end by ``test_mlops_pipeline`` and
``test_priors``; this module pins the individual seams so a regression names the
stage that broke: object storage round-trips (stages 1, 3, 9), packaged-prior
publication (stage 2/3 bootstrap), dataset validation (stage 6), and the
label-derivation rule that makes the generated data leakage-free (stage 5).
"""

from __future__ import annotations

import json
from datetime import date, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import numpy as np
import pandas as pd
import pytest
from google.api_core.exceptions import NotFound
from zellovest_workers.ml import dataset, gcs_artifacts
from zellovest_workers.ml.benchmark_generator import (
    TRAINING_CATALOG,
    build_features_from_telemetry,
    generate_company_telemetry,
)
from zellovest_workers.ml.extraction_job import publish_packaged_priors, run_extraction
from zellovest_workers.ml.pipeline import run_pipeline
from zellovest_workers.ml.priors.registry import default_priors_path, load_priors
from zellovest_workers.ml.train_vertex import FEATURE_COLUMNS, TARGET_COLUMN, TrainingConfig

REFERENCE_TODAY = date(2026, 11, 27)


def test_local_store_round_trips_and_rejects_traversal(tmp_path: Path) -> None:
    """Keys resolve inside the store root, and escaping keys are refused."""
    store = gcs_artifacts.LocalStore(tmp_path)
    location = store.upload_bytes("a/b.json", b"{}", content_type="application/json")

    assert Path(location).is_file()
    assert store.exists("a/b.json")
    assert store.download_bytes("a/b.json") == b"{}"
    assert not store.exists("a/missing.json")
    with pytest.raises(gcs_artifacts.StorageError):
        store.download_bytes("a/missing.json")
    with pytest.raises(gcs_artifacts.StorageError, match="escapes the store root"):
        store.upload_bytes("../escape.json", b"{}", content_type="application/json")


def test_publish_and_fetch_priors_round_trip(tmp_path: Path) -> None:
    """A published bundle is retrievable and validates in strict mode."""
    store = gcs_artifacts.LocalStore(tmp_path)
    layout = gcs_artifacts.PipelineLayout()
    bundle = load_priors(strict=True)

    published = gcs_artifacts.publish_priors(store, layout, "benchmark-v1", bundle)
    path, file_sha = gcs_artifacts.fetch_priors(
        store, layout, "benchmark-v1", tmp_path / "downloaded" / "priors.json"
    )

    assert published["sha256"] == bundle.sha256()
    assert file_sha == gcs_artifacts.sha256_bytes(path.read_bytes())
    assert load_priors(path, strict=True).sha256() == bundle.sha256()


def test_publish_dataset_writes_parquet_manifest(tmp_path: Path) -> None:
    """Generated tables land as Parquet with a manifest describing each table."""
    store = gcs_artifacts.LocalStore(tmp_path)
    layout = gcs_artifacts.PipelineLayout()
    frames = {"dim_users": pd.DataFrame({"user_id": ["u1", "u2"]})}

    manifest = gcs_artifacts.publish_dataset(store, layout, "benchmark-v1", frames)

    assert manifest["tables"]["dim_users"]["rows"] == 2
    stored = pd.read_parquet(tmp_path / "ml" / "datasets" / "benchmark-v1" / "dim_users.parquet")
    assert stored["user_id"].tolist() == ["u1", "u2"]
    written = json.loads(
        (tmp_path / "ml" / "datasets" / "benchmark-v1" / "manifest.json").read_text("utf-8")
    )
    assert written["tables"]["dim_users"]["sha256"] == manifest["tables"]["dim_users"]["sha256"]


def test_packaged_priors_bootstrap_a_fresh_store(tmp_path: Path) -> None:
    """The packaged bundle can seed a store before any measured extraction ran."""
    store = gcs_artifacts.LocalStore(tmp_path)
    summary = publish_packaged_priors(dataset_id="benchmark-v1", ml_store=store)

    assert summary["status"] == "published"
    assert summary["source"] == "packaged_bundle"
    assert summary["provenance_kind"] == "bootstrap_defaults"
    published = tmp_path / "ml" / "priors" / "benchmark-v1" / "priors.json"
    assert load_priors(published, strict=True).sha256() == summary["priors"]["sha256"]


def test_extraction_job_publishes_from_local_raw_datasets(tmp_path: Path) -> None:
    """Stages 1-3 run end to end against a filesystem-backed raw store."""
    raw_root = tmp_path / "raw"
    for relative in gcs_artifacts.RAW_DATASET_FILES:
        if relative.endswith("churn_events.csv"):
            continue
        target = raw_root / "ml" / "raw" / "benchmark-v1" / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        _raw_frame_for(relative).to_csv(target, index=False)

    summary = run_extraction(
        dataset_id="benchmark-v1",
        raw_store=gcs_artifacts.LocalStore(raw_root),
        ml_store=gcs_artifacts.LocalStore(tmp_path / "ml"),
    )

    assert summary["status"] == "published"
    assert summary["provenance_kind"] == "measured"
    assert set(summary["input_files"]) == {
        "hr/human_resources.csv",
        "churn/customer_churn.csv",
        "saas/subscriptions.csv",
        "saas/feature_usage.csv",
    }
    bundle = load_priors(Path(summary["priors"]["location"]), strict=True)
    assert bundle.provenance_kind == "measured"


def _raw_frame_for(relative: str) -> pd.DataFrame:
    """Build a minimal but valid upstream frame for one raw dataset file."""
    if relative == "hr/human_resources.csv":
        rows: list[dict[str, Any]] = []
        for index in range(80):
            hire = pd.Timestamp("2022-01-01") + pd.Timedelta(days=index * 7)
            terminated = index % 5 == 0
            rows.append(
                {
                    "Department": ["Sales", "Production", "IT/IS", "HR", "Marketing"][index % 5],
                    "DateofHire": hire.strftime("%m/%d/%Y"),
                    "DateofTermination": (hire + pd.Timedelta(days=300)).strftime("%m/%d/%Y")
                    if terminated
                    else "",
                    "Termd": int(terminated),
                }
            )
        return pd.DataFrame(rows)
    if relative == "churn/customer_churn.csv":
        rng = np.random.default_rng(11)
        days = rng.uniform(0, 60, 300)
        usage = rng.uniform(0, 100, 300)
        churn = (
            rng.random(300) < 1.0 / (1.0 + np.exp(-(-2.0 + 0.08 * days - 0.05 * usage)))
        ).astype(int)
        return pd.DataFrame(
            {
                "last_login_days": days,
                "usage_frequency": usage,
                "support_tickets": rng.integers(0, 5, 300),
                "churn": churn,
            }
        )
    if relative == "saas/subscriptions.csv":
        return pd.DataFrame(
            {
                "subscription_id": ["sub_a", "sub_b", "sub_c"],
                "seats": [10, 20, 5],
                "arr": [18000.0, 60000.0, 3000.0],
                "start_date": ["2024-01-01"] * 3,
                "end_date": ["2025-06-30"] * 3,
                "category": ["Sales", "Engineering", "Collaboration"],
            }
        )
    usage_rows = [
        {
            "subscription_id": subscription,
            "usage_date": (pd.Timestamp("2025-06-30") + pd.Timedelta(days=offset)).strftime(
                "%Y-%m-%d"
            ),
            "usage_count": 10 + max(0, -offset),
        }
        for subscription in ("sub_a", "sub_b", "sub_c")
        for offset in range(-90, 1)
    ]
    return pd.DataFrame(usage_rows)


def _well_formed_feature_frame() -> pd.DataFrame:
    """Build a frame that satisfies every dataset-validation precondition."""
    rows: list[dict[str, Any]] = []
    rng = np.random.default_rng(3)
    for index in range(150):
        department = ["Engineering", "Sales", "Marketing", "Finance"][index % 4]
        churned = index % 10 < 3
        logins_30 = int(rng.integers(0, 2)) if churned else int(rng.integers(2, 12))
        logins_90 = logins_30 + int(rng.integers(1, 10))
        for horizon in (120, 90, 60, 30):
            row: dict[str, Any] = {column: float(rng.normal()) for column in FEATURE_COLUMNS}
            row.update(
                {
                    "tenant_id": "bench_train_01",
                    "employee_id": f"u{index}",
                    "app_name": "slack",
                    "department": department,
                    "renewal_horizon_days": horizon,
                    "logins_30d": logins_30,
                    "logins_60d": int(rng.integers(logins_30, logins_90 + 1)),
                    "logins_90d": logins_90,
                    "days_since_last_login": int(rng.integers(0, 90)),
                    TARGET_COLUMN: int(churned),
                }
            )
            rows.append(row)
    return pd.DataFrame(rows)


def test_dataset_validation_accepts_a_well_formed_frame() -> None:
    """A complete frame with both classes and four horizons passes."""
    report = dataset.validate_dataset(_well_formed_feature_frame())

    assert report.passed, report.failures
    assert report.labeled_rows == 600
    assert report.horizons == [30, 60, 90, 120]
    assert report.departments == ["Engineering", "Finance", "Marketing", "Sales"]
    dataset.assert_valid_dataset(report)


def test_dataset_validation_rejects_empty_and_incomplete_frames() -> None:
    """Empty frames and frames missing model inputs fail with explicit reasons."""
    empty = dataset.validate_dataset(pd.DataFrame())
    assert not empty.passed
    assert empty.failures == ["dataset is empty"]

    incomplete = _well_formed_feature_frame().drop(columns=["logins_30d"])
    report = dataset.validate_dataset(incomplete)
    assert not report.passed
    assert any("logins_30d" in failure for failure in report.failures)
    with pytest.raises(dataset.DatasetValidationError) as excinfo:
        dataset.assert_valid_dataset(report)
    assert excinfo.value.report is report


def test_dataset_validation_rejects_a_single_class_label() -> None:
    """A degenerate label rate cannot train a classifier."""
    frame = _well_formed_feature_frame()
    frame[TARGET_COLUMN] = 1
    report = dataset.validate_dataset(frame)

    assert not report.passed
    assert any("both retained and churned" in failure for failure in report.failures)
    assert any("label rate" in failure for failure in report.failures)


def test_generated_labels_match_the_gold_rule_exactly() -> None:
    """``retained_label`` is derived from telemetry, never decided in advance.

    The check re-implements the rule from ``03_gold_seat_features.sql`` against
    the raw tables, so a drift in either implementation fails the test.
    """
    bundle = generate_company_telemetry(
        tenant_id="bench_train_01",
        headcount=90,
        renewal_dates=tuple(
            REFERENCE_TODAY - timedelta(days=offset) for offset in (390, 300, 210, 120, 45)
        ),
        tools=TRAINING_CATALOG,
        growth_profile="steady",
        seed=47,
        reference_today=REFERENCE_TODAY,
        priors=load_priors(strict=True),
    )
    assert "retained_label" not in bundle["fact_seat_assignments"].columns
    assert "retained_label" not in bundle["fact_sso_events"].columns

    features = build_features_from_telemetry(bundle, reference_today=REFERENCE_TODAY)
    labeled = features[features[TARGET_COLUMN].notna()]
    assert not labeled.empty

    users = bundle["dim_users"].set_index(["tenant_id", "user_id"])
    events = bundle["fact_sso_events"].copy()
    events["occurred_at"] = pd.to_datetime(events["occurred_at"], utc=True).dt.tz_localize(None)

    mismatches: list[tuple[str, str, int, int]] = []
    for row in labeled.sample(min(80, len(labeled)), random_state=7).itertuples(index=False):
        renewal = date.fromisoformat(str(row.renewal_date))
        user = users.loc[(row.tenant_id, row.employee_id)]
        hire = date.fromisoformat(str(user["hire_date"]))
        termination = user["termination_date"]
        term = (
            date.fromisoformat(str(termination))
            if isinstance(termination, str) and termination
            else None
        )
        active = hire <= renewal and (term is None or term >= renewal)

        seat_events = events[
            (events["tenant_id"] == row.tenant_id)
            & (events["user_id"] == row.employee_id)
            & (events["app_name"] == row.app_name)
        ]
        window_start = pd.Timestamp(renewal - timedelta(days=30))
        window_end = pd.Timestamp(renewal)
        logins = int(
            (
                (seat_events["occurred_at"] >= window_start)
                & (seat_events["occurred_at"] < window_end)
            ).sum()
        )
        expected = int(active and logins >= 2)
        if expected != int(row.retained_label):
            mismatches.append((row.employee_id, row.app_name, expected, int(row.retained_label)))

    assert not mismatches, mismatches[:5]


def test_generated_engagement_decays_instead_of_collapsing_on_the_label() -> None:
    """Churned seats were engaged earlier, which label-first generation forbids."""
    bundle = generate_company_telemetry(
        tenant_id="bench_train_01",
        headcount=120,
        renewal_dates=tuple(
            REFERENCE_TODAY - timedelta(days=offset) for offset in (390, 300, 210, 120, 45)
        ),
        tools=TRAINING_CATALOG,
        growth_profile="steady",
        seed=47,
        reference_today=REFERENCE_TODAY,
        priors=load_priors(strict=True),
    )
    features = build_features_from_telemetry(bundle, reference_today=REFERENCE_TODAY)
    churned = features[features[TARGET_COLUMN] == 0]
    retained = features[features[TARGET_COLUMN] == 1]

    assert not churned.empty and not retained.empty
    # Churned seats were genuinely used: engagement decays across the 90-day
    # window instead of being switched off as soon as the outcome is known.
    assert churned["logins_90d"].gt(0).mean() > 0.8
    assert (churned["logins_90d"] >= 4).any()
    # The signal is real but imperfect, which is what a leak-free generator
    # should produce: churned seats are less active than retained ones, not
    # perfectly separable from them.
    assert churned["logins_30d"].mean() < retained["logins_30d"].mean()
    assert churned["login_momentum"].mean() < retained["login_momentum"].mean()


class _MemoryBlob:
    """GCS-compatible blob carrying bytes and immutable model metadata in memory."""

    def __init__(self, objects: dict[str, Any], name: str) -> None:
        """Bind one key to the shared fake bucket."""
        self.objects = objects
        self.name = name
        self.metadata: dict[str, str] = {}
        self.generation = 1

    def exists(self) -> bool:
        """Report object presence without contacting GCS."""
        return self.name in self.objects

    def reload(self) -> None:
        """Read the same metadata that a worker would load from GCS."""
        self.metadata = dict(self.objects[self.name][1])

    def upload_from_filename(self, filename: str, *, content_type: str) -> None:
        """Store artifact bytes alongside their checksum and model identity."""
        self.objects[self.name] = (Path(filename).read_bytes(), dict(self.metadata))

    def download_as_bytes(self) -> bytes:
        """Fetch bytes or reproduce GCS's not-found exception."""
        if not self.exists():
            raise NotFound(self.name)
        return self.objects[self.name][0]

    def download_to_filename(self, filename: str) -> None:
        """Materialize an artifact for the real LightGBM loader."""
        Path(filename).write_bytes(self.download_as_bytes())


def test_pipeline_runs_stages_four_to_nine_against_a_local_store(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Publish a generated model and load its versioned sidecars for real inference."""
    from zellovest_workers.ml import experiments, train_vertex
    from zellovest_workers.tasks import seat_forecasting

    objects: dict[str, Any] = {}
    bucket = SimpleNamespace(blob=lambda name: _MemoryBlob(objects, name))
    client = SimpleNamespace(bucket=lambda _name: bucket)
    monkeypatch.setattr(train_vertex, "_storage_client", lambda _config: client)
    tracker = MagicMock(return_value=True)
    monkeypatch.setattr(experiments, "log_run", tracker)
    summary = run_pipeline(
        TrainingConfig(
            project_id="local",
            region="local",
            ml_bucket="local",
            dataset_id="benchmark-local",
        ),
        store=gcs_artifacts.LocalStore(tmp_path),
        priors_path=default_priors_path(),
        reference_today=REFERENCE_TODAY,
        training_tenants=1,
        seed=47,
        publish_model=True,
        run_id="test-run",
    )

    assert summary["status"] == "approved"
    assert summary["validation"]["passed"], summary["validation"]["failures"]
    assert summary["priors_kind"] == "bootstrap_defaults"
    assert len(summary["priors_sha256"]) == 64
    assert summary["model"]["metrics"]["roc_auc"] > 0.65
    root = tmp_path / "ml" / "datasets" / "benchmark-local" / "test-run"
    assert (root / "validation.json").is_file()
    manifest = json.loads((root / "manifest.json").read_text("utf-8"))
    assert set(manifest["tables"]) == {
        "dim_users",
        "fact_seat_assignments",
        "fact_sso_events",
        "dim_contracts",
        "features_train",
        "features_inference",
        "inference_dim_users",
        "inference_fact_seat_assignments",
        "inference_fact_sso_events",
        "inference_dim_contracts",
    }
    assert manifest["priors_sha256"] == summary["priors_sha256"]
    assert manifest["reference_date"] == REFERENCE_TODAY.isoformat()
    tracker.assert_called_once()
    assert tracker.call_args.kwargs["parameters"]["priors_sha256"] == summary["priors_sha256"]
    metrics = json.loads(objects["models/latest/metrics.json"][0])
    assert metrics["evaluation_scope"] == "synthetic_holdout_only"
    assert metrics["priors_kind"] == "bootstrap_defaults"
    # A concurrent publication changes mutable sidecars, but the loader must
    # still use the complete immutable version referenced by the latest booster.
    objects["models/latest/calibration.json"] = (b"invalid sidecar", {})
    monkeypatch.setattr(seat_forecasting, "make_storage_client", lambda _project: client)
    predictor = seat_forecasting.load_latest_model(SimpleNamespace(
        seat_synthetic_mode=False, gcs_ml_bucket="local", gcs_ml_synth="",
        seat_model_cache_dir=str(tmp_path / "model-cache"), google_cloud_project="local",
    ))
    inference = pd.read_parquet(root / "features_inference.parquet")
    probabilities = predictor.predict(inference.to_dict("records"))
    assert np.isfinite(probabilities).all()
    assert ((probabilities >= 0) & (probabilities <= 1)).all()
