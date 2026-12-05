"""Celery batch inference and PostgreSQL sync for license seat forecasts."""

from __future__ import annotations

import hashlib
import json
import os
import re
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any, Protocol

import numpy as np
import redis
from celery import Task
from sqlalchemy import func, select
from sqlalchemy.orm import Session
from zellovest_shared.config import Settings, get_settings
from zellovest_shared.db.core import Department, Employee
from zellovest_shared.db.intelligence import LicenseAssignment, SeatForecast
from zellovest_shared.db.transact import Contract, ContractStatus
from zellovest_shared.db.session import get_session_factory
from zellovest_shared.logging_conf import get_logger
from zellovest_shared.workers.gcs_writer import make_storage_client

from zellovest_workers.celery_app import QUEUE_ANALYTICS, celery_app
from zellovest_workers.ml.evaluation import build_prediction_log_rows, log_seat_predictions
from zellovest_workers.ml.feature_pipeline import FeaturePipelineConfig, run_feature_pipeline
from zellovest_workers.ml.optimizer import optimize_commitment
from zellovest_workers.ml.train_vertex import (
    FEATURE_COLUMNS,
    CalibrationParameters,
    apply_calibration,
)

logger = get_logger(__name__)
ALLOWED_HORIZONS = frozenset({120, 90, 60, 30})
_BQ_IDENTIFIER = re.compile(r"^[A-Za-z0-9_-]+\.[A-Za-z0-9_]+\.[A-Za-z0-9_]+$")


class RetentionPredictor(Protocol):
    """Minimal batch predictor contract used by the forecast service."""

    model_version: str

    def predict(self, feature_rows: Sequence[Mapping[str, Any]]) -> np.ndarray:
        """Return one calibrated retention probability per feature row."""


@dataclass(frozen=True, slots=True)
class ActiveSeat:
    """Canonical PostgreSQL seat assignment used to scope inference."""

    employee_id: str
    vendor_id: str
    department_id: uuid.UUID | None
    department: str
    seats: int


@dataclass(frozen=True, slots=True)
class RenewalCandidate:
    """Tenant-owned vendor renewal eligible for a horizon forecast."""

    vendor_id: str
    renewal_date: date


@dataclass(frozen=True, slots=True)
class VendorDataAssessment:
    """Data completeness decision for one vendor's model inference."""

    use_model: bool
    data_quality: str
    login_coverage: float | None
    missing_feeds: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class ForecastRecord:
    """Database-ready output for one vendor, department, and horizon cohort."""

    tenant_id: str
    vendor_id: uuid.UUID
    department_id: uuid.UUID | None
    department: str
    forecast_date: date
    current_seats: int
    recommended_seats: int
    retention_curve: dict[str, Any]
    confidence: float | None
    shelfware_amount: float | None
    trueup_risk_amount: float | None
    savings_estimate: float | None
    model_version: str
    horizon_days: int = 90
    renewal_date: date | None = None
    headcount_growth_seats: int = 0
    data_quality: str = "complete"
    method: str = "lightgbm"
    forecast_confidence_tier: str | None = None

    def to_orm(self) -> SeatForecast:
        """Create the canonical immutable ORM record."""
        return SeatForecast(
            tenant_id=self.tenant_id,
            vendor_id=self.vendor_id,
            department_id=self.department_id,
            department=self.department,
            forecast_date=self.forecast_date,
            horizon_days=self.horizon_days,
            renewal_date=self.renewal_date,
            current_seats=self.current_seats,
            recommended_seats=self.recommended_seats,
            headcount_growth_seats=self.headcount_growth_seats,
            retention_curve=self.retention_curve,
            confidence=self.confidence,
            shelfware_amount=self.shelfware_amount,
            trueup_risk_amount=self.trueup_risk_amount,
            savings_estimate=self.savings_estimate,
            model_version=self.model_version,
            data_quality=self.data_quality,
            method=self.method,
            forecast_confidence_tier=(
                self.forecast_confidence_tier or _confidence_tier(self.confidence)
            ),
        )


