"""Feature engineering and dataset validation for synthetic training runs (stage 6).

The generator produces relational tables; this module turns them into the exact
point-in-time feature frame that ``03_gold_seat_features.sql`` produces in
production, then validates that frame before any model sees it.

Validation is deliberately strict and runs before training: a synthetic dataset
with an empty horizon slice, a degenerate label rate, or a non-finite feature
produces a model that trains successfully and fails silently in production.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import date
from typing import Any

import numpy as np
import pandas as pd
from zellovest_shared.logging_conf import get_logger

from zellovest_workers.ml.benchmark_generator import build_features_from_telemetry
from zellovest_workers.ml.train_vertex import FEATURE_COLUMNS, TARGET_COLUMN

logger = get_logger(__name__)

MIN_TRAINING_ROWS = 400
MIN_LABEL_RATE = 0.02
MAX_LABEL_RATE = 0.98
SENTINEL_DAYS = 9999


class DatasetValidationError(ValueError):
    """Raised when a generated dataset fails a mandatory training precondition."""

    def __init__(self, failures: list[str], report: DatasetValidationReport) -> None:
        """Attach the full report so the caller can persist it before re-raising."""
        self.failures = failures
        self.report = report
        super().__init__("; ".join(failures))


@dataclass(frozen=True, slots=True)
class DatasetValidationReport:
    """Machine-readable outcome of the pre-training dataset checks."""

    passed: bool
    rows: int
    labeled_rows: int
    label_rate: float
    horizons: list[int] = field(default_factory=list)
    departments: list[str] = field(default_factory=list)
    apps: list[str] = field(default_factory=list)
    checks: dict[str, bool] = field(default_factory=dict)
    failures: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serialisable representation."""
        return asdict(self)


def build_training_dataset(
    bundle: dict[str, pd.DataFrame],
    *,
    reference_today: date | None = None,
    horizons: tuple[int, ...] = (120, 90, 60, 30),
) -> pd.DataFrame:
    """Turn generated relational tables into the point-in-time feature frame."""
    frame = build_features_from_telemetry(
        bundle,
        horizons=horizons,
        reference_today=reference_today,
    )
    logger.info(
        "training_dataset_built",
        rows=len(frame),
        labeled_rows=int(frame[TARGET_COLUMN].notna().sum()) if not frame.empty else 0,
        horizons=list(horizons),
    )
    return frame


def validate_dataset(
    frame: pd.DataFrame,
    *,
    min_rows: int = MIN_TRAINING_ROWS,
    require_all_horizons: bool = True,
) -> DatasetValidationReport:
    """Validate a generated feature frame and return a structured report.

    Args:
        frame: Feature frame produced by :func:`build_training_dataset`.
        min_rows: Minimum number of labelled rows required for training.
        require_all_horizons: Whether every requested horizon must be present.

    Returns:
        A populated :class:`DatasetValidationReport`; ``passed`` is ``False``
        when any check fails, and ``failures`` explains each one.
    """
    failures: list[str] = []
    checks: dict[str, bool] = {}

    def record(name: str, condition: bool, detail: str) -> None:
        """Store one validation check and explain any failure."""
        checks[name] = bool(condition)
        if not condition:
            failures.append(detail)

    if frame.empty:
        report = DatasetValidationReport(
            passed=False,
            rows=0,
            labeled_rows=0,
            label_rate=0.0,
            checks={"non_empty": False},
            failures=["dataset is empty"],
        )
        return report

    missing = sorted({*FEATURE_COLUMNS, TARGET_COLUMN, "department"} - set(frame.columns))
    record(
        "required_columns",
        not missing,
        f"missing required columns: {missing}",
    )
    if missing:
        return DatasetValidationReport(
            passed=False,
            rows=len(frame),
            labeled_rows=0,
            label_rate=0.0,
            checks=checks,
            failures=failures,
        )

    labeled = frame[frame[TARGET_COLUMN].notna()]
    record(
        "binary_labels",
        bool(labeled[TARGET_COLUMN].isin([0, 1]).all()),
        "labels must be binary 0/1",
    )
    record(
        "minimum_rows",
        len(labeled) >= min_rows,
        f"only {len(labeled)} labelled rows, at least {min_rows} required",
    )

    label_rate = float(labeled[TARGET_COLUMN].mean()) if len(labeled) else 0.0
    record(
        "both_classes",
        len(labeled) > 0 and labeled[TARGET_COLUMN].nunique() == 2,
        "labelled rows must contain both retained and churned examples",
    )
    record(
        "label_rate_range",
        MIN_LABEL_RATE <= label_rate <= MAX_LABEL_RATE,
        f"label rate {label_rate:.4f} outside [{MIN_LABEL_RATE}, {MAX_LABEL_RATE}]",
    )

    numeric = frame[list(FEATURE_COLUMNS)].apply(pd.to_numeric, errors="coerce")
    finite = bool(np.isfinite(numeric.to_numpy(dtype=np.float64, na_value=np.nan)).all())
    record("features_finite", finite, "feature matrix contains NaN or infinite values")

    negative_logins = [
        column
        for column in ("logins_30d", "logins_60d", "logins_90d")
        if column in numeric.columns and (numeric[column] < 0).any()
    ]
    record(
        "logins_non_negative",
        not negative_logins,
        f"negative login counts in {negative_logins}",
    )

    sentinel_ok = bool(numeric["days_since_last_login"].between(0, SENTINEL_DAYS).all())
    record(
        "recency_sentinel_bounds",
        sentinel_ok,
        "days_since_last_login must lie within [0, 9999]",
    )

    horizons = sorted(int(value) for value in frame["renewal_horizon_days"].unique())
    record(
        "horizon_coverage",
        (not require_all_horizons) or set(horizons) == {30, 60, 90, 120},
        f"expected four horizons, found {horizons}",
    )

    monotone = bool(
        (
            (numeric["logins_90d"] >= numeric["logins_60d"])
            & (numeric["logins_60d"] >= numeric["logins_30d"])
        ).all()
    )
    record(
        "login_windows_nested",
        monotone,
        "login windows must satisfy logins_30d <= logins_60d <= logins_90d",
    )

    departments = sorted(str(value) for value in frame["department"].unique())
    record("department_variety", len(departments) >= 3, "fewer than three departments present")

    report = DatasetValidationReport(
        passed=not failures,
        rows=len(frame),
        labeled_rows=len(labeled),
        label_rate=round(label_rate, 6),
        horizons=horizons,
        departments=departments,
        apps=sorted(str(value) for value in frame["app_name"].unique())
        if "app_name" in frame.columns
        else [],
        checks=checks,
        failures=failures,
    )
    logger.info(
        "dataset_validated",
        passed=report.passed,
        rows=report.rows,
        labeled_rows=report.labeled_rows,
        label_rate=report.label_rate,
        failures=report.failures,
    )
    return report


def assert_valid_dataset(report: DatasetValidationReport) -> None:
    """Raise :class:`DatasetValidationError` when a report failed."""
    if not report.passed:
        raise DatasetValidationError(report.failures, report)
