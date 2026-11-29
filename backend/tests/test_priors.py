"""Tests for the prior bundle contract, schema invariants, and extraction job."""

from __future__ import annotations

import json
from collections.abc import Iterator
from datetime import date, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import numpy as np
import pandas as pd
import pytest
from zellovest_workers.ml.priors import extract
from zellovest_workers.ml.priors.registry import (
    PriorBundleError,
    PriorFailure,
    clear_priors_cache,
    load_priors,
)
from zellovest_workers.ml.priors.schema import (
    BOOTSTRAP_KIND,
    PriorBundle,
    RetentionLogitPrior,
    TenureHazardPrior,
)

pytestmark = pytest.mark.filterwarnings("ignore::DeprecationWarning")


@pytest.fixture(autouse=True)
def _isolate_priors_cache() -> Iterator[None]:
    """Clear the module-level parse cache so tests cannot observe each other."""
    clear_priors_cache()
    yield
    clear_priors_cache()


def _write_bundle(path: Path, mutate: Any = None) -> Path:
    """Write a valid bundle to ``path``, optionally mutating the payload first."""
    payload = PriorBundle.defaults().model_dump(mode="json")
    if mutate is not None:
        mutate(payload)
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


def test_packaged_bundle_loads_in_strict_mode() -> None:
    """The committed v1.json must satisfy strict validation."""
    bundle = load_priors(strict=True)
    assert bundle.provenance_kind == BOOTSTRAP_KIND
    assert abs(sum(item.share for item in bundle.departments.values()) - 1.0) < 1e-9
    assert len(bundle.tenure_hazard.monthly_hazard) == (
        len(bundle.tenure_hazard.bucket_edges_months) - 1
    )