class LightGBMPredictor:
    """Locally cached LightGBM booster with a Platt calibration sidecar."""

    def __init__(
        self,
        model_path: Path,
        calibration: CalibrationParameters,
        model_version: str,
        feature_columns: Sequence[str] | None = None,
    ) -> None:
        """Load a booster from disk and retain its calibration and schema metadata."""
        import lightgbm as lgb

        self._booster = lgb.Booster(model_file=str(model_path))
        self._calibration = calibration
        self.model_version = model_version
        expected_count = int(self._booster.num_feature())
        resolved_columns = list(feature_columns or FEATURE_COLUMNS)
        if len(resolved_columns) != expected_count:
            resolved_columns = list(FEATURE_COLUMNS[:expected_count])
        self.feature_columns = tuple(resolved_columns)

    def predict_with_raw(
        self, feature_rows: Sequence[Mapping[str, Any]]
    ) -> tuple[np.ndarray, np.ndarray]:
        """Return ``(raw_probabilities, calibrated_probabilities)`` in stable order."""
        matrix: np.ndarray[Any, np.dtype[np.float64]] = np.asarray(
            [
                [float(row.get(column, 0.0) or 0.0) for column in self.feature_columns]
                for row in feature_rows
            ],
            dtype=np.float64,
        )
        raw = np.asarray(self._booster.predict(matrix), dtype=np.float64)
        return raw, apply_calibration(raw, self._calibration)

    def predict(self, feature_rows: Sequence[Mapping[str, Any]]) -> np.ndarray:
        """Predict calibrated retention probabilities in stable feature order."""
        _, calibrated = self.predict_with_raw(feature_rows)
        return calibrated


