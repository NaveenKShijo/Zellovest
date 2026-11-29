"""Prior-driven synthetic SaaS telemetry generator (stage 5 of the ML pipeline).

The generator emits the four canonical relational feeds — HRIS users, seat
assignments, SSO events, and contracts — from which the point-in-time feature
frame is derived.

Design notes that matter:

* **No label leakage.** Engagement is sampled first, events are generated from
  it, and ``retained_label`` is then *derived* from those events using the exact
  rule in ``03_gold_seat_features.sql``. The previous implementation decided the
  outcome first and generated a login collapse from it, which made every feature
  a deterministic function of the label and inflated offline AUC.
* **Priors, not constants.** Department mix, tenure hazard, login cadence, the
  disengagement curve, pricing, and the retention logit all come from a
  validated :class:`PriorBundle`. Only the tool catalogue stays hand-written,
  because *which tools exist* is a product decision rather than a statistic.
* **Calibrated retention.** A single global engagement scale is solved so the
  expected retention rate matches ``priors.calibration.target_retention_rate``.
"""

from __future__ import annotations

import argparse
import uuid
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any, cast

import numpy as np
import pandas as pd
from zellovest_shared.logging_conf import get_logger

from zellovest_workers.ml.priors.schema import PriorBundle, TenureHazardPrior
from zellovest_workers.ml.synthetic_ingest import synthetic_vendor_id
from zellovest_workers.ml.train_vertex import FEATURE_COLUMNS, TARGET_COLUMN

logger = get_logger(__name__)

PERSONA_WEIGHTS: dict[str, float] = {
    "power": 0.42,
    "occasional": 0.30,
    "abandoning": 0.16,
    "zombie": 0.12,
}
PERSONA_ENGAGEMENT: dict[str, float] = {
    "power": 1.25,
    "occasional": 0.55,
    "abandoning": 0.18,
    "zombie": 0.05,
}
# Logins in the final 30 days required by the Gold label definition.
LABEL_MIN_LOGINS_30D = 2
# Features need 90 days of history before the earliest horizon snapshot.
FEATURE_LOOKBACK_DAYS = 90
MAX_HORIZON_DAYS = 120
MAX_EVENTS_PER_DAY = 3


@dataclass(frozen=True, slots=True)
class ToolSpec:
    """SaaS application profile governing pricing, penalty, and login cadence."""

    app_name: str
    category: str
    seat_cost_annual: float
    trueup_penalty_rate: float
    base_weekly_logins: float
    target_departments: tuple[str, ...]


TRAINING_CATALOG: tuple[ToolSpec, ...] = (
    ToolSpec("salesforce", "Sales", 1800.0, 0.50, 5.5, ("Sales", "Marketing", "Customer Support")),
    ToolSpec(
        "slack",
        "Collaboration",
        180.0,
        0.15,
        16.0,
        ("Engineering", "Sales", "Marketing", "Finance", "HR", "Operations"),
    ),
    ToolSpec(
        "zoom",
        "Communication",
        240.0,
        0.20,
        7.0,
        ("Engineering", "Sales", "Marketing", "Finance", "HR", "Operations"),
    ),
    ToolSpec("figma", "Design", 900.0, 0.40, 4.5, ("Engineering", "Marketing")),
    ToolSpec("github", "Engineering", 252.0, 0.25, 12.0, ("Engineering",)),
    ToolSpec("hubspot", "Marketing", 1200.0, 0.35, 4.0, ("Marketing", "Sales")),
    ToolSpec("docusign", "Operations", 480.0, 0.30, 0.9, ("Sales", "Finance", "HR")),
)

UNSEEN_INFERENCE_CATALOG: tuple[ToolSpec, ...] = (
    ToolSpec(
        "notion",
        "Collaboration",
        192.0,
        0.20,
        9.0,
        ("Engineering", "Marketing", "Operations", "HR"),
    ),
    ToolSpec("linear", "Engineering", 216.0, 0.25, 11.0, ("Engineering",)),
    ToolSpec("datadog", "Engineering", 1440.0, 0.45, 5.0, ("Engineering", "Operations")),
    ToolSpec("gong", "Sales", 1600.0, 0.40, 4.2, ("Sales",)),
    ToolSpec("carta", "Finance", 600.0, 0.30, 0.8, ("Finance", "HR")),
)

DEPARTMENT_ALIASES: dict[str, str] = {
    "customer support": "Operations",
    "support": "Operations",
    "customer success": "Operations",
}


def _sigmoid(value: np.ndarray | float) -> np.ndarray | float:
    """Numerically stable logistic function."""
    clipped = np.clip(value, -40.0, 40.0)
    return cast(np.ndarray | float, 1.0 / (1.0 + np.exp(-clipped)))


def _poisson_tail_ge_two(mean: np.ndarray) -> np.ndarray:
    """Return ``P(X >= 2)`` for ``X ~ Poisson(mean)``."""
    safe = np.clip(mean, 0.0, 700.0)
    return cast(np.ndarray, 1.0 - np.exp(-safe) * (1.0 + safe))


