"""Derive a validated prior bundle from public benchmark datasets.

Runs as a Cloud Run job (stage 2 of the pipeline). The three upstream datasets
have different grains and no shared key, so they are never joined. Instead each
source contributes a small set of fitted parameters:

* an HRIS extract supplies the department mix, the person-time churn hazard, the
  tenure hazard curve, and net headcount growth;
* an observed churn extract supplies the retention-logit shape (recency, usage,
  support friction);
* a SaaS usage extract supplies the per-seat login cadence, the pre-renewal
  disengagement curve, seat pricing, and seat utilisation.

The outputs are combined into one immutable JSON document. Raw rows are never
redistributed: only fitted aggregates leave this job.
"""

from __future__ import annotations

import argparse
import itertools
import math
import sys
from dataclasses import dataclass
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any, cast

import numpy as np
import pandas as pd
from zellovest_shared.logging_conf import get_logger

from zellovest_workers.ml.priors.schema import (
    CANONICAL_DEPARTMENTS,
    CalibrationPrior,
    DecayPrior,
    DepartmentPrior,
    PricingPrior,
    PriorBundle,
    ProvenanceEntry,
    RetentionLogitPrior,
    TenureHazardPrior,
    UsagePrior,
    UtilizationPrior,
)

logger = get_logger(__name__)

# Additive smoothing applied to department shares so a canonical label that is
# absent from a small source still receives a small, non-zero probability.
_SHARE_PSEUDOCOUNT = 1.0
# Pseudo person-months of exposure pulling sparse tenure buckets toward the
# pooled hazard, preventing 0/0 buckets from producing absurd estimates.
_HAZARD_PRIOR_EXPOSURE = 12.0
_MIN_HAZARD = 1e-5
_MAX_HAZARD = 0.5


class ColumnMismatchError(ValueError):
    """Raised when an upstream dataset does not expose the expected columns."""


class SourceDataError(ValueError):
    """Raised when an upstream dataset is present but statistically unusable."""


DEPARTMENT_ALIASES: dict[str, str] = {
    "engineering": "Engineering",
    "product": "Engineering",
    "r&d": "Engineering",
    "software engineering": "Engineering",
    "it/is": "Engineering",
    "it": "Engineering",
    "technology": "Engineering",
    "sales": "Sales",
    "revenue": "Sales",
    "business development": "Sales",
    "marketing": "Marketing",
    "growth": "Marketing",
    "finance": "Finance",
    "accounting": "Finance",
    "procurement": "Finance",
    "hr": "HR",
    "people": "HR",
    "human resources": "HR",
    "operations": "Operations",
    "production": "Operations",
    "admin offices": "Operations",
    "executive office": "Operations",
    "customer success": "Operations",
    "support": "Operations",
}


@dataclass(frozen=True, slots=True)
class SourceSpec:
    """Canonical columns and accepted source-header aliases for an input file."""

    name: str
    required: tuple[str, ...]
    optional: tuple[str, ...] = ()
    aliases: tuple[tuple[str, tuple[str, ...]], ...] = ()


HR_SPEC = SourceSpec(
    name="hr",
    required=("Department", "DateofHire", "DateofTermination"),
    optional=("Termd", "EmploymentStatus"),
)
CHURN_SPEC = SourceSpec(
    name="churn",
    required=("last_login_days", "usage_frequency", "churn"),
    optional=("support_tickets", "total_spent", "monthly_charges"),
    aliases=(
        ("last_login_days", ("last_login_days_ago",)),
        ("usage_frequency", ("number_of_logins_per_month",)),
        ("support_tickets", ("number_of_support_tickets",)),
    ),
)
SUBSCRIPTION_SPEC = SourceSpec(
    name="subscriptions",
    required=("subscription_id", "seats"),
    optional=("arr", "mrr", "start_date", "end_date", "churn_flag", "category", "plan_tier"),
    aliases=(("arr", ("arr_amount",)), ("mrr", ("mrr_amount",))),
)
USAGE_SPEC = SourceSpec(
    name="usage",
    required=("subscription_id", "usage_date", "usage_count"),
    optional=("usage_duration_secs", "user_id", "seat_id"),
)


def canonical_department(value: Any) -> str | None:
    """Map a free-text department label onto a canonical department, if known."""
    if value is None or (isinstance(value, float) and math.isnan(value)):
        return None
    key = str(value).strip().casefold()
    if not key:
        return None
    return DEPARTMENT_ALIASES.get(key)


def resolve_columns(frame: pd.DataFrame, spec: SourceSpec) -> dict[str, str]:
    """Resolve canonical names and aliases case-insensitively.

    Args:
        frame: Loaded upstream dataset.
        spec: Expected column specification.

    Returns:
        Mapping of expected name to the actual column name in ``frame``.

    Raises:
        ColumnMismatchError: When any required column is absent.
    """
    lookup = {str(column).strip().casefold(): str(column) for column in frame.columns}
    aliases = dict(spec.aliases)
    resolved: dict[str, str] = {}
    missing: list[str] = []
    for expected in (*spec.required, *spec.optional):
        actual = next(
            (
                lookup[candidate.casefold()]
                # Prefer the source-specific alias when both it and the
                # canonical name are present; the source may use the canonical
                # name for a different, non-equivalent field.
                for candidate in (*aliases.get(expected, ()), expected)
                if candidate.casefold() in lookup
            ),
            None,
        )
        if actual is not None:
            resolved[expected] = actual
        elif expected in spec.required:
            missing.append(expected)
    if missing:
        available = ", ".join(sorted(lookup.values())[:15])
        raise ColumnMismatchError(
            f"{spec.name}: missing required columns {missing}; available: {available}"
        )
    if spec.name == "subscriptions" and not {"arr", "mrr"}.intersection(resolved):
        raise ColumnMismatchError("subscriptions: missing annual revenue 'arr' or monthly 'mrr'")
    return resolved