def _sha256(path: Path) -> str:
    """Calculate a local model artifact's SHA-256 digest."""
    digest = hashlib.sha256()
    with path.open("rb") as model_file:
        for chunk in iter(lambda: model_file.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _atomic_write(path: Path, content: bytes) -> None:
    """Write cache metadata atomically so concurrent workers never see partial data."""
    temporary = path.with_name(f"{path.name}.{uuid.uuid4().hex}.part")
    temporary.write_bytes(content)
    temporary.replace(path)


def load_latest_model(settings: Settings | None = None) -> LightGBMPredictor:
    """Hot-reload ``model.booster`` from GCS with generation and SHA validation."""
    resolved = settings or get_settings()
    synthetic = resolved.seat_synthetic_mode
    configured_bucket = resolved.gcs_ml_synth if synthetic else resolved.gcs_ml_bucket
    bucket_name = configured_bucket.removeprefix("gs://").rstrip("/")
    if not bucket_name:
        raise ValueError("GCS_ML_BUCKET is required for batch inference")

    cache_directory = Path(resolved.seat_model_cache_dir)
    cache_directory.mkdir(parents=True, exist_ok=True)
    model_path = cache_directory / "model.booster"
    manifest_path = cache_directory / "model.manifest.json"
    client = make_storage_client(resolved.google_cloud_project or None)
    bucket = client.bucket(bucket_name)
    model_blob = bucket.blob("models/latest/model.booster")
    model_blob.reload()
    metadata = model_blob.metadata or {}
    expected_sha = metadata.get("sha256", "")
    model_version = metadata.get("model_version", "")
    generation = str(model_blob.generation or "")
    if not expected_sha:
        raise RuntimeError("latest model is missing required sha256 GCS metadata")
    if not model_version:
        raise RuntimeError("latest model is missing required model_version GCS metadata")
    artifact_prefix = metadata.get("artifact_prefix", "models/latest")
    if artifact_prefix != "models/latest" and artifact_prefix != f"models/{model_version}":
        raise RuntimeError("model artifact prefix does not match its version")

    manifest: dict[str, Any] = {}
    if manifest_path.exists():
        try:
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            manifest = {}
    cache_valid = (
        model_path.exists()
        and manifest.get("generation") == generation
        and manifest.get("sha256") == expected_sha
        and _sha256(model_path) == expected_sha
    )
    if not cache_valid:
        temporary = model_path.with_name(f"model.{uuid.uuid4().hex}.part")
        try:
            model_blob.download_to_filename(str(temporary))
            actual_sha = _sha256(temporary)
            if actual_sha != expected_sha:
                raise RuntimeError(
                    f"model SHA mismatch: expected {expected_sha}, received {actual_sha}"
                )
            temporary.replace(model_path)
        finally:
            temporary.unlink(missing_ok=True)

    # Versioned sidecars were fully uploaded before the latest booster was
    # published, so a worker cannot mix two model versions during promotion.
    calibration_blob = bucket.blob(f"{artifact_prefix}/calibration.json")
    calibration_data = json.loads(calibration_blob.download_as_bytes().decode("utf-8"))
    calibration = CalibrationParameters(**calibration_data)

    feature_columns: list[str] | None = None
    schema_blob = bucket.blob(f"{artifact_prefix}/feature_schema.json")
    try:
        if schema_blob.exists():
            schema_data = json.loads(schema_blob.download_as_bytes().decode("utf-8"))
            cols = schema_data.get("feature_columns")
            if isinstance(cols, list) and cols:
                feature_columns = [str(col) for col in cols]
    except Exception:
        if artifact_prefix != "models/latest":
            raise
        feature_columns = None

    _atomic_write(
        manifest_path,
        json.dumps(
            {
                "generation": generation,
                "sha256": expected_sha,
                "model_version": model_version,
            },
            sort_keys=True,
        ).encode("utf-8"),
    )
    logger.info(
        "seat_model_cache_ready",
        model_version=model_version,
        generation=generation,
        cache_hit=cache_valid,
    )
    return LightGBMPredictor(
        model_path,
        calibration,
        model_version,
        feature_columns=feature_columns,
    )


def _feature_table(settings: Settings) -> str:
    """Build and validate the configured fully-qualified Gold table identifier."""
    table = (
        f"{settings.google_cloud_project}.{settings.bigquery_gold_dataset}."
        f"{settings.bigquery_seat_features_table}"
    )
    if not _BQ_IDENTIFIER.fullmatch(table):
        raise ValueError(f"invalid BigQuery feature table identifier: {table!r}")
    return table


def fetch_bigquery_features(
    tenant_id: str,
    horizon_days: int,
    *,
    vendor_id: str | None = None,
    settings: Settings | None = None,
) -> list[dict[str, Any]]:
    """Fetch Gold point-in-time rows, including contract-only vendor placeholders."""
    from google.cloud import bigquery

    resolved = settings or get_settings()
    credentials = None
    if resolved.google_application_credentials:
        from google.oauth2 import service_account

        credentials = service_account.Credentials.from_service_account_file(
            resolved.google_application_credentials
        )
    client = bigquery.Client(
        project=resolved.google_cloud_project,
        credentials=credentials,
    )
    vendor_filter = "AND CAST(vendor_id AS STRING) = @vendor_id" if vendor_id else ""
    query = f"""
        SELECT *
        FROM `{_feature_table(resolved)}`
        WHERE tenant_id = @tenant_id
          AND renewal_horizon_days = @horizon_days
          AND renewal_date >= CURRENT_DATE()
          AND feature_as_of_date <= CURRENT_DATE()
          {vendor_filter}
        QUALIFY ROW_NUMBER() OVER (
          PARTITION BY employee_id, vendor_id
          ORDER BY renewal_date, feature_as_of_date DESC
        ) = 1
    """
    parameters: list[Any] = [
        bigquery.ScalarQueryParameter("tenant_id", "STRING", tenant_id),
        bigquery.ScalarQueryParameter("horizon_days", "INT64", horizon_days),
    ]
    if vendor_id:
        parameters.append(bigquery.ScalarQueryParameter("vendor_id", "STRING", vendor_id))
    job_config = bigquery.QueryJobConfig(query_parameters=parameters)
    rows = [dict(row.items()) for row in client.query(query, job_config=job_config).result()]
    logger.info(
        "seat_features_loaded",
        tenant_id=tenant_id,
        horizon_days=horizon_days,
        rows=len(rows),
    )
    return rows


def load_active_seats(
    session: Session,
    tenant_id: str,
    *,
    vendor_id: str | None = None,
) -> list[ActiveSeat]:
    """Load tenant-scoped active assignments and any available HR departments."""
    statement = (
        select(
            LicenseAssignment.employee_id,
            LicenseAssignment.vendor_id,
            LicenseAssignment.seats,
            Employee.department_id,
            Department.name.label("department_name"),
            Employee.department_raw,
        )
        .join(
            Employee,
            (Employee.id == LicenseAssignment.employee_id)
            & (Employee.tenant_id == LicenseAssignment.tenant_id),
            isouter=True,
        )
        .outerjoin(
            Department,
            (Department.id == Employee.department_id)
            & (Department.tenant_id == LicenseAssignment.tenant_id),
        )
        .where(
            LicenseAssignment.tenant_id == tenant_id,
            LicenseAssignment.status == "active",
            LicenseAssignment.unassigned_at.is_(None),
        )
    )
    if vendor_id:
        try:
            statement = statement.where(LicenseAssignment.vendor_id == uuid.UUID(vendor_id))
        except ValueError as exc:
            raise ValueError("vendor_id must be a UUID") from exc
    seats = [
        ActiveSeat(
            employee_id=str(row.employee_id),
            vendor_id=str(row.vendor_id),
            department_id=row.department_id,
            department=row.department_name or row.department_raw or "Unassigned",
            seats=max(int(row.seats), 1),
        )
        for row in session.execute(statement)
    ]
    logger.info("active_seats_loaded", tenant_id=tenant_id, rows=len(seats))
    return seats


def _parse_renewal_date(value: Any) -> date | None:
    """Coerce a date, datetime, or ISO date string into ``datetime.date``."""
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if isinstance(value, str) and value.strip():
        try:
            return date.fromisoformat(value.strip()[:10])
        except ValueError:
            return None
    return None


def load_renewal_candidates(
    session: Session,
    tenant_id: str,
    horizon_days: int,
    *,
    vendor_id: str | None = None,
    forecast_on: date | None = None,
) -> dict[str, RenewalCandidate]:
    """Load tenant-scoped active contract renewals within the forecast horizon."""
    today = forecast_on or datetime.now(UTC).date()
    renewal_date = func.coalesce(Contract.renewal_date, Contract.end_date)
    statement = select(Contract.vendor_id, renewal_date.label("renewal_date")).where(
        Contract.tenant_id == tenant_id,
        Contract.status == ContractStatus.ACTIVE,
        renewal_date.is_not(None),
        renewal_date >= today,
        renewal_date <= today + timedelta(days=horizon_days),
    )
    if vendor_id:
        try:
            statement = statement.where(Contract.vendor_id == uuid.UUID(vendor_id))
        except ValueError as exc:
            raise ValueError("vendor_id must be a UUID") from exc

    candidates: dict[str, RenewalCandidate] = {}
    for row in session.execute(statement.order_by(renewal_date)):
        vendor_key = str(row.vendor_id)
        candidate = RenewalCandidate(vendor_key, row.renewal_date)
        candidates.setdefault(vendor_key, candidate)
    logger.info(
        "seat_renewal_candidates_loaded",
        tenant_id=tenant_id,
        horizon_days=horizon_days,
        vendor_count=len(candidates),
    )
    return candidates


def _confidence_tier(confidence: float | None) -> str:
    """Map numeric model confidence to the dashboard's stable tier labels."""
    value = float(confidence or 0.0)
    if value >= 0.8:
        return "high"
    if value >= 0.5:
        return "medium"
    return "low"


def assess_vendor_data_quality(
    *,
    active_seats: Sequence[ActiveSeat],
    feature_rows: Sequence[Mapping[str, Any]],
    vendor_id: str,
    min_login_coverage: float,
) -> VendorDataAssessment:
    """Gate model inference on seat-feature coverage and observed Okta logins."""
    vendor_seats = [seat for seat in active_seats if seat.vendor_id == vendor_id]
    vendor_features = [
        row for row in feature_rows if str(row.get("vendor_id")) == vendor_id
    ]
    missing_optional_feeds = {
        feed
        for feed, flag in (
            ("license_assignments", "has_assignment_record"),
            ("hris_employees", "has_hris_record"),
        )
        if any(row.get(flag) is False for row in vendor_features)
    }
    if not vendor_seats:
        return VendorDataAssessment(
            False,
            "missing_assignments",
            None,
            tuple(sorted(missing_optional_feeds | {"license_assignments"})),
        )

    usable_features = {
        (str(row.get("employee_id")), str(row.get("vendor_id"))): row
        for row in vendor_features
        if row.get("employee_id") is not None
    }
    if "license_assignments" in missing_optional_feeds:
        return VendorDataAssessment(
            False,
            "missing_assignments",
            None,
            tuple(sorted(missing_optional_feeds)),
        )
    if not vendor_features:
        return VendorDataAssessment(
            False, "missing_gold_features", None, ("gold_seat_features",)
        )

    covered_seats = 0
    active_count = 0
    login_count = 0
    for seat in vendor_seats:
        active_count += seat.seats
        row = usable_features.get((seat.employee_id, vendor_id))
        if row is None:
            continue
        covered_seats += seat.seats
        if int(row.get("logins_30d") or 0) > 0:
            login_count += seat.seats
    if covered_seats < active_count:
        return VendorDataAssessment(
            False, "missing_gold_features", None,
            ("gold_seat_features",),
        )

    login_coverage = login_count / active_count if active_count else 0.0
    if login_coverage < min_login_coverage:
        return VendorDataAssessment(
            False,
            "insufficient_usage",
            login_coverage,
            tuple(sorted(missing_optional_feeds | {"okta_logs"})),
        )

    missing_hris = "hris_employees" in missing_optional_feeds
    quality = "partial:hris_employees" if missing_hris else "complete"
    missing_feeds = ("hris_employees",) if missing_hris else ()
    return VendorDataAssessment(True, quality, login_coverage, missing_feeds)


def _candidates_from_features(
    feature_rows: Sequence[Mapping[str, Any]],
) -> dict[str, RenewalCandidate]:
    """Derive renewal candidates from existing Gold rows for legacy deployments."""
    candidates: dict[str, RenewalCandidate] = {}
    for row in feature_rows:
        vendor_key = str(row.get("vendor_id") or "")
        renewal = _parse_renewal_date(row.get("renewal_date"))
        if not vendor_key or renewal is None:
            continue
        current = candidates.get(vendor_key)
        if current is None or renewal < current.renewal_date:
            candidates[vendor_key] = RenewalCandidate(vendor_key, renewal)
    return candidates


def _build_heuristic_records(
    *,
    tenant_id: str,
    horizon_days: int,
    candidate: RenewalCandidate,
    active_seats: Sequence[ActiveSeat],
    assessment: VendorDataAssessment,
    forecast_on: date | None = None,
) -> list[ForecastRecord]:
    """Use observed assignments as a low-confidence contract renewal baseline."""
    vendor_seats = [seat for seat in active_seats if seat.vendor_id == candidate.vendor_id]
    groups: dict[tuple[uuid.UUID | None, str], int] = {}
    for seat in vendor_seats:
        key = (seat.department_id, seat.department or "Unassigned")
        groups[key] = groups.get(key, 0) + seat.seats
    if not groups:
        groups[(None, "Unassigned")] = 0

    today = forecast_on or datetime.now(UTC).date()
    records: list[ForecastRecord] = []
    for (department_id, department), current_seats in groups.items():
        try:
            vendor_uuid = uuid.UUID(candidate.vendor_id)
        except ValueError as exc:
            raise ValueError(
                f"renewal candidate vendor_id is not a UUID: {candidate.vendor_id!r}"
            ) from exc
        records.append(
            ForecastRecord(
                tenant_id=tenant_id,
                vendor_id=vendor_uuid,
                department_id=department_id,
                department=department,
                forecast_date=today,
                horizon_days=horizon_days,
                renewal_date=candidate.renewal_date,
                current_seats=current_seats,
                recommended_seats=current_seats,
                headcount_growth_seats=0,
                retention_curve={
                    "horizon_days": horizon_days,
                    "fallback_reason": assessment.data_quality,
                    "missing_feeds": list(assessment.missing_feeds),
                    "okta_login_coverage": (
                        round(assessment.login_coverage, 4)
                        if assessment.login_coverage is not None
                        else None
                    ),
                    "observed_active_seats": current_seats,
                    "seat_count_source": (
                        "tenant_active_license_assignments"
                        if vendor_seats
                        else "no_active_assignments_observed"
                    ),
                },
                confidence=None,
                shelfware_amount=None,
                trueup_risk_amount=None,
                savings_estimate=None,
                model_version="heuristic",
                data_quality=assessment.data_quality,
                method="heuristic_contract_based",
                forecast_confidence_tier="low",
            )
        )
    return records


def _score_and_build(
    *,
    tenant_id: str,
    horizon_days: int,
    active_seats: Sequence[ActiveSeat],
    feature_rows: Sequence[Mapping[str, Any]],
    predictor: RetentionPredictor,
    annual_seat_cost_override: float | None = None,
    penalty_rate_override: float | None = None,
    default_penalty_rate: float = 0.25,
    forecast_on: date | None = None,
    growth_attach_rate: float = 1.0,
    data_quality_by_vendor: Mapping[str, str] | None = None,
) -> tuple[list[ForecastRecord], list[dict[str, Any]]]:
    """Score active seats, optimize cohorts, and construct prediction logs."""
    if horizon_days not in ALLOWED_HORIZONS:
        raise ValueError(f"horizon_days must be one of {sorted(ALLOWED_HORIZONS)}")
    if not active_seats:
        return [], []
    feature_index = {
        (str(row.get("employee_id")), str(row.get("vendor_id"))): row for row in feature_rows
    }
    renewal_vendor_ids = {str(row.get("vendor_id")) for row in feature_rows}
    selected_seats = [seat for seat in active_seats if seat.vendor_id in renewal_vendor_ids]
    if not selected_seats:
        raise ValueError("no active PostgreSQL seats match the BigQuery renewal features")
    missing = [
        (seat.employee_id, seat.vendor_id)
        for seat in selected_seats
        if (seat.employee_id, seat.vendor_id) not in feature_index
    ]
    if missing:
        raise ValueError(
            f"BigQuery feature coverage is incomplete for {len(missing)} active seat assignments"
        )

    scored_features = []
    for seat in selected_seats:
        features = dict(feature_index[(seat.employee_id, seat.vendor_id)])
        actual_horizon = features.get("actual_days_to_renewal")
        if actual_horizon is not None:
            features["renewal_horizon_days"] = actual_horizon
        scored_features.append(features)
    if hasattr(predictor, "predict_with_raw"):
        raw_probabilities, probabilities = predictor.predict_with_raw(scored_features)
    else:
        probabilities = predictor.predict(scored_features)
        raw_probabilities = probabilities

    if len(probabilities) != len(selected_seats):
        raise RuntimeError("predictor returned a different number of probabilities than seats")
    if np.any(~np.isfinite(probabilities)) or np.any((probabilities < 0) | (probabilities > 1)):
        raise RuntimeError("predictor returned invalid retention probabilities")

    grouped: dict[tuple[str, uuid.UUID | None, str], list[tuple[float, Mapping[str, Any]]]] = {}
    for seat, probability, features in zip(
        selected_seats, probabilities, scored_features, strict=True
    ):
        key = (seat.vendor_id, seat.department_id, seat.department)
        expanded = grouped.setdefault(key, [])
        expanded.extend((float(probability), features) for _ in range(seat.seats))

    resolved_forecast_date = forecast_on or datetime.now(UTC).date()
    records: list[ForecastRecord] = []
    cohort_recommendations: dict[tuple[str, str], tuple[int, int]] = {}
    for (vendor_id, department_id, department), values in grouped.items():
        group_probabilities = [value[0] for value in values]
        sample_features = values[0][1]
        annual_cost_value = (
            annual_seat_cost_override
            if annual_seat_cost_override is not None
            else sample_features.get("annual_seat_cost")
        )
        feature_penalty = sample_features.get("trueup_penalty_rate")
        penalty_value = (
            penalty_rate_override
            if penalty_rate_override is not None
            else feature_penalty
            if feature_penalty is not None
            else default_penalty_rate
        )
        if annual_cost_value is None:
            raise ValueError(f"annual seat cost is missing for vendor {vendor_id}")
        if penalty_value is None:
            raise ValueError(f"true-up penalty rate is missing for vendor {vendor_id}")

        dept_growth_rate = float(sample_features.get("department_growth_rate") or 0.0)
        actual_horizon = sample_features.get("actual_days_to_renewal")
        optimization = optimize_commitment(
            group_probabilities,
            float(annual_cost_value),
            float(penalty_value),
            departments=[department] * len(group_probabilities),
            horizon_days=(
                max(1, int(actual_horizon))
                if actual_horizon is not None
                else horizon_days
            ),
            expected_growth_rate=dept_growth_rate,
            growth_attach_rate=growth_attach_rate,
        )
        retention_curve = {
            "horizon_days": horizon_days,
            "expected_demand": optimization.expected_demand,
            "expected_retained_seats": optimization.expected_retained_seats,
            "expected_growth_seats": optimization.expected_growth_seats,
            "critical_fractile": optimization.critical_fractile,
            "expected_shelfware_seats": optimization.expected_shelfware_seats,
            "expected_trueup_seats": optimization.expected_trueup_seats,
            "departments": [curve.to_dict() for curve in optimization.departmental_curves],
        }
        try:
            vendor_uuid = uuid.UUID(vendor_id)
        except ValueError as exc:
            raise ValueError(f"Gold feature vendor_id is not a UUID: {vendor_id!r}") from exc

        cohort_recommendations[(vendor_id, department)] = (
            optimization.recommended_seats,
            optimization.current_seats,
        )
        records.append(
            ForecastRecord(
                tenant_id=tenant_id,
                vendor_id=vendor_uuid,
                department_id=department_id,
                department=department,
                forecast_date=resolved_forecast_date,
                horizon_days=horizon_days,
                renewal_date=_parse_renewal_date(sample_features.get("renewal_date")),
                current_seats=optimization.current_seats,
                recommended_seats=optimization.recommended_seats,
                headcount_growth_seats=round(optimization.expected_growth_seats),
                retention_curve=retention_curve,
                confidence=optimization.commitment_confidence,
                shelfware_amount=optimization.shelfware_amount,
                trueup_risk_amount=optimization.trueup_risk_amount,
                savings_estimate=optimization.savings_estimate,
                model_version=predictor.model_version,
                data_quality=(data_quality_by_vendor or {}).get(vendor_id, "complete"),
                method="lightgbm",
                forecast_confidence_tier=_confidence_tier(
                    optimization.commitment_confidence
                ),
            )
        )

    prediction_logs = build_prediction_log_rows(
        tenant_id=tenant_id,
        horizon_days=horizon_days,
        forecast_date=resolved_forecast_date,
        model_version=predictor.model_version,
        feature_rows=scored_features,
        raw_probabilities=[float(p) for p in raw_probabilities],
        calibrated_probabilities=[float(p) for p in probabilities],
        cohort_recommendations=cohort_recommendations,
    )
    return records, prediction_logs


def build_forecast_records(
    *,
    tenant_id: str,
    horizon_days: int,
    active_seats: Sequence[ActiveSeat],
    feature_rows: Sequence[Mapping[str, Any]],
    predictor: RetentionPredictor,
    annual_seat_cost_override: float | None = None,
    penalty_rate_override: float | None = None,
    default_penalty_rate: float = 0.25,
    forecast_on: date | None = None,
) -> list[ForecastRecord]:
    """Join features to seats, score individuals, and optimize each department."""
    records, _ = _score_and_build(
        tenant_id=tenant_id,
        horizon_days=horizon_days,
        active_seats=active_seats,
        feature_rows=feature_rows,
        predictor=predictor,
        annual_seat_cost_override=annual_seat_cost_override,
        penalty_rate_override=penalty_rate_override,
        default_penalty_rate=default_penalty_rate,
        forecast_on=forecast_on,
    )
    return records


def persist_forecasts(session: Session, records: Sequence[ForecastRecord]) -> list[uuid.UUID]:
    """Save the latest calculation for each tenant, vendor, department, date, and horizon."""
    inserted: list[uuid.UUID] = []
    for record in records:
        existing = session.scalar(
            select(SeatForecast).where(
                SeatForecast.tenant_id == record.tenant_id,
                SeatForecast.vendor_id == record.vendor_id,
                SeatForecast.department == record.department,
                SeatForecast.forecast_date == record.forecast_date,
                SeatForecast.horizon_days == record.horizon_days,
            )
        )
        if existing is not None:
            fresh = record.to_orm()
            for name in (
                "department_id", "renewal_date", "current_seats", "recommended_seats",
                "headcount_growth_seats", "retention_curve", "confidence", "shelfware_amount",
                "trueup_risk_amount", "savings_estimate", "model_version",
                "data_quality", "method", "forecast_confidence_tier",
            ):
                setattr(existing, name, getattr(fresh, name))
            existing.created_at = datetime.now(UTC)
            inserted.append(existing.id)
            continue
        row = record.to_orm()
        session.add(row)
        session.flush()
        inserted.append(row.id)
    session.commit()
    return inserted


@celery_app.task(
    name="zellovest.workers.tasks.forecasting.refresh_seat_features",
    bind=True,
    queue=QUEUE_ANALYTICS,
    max_retries=10,
)
def refresh_seat_features(
    self: Task, tenant_id: str, run_forecasts: bool = False,
) -> dict[str, Any]:
    """Refresh Gold features after a sync, optionally followed by inference."""
    configured_tenant = os.getenv("TENANT_ID", "").strip()
    if not configured_tenant or configured_tenant != tenant_id:
        raise ValueError("TENANT_ID must match the tenant owning the raw feature feeds")
    settings = get_settings()
    client = redis.Redis.from_url(settings.redis_url)
    lock = client.lock("seat-feature-refresh", timeout=7200, blocking_timeout=0)
    if not lock.acquire():
        raise self.retry(countdown=30)
    try:
        self.update_state(state="PROGRESS", meta={"stage": "refreshing_features"})
        completed = run_feature_pipeline(
            FeaturePipelineConfig.from_environment(tenant_id=tenant_id)
        )
        logger.info("seat_feature_refresh_completed", tenant_id=tenant_id, scripts=completed)
        results = []
        if run_forecasts:
            self.update_state(state="PROGRESS", meta={"stage": "forecasting"})
            for horizon in sorted(ALLOWED_HORIZONS, reverse=True):
                results.append(run_seat_forecast.run(tenant_id, horizon))
        return {
            "status": "completed", "tenant_id": tenant_id,
            "forecasts_written": sum(item.get("forecasts_written", 0) for item in results),
        }
    except Exception:
        logger.exception("seat_feature_refresh_failed", tenant_id=tenant_id)
        raise
    finally:
        lock.release()


@celery_app.task(
    name="zellovest.workers.tasks.forecasting.run_seat_forecast",
    queue=QUEUE_ANALYTICS,
    max_retries=3,
    autoretry_for=(ConnectionError, TimeoutError),
    retry_backoff=True,
    retry_jitter=True,
)
def run_seat_forecast(
    tenant_id: str,
    horizon_days: int,
    vendor_id: str | None = None,
    annual_seat_cost: float | None = None,
    trueup_penalty_rate: float | None = None,
) -> dict[str, Any]:
    """Score eligible seats or write a contract baseline when vendor data is incomplete."""
    if not tenant_id.strip():
        raise ValueError("tenant_id is required")
    if horizon_days not in ALLOWED_HORIZONS:
        raise ValueError(f"horizon_days must be one of {sorted(ALLOWED_HORIZONS)}")
    logger.info(
        "seat_forecast_started",
        tenant_id=tenant_id,
        horizon_days=horizon_days,
        vendor_id=vendor_id,
    )
    settings = get_settings()
    feature_rows = fetch_bigquery_features(
        tenant_id,
        horizon_days,
        vendor_id=vendor_id,
        settings=settings,
    )
    session = get_session_factory()()
    predictor: RetentionPredictor | None = None
    try:
        candidates = load_renewal_candidates(
            session,
            tenant_id,
            horizon_days,
            vendor_id=vendor_id,
        )
        if not candidates:
            candidates = _candidates_from_features(feature_rows)
        if not candidates:
            logger.info(
                "seat_forecast_no_renewals",
                tenant_id=tenant_id,
                horizon_days=horizon_days,
            )
            return {
                "tenant_id": tenant_id,
                "horizon_days": horizon_days,
                "status": "no_renewals",
                "forecasts_written": 0,
            }

        active_seats = load_active_seats(session, tenant_id, vendor_id=vendor_id)
        minimum_coverage = float(
            getattr(settings, "seat_min_okta_login_coverage", 0.30)
        )
        assessments = {
            vendor_key: assess_vendor_data_quality(
                active_seats=active_seats,
                feature_rows=feature_rows,
                vendor_id=vendor_key,
                min_login_coverage=minimum_coverage,
            )
            for vendor_key in candidates
        }
        model_vendor_ids = {
            vendor_key
            for vendor_key, assessment in assessments.items()
            if assessment.use_model
        }
        records: list[ForecastRecord] = []
        prediction_logs: list[dict[str, Any]] = []
        if model_vendor_ids:
            predictor = load_latest_model(settings)
            model_seats = [
                seat for seat in active_seats if seat.vendor_id in model_vendor_ids
            ]
            model_features = [
                row
                for row in feature_rows
                if str(row.get("vendor_id")) in model_vendor_ids
            ]
            model_records, prediction_logs = _score_and_build(
                tenant_id=tenant_id,
                horizon_days=horizon_days,
                active_seats=model_seats,
                feature_rows=model_features,
                predictor=predictor,
                annual_seat_cost_override=annual_seat_cost,
                penalty_rate_override=(
                    trueup_penalty_rate if trueup_penalty_rate is not None else None
                ),
                default_penalty_rate=settings.seat_default_trueup_penalty_rate,
                data_quality_by_vendor={
                    vendor_key: assessments[vendor_key].data_quality
                    for vendor_key in model_vendor_ids
                },
            )
            records.extend(model_records)

        for vendor_key, candidate in candidates.items():
            assessment = assessments[vendor_key]
            if assessment.use_model:
                continue
            logger.warning(
                "seat_forecast_using_contract_heuristic",
                tenant_id=tenant_id,
                vendor_id=vendor_key,
                horizon_days=horizon_days,
                data_quality=assessment.data_quality,
                login_coverage=assessment.login_coverage,
                missing_feeds=list(assessment.missing_feeds),
            )
            records.extend(
                _build_heuristic_records(
                    tenant_id=tenant_id,
                    horizon_days=horizon_days,
                    candidate=candidate,
                    active_seats=active_seats,
                    assessment=assessment,
                )
            )
        forecast_ids = persist_forecasts(session, records)
    except Exception:
        session.rollback()
        logger.exception(
            "seat_forecast_failed",
            tenant_id=tenant_id,
            horizon_days=horizon_days,
            vendor_id=vendor_id,
        )
        raise
    finally:
        session.close()

    logged_predictions = 0
    try:
        logged_predictions = log_seat_predictions(prediction_logs, settings=settings)
    except Exception as exc:
        logger.warning(
            "seat_prediction_log_failed",
            tenant_id=tenant_id,
            horizon_days=horizon_days,
            error=str(exc),
        )

    result = {
        "tenant_id": tenant_id,
        "horizon_days": horizon_days,
        "status": "completed",
        "forecasts_written": len(forecast_ids),
        "ml_forecasts_written": sum(record.method == "lightgbm" for record in records),
        "heuristic_forecasts_written": sum(
            record.method == "heuristic_contract_based" for record in records
        ),
        "predictions_logged": logged_predictions,
        "forecast_ids": [str(value) for value in forecast_ids],
        "model_version": predictor.model_version if predictor else None,
    }
    logger.info("seat_forecast_completed", **result)
    return result