def _invert_poisson_tail(probability: np.ndarray) -> np.ndarray:
    """Solve for the Poisson mean whose ``P(X >= 2)`` equals ``probability``.

    The tail is strictly increasing in the mean, so a vectorised bisection is
    both exact to tolerance and free of an iterative solver dependency.
    """
    target = np.clip(probability, 1e-6, 1.0 - 1e-9)
    low = np.full_like(target, 1e-6)
    high = np.full_like(target, 500.0)
    for _ in range(60):
        middle = 0.5 * (low + high)
        above = _poisson_tail_ge_two(middle) < target
        low = np.where(above, middle, low)
        high = np.where(above, high, middle)
    return cast(np.ndarray, 0.5 * (low + high))


def _survival_grid(hazard: TenureHazardPrior, max_months: int = 480) -> np.ndarray:
    """Build a monthly survival curve from a piecewise-constant hazard."""
    edges = hazard.bucket_edges_months
    monthly = np.asarray(hazard.monthly_hazard, dtype=np.float64)
    survival: np.ndarray = np.ones(max_months + 1, dtype=np.float64)
    for month in range(1, max_months + 1):
        bucket = int(np.searchsorted(edges, month, side="right") - 1)
        bucket = min(max(bucket, 0), len(monthly) - 1)
        survival[month] = survival[month - 1] * (1.0 - monthly[bucket])
    return survival


def _sample_termination_month(
    rng: np.random.Generator,
    survival: np.ndarray,
    max_tenure_months: float,
) -> float | None:
    """Draw a tenure-at-termination from the hazard curve, or ``None`` to survive."""
    limit = int(min(max(max_tenure_months, 1.0), len(survival) - 1))
    draw = float(rng.random())
    curve = survival[: limit + 1]
    below = np.nonzero(curve <= draw)[0]
    if below.size == 0:
        return None
    return float(below[0])


def _retention_logit(
    priors: PriorBundle,
    *,
    persona: str,
    tool: ToolSpec,
    days_assigned: int,
    department_churn: float,
    weekly_rate: float | None = None,
    tenure_days: int | None = None,
) -> float:
    """Compute a seat's latent retention log-odds from the prior bundle."""
    model = priors.retention_logit
    if model.form == "persona":
        base = model.persona_bases.get(persona, 0.0)
        tenure_effect = model.beta_tenure_mature if days_assigned > 120 else model.beta_tenure_new
        return (
            base
            + tenure_effect
            + model.beta_dept_churn * department_churn
            + priors.calibration.intercept_shift
        )

    # Empirical form: the realised features do not exist yet, so use the
    # persona's expected cadence as the input to the fitted model.
    weekly = (
        weekly_rate
        if weekly_rate is not None
        else (
            priors.usage.rate_mean
            * priors.usage.category_multiplier.get(tool.category, 1.0)
            * PERSONA_ENGAGEMENT[persona]
        )
    )
    daily = max(weekly / 7.0, 1e-4)
    expected_logins_30d = 30.0 * daily
    expected_days_since_login = min(365.0, 1.0 / daily)
    return float(
        model.intercept
        + model.beta_days_since_login * expected_days_since_login
        + model.beta_log_logins_30d * float(np.log1p(expected_logins_30d))
        + model.beta_tenure_years
        * ((days_assigned if tenure_days is None else tenure_days) / 365.25)
        + model.beta_dept_churn * department_churn
        + priors.calibration.intercept_shift
        + model.beta_support_tickets * model.feature_means.get("support_tickets", 0.0)
        + model.beta_log_total_spent * model.feature_means.get("log_total_spent", 0.0)
    )


def _canonical_department(value: str) -> str:
    """Normalise a tool's target department onto a canonical label."""
    return DEPARTMENT_ALIASES.get(value.strip().casefold(), value)