def _coerce_dates(series: pd.Series) -> pd.Series:
    """Parse a date-like column into naive timestamps, coercing failures to ``NaT``.

    Timestamps are kept rather than Python ``date`` objects so that vectorised
    timedelta arithmetic (``Series.dt.days``) stays available downstream.
    """
    return pd.to_datetime(series, errors="coerce", format="mixed")


def _clamp(value: float, low: float, high: float) -> float:
    """Clamp a value into the closed interval ``[low, high]``."""
    return max(low, min(high, value))


def _renormalise_shares(raw: dict[str, float]) -> dict[str, float]:
    """Round shares to six decimals while preserving an exact unit total.

    Rounding each share independently breaks the distribution invariant (the
    rounded values no longer sum to one), which the prior schema rejects. The
    largest-remainder method allocates the residual units to the departments
    with the largest truncated fractions, so the result sums to exactly one
    while staying within one micro-unit of the raw estimate.
    """
    if not raw:
        return {}
    scale = 1_000_000
    total = sum(raw.values())
    if total <= 0:
        return {label: 1.0 / len(raw) for label in raw}

    normalised = {label: value / total for label, value in raw.items()}
    exact = {label: value * scale for label, value in normalised.items()}
    units = {label: int(value) for label, value in exact.items()}
    remainder = scale - sum(units.values())
    order = sorted(
        exact,
        key=lambda label: (exact[label] - units[label], exact[label]),
        reverse=True,
    )
    for label in order[:remainder]:
        units[label] += 1
    return {label: value / scale for label, value in units.items()}


def extract_departments_and_hazard(
    frame: pd.DataFrame,
    *,
    snapshot_date: date | None = None,
) -> tuple[dict[str, DepartmentPrior], TenureHazardPrior, dict[str, float]]:
    """Fit department shares, churn hazards, growth, and the tenure hazard curve.

    Churn is estimated with a person-time hazard rather than ``terminations /
    headcount``: the latter ignores how long each employee was actually exposed
    and systematically understates turnover in small departments.
    """
    columns = resolve_columns(frame, HR_SPEC)
    hire = _coerce_dates(frame[columns["DateofHire"]])
    term = _coerce_dates(frame[columns["DateofTermination"]])
    nonempty_term = frame[columns["DateofTermination"]].notna() & (
        frame[columns["DateofTermination"]].astype(str).str.strip() != ""
    )
    if hire.isna().any() or (nonempty_term & term.isna()).any():
        raise SourceDataError("hr: hire or termination dates could not be parsed")
    if (term.notna() & (term < hire)).any():
        raise SourceDataError("hr: termination precedes hire")
    department = frame[columns["Department"]].map(canonical_department)

    working = pd.DataFrame({"hire": hire, "term": term, "department": department}).dropna(
        subset=["hire"]
    )
    if working.empty:
        raise SourceDataError("hr: no rows with a parseable hire date")

    observed = [value for value in (*working["hire"], *working["term"].dropna()) if value]
    snapshot_end = pd.Timestamp(snapshot_date) if snapshot_date else max(observed)
    working = working[working["hire"] <= snapshot_end].copy()
    working["term"] = working["term"].where(working["term"] <= snapshot_end)
    working["effective_end"] = working["term"].fillna(snapshot_end)
    working = working[working["effective_end"] >= working["hire"]]
    working["tenure_days"] = (working["effective_end"] - working["hire"]).dt.days
    working["exposure_years"] = working["tenure_days"].clip(lower=0) / 365.25
    working["terminated"] = working["term"].notna() & (working["term"] <= snapshot_end)

    global_terms = float(working["terminated"].sum())
    global_exposure = float(working["exposure_years"].sum())
    global_hazard = (global_terms / global_exposure) if global_exposure > 0 else 0.15
    global_hazard = _clamp(global_hazard, 0.02, 0.60)

    counts = working["department"].value_counts()
    total = float(counts.sum())
    raw_shares = {
        label: (float(counts.get(label, 0)) + _SHARE_PSEUDOCOUNT)
        / (total + _SHARE_PSEUDOCOUNT * len(CANONICAL_DEPARTMENTS))
        for label in CANONICAL_DEPARTMENTS
    }
    shares = _renormalise_shares(raw_shares)
    departments: dict[str, DepartmentPrior] = {}
    for label in CANONICAL_DEPARTMENTS:
        subset = working[working["department"] == label]
        exposure = float(subset["exposure_years"].sum())
        terms = float(subset["terminated"].sum())
        # Empirical-Bayes shrink toward the pooled hazard for thin departments.
        smoothed = (
            (terms + global_hazard * _HAZARD_PRIOR_EXPOSURE / 12.0)
            / (exposure + _HAZARD_PRIOR_EXPOSURE / 12.0)
            if exposure > 0
            else global_hazard
        )
        one_year_ago = snapshot_end - pd.Timedelta(days=365)
        hires_1y = int((subset["hire"] > one_year_ago).sum())
        terms_1y = int((subset["term"].notna() & (subset["term"] > one_year_ago)).sum())
        base_1y = int(
            (
                (subset["hire"] <= one_year_ago)
                & (subset["term"].isna() | (subset["term"] > one_year_ago))
            ).sum()
        )
        growth = ((hires_1y - terms_1y) / base_1y) if base_1y > 0 else 0.0
        departments[label] = DepartmentPrior(
            share=shares[label],
            annual_churn_rate=round(_clamp(smoothed, 0.0, 1.0), 6),
            annual_growth_rate=round(_clamp(growth, -0.25, 0.50), 6),
            person_years=round(exposure, 4),
        )

    hazard = _fit_tenure_hazard(working, global_hazard)
    summary = {
        "hr_rows": float(len(working)),
        "hr_global_annual_hazard": round(global_hazard, 6),
    }
    return departments, hazard, summary


