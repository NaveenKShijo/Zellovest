"""Integration coverage for seat feature mocks, optimization, and DB sync."""

from __future__ import annotations

import re
import uuid
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import numpy as np
import pandas as pd
import pytest
from sqlalchemy import create_engine, func, select
from sqlalchemy.orm import Session, sessionmaker
from zellovest_shared.config import MLRuntimeSettings, Settings
from zellovest_shared.db.intelligence import SeatForecast
from zellovest_workers.ml.experiments import normalise_run_id
from zellovest_workers.ml.feature_pipeline import (
    SQL_DIRECTORY,
    SQL_FILES,
    FeaturePipelineConfig,
    render_sql,
    validate_raw_feeds,
)
from zellovest_workers.ml.optimizer import optimize_commitment, poisson_binomial_pmf
from zellovest_workers.ml.train_vertex import (
    FEATURE_COLUMNS,
    ModelRejectedError,
    TrainingMetrics,
    train_challenger,
    validate_challenger,
)
from zellovest_workers.tasks import seat_forecasting
from zellovest_workers.tasks.seat_forecasting import ActiveSeat

TELEMETRY_DIRECTORY = Path(__file__).resolve().parents[2] / "data" / "telemetry"


def test_feature_sql_templates_render_without_unresolved_placeholders() -> None:
    """Ensure documented SQL comments do not look like unresolved variables."""
    config = FeaturePipelineConfig(
        project_id="test-project",
        tenant_id="tenant_test",
        gcs_raw_bucket="test-raw-bucket",
        bronze_dataset="bronze",
        silver_dataset="silver",
        gold_dataset="gold",
        bq_location="US",
        default_trueup_penalty_rate=0.25,
    )

    for filename in SQL_FILES:
        rendered = render_sql(
            (SQL_DIRECTORY / filename).read_text(encoding="utf-8"),
            config.template_values(),
        )
        assert "{{" not in rendered
        assert "}}" not in rendered
        if filename == "01_bronze_okta_logs.sql":
            assert "autodetect =" not in rendered.lower()
            for uri in re.findall(r"gs://[^']+", rendered):
                assert uri.count("*") <= 1