def generate_company_telemetry(
    *,
    tenant_id: str,
    headcount: int,
    renewal_dates: tuple[date, ...],
    tools: tuple[ToolSpec, ...],
    growth_profile: str = "steady",
    seed: int = 47,
    reference_today: date | None = None,
    priors: PriorBundle | None = None,
) -> dict[str, pd.DataFrame]:
    """Generate prior-driven multi-renewal telemetry for one organisation.

    Args:
        tenant_id: Target tenant identifier.
        headcount: Approximate active employee count.
        renewal_dates: Ordered contract renewal dates (historical or future).
        tools: Tool catalog specifications.
        growth_profile: One of ``high_growth``, ``steady``, or ``cost_cutting``.
        seed: Deterministic random seed.
        reference_today: Override for ``today`` when simulating events.
        priors: Validated parameter bundle. Defaults to the bootstrap bundle.

    Returns:
        ``dim_users``, ``fact_seat_assignments``, ``fact_sso_events``, and
        ``dim_contracts`` DataFrames.
    """
    resolved_priors = priors or PriorBundle.defaults()
    if headcount < 1 or not tools or not renewal_dates:
        raise ValueError("positive headcount, tools, and renewal dates are required")
    if growth_profile not in {"high_growth", "steady", "cost_cutting"}:
        raise ValueError(f"unsupported growth profile: {growth_profile}")
    rng = np.random.default_rng(seed)
    today = reference_today or datetime.now(UTC).date()
    earliest_renewal = min(renewal_dates)
    latest_renewal = max(renewal_dates)
    sim_start = earliest_renewal - timedelta(days=480)
    event_end = min(today, latest_renewal + timedelta(days=7))
    history_start = max(
        sim_start, earliest_renewal - timedelta(days=FEATURE_LOOKBACK_DAYS + MAX_HORIZON_DAYS)
    )

    growth_bias = {"high_growth": 0.28, "steady": 0.08, "cost_cutting": -0.06}[growth_profile]
    dept_names = list(resolved_priors.departments)
    dept_shares = np.asarray(
        [resolved_priors.departments[name].share for name in dept_names], dtype=np.float64
    )
    dept_shares = dept_shares / dept_shares.sum()
    dept_churn = {name: resolved_priors.departments[name].annual_churn_rate for name in dept_names}
    survival = _survival_grid(resolved_priors.tenure_hazard)
    pooled_churn = max(
        sum(
            prior.share * prior.annual_churn_rate for prior in resolved_priors.departments.values()
        ),
        1e-6,
    )

    users_rows: list[dict[str, Any]] = []
    assignment_rows: list[dict[str, Any]] = []
    event_rows: list[dict[str, Any]] = []
    contract_rows: list[dict[str, Any]] = []

    total_users = round(headcount * (1.25 if growth_profile == "high_growth" else 1.1))
    for idx in range(total_users):
        department = str(rng.choice(dept_names, p=dept_shares))
        span = max((event_end - sim_start).days - 10, 30)
        growth = resolved_priors.departments[department].annual_growth_rate + growth_bias
        hire_offset = int(span * rng.random() ** np.exp(-2.0 * growth))
        hire_date = sim_start + timedelta(days=hire_offset)
        if hire_date > today:
            hire_date = today - timedelta(days=int(rng.integers(5, 60)))

        tenure_months = max((today - hire_date).days, 0) / 30.4375
        department_survival = survival ** (dept_churn[department] / pooled_churn)
        termination_month = _sample_termination_month(rng, department_survival, tenure_months)
        term_date: date | None = None
        status = "ACTIVE"
        if termination_month is not None:
            candidate = hire_date + timedelta(days=int(termination_month * 30.4375))
            if candidate <= today:
                term_date = candidate
                status = "DEPROVISIONED"

        user_id = str(uuid.uuid5(uuid.NAMESPACE_URL, f"bench:{tenant_id}:user:{idx}"))
        users_rows.append(
            {
                "user_id": user_id,
                "tenant_id": tenant_id,
                "email": f"emp.{idx}.{department.lower()}@{tenant_id}.example.com",
                "first_name": "Emp",
                "last_name": f"{idx}",
                "department": department,
                "hire_date": hire_date.isoformat(),
                "termination_date": term_date.isoformat() if term_date else None,
                "status": status,
                "employment_type": "FTE" if rng.random() < 0.88 else "CONTRACTOR",
            }
        )

    users_df = pd.DataFrame(users_rows)
    for tool_idx, tool in enumerate(tools):
        renewal_date = renewal_dates[tool_idx % len(renewal_dates)]
        app_id = f"app_{tool.app_name}_{tenant_id}"
        vendor_id = synthetic_vendor_id(tenant_id, tool.app_name)
        eligible = users_df[
            users_df["department"]
            .map(_canonical_department)
            .isin([_canonical_department(value) for value in tool.target_departments])
        ]
        weekly_mean = resolved_priors.usage.rate_mean * (
            resolved_priors.usage.category_multiplier.get(tool.category, 1.0)
        )
        price_median = resolved_priors.pricing.by_category.get(tool.category)
        price_log_mean = (
            float(np.log(price_median))
            if price_median is not None
            else resolved_priors.pricing.log_mean
        )
        annual_price = float(
            np.clip(rng.lognormal(price_log_mean, resolved_priors.pricing.log_std), 1.0, 100000.0)
        )
        utilization = float(
            np.clip(
                rng.normal(
                    resolved_priors.utilization.active_seat_ratio_mean,
                    resolved_priors.utilization.active_seat_ratio_std,
                ),
                0.05,
                1.0,
            )
        )

        candidates: list[dict[str, Any]] = []
        for user in eligible.itertuples(index=False):
            if rng.random() > 0.78:
                continue
            u_hire = date.fromisoformat(str(user.hire_date))
            if u_hire > renewal_date - timedelta(days=30):
                continue
            u_term = (
                date.fromisoformat(str(user.termination_date))
                if pd.notna(user.termination_date) and str(user.termination_date).strip()
                else None
            )
            assigned_at = max(
                min(
                    u_hire
                    + timedelta(
                        days=int(rng.exponential(resolved_priors.usage.onboarding_delay_days))
                    ),
                    renewal_date - timedelta(days=35),
                ),
                u_hire,
            )
            if u_term is not None and assigned_at >= u_term:
                continue

            weights = resolved_priors.usage.persona_weights
            persona = str(rng.choice(list(weights), p=list(weights.values())))
            days_assigned = max((renewal_date - assigned_at).days, 1)
            dispersion = resolved_priors.usage.rate_dispersion
            weekly = (
                float(rng.gamma(1.0 / dispersion, weekly_mean * dispersion))
                if dispersion > 0
                else weekly_mean
            ) * PERSONA_ENGAGEMENT[persona]
            logit = _retention_logit(
                resolved_priors,
                persona=persona,
                tool=tool,
                days_assigned=days_assigned,
                department_churn=dept_churn.get(str(user.department), 0.15),
                weekly_rate=weekly,
                tenure_days=max((renewal_date - u_hire).days, 0),
            )
            # Engagement and its trajectory precede all events and labels. A
            # fitted churn shape adjusts this latent rate; it never draws a label.
            daily_rate = max(weekly / 7.0, 1e-5) * float(
                np.exp(
                    np.clip(
                        0.25 * logit + rng.normal(0.0, resolved_priors.retention_logit.noise_std),
                        -5.0,
                        3.0,
                    )
                )
            )
            decay_chance = {"power": 0.08, "occasional": 0.30, "abandoning": 0.85, "zombie": 0.95}[
                persona
            ]
            severity = float(rng.uniform(0.65, 1.0)) if rng.random() < decay_chance else 0.0
            center = renewal_date - timedelta(
                days=int(resolved_priors.decay.midpoint_days * rng.lognormal(0.0, 0.25))
            )
            candidates.append(
                {
                    "user": user,
                    "assigned_at": assigned_at,
                    "termination": u_term,
                    "persona": persona,
                    "days_assigned": days_assigned,
                    "daily_rate": daily_rate,
                    "decay_center": center,
                    "decay_severity": severity,
                    "drift": float(rng.normal(0.0, 0.30)),
                }
            )

        if not candidates:
            contract_rows.append(
                {
                    "tenant_id": tenant_id,
                    "vendor_id": vendor_id,
                    "app_id": app_id,
                    "app_name": tool.app_name,
                    "committed_seats": 1,
                    "seat_cost_annual": annual_price,
                    "trueup_penalty_rate": tool.trueup_penalty_rate,
                    "renewal_date": renewal_date.isoformat(),
                    "category": tool.category,
                }
            )
            continue

        # Calibrate the population's expected final-window counts, including
        # HRIS survival, rather than imposing an individual Bernoulli outcome.
        final_means = []
        active_at_renewal = []
        for item in candidates:
            final_days = np.arange(30, dtype=float) - 30.0
            days_from_center = final_days + (renewal_date - item["decay_center"]).days
            factors = _engagement_curve(days_from_center, resolved_priors, item["decay_severity"])
            final_means.append(item["daily_rate"] * float(factors.sum()))
            active_at_renewal.append(
                item["termination"] is None or item["termination"] >= renewal_date
            )
        active_mask = np.asarray(active_at_renewal, dtype=bool)
        retention_target = resolved_priors.calibration.target_retention_rate
        shifted_target = float(
            _sigmoid(
                np.log(retention_target / (1.0 - retention_target))
                + resolved_priors.calibration.intercept_shift
            )
        )
        target = min(
            shifted_target,
            max(float(active_mask.mean()) - 0.01, 0.01),
        )
        low, high = 1e-4, 1e3
        for _ in range(45):
            scale = (low + high) / 2.0
            expected = float(
                np.mean(_poisson_tail_ge_two(np.asarray(final_means) * scale) * active_mask)
            )
            if expected < target:
                low = scale
            else:
                high = scale
        daily_rates = np.asarray([item["daily_rate"] for item in candidates]) * scale

        assigned_count = 0
        for item, daily_rate in zip(candidates, daily_rates, strict=True):
            user = item["user"]
            assigned_at = item["assigned_at"]
            u_term = item["termination"]
            assignment_id = str(
                uuid.uuid5(
                    uuid.NAMESPACE_URL,
                    f"bench:{tenant_id}:assign:{tool.app_name}:{user.user_id}",
                )
            )
            unassigned_at = u_term if u_term is not None and u_term <= today else None
            assignment_rows.append(
                {
                    "assignment_id": assignment_id,
                    "tenant_id": tenant_id,
                    "user_id": user.user_id,
                    "vendor_id": vendor_id,
                    "app_id": app_id,
                    "app_name": tool.app_name,
                    "department": user.department,
                    "assigned_at": assigned_at.isoformat(),
                    "unassigned_at": unassigned_at.isoformat() if unassigned_at else None,
                    "status": "INACTIVE" if unassigned_at else "ACTIVE",
                    "persona": item["persona"],
                    "zombie_cutoff": None,
                    "license_tier": "Enterprise" if annual_price >= 900 else "Standard",
                }
            )
            assigned_count += 1
            event_rows.extend(
                _simulate_events(
                    rng,
                    tenant_id=tenant_id,
                    user_id=str(user.user_id),
                    app_id=app_id,
                    app_name=tool.app_name,
                    department=str(user.department),
                    assigned_at=assigned_at,
                    active_end=min(event_end, u_term) if u_term else event_end,
                    history_start=history_start,
                    daily_rate=float(daily_rate),
                    priors=resolved_priors,
                    decay_center=item["decay_center"],
                    decay_severity=item["decay_severity"],
                    drift=item["drift"],
                )
            )

        contract_rows.append(
            {
                "tenant_id": tenant_id,
                "vendor_id": vendor_id,
                "app_id": app_id,
                "app_name": tool.app_name,
                "committed_seats": max(int(np.ceil(assigned_count * target / utilization)), 1),
                "seat_cost_annual": annual_price,
                "trueup_penalty_rate": tool.trueup_penalty_rate,
                "renewal_date": renewal_date.isoformat(),
                "category": tool.category,
            }
        )

    logger.debug(
        "synthetic_tenant_generated",
        tenant_id=tenant_id,
        users=len(users_rows),
        assignments=len(assignment_rows),
        events=len(event_rows),
        priors_sha256=resolved_priors.sha256()[:12],
        growth_bias=growth_bias,
    )
    return {
        "dim_users": users_df,
        "fact_seat_assignments": pd.DataFrame(assignment_rows),
        "fact_sso_events": pd.DataFrame(event_rows),
        "dim_contracts": pd.DataFrame(contract_rows),
    }