def _fit_tenure_hazard(working: pd.DataFrame, global_hazard: float) -> TenureHazardPrior:
    """Estimate a piecewise-constant monthly hazard over tenure buckets."""
    edges_months = [0.0, 6.0, 12.0, 24.0, 36.0, 60.0, 999.0]
    tenure_months = working["tenure_days"].to_numpy(dtype=np.float64) / 30.4375
    terminated = working["terminated"].to_numpy(dtype=bool)

    monthly_hazard: list[float] = []
    for low, high in itertools.pairwise(edges_months):
        exposure = float(np.clip(np.minimum(tenure_months, high) - low, 0.0, None).sum())
        # A termination belongs to the bucket containing its final tenure.
        events = float(np.sum(terminated & (tenure_months > low) & (tenure_months <= high)))
        pooled = (events + global_hazard / 12.0 * _HAZARD_PRIOR_EXPOSURE) / (
            exposure + _HAZARD_PRIOR_EXPOSURE
        )
        monthly_hazard.append(round(_clamp(pooled, _MIN_HAZARD, _MAX_HAZARD), 6))

    return TenureHazardPrior(
        bucket_edges_months=edges_months,
        monthly_hazard=monthly_hazard,
    )


def extract_retention_logit(
    frame: pd.DataFrame, hazard: TenureHazardPrior
) -> tuple[RetentionLogitPrior, dict[str, float]]:
    """Fit the retention logit shape on an observed churn dataset.

    Coefficients are fitted on standardised inputs for numerical stability and
    then converted back to raw units, because the generator applies them to
    unstandardised feature values. Rows with invalid predictor values are
    excluded from the fit and counted in the returned summary.
    """
    from sklearn.linear_model import LogisticRegression

    columns = resolve_columns(frame, CHURN_SPEC)
    working = frame.copy()
    working["_churn"] = pd.to_numeric(working[columns["churn"]], errors="coerce")
    working = working.dropna(subset=["_churn"])
    if not set(working["_churn"].unique()).issubset({0, 1}):
        raise SourceDataError("churn: labels must be binary 0/1")

    raw_features: dict[str, pd.Series] = {
        "days_since_login": pd.to_numeric(
            working[columns["last_login_days"]], errors="coerce"
        ),
        "logins_per_month": pd.to_numeric(
            working[columns["usage_frequency"]], errors="coerce"
        ),
    }
    if "support_tickets" in columns:
        raw_features["support_tickets"] = pd.to_numeric(
            working[columns["support_tickets"]], errors="coerce"
        )
    if "total_spent" in columns:
        raw_features["total_spent"] = pd.to_numeric(
            working[columns["total_spent"]], errors="coerce"
        )

    raw_design = pd.DataFrame(raw_features, index=working.index)
    raw_values = raw_design.to_numpy(dtype=np.float64, na_value=np.nan)
    invalid_cells = ~np.isfinite(raw_values) | (raw_values < 0)
    valid_rows = ~invalid_cells.any(axis=1)
    dropped_rows = int((~valid_rows).sum())
    if dropped_rows:
        invalid_by_feature = {
            name: int(count)
            for name, count in zip(raw_design.columns, invalid_cells.sum(axis=0), strict=True)
        }
        logger.warning(
            "churn_invalid_feature_rows_dropped",
            rows_dropped=dropped_rows,
            rows_before=len(working),
            invalid_values_by_feature=invalid_by_feature,
        )
        working = working.loc[valid_rows].copy()
        raw_design = raw_design.loc[valid_rows]

    if working["_churn"].nunique() != 2:
        raise SourceDataError("churn: target must contain both churned and retained rows")
    if len(working) < 50:
        raise SourceDataError("churn: at least 50 valid labelled rows are required")

    design = pd.DataFrame(index=working.index)
    design["days_since_login"] = raw_design["days_since_login"]
    design["log_logins_30d"] = np.log1p(raw_design["logins_per_month"])
    if "support_tickets" in raw_design:
        design["support_tickets"] = np.log1p(raw_design["support_tickets"])
    if "total_spent" in raw_design:
        design["log_total_spent"] = np.log1p(raw_design["total_spent"])
    if not np.isfinite(design.to_numpy()).all() or (design < 0).any().any():
        raise SourceDataError("churn: features must be finite, non-negative numbers")
    labels = working["_churn"].to_numpy(dtype=int)
    means = design.mean()
    stds = design.std(ddof=0).replace(0.0, 1.0)
    standardised = ((design - means) / stds).to_numpy(dtype=np.float64)

    estimator = LogisticRegression(max_iter=2000, solver="lbfgs", C=1e6)
    estimator.fit(standardised, labels)
    coefficients = estimator.coef_[0]
    intercept_std = float(estimator.intercept_[0])
    unconstrained_coefficients = coefficients.copy()

    # The synthetic source has a suppressor effect: the marginal association
    # between logins and churn is negative, but the unconstrained conditional
    # coefficient reverses after controlling for recency. Keep the generator's
    # domain directions by refitting with sign bounds only when the free fit
    # contradicts them; the unconstrained value remains in validation metadata.
    sign_conflict = (
        float(coefficients[list(design.columns).index("days_since_login")]) < 0.0
        or float(coefficients[list(design.columns).index("log_logins_30d")]) > 0.0
    )
    if sign_conflict:
        from scipy.optimize import minimize
        from scipy.special import expit

        logger.warning(
            "churn_logit_domain_sign_constraint_applied",
            unconstrained_churn_coefficients={
                name: float(value)
                for name, value in zip(design.columns, unconstrained_coefficients, strict=True)
            },
        )
        bounds: list[tuple[float | None, float | None]] = [(None, None)]
        for name in design.columns:
            if name == "days_since_login":
                bounds.append((0.0, None))
            elif name == "log_logins_30d":
                bounds.append((None, 0.0))
            else:
                bounds.append((None, None))

        def objective(parameters: np.ndarray) -> tuple[float, np.ndarray]:
            """Return penalized logistic loss and its gradient."""
            intercept = parameters[0]
            weights = parameters[1:]
            scores = intercept + standardised @ weights
            residuals = expit(scores) - labels
            loss = float(
                np.mean(np.logaddexp(0.0, scores) - labels * scores)
                + 0.5 * np.dot(weights, weights) / 1e6
            )
            gradient = np.concatenate(
                (
                    np.asarray([residuals.mean()]),
                    standardised.T @ residuals / len(labels) + weights / 1e6,
                )
            )
            return loss, gradient

        fit = minimize(
            objective,
            np.concatenate(([intercept_std], coefficients)),
            method="L-BFGS-B",
            jac=True,
            bounds=bounds,
            options={"maxiter": 2000, "ftol": 1e-12},
        )
        if not fit.success:
            raise SourceDataError(f"churn: constrained logistic fit failed: {fit.message}")
        intercept_std = float(fit.x[0])
        coefficients = fit.x[1:]

    # The upstream model predicts churn; the generator needs retention. Because
    # ``P(retained) = 1 - P(churned)``, the retention log-odds are exactly the
    # negated churn log-odds, so every coefficient and the intercept flip sign.
    churn_raw: dict[str, float] = {
        name: float(coefficient / stds[name])
        for name, coefficient in zip(design.columns, coefficients, strict=True)
    }
    churn_intercept_raw = intercept_std - sum(
        churn_raw[name] * float(means[name]) for name in design.columns
    )
    raw = {name: -value for name, value in churn_raw.items()}
    intercept_raw = -churn_intercept_raw

    beta_tenure = _tenure_logit_slope(hazard)
    bundle = RetentionLogitPrior(
        form="empirical",
        intercept=round(intercept_raw, 6),
        beta_days_since_login=round(raw.get("days_since_login", 0.0), 6),
        beta_log_logins_30d=round(raw.get("log_logins_30d", 0.0), 6),
        beta_tenure_years=round(beta_tenure, 6),
        beta_dept_churn=-2.0,
        beta_support_tickets=round(raw.get("support_tickets", 0.0), 6),
        beta_log_total_spent=round(raw.get("log_total_spent", 0.0), 6),
        feature_means={name: round(float(value), 6) for name, value in means.items()},
        feature_stds={name: round(float(value), 6) for name, value in stds.items()},
        noise_std=0.55,
    )
    summary = {
        "churn_rows": float(len(working)),
        "churn_rows_dropped_invalid_features": float(dropped_rows),
        "churn_positive_rate": round(float(labels.mean()), 6),
        "churn_logit_domain_sign_constraint_applied": float(sign_conflict),
        "churn_unconstrained_beta_log_logins_30d": round(
            float(-unconstrained_coefficients[list(design.columns).index("log_logins_30d")] / stds[
                "log_logins_30d"
            ]),
            6,
        ),
    }
    return bundle, summary