@pytest.mark.parametrize("strict", [False, True])
@pytest.mark.parametrize(
    ("scenario", "reason"),
    [
        ("missing", PriorFailure.MISSING),
        ("invalid_params", PriorFailure.INVALID_PARAMS),
        ("bad_schema", PriorFailure.UNSUPPORTED_SCHEMA),
        ("corrupt_json", PriorFailure.CORRUPTED_JSON),
        ("io_error", PriorFailure.IO_ERROR),
    ],
)
def test_failure_matrix(
    tmp_path: Path,
    scenario: str,
    reason: PriorFailure,
    strict: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Every failure mode raises under strict mode and falls back otherwise."""
    from zellovest_workers.ml.priors import registry

    log = MagicMock()
    monkeypatch.setattr(registry, "logger", log)
    if scenario == "missing":
        target = tmp_path / "absent.json"
    elif scenario == "invalid_params":
        target = _write_bundle(
            tmp_path / "bad.json",
            lambda payload: payload["departments"]["Engineering"].__setitem__("share", 0.9),
        )
    elif scenario == "bad_schema":
        target = _write_bundle(
            tmp_path / "v2.json",
            lambda payload: payload.__setitem__("schema_version", 2),
        )
    elif scenario == "corrupt_json":
        target = tmp_path / "corrupt.json"
        target.write_text("{not valid json", encoding="utf-8")
    else:
        target = _write_bundle(tmp_path / "unreadable.json")

        def unreadable(*args: Any, **kwargs: Any) -> str:
            """Reproduce a read permission failure consistently on every platform."""
            raise PermissionError("test permission denial")

        monkeypatch.setattr(Path, "read_text", unreadable)

    if strict:
        with pytest.raises(PriorBundleError) as excinfo:
            load_priors(target, strict=True)
        assert excinfo.value.reason == reason
    else:
        bundle = load_priors(target, strict=False)
        assert bundle.provenance_kind == BOOTSTRAP_KIND
    assert log.error.call_count == 1
    assert log.error.call_args.args == ("priors_load_failed",)
    assert log.error.call_args.kwargs["reason"] == reason.value
    assert log.error.call_args.kwargs["strict"] is strict


def test_valid_file_is_returned_verbatim(tmp_path: Path) -> None:
    """A valid bundle round-trips through the registry unchanged."""
    payload = PriorBundle.defaults().model_dump(mode="json")
    payload["calibration"]["target_retention_rate"] = 0.83
    target = tmp_path / "priors.json"
    target.write_text(json.dumps(payload), encoding="utf-8")

    bundle = load_priors(target, strict=True)
    assert bundle.calibration.target_retention_rate == 0.83


def test_schema_rejects_share_that_does_not_sum_to_one() -> None:
    """Department shares must form a distribution."""
    payload = PriorBundle.defaults().model_dump(mode="json")
    payload["departments"]["Sales"]["share"] = 0.5
    with pytest.raises(ValueError, match="department shares sum"):
        PriorBundle.model_validate(payload)


def test_schema_rejects_hazard_length_mismatch() -> None:
    """Hazard vector length must equal the number of buckets."""
    with pytest.raises(ValueError, match="tenure hazard length"):
        TenureHazardPrior(
            bucket_edges_months=[0.0, 6.0, 12.0],
            monthly_hazard=[0.02, 0.01, 0.005],
        )


def test_schema_rejects_flipped_recency_coefficient() -> None:
    """A positive recency coefficient is a data error, not a new insight."""
    with pytest.raises(ValueError, match="beta_days_since_login must be negative"):
        RetentionLogitPrior(
            form="empirical",
            beta_days_since_login=0.01,
            beta_log_logins_30d=0.5,
            beta_dept_churn=-1.0,
        )


def test_schema_rejects_unknown_department() -> None:
    """Unknown department labels would silently break the Gold one-hot mapping."""
    payload = PriorBundle.defaults().model_dump(mode="json")
    payload["departments"]["Legal"] = payload["departments"].pop("HR")
    with pytest.raises(ValueError, match="unknown department labels"):
        PriorBundle.model_validate(payload)


def test_sha256_is_stable_across_serialisation() -> None:
    """The lineage digest must not depend on dict ordering or formatting."""
    first = PriorBundle.defaults()
    second = PriorBundle.model_validate(json.loads(first.to_json()))
    assert first.sha256() == second.sha256()


def _hr_frame() -> pd.DataFrame:
    """Build a small HRIS extract with hire and termination dates."""
    rows = []
    for index in range(60):
        hire = pd.Timestamp("2023-01-01") + pd.Timedelta(days=index * 9)
        terminated = index % 4 == 0
        term = hire + pd.Timedelta(days=200) if terminated else pd.NaT
        rows.append(
            {
                "Department": ["Sales", "Production", "IT/IS", "HR", "Marketing"][index % 5],
                "DateofHire": hire.strftime("%m/%d/%Y"),
                "DateofTermination": term.strftime("%m/%d/%Y") if terminated else "",
                "Termd": int(terminated),
            }
        )
    return pd.DataFrame(rows)


def _churn_frame(seed: int = 7) -> pd.DataFrame:
    """Build a churn extract where recency and usage have the expected signs."""
    rng = np.random.default_rng(seed)
    days = rng.uniform(0, 60, 400)
    usage = rng.uniform(0, 100, 400)
    logit = -2.0 + 0.08 * days - 0.05 * usage
    churn = (rng.random(400) < 1.0 / (1.0 + np.exp(-logit))).astype(int)
    return pd.DataFrame(
        {
            "last_login_days": days,
            "usage_frequency": usage,
            "support_tickets": rng.integers(0, 5, 400),
            "churn": churn,
        }
    )


def _saas_frames() -> tuple[pd.DataFrame, pd.DataFrame]:
    """Build subscription and usage frames with a declining pre-renewal curve."""
    subscriptions = pd.DataFrame(
        {
            "subscription_id": [f"sub_{index}" for index in range(6)],
            "seats": [10] * 6,
            "arr": [18000.0] * 6,
            "start_date": ["2024-01-01"] * 6,
            "end_date": ["2025-06-30"] * 6,
            "category": ["Sales", "Engineering", "Collaboration", "Sales", "Engineering", "Sales"],
        }
    )
    end = pd.Timestamp("2025-06-30")
    rows = []
    for subscription in subscriptions["subscription_id"]:
        for offset in range(-90, 1):
            rows.append(
                {
                    "subscription_id": subscription,
                    "usage_date": (end + pd.Timedelta(days=offset)).strftime("%Y-%m-%d"),
                    "usage_count": 10 + max(0, -offset),
                }
            )
    return subscriptions, pd.DataFrame(rows)


def test_build_bundle_fits_every_parameter_from_raw_sources(tmp_path: Path) -> None:
    """The extraction job produces a valid, fully populated bundle."""
    hr_path = tmp_path / "hr.csv"
    churn_path = tmp_path / "churn.csv"
    subscriptions_path = tmp_path / "subscriptions.csv"
    usage_path = tmp_path / "usage.csv"
    _hr_frame().to_csv(hr_path, index=False)
    _churn_frame().to_csv(churn_path, index=False)
    subscriptions, usage = _saas_frames()
    subscriptions.to_csv(subscriptions_path, index=False)
    usage.to_csv(usage_path, index=False)

    bundle = extract.build_bundle(
        hr_csv=hr_path,
        churn_csv=churn_path,
        subscriptions_csv=subscriptions_path,
        usage_csv=usage_path,
    )

    assert bundle.provenance_kind == "measured"
    assert {entry.kind for entry in bundle.provenance} == {"real", "synthetic"}
    assert abs(sum(item.share for item in bundle.departments.values()) - 1.0) < 1e-6
    assert bundle.retention_logit.form == "empirical"
    assert bundle.retention_logit.beta_days_since_login < 0
    assert bundle.retention_logit.beta_log_logins_30d > 0
    assert bundle.decay.midpoint_days > 0
    assert bundle.usage.rate_mean > 0
    assert bundle.validation["hr_rows"] > 0


def test_extraction_requires_both_churn_classes(tmp_path: Path) -> None:
    """A single-class churn extract must fail loudly, not produce a null fit."""
    frame = _churn_frame()
    frame["churn"] = 1
    path = tmp_path / "churn.csv"
    frame.to_csv(path, index=False)
    with pytest.raises(extract.SourceDataError, match="both churned and retained"):
        extract.extract_retention_logit(frame, PriorBundle.defaults().tenure_hazard)


def test_column_check_reports_missing_headers(tmp_path: Path) -> None:
    """Header validation surfaces the offending file and column."""
    hr_path = tmp_path / "hr.csv"
    pd.DataFrame({"Department": ["Sales"]}).to_csv(hr_path, index=False)
    problems = extract.check_columns(
        hr_csv=hr_path,
        churn_csv=tmp_path / "absent_churn.csv",
        subscriptions_csv=tmp_path / "absent_subs.csv",
        usage_csv=tmp_path / "absent_usage.csv",
    )
    joined = " ".join(problems)
    assert "DateofHire" in joined
    assert "file not found" in joined


def test_canonical_department_maps_known_aliases() -> None:
    """Free-text department labels collapse onto the canonical Gold taxonomy."""
    assert extract.canonical_department("Software Engineering") == "Engineering"
    assert extract.canonical_department("Production") == "Operations"
    assert extract.canonical_department("  ") is None
    assert extract.canonical_department("Legal") is None


def test_defaults_reproduce_current_output_and_packaged_parameters() -> None:
    """Implicit and explicit defaults generate identical telemetry for a fixed seed."""
    from zellovest_workers.ml.benchmark_generator import (
        TRAINING_CATALOG,
        generate_company_telemetry,
    )

    today = date(2026, 11, 28)
    arguments = {
        "tenant_id": "test-defaults", "headcount": 30,
        "renewal_dates": (today - timedelta(days=60),), "tools": TRAINING_CATALOG[:2],
        "seed": 47, "reference_today": today,
    }
    implicit = generate_company_telemetry(**arguments)
    explicit = generate_company_telemetry(**arguments, priors=PriorBundle.defaults())
    for name, frame in implicit.items():
        pd.testing.assert_frame_equal(frame, explicit[name])
    assert load_priors(strict=True).sha256() == PriorBundle.defaults().sha256()


def test_bootstrap_warning_and_valid_file_do_not_log_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A valid bootstrap bundle is usable and is visibly marked as an assumption."""
    from zellovest_workers.ml.priors import registry

    log = MagicMock()
    monkeypatch.setattr(registry, "logger", log)
    load_priors(strict=True)
    assert log.warning.call_args.args == ("priors_are_bootstrap_defaults",)
    log.error.assert_not_called()


def test_parameter_recovery_recency_usage_and_support() -> None:
    """Recover coefficients from an independently sampled, known logistic DGP."""
    rng = np.random.default_rng(47)
    recency = rng.uniform(0, 90, 20000)
    log_usage = rng.uniform(0, 5, 20000)
    log_support = rng.uniform(0, 2, 20000)
    expected = np.array([-0.045, 0.9, -0.6])
    retained_odds = (
        0.8 + expected[0] * recency + expected[1] * log_usage + expected[2] * log_support
    )
    retention = 1.0 / (1.0 + np.exp(-retained_odds))
    frame = pd.DataFrame(
        {
            "last_login_days": recency,
            "usage_frequency": np.expm1(log_usage),
            "support_tickets": np.expm1(log_support),
            "churn": (rng.random(len(recency)) >= retention).astype(int),
        }
    )
    fitted, _ = extract.extract_retention_logit(frame, PriorBundle.defaults().tenure_hazard)
    actual = np.array(
        [fitted.beta_days_since_login, fitted.beta_log_logins_30d, fitted.beta_support_tickets]
    )
    assert np.sign(actual).tolist() == np.sign(expected).tolist()
    assert np.max(np.abs((actual - expected) / expected)) < 0.15


def test_decay_is_fit_before_cancellation_not_after_it() -> None:
    """Known pre-cancellation activity recovers the midpoint in the correct direction."""
    from scipy.special import expit

    subscriptions, _ = _saas_frames()
    subscriptions["churn_flag"] = 1
    rows = []
    for subscription in subscriptions["subscription_id"]:
        for days in range(91):
            rows.append(
                {
                    "subscription_id": subscription,
                    "usage_date": pd.Timestamp("2025-06-30") - pd.Timedelta(days=days),
                    "usage_count": 1000 * (0.04 + 0.96 * expit((days - 35) / 8)),
                }
            )
    _, decay, _, _, stats = extract.extract_usage_priors(subscriptions, pd.DataFrame(rows))
    assert stats["decay_fitted"] == 1
    assert decay.midpoint_days == pytest.approx(35, abs=3)
    assert decay.steepness_days == pytest.approx(8, abs=2)


def test_marginal_fidelity_on_an_independent_event_process() -> None:
    """Poisson event windows agree with independent analytic count/recency samples."""
    from zellovest_workers.ml.benchmark_generator import (
        _simulate_events,
        build_features_from_telemetry,
    )
    from zellovest_workers.ml.validation import compare_marginals

    rng = np.random.default_rng(123)
    daily_rate = 0.15
    today = date(2026, 11, 28)
    start = today - timedelta(days=90)
    payload = PriorBundle.defaults().model_dump(mode="json")
    payload["usage"]["onboarding_delay_days"] = 0.0
    priors = PriorBundle.model_validate(payload)
    user_ids = [f"u{index}" for index in range(2000)]
    events = [event for user in user_ids for event in _simulate_events(
        rng, tenant_id="fidelity", user_id=user, app_id="app-test", app_name="test-app",
        department="Engineering", assigned_at=start, active_end=today,
        history_start=start, daily_rate=daily_rate, priors=priors,
        decay_center=today, decay_severity=0.0, drift=0.0,
    )]
    tables = {
        "dim_users": pd.DataFrame({"user_id": user_ids, "tenant_id": "fidelity",
            "department": "Engineering", "hire_date": start, "termination_date": None}),
        "fact_seat_assignments": pd.DataFrame({"user_id": user_ids, "tenant_id": "fidelity",
            "department": "Engineering", "app_name": "test-app", "app_id": "app-test",
            "vendor_id": "vendor-test", "assigned_at": start, "unassigned_at": None}),
        "fact_sso_events": pd.DataFrame(events),
        "dim_contracts": pd.DataFrame([{"tenant_id": "fidelity", "app_name": "test-app",
            "vendor_id": "vendor-test", "renewal_date": today + timedelta(days=30),
            "seat_cost_annual": 1000.0, "trueup_penalty_rate": 0.25, "category": "Engineering"}]),
    }
    synthetic = build_features_from_telemetry(tables, reference_today=today, horizons=(30,))
    holdout_recency = rng.geometric(1.0 - np.exp(-daily_rate), 10000) - 1
    holdout = pd.DataFrame(
        {
            # Gold's named 30/90-day windows include the feature_as_of day.
            "logins_30d": rng.poisson(31 * daily_rate, 10000),
            "days_since_last_login": np.where(holdout_recency < 91, holdout_recency, 9999),
        }
    )
    assert compare_marginals(synthetic, holdout)["passed"]
    shifted = holdout.assign(logins_30d=holdout["logins_30d"] + 10)
    assert not compare_marginals(synthetic, shifted)["passed"]


@pytest.mark.parametrize("value", [float("nan"), float("inf"), -0.1])
def test_invalid_usage_parameters_are_rejected(value: float) -> None:
    """Non-finite or negative usage means cannot reach a stochastic sampler."""
    payload = PriorBundle.defaults().model_dump(mode="json")
    payload["usage"]["rate_mean"] = value
    with pytest.raises(ValueError):
        PriorBundle.model_validate(payload)