def _solve_engagement_scale(daily_rates: np.ndarray, target_rate: float) -> float:
    """Solve the global multiplier that matches the target retention rate."""
    if daily_rates.size == 0:
        return 1.0
    low, high = 1e-3, 1e3
    for _ in range(50):
        middle = 0.5 * (low + high)
        expected = float(np.mean(_poisson_tail_ge_two(30.0 * daily_rates * middle)))
        if expected < target_rate:
            low = middle
        else:
            high = middle
    return 0.5 * (low + high)


def _engagement_curve(
    days_from_center: np.ndarray, priors: PriorBundle, severity: float
) -> np.ndarray:
    """Evaluate a smooth decay trajectory independent of any realized label."""
    curve = priors.decay.floor + (1.0 - priors.decay.floor) * np.asarray(
        _sigmoid(-days_from_center / priors.decay.steepness_days)
    )
    return cast(np.ndarray, 1.0 - severity * (1.0 - curve))


def _simulate_events(
    rng: np.random.Generator,
    *,
    tenant_id: str,
    user_id: str,
    app_id: str,
    app_name: str,
    department: str,
    assigned_at: date,
    active_end: date,
    history_start: date,
    daily_rate: float,
    priors: PriorBundle,
    decay_center: date,
    decay_severity: float,
    drift: float,
) -> list[dict[str, Any]]:
    """Simulate one seat's SSO events over the feature-relevant window.

    A per-seat drift term produces the login-momentum variation that real
    telemetry shows, without making the events depend on the eventual label.
    """
    window_start = max(assigned_at, history_start)
    total_days = (active_end - window_start).days
    if total_days <= 0:
        return []

    days = np.arange(0, total_days + 1)
    trend = np.clip(1.0 + drift * (days / max(total_days, 1) - 0.5), 0.2, 2.5)
    decay = _engagement_curve(days - (decay_center - window_start).days, priors, decay_severity)
    ramp_days = max(priors.usage.onboarding_delay_days, 1.0)
    onboarding = np.clip((days + (window_start - assigned_at).days + 1) / ramp_days, 0.05, 1.0)
    counts = rng.poisson(np.clip(daily_rate * trend * decay * onboarding, 0.0, 10.0))
    counts = np.minimum(counts, MAX_EVENTS_PER_DAY)

    rows: list[dict[str, Any]] = []
    for day_offset in np.nonzero(counts)[0]:
        day = window_start + timedelta(days=int(day_offset))
        for event_index in range(int(counts[day_offset])):
            occurred = datetime.combine(day, datetime.min.time(), tzinfo=UTC) + timedelta(
                hours=int(rng.integers(8, 19)), minutes=int(rng.integers(0, 60))
            )
            rows.append(
                {
                    "event_id": str(
                        uuid.uuid5(
                            uuid.NAMESPACE_URL,
                            f"bench:{tenant_id}:{app_name}:{user_id}:{day.isoformat()}:{event_index}",
                        )
                    ),
                    "tenant_id": tenant_id,
                    "user_id": user_id,
                    "app_id": app_id,
                    "app_name": app_name,
                    "department": department,
                    "occurred_at": occurred,
                    "event_type": "user.authentication.sso",
                    "outcome": "SUCCESS",
                }
            )
    return rows