def _tenure_logit_slope(hazard: TenureHazardPrior) -> float:
    """Derive a per-year tenure coefficient from the HRIS hazard curve.

    The churn dataset has no tenure column, so this slope cannot come from a
    joint fit. Retention is the complement of hazard, so a hazard that decays
    with tenure implies a positive retention slope.
    """
    edges = hazard.bucket_edges_months
    midpoints_years = [
        ((low + min(high, 120.0)) / 2.0) / 12.0 for low, high in itertools.pairwise(edges)
    ]
    log_hazard = np.log(np.maximum(hazard.monthly_hazard, 1e-8))
    design = np.vstack([np.ones(len(midpoints_years)), np.asarray(midpoints_years)]).T
    _, slope = np.linalg.lstsq(design, log_hazard, rcond=None)[0]
    return float(_clamp(-slope, -1.0, 1.0))


def extract_usage_priors(
    subscriptions: pd.DataFrame,
    usage: pd.DataFrame,
    *,
    churn_events: pd.DataFrame | None = None,
) -> tuple[UsagePrior, DecayPrior, PricingPrior, UtilizationPrior, dict[str, float]]:
    """Fit login cadence, disengagement curve, pricing, and utilisation."""
    subscription_columns = resolve_columns(subscriptions, SUBSCRIPTION_SPEC)
    usage_columns = resolve_columns(usage, USAGE_SPEC)

    subs = subscriptions.rename(
        columns={actual: expected for expected, actual in subscription_columns.items()}
    )
    activity = usage.rename(
        columns={actual: expected for expected, actual in usage_columns.items()}
    )
    subs["seats"] = pd.to_numeric(subs["seats"], errors="coerce")
    if subs["subscription_id"].duplicated().any():
        raise SourceDataError("subscriptions: subscription_id must be unique")
    if not np.isfinite(subs["seats"]).all() or (subs["seats"] <= 0).any():
        raise SourceDataError("subscriptions: seats must be positive, finite counts")
    activity["usage_count"] = pd.to_numeric(activity["usage_count"], errors="coerce")
    activity["usage_date"] = pd.to_datetime(activity["usage_date"], errors="coerce")
    if not np.isfinite(activity["usage_count"]).all() or (activity["usage_count"] < 0).any():
        raise SourceDataError("usage: counts must be finite and non-negative")
    if activity["usage_date"].isna().any():
        raise SourceDataError("usage: unparseable usage_date values")
    if not activity["subscription_id"].isin(subs["subscription_id"]).all():
        raise SourceDataError("usage: subscription_id not found in subscriptions")

    merged = activity.merge(
        subs[["subscription_id", "seats"]], on="subscription_id", how="inner"
    ).dropna(subset=["usage_date", "usage_count"])
    merged = merged[merged["seats"] > 0]
    if merged.empty:
        raise SourceDataError("usage: no usable subscription/usage rows after the join")

    merged["week"] = merged["usage_date"].dt.to_period("W")
    weekly = (
        merged.groupby(["subscription_id", "week"], observed=True)["usage_count"]
        .sum()
        .reset_index()
    )
    # Missing observed weeks are zero-usage weeks, not evidence of engagement.
    parts = []
    for subscription_id, group in weekly.groupby("subscription_id", observed=True):
        complete = (
            group.set_index("week")["usage_count"]
            .reindex(
                pd.period_range(group["week"].min(), group["week"].max(), freq="W"),
                fill_value=0.0,
            )
            .rename_axis("week")
            .reset_index()
        )
        complete["subscription_id"] = subscription_id
        parts.append(complete)
    weekly = pd.concat(parts, ignore_index=True)
    weekly = weekly.merge(subs[["subscription_id", "seats"]], on="subscription_id", how="left")
    per_seat = (weekly["usage_count"] / weekly["seats"]).to_numpy(dtype=np.float64)
    per_seat = per_seat[np.isfinite(per_seat) & (per_seat >= 0)]
    if per_seat.size == 0:
        raise SourceDataError("usage: no finite per-seat weekly rates")

    rate_mean = float(per_seat.mean())
    rate_variance = float(per_seat.var())
    if rate_mean <= 0:
        raise SourceDataError("usage: all observed weekly rates are zero")
    poisson_variance = float((rate_mean / weekly["seats"]).mean())
    dispersion = max((rate_variance - poisson_variance) / (rate_mean**2), 0.0)

    category_multiplier: dict[str, float] = {}
    if "category" in subs.columns:
        category_multiplier = _category_multipliers(weekly, subs, rate_mean)

    decay, decay_fitted = _fit_decay_curve(merged, subs, churn_events)
    pricing = _fit_pricing(subs)
    utilization = _fit_utilization(merged, subs, usage_columns)

    summary = {
        "usage_rows": float(len(merged)),
        "usage_rate_mean": round(rate_mean, 6),
        "usage_rate_dispersion": round(dispersion, 6),
        "decay_fitted": float(decay_fitted),
        "utilization_fitted": float("user_id" in merged or "seat_id" in merged),
    }
    usage_prior = UsagePrior(
        rate_mean=round(rate_mean, 6),
        rate_dispersion=round(dispersion, 6),
        category_multiplier=category_multiplier,
        persona_weights=_renormalise_shares(
            {
                "power": float(weekly.loc[per_seat >= 1.5 * rate_mean, "seats"].sum()) + 1.0,
                "occasional": float(
                    weekly.loc[
                        (per_seat >= 0.5 * rate_mean) & (per_seat < 1.5 * rate_mean), "seats"
                    ].sum()
                )
                + 1.0,
                "abandoning": float(
                    weekly.loc[
                        (per_seat >= 0.05 * rate_mean) & (per_seat < 0.5 * rate_mean), "seats"
                    ].sum()
                )
                + 1.0,
                "zombie": float(weekly.loc[per_seat < 0.05 * rate_mean, "seats"].sum()) + 1.0,
            }
        ),
    )
    return usage_prior, decay, pricing, utilization, summary