def test_raw_feed_validation_allows_missing_optional_feeds_and_builds_empty_tables(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Assignments and HRIS may be absent while required customer feeds remain present."""
    from google.cloud import storage

    config = FeaturePipelineConfig(
        project_id="test-project", tenant_id="tenant-one", gcs_raw_bucket="raw-bucket",
        bronze_dataset="bronze", silver_dataset="silver", gold_dataset="gold",
        bq_location="US", default_trueup_penalty_rate=0.25,
    )

    class _Blob:
        """Represent one object returned by the fake bucket listing."""

        def __init__(self, name: str) -> None:
            """Keep the path checked by raw-feed validation."""
            self.name = name

    class _StorageClient:
        """Return only the required source objects from the fake bucket."""

        def __init__(self, project: str) -> None:
            """Check that validation uses this test's GCP project."""
            assert project == "test-project"

        def list_blobs(self, bucket: str, *, prefix: str) -> list[_Blob]:
            """Return a valid object for required feeds and none for optional feeds."""
            assert bucket == "raw-bucket"
            if prefix.endswith(("okta_logs/sync=", "license_contracts/sync=")):
                return [_Blob(prefix + "batch-1/events.jsonl.gz")]
            return []

    monkeypatch.setattr(storage, "Client", _StorageClient)
    missing = validate_raw_feeds(config)
    assert missing == ("license_assignments", "hris_employees")
    rendered = render_sql(
        (SQL_DIRECTORY / "01_bronze_okta_logs.sql").read_text(encoding="utf-8"),
        config.template_values(missing),
    )
    assert "CREATE TABLE `test-project.bronze.license_assignments` (sync STRING)" in rendered
    assert "CREATE TABLE `test-project.bronze.hris_employees` (sync STRING)" in rendered
    assert "CREATE OR REPLACE EXTERNAL TABLE" in rendered


def test_raw_feed_validation_still_requires_okta_and_contract_data(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An absent essential source feed remains an explicit pipeline failure."""
    from google.cloud import storage

    config = FeaturePipelineConfig(
        project_id="test-project", tenant_id="tenant-one", gcs_raw_bucket="raw-bucket",
        bronze_dataset="bronze", silver_dataset="silver", gold_dataset="gold",
        bq_location="US", default_trueup_penalty_rate=0.25,
    )
    monkeypatch.setattr(
        storage,
        "Client",
        lambda **_: SimpleNamespace(list_blobs=lambda *_a, **_k: []),
    )
    with pytest.raises(
        ValueError,
        match="Missing required raw feeds: okta_logs, license_contracts",
    ):
        validate_raw_feeds(config)


def test_raw_feed_validation_accepts_all_four_feeds(monkeypatch: pytest.MonkeyPatch) -> None:
    """The complete customer data path remains eligible for normal model inference."""
    from google.cloud import storage

    config = FeaturePipelineConfig(
        project_id="test-project", tenant_id="tenant-one", gcs_raw_bucket="raw-bucket",
        bronze_dataset="bronze", silver_dataset="silver", gold_dataset="gold",
        bq_location="US", default_trueup_penalty_rate=0.25,
    )

    class _Blob:
        """Represent a single valid feed object in the fake bucket."""

        def __init__(self, name: str) -> None:
            """Store the object path for the feed validator."""
            self.name = name

    class _StorageClient:
        """Return a valid object for each of the four raw feed prefixes."""

        def __init__(self, **_: Any) -> None:
            """Accept the configured project argument from the storage client."""

        def list_blobs(self, bucket: str, *, prefix: str) -> list[_Blob]:
            """Return one object under the requested prefix."""
            assert bucket == "raw-bucket"
            return [_Blob(prefix + "batch-1/events.jsonl.gz")]

    monkeypatch.setattr(storage, "Client", _StorageClient)
    assert validate_raw_feeds(config) == ()


def test_gold_sql_emits_contract_rows_without_assignment_or_hris_rows() -> None:
    """Contract cohorts survive left joins and missing employee fields default safely."""
    gold_sql = (SQL_DIRECTORY / "03_gold_seat_features.sql").read_text(encoding="utf-8")
    assert "FROM contract_horizons\n  LEFT JOIN assignments" in gold_sql
    assert "LEFT JOIN employees" in gold_sql
    assert "'Unassigned'" in gold_sql
    assert "features.employee_id IS NULL THEN NULL" in gold_sql
    assert "COALESCE(features.assigned_at, features.feature_as_of_date)" in gold_sql


def test_vertex_experiment_run_id_uses_valid_resource_characters() -> None:
    """Timestamp model versions must be normalized before Vertex run creation."""
    run_id = normalise_run_id("v_20261121T070616Z")
    assert run_id == "v-20261121t070616z"
    assert re.fullmatch(r"[a-z0-9][a-z0-9-]{0,127}", run_id)


class _TelemetryPredictor:
    """Deterministic stand-in for a calibrated LightGBM booster."""

    model_version = "v_test_telemetry"

    def predict(self, feature_rows: Sequence[Mapping[str, Any]]) -> np.ndarray:
        """Map synthetic 30-day activity into bounded retention probabilities."""
        return np.asarray(
            [min(0.98, 0.10 + (float(row["logins_30d"]) * 0.04)) for row in feature_rows]
        )


def _synthetic_feature_mock() -> tuple[list[ActiveSeat], list[dict[str, Any]]]:
    """Build a mocked BigQuery response from repository telemetry Parquet files."""
    assignments = pd.read_parquet(TELEMETRY_DIRECTORY / "fact_seat_assignments.parquet")
    events = pd.read_parquet(TELEMETRY_DIRECTORY / "fact_sso_events.parquet")
    users = pd.read_parquet(TELEMETRY_DIRECTORY / "dim_users.parquet")
    active = assignments[assignments["status"].str.upper() == "ACTIVE"].copy()
    candidates = active.merge(
        events[["tenant_id", "user_id", "app_id", "occurred_at"]],
        on=["tenant_id", "user_id", "app_id"],
        how="inner",
    )
    if candidates.empty:
        pytest.fail("synthetic assignment and SSO telemetry have no joinable rows")
    tenant_id, app_id = candidates[["tenant_id", "app_id"]].iloc[0]
    cohort = active[(active["tenant_id"] == tenant_id) & (active["app_id"] == app_id)].head(20)
    cohort = cohort.merge(
        users[["tenant_id", "user_id", "department"]],
        on=["tenant_id", "user_id"],
        how="left",
        suffixes=("", "_hris"),
    )
    cohort_events = events[(events["tenant_id"] == tenant_id) & (events["app_id"] == app_id)]
    as_of = pd.Timestamp(cohort_events["occurred_at"].max()).normalize()
    vendor_id = uuid.uuid4()
    department_ids: dict[str, uuid.UUID] = {}
    seats: list[ActiveSeat] = []
    features: list[dict[str, Any]] = []
    for assignment in cohort.to_dict("records"):
        department = str(
            assignment.get("department_hris") or assignment.get("department") or "Unassigned"
        )
        department_id = department_ids.setdefault(department, uuid.uuid4())
        user_events = cohort_events[cohort_events["user_id"] == assignment["user_id"]]
        ages = (as_of - pd.to_datetime(user_events["occurred_at"]).dt.normalize()).dt.days
        login_30 = int((ages <= 30).sum())
        login_60 = int((ages <= 60).sum())
        login_90 = int((ages <= 90).sum())
        days_since = int(ages.min()) if not ages.empty else 9999
        department_lower = department.casefold()
        features.append(
            {
                "tenant_id": tenant_id,
                "employee_id": assignment["user_id"],
                "vendor_id": str(vendor_id),
                "logins_30d": login_30,
                "logins_60d": login_60,
                "logins_90d": login_90,
                "days_since_last_login": days_since,
                "login_momentum": (login_30 / 30.0) / ((login_90 / 90.0) + 1e-4),
                "tenure_days": 365,
                "days_since_assigned": 180,
                "department_churn_rate": 0.08,
                "department_engineering": int("engineering" in department_lower),
                "department_sales": int("sales" in department_lower),
                "department_marketing": int("marketing" in department_lower),
                "department_finance": int("finance" in department_lower),
                "department_hr": int("hr" in department_lower),
                "department_operations": int("operations" in department_lower),
                "department_other": 0,
                "annual_seat_cost": 1200.0,
                "trueup_penalty_rate": 0.25,
                "has_assignment_record": True,
                "has_hris_record": True,
            }
        )
        seats.append(
            ActiveSeat(
                employee_id=str(assignment["user_id"]),
                vendor_id=str(vendor_id),
                department_id=department_id,
                department=department,
                seats=1,
            )
        )
    return seats, features


def test_poisson_binomial_distribution_is_normalized() -> None:
    """Exact demand convolution returns all N+1 outcomes and unit mass."""
    pmf = poisson_binomial_pmf([0.2, 0.5, 0.9])
    assert len(pmf) == 4
    assert float(pmf.sum()) == pytest.approx(1.0)


def test_high_penalty_protects_with_at_least_as_many_committed_seats() -> None:
    """A larger true-up penalty raises the critical fractile and commitment."""
    probabilities = [0.22, 0.38, 0.51, 0.64, 0.73, 0.82, 0.91]
    low_penalty = optimize_commitment(probabilities, 1000.0, 0.0)
    high_penalty = optimize_commitment(probabilities, 1000.0, 2.0)
    assert high_penalty.critical_fractile > low_penalty.critical_fractile
    assert high_penalty.recommended_seats >= low_penalty.recommended_seats
    assert high_penalty.commitment_confidence >= low_penalty.commitment_confidence


def test_champion_gate_rejects_bad_calibration_and_f1_regression() -> None:
    """Both mandatory challenger gates produce an explicit rejection."""
    metrics = TrainingMetrics(
        roc_auc=0.70,
        log_loss=0.60,
        # Above the coarse Brier ceiling: a score this high is unusable even
        # before the relative skill check is applied.
        brier_score=0.30,
        f1=0.65,
        decision_threshold=0.5,
        train_rows=100,
        validation_rows=20,
        test_rows=20,
    )
    with pytest.raises(ModelRejectedError, match="Brier score.*lower than champion F1"):
        validate_challenger(metrics, {"f1": 0.75})


def test_lightgbm_training_and_calibration_smoke() -> None:
    """The Vertex training core fits an early-stopped, calibrated challenger."""
    random = np.random.default_rng(47)
    row_count = 120
    frame = pd.DataFrame(
        {column: random.normal(size=row_count) for column in FEATURE_COLUMNS}
    )
    frame["retained_label"] = np.arange(row_count) % 2
    frame["feature_as_of_date"] = pd.date_range("2025-01-01", periods=row_count)
    booster, calibration, metrics, parameters = train_challenger(frame)
    assert booster.current_iteration() > 0
    assert np.isfinite(calibration.coefficient)
    assert 0.0 <= metrics.brier_score <= 1.0
    assert parameters["feature_columns"] == list(FEATURE_COLUMNS)


def test_worker_uses_parquet_feature_mock_and_inserts_forecasts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Run the Celery task body with mocked BigQuery and a real SQL seat table."""
    active_seats, feature_rows = _synthetic_feature_mock()
    for row in feature_rows:
        row["logins_30d"] = max(int(row["logins_30d"]), 1)
    tenant_id = str(feature_rows[0]["tenant_id"])
    engine = create_engine("sqlite+pysqlite:///:memory:")
    SeatForecast.__table__.create(engine)
    factory = sessionmaker(bind=engine, class_=Session, expire_on_commit=False)

    monkeypatch.setattr(
        seat_forecasting,
        "get_settings",
        lambda: SimpleNamespace(
            seat_default_trueup_penalty_rate=0.25,
            seat_min_okta_login_coverage=0.30,
        ),
    )
    monkeypatch.setattr(seat_forecasting, "get_session_factory", lambda: factory)
    monkeypatch.setattr(
        seat_forecasting,
        "fetch_bigquery_features",
        lambda *_args, **_kwargs: feature_rows,
    )
    monkeypatch.setattr(
        seat_forecasting,
        "load_active_seats",
        lambda *_args, **_kwargs: active_seats,
    )
    monkeypatch.setattr(
        seat_forecasting,
        "load_renewal_candidates",
        lambda *_args, **_kwargs: {
            str(feature_rows[0]["vendor_id"]): seat_forecasting.RenewalCandidate(
                str(feature_rows[0]["vendor_id"]),
                datetime.now(tz=UTC).date() + timedelta(days=60),
            )
        },
    )
    monkeypatch.setattr(
        seat_forecasting,
        "load_latest_model",
        lambda *_args, **_kwargs: _TelemetryPredictor(),
    )

    result = seat_forecasting.run_seat_forecast.run(tenant_id, 90)
    assert result["status"] == "completed"
    assert result["forecasts_written"] > 0
    with factory() as session:
        count = session.scalar(select(func.count()).select_from(SeatForecast))
        stored = session.scalars(select(SeatForecast)).all()
    assert count == result["forecasts_written"]
    assert all(row.tenant_id == tenant_id for row in stored)
    assert all(row.model_version == "v_test_telemetry" for row in stored)
    assert all(row.retention_curve["horizon_days"] == 90 for row in stored)
    assert all(row.method == "lightgbm" for row in stored)
    assert all(row.data_quality == "complete" for row in stored)


def test_hris_missing_does_not_block_sufficient_usage_model_path() -> None:
    """HRIS absence is visible but does not block scoring when model inputs exist."""
    vendor_id = str(uuid.uuid4())
    seat = ActiveSeat("employee-a", vendor_id, None, "Unassigned", 1)
    row = {
        "vendor_id": vendor_id,
        "employee_id": "employee-a",
        "logins_30d": 4,
        "has_assignment_record": True,
        "has_hris_record": False,
    }
    assessment = seat_forecasting.assess_vendor_data_quality(
        active_seats=[seat], feature_rows=[row], vendor_id=vendor_id,
        min_login_coverage=0.30,
    )
    assert assessment.use_model
    assert assessment.data_quality == "partial:hris_employees"
    assert assessment.missing_feeds == ("hris_employees",)


def test_okta_coverage_below_configured_threshold_disables_model() -> None:
    """One active login among four seats falls below the configurable 30% gate."""
    vendor_id = str(uuid.uuid4())
    seats = [
        ActiveSeat(f"employee-{index}", vendor_id, None, "Sales", 1)
        for index in range(4)
    ]
    features = [
        {
            "vendor_id": vendor_id,
            "employee_id": f"employee-{index}",
            "logins_30d": int(index == 0),
            "has_assignment_record": True,
            "has_hris_record": True,
        }
        for index in range(4)
    ]
    assessment = seat_forecasting.assess_vendor_data_quality(
        active_seats=seats,
        feature_rows=features,
        vendor_id=vendor_id,
        min_login_coverage=0.30,
    )
    assert not assessment.use_model
    assert assessment.data_quality == "insufficient_usage"
    assert assessment.login_coverage == pytest.approx(0.25)
    assert assessment.missing_feeds == ("okta_logs",)


def test_heuristic_forecast_persists_observed_seat_count_without_loading_model(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A contract renewal with missing Gold rows gets a low-confidence baseline."""
    tenant_id = "tenant-cold-start"
    vendor_id = str(uuid.uuid4())
    active_seats = [
        ActiveSeat("employee-a", vendor_id, None, "Sales", 2),
        ActiveSeat("employee-b", vendor_id, None, "Sales", 1),
    ]
    renewal = datetime.now(tz=UTC).date() + timedelta(days=60)
    engine = create_engine("sqlite+pysqlite:///:memory:")
    SeatForecast.__table__.create(engine)
    factory = sessionmaker(bind=engine, class_=Session, expire_on_commit=False)
    monkeypatch.setattr(
        seat_forecasting,
        "get_settings",
        lambda: SimpleNamespace(
            seat_default_trueup_penalty_rate=0.25,
            seat_min_okta_login_coverage=0.30,
        ),
    )
    monkeypatch.setattr(seat_forecasting, "get_session_factory", lambda: factory)
    monkeypatch.setattr(seat_forecasting, "fetch_bigquery_features", lambda *_a, **_k: [])
    monkeypatch.setattr(seat_forecasting, "load_active_seats", lambda *_a, **_k: active_seats)
    monkeypatch.setattr(
        seat_forecasting,
        "load_renewal_candidates",
        lambda *_a, **_k: {
            vendor_id: seat_forecasting.RenewalCandidate(vendor_id, renewal)
        },
    )
    monkeypatch.setattr(
        seat_forecasting,
        "load_latest_model",
        lambda *_a, **_k: pytest.fail("heuristic fallback must not load the ML model"),
    )

    result = seat_forecasting.run_seat_forecast.run(tenant_id, 90)
    assert result["status"] == "completed"
    assert result["heuristic_forecasts_written"] == 1
    with factory() as session:
        forecast = session.scalar(select(SeatForecast))
    assert forecast is not None
    assert forecast.current_seats == forecast.recommended_seats == 3
    assert forecast.confidence is None
    assert forecast.forecast_confidence_tier == "low"
    assert forecast.method == "heuristic_contract_based"
    assert forecast.data_quality == "missing_gold_features"
    assert forecast.retention_curve["seat_count_source"] == "tenant_active_license_assignments"


def test_no_assignment_heuristic_is_explicit_and_does_not_fabricate_seats() -> None:
    """A contract-only row reports zero observed assignments with a missing-data flag."""
    vendor_id = str(uuid.uuid4())
    assessment = seat_forecasting.assess_vendor_data_quality(
        active_seats=[],
        feature_rows=[{
            "vendor_id": vendor_id,
            "employee_id": None,
            "has_assignment_record": False,
            "has_hris_record": False,
        }],
        vendor_id=vendor_id,
        min_login_coverage=0.30,
    )
    records = seat_forecasting._build_heuristic_records(
        tenant_id="tenant-one",
        horizon_days=60,
        candidate=seat_forecasting.RenewalCandidate(
            vendor_id, datetime.now(tz=UTC).date() + timedelta(days=60)
        ),
        active_seats=[],
        assessment=assessment,
    )
    assert records[0].current_seats == records[0].recommended_seats == 0
    assert records[0].data_quality == "missing_assignments"
    assert records[0].retention_curve["seat_count_source"] == "no_active_assignments_observed"
    assert records[0].retention_curve["missing_feeds"] == [
        "hris_employees", "license_assignments"
    ]


def test_gcp_ml_credentials_load_from_env_file(monkeypatch: pytest.MonkeyPatch) -> None:
    """The three required GCP ML values load through pydantic ``.env`` support."""
    for variable in (
        "GOOGLE_APPLICATION_CREDENTIALS",
        "GOOGLE_CLOUD_PROJECT",
        "GCS_ML_BUCKET",
    ):
        monkeypatch.delenv(variable, raising=False)
    env_file = Path(__file__).parent / "fixtures" / "seat_forecasting.env"
    settings = Settings(_env_file=env_file)  # type: ignore[call-arg]
    assert settings.google_cloud_project == "project-test"
    assert settings.gcs_ml_bucket == "ml-test"
    assert settings.google_application_credentials == "/secrets/gcp.json"


def test_ml_runtime_settings_do_not_require_application_secrets() -> None:
    """Standalone training configuration loads with only ML runtime values."""
    settings = MLRuntimeSettings(
        _env_file=Path(__file__).parent / "fixtures" / "seat_ml_runtime.env"
    )  # type: ignore[call-arg]
    assert settings.google_cloud_project == "project-test"
    assert settings.gcs_raw_bucket == "raw-test"
    assert settings.gcs_ml_bucket == "ml-test"


def test_forecasting_task_is_registered_on_celery() -> None:
    """The externally documented Celery task name remains stable."""
    from zellovest_workers.celery_app import celery_app

    task_name = "zellovest.workers.tasks.forecasting.run_seat_forecast"
    assert task_name in celery_app.tasks