def generate_multi_cohort_benchmark(
    *,
    num_training_tenants: int = 6,
    seed: int = 47,
    reference_today: date | None = None,
    priors: PriorBundle | None = None,
) -> tuple[dict[str, pd.DataFrame], dict[str, pd.DataFrame]]:
    """Generate a multi-cohort training set and an unseen-vendor inference tenant."""
    resolved_priors = priors or PriorBundle.defaults()
    if num_training_tenants < 1:
        raise ValueError("at least one training tenant is required")
    today = reference_today or datetime.now(UTC).date()
    historical_renewals = (
        today - timedelta(days=390),
        today - timedelta(days=300),
        today - timedelta(days=210),
        today - timedelta(days=120),
        today - timedelta(days=45),
    )
    profiles = ("steady", "high_growth", "cost_cutting")

    train_parts: dict[str, list[pd.DataFrame]] = {
        "dim_users": [],
        "fact_seat_assignments": [],
        "fact_sso_events": [],
        "dim_contracts": [],
    }
    for idx in range(num_training_tenants):
        tenant_id = f"bench_train_{idx + 1:02d}"
        data = generate_company_telemetry(
            tenant_id=tenant_id,
            headcount=120 + (idx % 3) * 60,
            renewal_dates=historical_renewals,
            tools=TRAINING_CATALOG,
            growth_profile=profiles[idx % len(profiles)],
            seed=seed + idx * 17,
            reference_today=today,
            priors=resolved_priors,
        )
        for key, frame in data.items():
            train_parts[key].append(frame)

    train_bundle = {key: pd.concat(parts, ignore_index=True) for key, parts in train_parts.items()}

    future_renewals = (
        today + timedelta(days=30),
        today + timedelta(days=60),
        today + timedelta(days=90),
        today + timedelta(days=120),
    )
    inference_bundle = generate_company_telemetry(
        tenant_id="default_org",
        headcount=160,
        renewal_dates=future_renewals,
        tools=UNSEEN_INFERENCE_CATALOG,
        growth_profile="high_growth",
        seed=seed + 999,
        reference_today=today,
        priors=resolved_priors,
    )
    return train_bundle, inference_bundle