def _category_multipliers(
    merged: pd.DataFrame, subs: pd.DataFrame, rate_mean: float
) -> dict[str, float]:
    """Scale each app category's login cadence relative to the global mean."""
    if rate_mean <= 0:
        return {}
    joined = merged.merge(subs[["subscription_id", "category"]], on="subscription_id", how="left")
    joined["weekly_per_seat"] = joined["usage_count"] / joined["seats"]
    grouped = joined.groupby("category", observed=True)["weekly_per_seat"].mean()
    return {
        str(category): round(_clamp(float(value) / rate_mean, 0.05, 10.0), 6)
        for category, value in grouped.items()
        if pd.notna(category)
    }


def _fit_decay_curve(
    merged: pd.DataFrame,
    subs: pd.DataFrame,
    churn_events: pd.DataFrame | None,
) -> tuple[DecayPrior, bool]:
    """Fit the logistic pre-renewal disengagement curve.

    Usage is aligned to each subscription's end date, normalised by that
    subscription's own baseline, and then pooled. Because the curve is logistic
    in time, its logit is linear, so ordinary least squares is sufficient and no
    iterative solver is required.
    """
    from scipy.optimize import curve_fit
    from scipy.special import expit

    fallback = DecayPrior(midpoint_days=82.5, steepness_days=25.0, floor=0.04)
    ends = subs[["subscription_id"]]
    event_dates_used = False
    if churn_events is not None:
        if "subscription_id" not in churn_events:
            logger.warning(
                "priors_decay_events_ignored",
                reason="missing_subscription_id",
                available_columns=list(churn_events.columns),
            )
        date_column = next(
            (
                column
                for column in ("churn_date", "event_date", "cancelled_at")
                if column in churn_events.columns
            ),
            None,
        )
        if "subscription_id" in churn_events and date_column is not None:
            events = churn_events[["subscription_id", date_column]].rename(
                columns={date_column: "end_date"}
            )
            ends = ends.merge(events, on="subscription_id", how="inner")
            event_dates_used = not ends.empty
            if not event_dates_used:
                logger.warning("priors_decay_events_ignored", reason="no_subscription_matches")
        elif "subscription_id" in churn_events:
            logger.warning(
                "priors_decay_events_ignored",
                reason="missing_cancellation_date",
                available_columns=list(churn_events.columns),
            )

    if not event_dates_used:
        ends = subs[["subscription_id"]]
        if "end_date" not in subs.columns or "churn_flag" not in subs.columns:
            logger.warning("priors_decay_assumed", reason="no_confirmed_cancellations")
            return fallback, False
        cancelled = subs["churn_flag"].astype(str).str.lower().isin({"1", "true", "yes"})
        ends = subs.loc[cancelled, ["subscription_id", "end_date"]].copy()

    if "end_date" not in ends.columns:
        logger.warning("priors_decay_assumed", reason="no_cancellation_dates")
        return fallback, False
    ends["end_date"] = pd.to_datetime(ends["end_date"], errors="coerce")
    ends = ends.dropna(subset=["end_date"])
    if ends.empty:
        logger.warning("priors_decay_assumed", reason="no_parseable_cancellation_dates")
        return fallback, False

    aligned = merged.merge(ends, on="subscription_id", how="inner")
    aligned["days_to_end"] = (aligned["end_date"] - aligned["usage_date"]).dt.days
    window = aligned[(aligned["days_to_end"] >= 0) & (aligned["days_to_end"] <= 90)]
    if window.empty:
        return fallback, False

    daily = (
        window.groupby(["subscription_id", "days_to_end"], observed=True)["usage_count"]
        .sum()
        .reset_index()
    )
    baseline = (
        daily[daily["days_to_end"] >= 60]
        .groupby("subscription_id")["usage_count"]
        .mean()
        .rename("baseline")
    )
    daily = daily.merge(baseline, on="subscription_id", how="inner")
    daily = daily[daily["baseline"] > 0]
    if daily.empty:
        return fallback, False

    daily["normalised"] = (daily["usage_count"] / daily["baseline"]).clip(0.0, 1.0)
    curve = daily.groupby("days_to_end", observed=True)["normalised"].mean().sort_index()
    if len(curve) < 10:
        return fallback, False

    def decay_curve(
        days: np.ndarray, midpoint: float, steepness: float, floor: float
    ) -> np.ndarray:
        """Evaluate activity as a function of days remaining until cancellation."""
        return cast(np.ndarray, floor + (1.0 - floor) * expit((days - midpoint) / steepness))

    try:
        fitted, _ = curve_fit(
            decay_curve,
            curve.index.to_numpy(dtype=float),
            curve.to_numpy(),
            p0=(40.0, 10.0, 0.03),
            bounds=([1.0, 1.0, 0.001], [180.0, 120.0, 0.6]),
            maxfev=10000,
        )
    except (ValueError, RuntimeError) as exc:
        raise SourceDataError(f"usage: decay fit failed: {exc}") from exc
    return DecayPrior(
        midpoint_days=float(fitted[0]), steepness_days=float(fitted[1]), floor=float(fitted[2])
    ), True


def _fit_pricing(subs: pd.DataFrame) -> PricingPrior:
    """Fit the lognormal annual seat-cost distribution."""
    working = subs.copy()
    revenue_column = "arr" if "arr" in working.columns else "mrr"
    if revenue_column not in working.columns:
        raise SourceDataError("subscriptions: no annual or monthly revenue column")
    revenue = pd.to_numeric(working[revenue_column], errors="coerce")
    if revenue_column == "mrr":
        revenue = revenue * 12.0
    per_seat = (revenue / working["seats"]).replace([np.inf, -np.inf], np.nan).dropna()
    per_seat = per_seat[per_seat > 0]
    if per_seat.empty:
        raise SourceDataError("subscriptions: no finite positive annual per-seat prices")

    logs = np.log(per_seat.to_numpy(dtype=np.float64))
    by_category: dict[str, float] = {}
    if "category" in working.columns:
        grouped = working.assign(_per_seat=revenue / working["seats"]).dropna(subset=["_per_seat"])
        grouped = grouped[grouped["_per_seat"] > 0]
        by_category = {
            str(category): round(float(value), 4)
            for category, value in grouped.groupby("category", observed=True)["_per_seat"]
            .median()
            .items()
            if pd.notna(category)
        }
    return PricingPrior(
        log_mean=round(float(logs.mean()), 6),
        log_std=round(float(logs.std(ddof=0)), 6),
        by_category=by_category,
    )