def build_features_from_telemetry(
    bundle: dict[str, pd.DataFrame],
    *,
    horizons: tuple[int, ...] = (120, 90, 60, 30),
    reference_today: date | None = None,
) -> pd.DataFrame:
    """Mirror ``03_gold_seat_features.sql`` in Python for local training and backtests.

    The label is derived from generated activity exactly as the Gold SQL does:
    the employee must be active in HRIS at renewal **and** produce at least two
    logins in the final 30 days.
    """
    today = reference_today or datetime.now(UTC).date()
    users = bundle["dim_users"].copy()
    assignments = bundle["fact_seat_assignments"].copy()
    events = bundle["fact_sso_events"].copy()
    contracts = bundle["dim_contracts"].copy()

    # Match the Silver activity contract before applying Gold window logic.
    if "outcome" in events:
        events = events[events["outcome"].str.upper() == "SUCCESS"]
    if "event_type" in events:
        events = events[events["event_type"].isin(
            ["user.authentication.sso", "user.session.start"]
        )]
    if "event_id" in events:
        events = events.drop_duplicates(["tenant_id", "event_id"], keep="last")

    users["hire_dt"] = pd.to_datetime(users["hire_date"]).dt.date
    users["term_dt"] = pd.to_datetime(users["termination_date"]).dt.date.astype(object)
    users["term_dt"] = users["term_dt"].where(users["term_dt"].notna(), None)
    assignments["assigned_dt"] = pd.to_datetime(assignments["assigned_at"]).dt.date
    assignments["unassigned_dt"] = (
        pd.to_datetime(assignments["unassigned_at"]).dt.date.astype(object)
    )
    assignments["unassigned_dt"] = assignments["unassigned_dt"].where(
        assignments["unassigned_dt"].notna(), None
    )
    contracts["renewal_dt"] = pd.to_datetime(contracts["renewal_date"]).dt.date
    events["occurred_dt"] = pd.to_datetime(events["occurred_at"], utc=True).dt.tz_localize(None)

    user_lookup = users.set_index(["tenant_id", "user_id"])
    contract_lookup = contracts.set_index(["tenant_id", "app_name"])

    events_grouped: dict[tuple[str, str, str], np.ndarray] = {}
    for (t_id, u_id, a_name), group in events.groupby(["tenant_id", "user_id", "app_name"]):
        events_grouped[(str(t_id), str(u_id), str(a_name))] = np.sort(
            group["occurred_dt"].to_numpy(dtype="datetime64[s]")
        )

    rows: list[dict[str, Any]] = []
    for assign in assignments.itertuples(index=False):
        contract_key = (str(assign.tenant_id), str(assign.app_name))
        if contract_key not in contract_lookup.index:
            continue
        contract = contract_lookup.loc[contract_key]
        if isinstance(contract, pd.DataFrame):
            contract = contract.iloc[0]
        renewal_dt: date = contract["renewal_dt"]
        user_key = (str(assign.tenant_id), str(assign.user_id))
        user_row = user_lookup.loc[user_key] if user_key in user_lookup.index else None
        department = str(user_row["department"] if user_row is not None else assign.department)
        hire_dt: date | None = user_row["hire_dt"] if user_row is not None else None
        term_dt: date | None = (
            user_row["term_dt"] if user_row is not None and pd.notna(user_row["term_dt"]) else None
        )
        event_array = events_grouped.get(
            (str(assign.tenant_id), str(assign.user_id), str(assign.app_name))
        )
        app_category = str(contract.get("category") or "Other")
        vendor_id = str(
            getattr(assign, "vendor_id", None) or contract.get("vendor_id") or assign.app_name
        )

        for horizon in horizons:
            as_of = renewal_dt - timedelta(days=horizon)
            if assign.assigned_dt > as_of:
                continue
            if pd.notna(assign.unassigned_dt) and assign.unassigned_dt <= as_of:
                continue
            if as_of > today:
                continue

            as_of_end = np.datetime64(
                datetime.combine(as_of + timedelta(days=1), datetime.min.time())
            )
            d30 = np.datetime64(datetime.combine(as_of - timedelta(days=30), datetime.min.time()))
            d60 = np.datetime64(datetime.combine(as_of - timedelta(days=60), datetime.min.time()))
            d90 = np.datetime64(datetime.combine(as_of - timedelta(days=90), datetime.min.time()))

            l30 = l60 = l90 = 0
            days_since_last = 9999
            if event_array is not None and len(event_array) > 0:
                window = event_array[(event_array >= d90) & (event_array < as_of_end)]
                l90 = len(window)
                l60 = int(np.sum(window >= d60))
                l30 = int(np.sum(window >= d30))
                if l90 > 0:
                    last_dt = pd.Timestamp(window[-1]).date()
                    days_since_last = max((as_of - last_dt).days, 0)

            label: int | None = None
            if renewal_dt <= today:
                renewal_start = np.datetime64(
                    datetime.combine(renewal_dt - timedelta(days=30), datetime.min.time())
                )
                renewal_end = np.datetime64(datetime.combine(renewal_dt, datetime.min.time()))
                post_count = 0
                if event_array is not None and len(event_array) > 0:
                    post_count = int(
                        np.sum((event_array >= renewal_start) & (event_array < renewal_end))
                    )
                active_hr = (hire_dt is not None and hire_dt <= renewal_dt
                             and (term_dt is None or term_dt >= renewal_dt))
                label = int(active_hr and post_count >= LABEL_MIN_LOGINS_30D)

            dept_lower = department.casefold()
            cat_lower = app_category.casefold()
            rows.append(
                {
                    "tenant_id": str(assign.tenant_id),
                    "employee_id": str(assign.user_id),
                    "vendor_id": vendor_id,
                    "app_id": getattr(assign, "app_id", contract.get("app_id")),
                    "department_id": (user_row.get("department_id")
                                      if user_row is not None else None),
                    "app_name": str(assign.app_name),
                    "app_category": app_category,
                    "department": department,
                    "renewal_date": renewal_dt.isoformat(),
                    "renewal_horizon_days": horizon,
                    "feature_as_of_date": as_of.isoformat(),
                    "annual_seat_cost": float(contract["seat_cost_annual"]),
                    "trueup_penalty_rate": float(contract["trueup_penalty_rate"]),
                    "logins_30d": l30,
                    "logins_60d": l60,
                    "logins_90d": l90,
                    "days_since_last_login": days_since_last,
                    "login_momentum": (l30 / 30.0) / ((l90 / 90.0) + 1e-4),
                    "tenure_days": max((as_of - hire_dt).days, 0) if hire_dt else 0,
                    "days_since_assigned": max((as_of - assign.assigned_dt).days, 0),
                    "department_churn_rate": 0.0,
                    "department_growth_rate": 0.0,
                    "app_median_logins_30d": 0.0,
                    "relative_login_ratio": 0.0,
                    "department_engineering": int(dept_lower in ("engineering", "product", "r&d")),
                    "department_sales": int(
                        dept_lower in ("sales", "revenue", "business development")
                    ),
                    "department_marketing": int(dept_lower in ("marketing", "growth")),
                    "department_finance": int(
                        dept_lower in ("finance", "accounting", "procurement")
                    ),
                    "department_hr": int(dept_lower in ("hr", "people", "hr & legal", "legal")),
                    "department_operations": int(
                        dept_lower in ("operations", "customer success", "support")
                    ),
                    "department_other": int(
                        dept_lower
                        not in (
                            "engineering",
                            "product",
                            "r&d",
                            "sales",
                            "revenue",
                            "business development",
                            "marketing",
                            "growth",
                            "finance",
                            "accounting",
                            "procurement",
                            "hr",
                            "people",
                            "hr & legal",
                            "legal",
                            "operations",
                            "customer success",
                            "support",
                        )
                    ),
                    "app_cat_sales": int(cat_lower in ("sales", "crm", "revenue")),
                    "app_cat_collaboration": int(
                        cat_lower in ("collaboration", "communication", "productivity")
                    ),
                    "app_cat_engineering": int(
                        cat_lower in ("engineering", "devtools", "infrastructure", "security")
                    ),
                    "app_cat_design": int(cat_lower in ("design", "creative")),
                    "app_cat_marketing": int(cat_lower in ("marketing", "analytics")),
                    "app_cat_other": int(
                        cat_lower
                        not in (
                            "sales",
                            "crm",
                            "revenue",
                            "collaboration",
                            "communication",
                            "productivity",
                            "engineering",
                            "devtools",
                            "infrastructure",
                            "security",
                            "design",
                            "creative",
                            "marketing",
                            "analytics",
                        )
                    ),
                    TARGET_COLUMN: label,
                }
            )

    frame = pd.DataFrame(rows)
    if frame.empty:
        return frame

    medians = frame.groupby(
        ["tenant_id", "vendor_id", "renewal_horizon_days", "feature_as_of_date"]
    )["logins_30d"].transform("median")
    frame["app_median_logins_30d"] = medians.astype(float)
    frame["relative_login_ratio"] = (frame["logins_30d"] + 1e-3) / (
        frame["app_median_logins_30d"] + 1.0
    )

    frame = _attach_department_rates(frame, users)
    for column in FEATURE_COLUMNS:
        if column not in frame.columns:
            frame[column] = 0.0
    return frame


def _attach_department_rates(frame: pd.DataFrame, users: pd.DataFrame) -> pd.DataFrame:
    """Compute department churn and growth rates from HRIS snapshots."""
    snapshots = frame[["tenant_id", "department", "feature_as_of_date"]].drop_duplicates()
    records: list[dict[str, Any]] = []
    for snapshot in snapshots.itertuples(index=False):
        as_of = date.fromisoformat(str(snapshot.feature_as_of_date))
        year_ago = as_of - timedelta(days=365)
        department_users = users[
            (users["tenant_id"] == snapshot.tenant_id)
            & (users["department"] == snapshot.department)
        ]
        hired_to_date = int((department_users["hire_dt"] <= as_of).sum())
        termed_1y = int(
            (
                department_users["term_dt"].notna()
                & (department_users["term_dt"] > year_ago)
                & (department_users["term_dt"] <= as_of)
            ).sum()
        )
        hired_1y = int(
            (
                (department_users["hire_dt"] > year_ago) & (department_users["hire_dt"] <= as_of)
            ).sum()
        )
        base_1y = int(
            (
                (department_users["hire_dt"] <= year_ago)
                & (department_users["term_dt"].isna() | (department_users["term_dt"] > year_ago))
            ).sum()
        )
        churn_rate = (termed_1y / hired_to_date) if hired_to_date > 0 else 0.0
        growth_rate = ((hired_1y - termed_1y) / base_1y) if base_1y > 0 else 0.0
        records.append(
            {
                "tenant_id": snapshot.tenant_id,
                "department": snapshot.department,
                "feature_as_of_date": snapshot.feature_as_of_date,
                "department_churn_rate": churn_rate,
                "department_growth_rate": max(-0.25, min(0.50, growth_rate)),
            }
        )
    rates = pd.DataFrame(records)
    merged = frame.drop(columns=["department_churn_rate", "department_growth_rate"]).merge(
        rates, on=["tenant_id", "department", "feature_as_of_date"], how="left"
    )
    merged["department_churn_rate"] = merged["department_churn_rate"].fillna(0.0)
    merged["department_growth_rate"] = merged["department_growth_rate"].fillna(0.0)
    return merged