def _fit_utilization(
    merged: pd.DataFrame, subs: pd.DataFrame, usage_columns: dict[str, str]
) -> UtilizationPrior:
    """Estimate the share of committed seats still actively used."""
    user_column = next((column for column in ("user_id", "seat_id") if column in merged), None)
    if user_column is None:
        return UtilizationPrior(active_seat_ratio_mean=0.78, active_seat_ratio_std=0.08)

    latest = merged["usage_date"].max()
    if pd.isna(latest):
        return UtilizationPrior(active_seat_ratio_mean=0.78, active_seat_ratio_std=0.08)
    recent = merged[merged["usage_date"] > latest - pd.Timedelta(days=30)]
    active = recent.groupby("subscription_id", observed=True)[user_column].nunique()
    ratios = (
        (active / subs.set_index("subscription_id")["seats"])
        .replace([np.inf, -np.inf], np.nan)
        .fillna(0.0)
    )
    ratios = ratios[(ratios >= 0) & (ratios <= 2.0)]
    if ratios.empty:
        return UtilizationPrior(active_seat_ratio_mean=0.78, active_seat_ratio_std=0.08)
    return UtilizationPrior(
        active_seat_ratio_mean=round(float(_clamp(ratios.mean(), 0.05, 1.0)), 6),
        active_seat_ratio_std=round(float(ratios.std(ddof=0)), 6),
    )


def check_columns(
    *,
    hr_csv: Path,
    churn_csv: Path,
    subscriptions_csv: Path,
    usage_csv: Path,
) -> list[str]:
    """Validate every upstream header, returning a list of problems."""
    problems: list[str] = []
    for spec, path, reader in (
        (HR_SPEC, hr_csv, pd.read_csv),
        (CHURN_SPEC, churn_csv, pd.read_csv),
        (SUBSCRIPTION_SPEC, subscriptions_csv, pd.read_csv),
        (USAGE_SPEC, usage_csv, pd.read_csv),
    ):
        if not path.exists():
            problems.append(f"{spec.name}: file not found at {path}")
            continue
        try:
            frame = reader(path, nrows=5)
            resolve_columns(frame, spec)
        except (
            ColumnMismatchError,
            OSError,
            pd.errors.ParserError,
            pd.errors.EmptyDataError,
        ) as exc:
            problems.append(str(exc))
    return problems