def main() -> None:
    """CLI to generate prior-driven benchmark Parquet datasets on disk."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output-dir", type=Path, required=True)
    parser.add_argument("--training-tenants", type=int, default=6)
    parser.add_argument("--seed", type=int, default=47)
    parser.add_argument("--priors", type=Path, help="Optional explicit prior bundle path.")
    parser.add_argument("--allow-default-priors", action="store_true")
    args = parser.parse_args()

    from zellovest_workers.ml.priors.registry import load_priors

    if args.allow_default_priors:
        logger.warning("default_priors_explicitly_allowed")
    priors = load_priors(args.priors, strict=not args.allow_default_priors)
    train_bundle, infer_bundle = generate_multi_cohort_benchmark(
        num_training_tenants=args.training_tenants,
        seed=args.seed,
        priors=priors,
    )
    train_dir = args.output_dir / "training"
    infer_dir = args.output_dir / "inference_unseen"
    train_dir.mkdir(parents=True, exist_ok=True)
    infer_dir.mkdir(parents=True, exist_ok=True)
    for name, frame in train_bundle.items():
        frame.to_parquet(train_dir / f"{name}.parquet", index=False)
    for name, frame in infer_bundle.items():
        frame.to_parquet(infer_dir / f"{name}.parquet", index=False)
    logger.info(
        "benchmark_datasets_generated",
        output_dir=str(args.output_dir),
        priors_sha256=priors.sha256(),
        training_rows={key: len(value) for key, value in train_bundle.items()},
        inference_rows={key: len(value) for key, value in infer_bundle.items()},
    )


if __name__ == "__main__":
    main()