def build_bundle(
    *,
    hr_csv: Path,
    churn_csv: Path,
    subscriptions_csv: Path,
    usage_csv: Path,
    churn_events_csv: Path | None = None,
    snapshot_date: date | None = None,
    target_retention_rate: float = 0.70,
) -> PriorBundle:
    """Fit every prior from the raw sources and assemble a validated bundle.

    Args:
        hr_csv: HRIS employee extract with department, hire, and termination dates.
        churn_csv: Observed churn dataset with recency, usage, and a churn label.
        subscriptions_csv: SaaS subscription table with seats and revenue.
        usage_csv: SaaS usage events with a date and count per subscription.
        churn_events_csv: Optional cancellation events used to anchor the decay curve.

    Returns:
        A validated :class:`PriorBundle` ready to publish.

    Raises:
        ColumnMismatchError: When any required column is absent.
        SourceDataError: When a source is present but statistically unusable.
    """
    for label, path in (
        ("hr", hr_csv),
        ("churn", churn_csv),
        ("subscriptions", subscriptions_csv),
        ("usage", usage_csv),
    ):
        if not path.exists():
            raise FileNotFoundError(f"{label}: dataset not found at {path}")

    hr_frame = pd.read_csv(hr_csv)
    churn_frame = pd.read_csv(churn_csv)
    subscriptions_frame = pd.read_csv(subscriptions_csv)
    usage_frame = pd.read_csv(usage_csv)
    churn_events = pd.read_csv(churn_events_csv) if churn_events_csv else None

    departments, hazard, hr_summary = extract_departments_and_hazard(
        hr_frame, snapshot_date=snapshot_date
    )
    retention, churn_summary = extract_retention_logit(churn_frame, hazard)
    usage_prior, decay, pricing, utilization, usage_summary = extract_usage_priors(
        subscriptions_frame, usage_frame, churn_events=churn_events
    )

    validation: dict[str, float] = {**hr_summary, **churn_summary, **usage_summary}
    validation["department_share_total"] = round(
        float(sum(item.share for item in departments.values())), 6
    )

    bundle = PriorBundle(
        generated_at=datetime.now(UTC).replace(microsecond=0).isoformat(),
        provenance=[
            ProvenanceEntry(
                source="rhuebner/human-resources-data-set",
                kind="real",
                license="CC0-1.0",
                rows=int(hr_summary["hr_rows"]),
                used_for=[
                    "department_mix",
                    "department_churn_rate",
                    "department_growth_rate",
                    "tenure_hazard",
                ],
            ),
            ProvenanceEntry(
                source="public-churn-behaviour-dataset",
                kind="synthetic",
                license="unknown",
                rows=int(churn_summary["churn_rows"]),
                used_for=["retention_logit"],
            ),
            ProvenanceEntry(
                source="rivalytics/saas-subscription-and-churn-analytics-dataset",
                kind="synthetic",
                license="unknown",
                rows=int(usage_summary["usage_rows"]),
                used_for=["usage_rate", "decay_curve", "pricing", "utilization"],
            ),
        ],
        calibration=CalibrationPrior(
            target_retention_rate=target_retention_rate, intercept_shift=0.0
        ),
        departments=departments,
        tenure_hazard=hazard,
        usage=usage_prior,
        decay=decay,
        retention_logit=retention,
        pricing=pricing,
        utilization=utilization,
        validation=validation,
        assumptions={
            "hr_snapshot": str(snapshot_date)
            if snapshot_date
            else (
                "Inferred from latest observed hire/termination; pass --snapshot-date to override."
            ),
            "tenure_effect": "Derived from HR tenure hazards; not a joint churn fit.",
            "department_effect": "beta_dept_churn=-2 is assumed; churn data has no department.",
            "onboarding": "Per-employee assignment delay and momentum remain modeled assumptions.",
            "decay": "Fitted to confirmed cancellations."
            if decay_fitted_from(usage_summary)
            else "Assumed; insufficient confirmed cancellation history.",
            "utilization": "Fitted from distinct active identities."
            if usage_summary["utilization_fitted"]
            else "Assumed; source has no seat identity.",
            "calibration": "Retention level is an operator target, not externally validated.",
        },
    )
    logger.info(
        "priors_bundle_built",
        sha256=bundle.sha256(),
        departments=len(bundle.departments),
        validation=validation,
    )
    return bundle


def decay_fitted_from(summary: dict[str, float]) -> bool:
    """Return whether confirmed cancellation history supported a decay fit."""
    return bool(summary.get("decay_fitted", 0.0))


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    """Parse the Cloud Run job command line."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--kaggle-dir", type=Path, default=Path("data/kaggle"))
    parser.add_argument("--hr-csv", type=Path)
    parser.add_argument("--churn-csv", type=Path)
    parser.add_argument("--subscriptions-csv", type=Path)
    parser.add_argument("--usage-csv", type=Path)
    parser.add_argument("--churn-events-csv", type=Path)
    parser.add_argument("--out", type=Path, required=False)
    parser.add_argument("--snapshot-date", type=date.fromisoformat)
    parser.add_argument("--target-retention-rate", type=float, default=0.70)
    parser.add_argument(
        "--check-columns",
        action="store_true",
        help="Validate upstream headers and exit without fitting anything.",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    """Run the extraction job and write the bundle, or report header problems."""
    args = _parse_args(argv)
    base: Path = args.kaggle_dir
    paths = {
        "hr": args.hr_csv or base / "hr" / "human_resources.csv",
        "churn": args.churn_csv or base / "churn" / "customer_churn.csv",
        "subscriptions": args.subscriptions_csv or base / "saas" / "subscriptions.csv",
        "usage": args.usage_csv or base / "saas" / "feature_usage.csv",
        "churn_events": args.churn_events_csv or base / "saas" / "churn_events.csv",
    }

    if args.check_columns:
        problems = check_columns(
            hr_csv=paths["hr"],
            churn_csv=paths["churn"],
            subscriptions_csv=paths["subscriptions"],
            usage_csv=paths["usage"],
        )
        if problems:
            for problem in problems:
                logger.error("priors_column_check_failed", problem=problem)
            return 1
        logger.info("priors_column_check_passed")
        return 0

    try:
        bundle = build_bundle(
            hr_csv=paths["hr"],
            churn_csv=paths["churn"],
            subscriptions_csv=paths["subscriptions"],
            usage_csv=paths["usage"],
            churn_events_csv=paths["churn_events"] if paths["churn_events"].exists() else None,
            snapshot_date=args.snapshot_date,
            target_retention_rate=args.target_retention_rate,
        )
    except (FileNotFoundError, ColumnMismatchError, SourceDataError) as exc:
        logger.error("priors_extraction_failed", error=str(exc))
        return 1

    destination = args.out or Path(__file__).with_name("v1.json")
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_text(bundle.to_json(), encoding="utf-8")
    logger.info(
        "priors_bundle_written",
        path=str(destination),
        sha256=bundle.sha256(),
        kind=bundle.provenance_kind,
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
