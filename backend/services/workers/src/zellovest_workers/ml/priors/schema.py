"""Validated statistical prior bundle for the synthetic seat-telemetry pipeline.

A prior bundle holds every parameter that the synthetic generator would
otherwise hard-code: department mix, HRIS tenure hazard, per-seat login cadence,
the pre-renewal disengagement curve, the retention logit, seat pricing, and seat
utilisation.

Bundles are produced offline by :mod:`zellovest_workers.ml.priors.extract` from
public benchmark datasets, committed as immutable JSON, and validated here before
any generator or training job may use them. Validation covers both structure
(types, required fields) and statistical plausibility (shares summing to one,
monotone hazard buckets, signed coefficients), because a structurally valid but
statistically nonsensical bundle silently produces a useless training set.
"""

from __future__ import annotations

import hashlib
import itertools
import json
from typing import Any, Literal, Self, cast

from pydantic import BaseModel, ConfigDict, Field, model_validator

PRIORS_SCHEMA_VERSION = 1
BOOTSTRAP_KIND = "bootstrap_defaults"

# Canonical department labels shared with ``03_gold_seat_features.sql``.
CANONICAL_DEPARTMENTS: tuple[str, ...] = (
    "Engineering",
    "Sales",
    "Marketing",
    "Operations",
    "Finance",
    "HR",
)


class PriorModel(BaseModel):
    """Immutable prior values that reject unknown fields and non-finite numbers."""

    model_config = ConfigDict(frozen=True, extra="forbid", allow_inf_nan=False)


class DepartmentPrior(PriorModel):
    """Department headcount share plus measured churn and growth rates."""

    share: float = Field(gt=0.0, le=1.0, description="Fraction of total headcount.")
    annual_churn_rate: float = Field(
        ge=0.0, le=1.0, description="Person-time annualised termination hazard."
    )
    annual_growth_rate: float = Field(
        ge=-0.25,
        le=0.50,
        description="Net headcount growth rate, clamped to the Gold SQL bounds.",
    )
    person_years: float = Field(
        default=0.0, ge=0.0, description="Observed exposure supporting this estimate."
    )


class TenureHazardPrior(PriorModel):
    """Piecewise-constant monthly termination hazard over tenure buckets."""

    bucket_edges_months: list[float] = Field(min_length=2)
    monthly_hazard: list[float] = Field(min_length=1)

    @model_validator(mode="after")
    def _check_partition(self) -> Self:
        """Verify bucket edges are strictly increasing and match the hazard length."""
        edges = self.bucket_edges_months
        if edges[0] != 0.0:
            raise ValueError("tenure hazard buckets must begin at zero")
        if any(later <= earlier for earlier, later in itertools.pairwise(edges)):
            raise ValueError("tenure hazard bucket edges must be strictly increasing")
        if len(self.monthly_hazard) != len(edges) - 1:
            raise ValueError(
                "tenure hazard length must equal len(bucket_edges_months) - 1 "
                f"(got {len(self.monthly_hazard)} hazards for {len(edges)} edges)"
            )
        if any(hazard < 0.0 or hazard > 0.5 for hazard in self.monthly_hazard):
            raise ValueError("monthly tenure hazard outside the plausible range [0, 0.5]")
        return self


class UsagePrior(PriorModel):
    """Per-seat weekly login cadence and per-category scaling."""

    rate_mean: float = Field(gt=0.0, description="Mean weekly logins per active seat.")
    rate_dispersion: float = Field(
        ge=0.0,
        description="Gamma shape-derived dispersion; 0 disables the stochastic draw.",
    )
    category_multiplier: dict[str, float] = Field(default_factory=dict)
    persona_weights: dict[str, float] = Field(
        default_factory=lambda: {
            "power": 0.42,
            "occasional": 0.30,
            "abandoning": 0.16,
            "zombie": 0.12,
        }
    )
    onboarding_delay_days: float = Field(default=22.0, ge=0.0, le=365.0)

    @model_validator(mode="after")
    def _check_rates(self) -> Self:
        """Require positive rate multipliers and a complete persona distribution."""
        if any(value <= 0 for value in self.category_multiplier.values()):
            raise ValueError("category multipliers must be positive")
        if set(self.persona_weights) != {"power", "occasional", "abandoning", "zombie"}:
            raise ValueError("persona_weights must describe all four engagement personas")
        if (
            any(value < 0 for value in self.persona_weights.values())
            or abs(sum(self.persona_weights.values()) - 1.0) > 1e-6
        ):
            raise ValueError("persona weights must be non-negative and sum to one")
        return self


class DecayPrior(PriorModel):
    """Logistic engagement decay, sampled before any outcome is observed."""

    midpoint_days: float = Field(gt=0.0, description="Days before renewal at half activity.")
    steepness_days: float = Field(gt=0.0, description="Logistic slope scale in days.")
    floor: float = Field(gt=0.0, lt=1.0, description="Residual activity fraction at renewal.")


class RetentionLogitPrior(PriorModel):
    """Retention log-odds model used to set each seat's engagement level.

    ``form="persona"`` reproduces the legacy persona-constant behaviour and is
    only used by bootstrap priors. ``form="empirical"`` uses coefficients fitted
    on an observed churn dataset and is what a real extraction produces.
    """

    form: Literal["persona", "empirical"] = "persona"
    intercept: float = 0.0
    beta_days_since_login: float = 0.0
    beta_log_logins_30d: float = 0.0
    beta_tenure_years: float = 0.0
    beta_dept_churn: float = 0.0
    beta_support_tickets: float = 0.0
    beta_log_total_spent: float = 0.0
    persona_bases: dict[str, float] = Field(default_factory=dict)
    beta_tenure_mature: float = 0.0
    beta_tenure_new: float = 0.0
    noise_std: float = Field(default=0.55, ge=0.0)
    feature_means: dict[str, float] = Field(default_factory=dict)
    feature_stds: dict[str, float] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _check_empirical_signs(self) -> Self:
        """Enforce domain-known coefficient signs for empirically fitted models."""
        if self.form != "empirical":
            return self
        if self.beta_days_since_login > 0.0:
            raise ValueError(
                "beta_days_since_login must be negative or zero (recency reduces retention)"
            )
        if self.beta_log_logins_30d < 0.0:
            raise ValueError("beta_log_logins_30d must be non-negative (usage increases retention)")
        if self.beta_dept_churn >= 0.0:
            raise ValueError("beta_dept_churn must be negative (churn reduces retention)")
        return self


class PricingPrior(PriorModel):
    """Annual seat cost distribution (lognormal) for synthetic contracts."""

    log_mean: float
    log_std: float = Field(ge=0.0)
    by_category: dict[str, float] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _check_prices(self) -> Self:
        """Reject impossible category prices before the generator samples them."""
        if any(value <= 0 for value in self.by_category.values()):
            raise ValueError("category prices must be positive")
        return self


class UtilizationPrior(PriorModel):
    """Share of committed seats that remain actively used."""

    active_seat_ratio_mean: float = Field(gt=0.0, le=1.0)
    active_seat_ratio_std: float = Field(ge=0.0)


class CalibrationPrior(PriorModel):
    """Targets the generator must hit on the realised synthetic population."""

    target_retention_rate: float = Field(gt=0.0, lt=1.0)
    intercept_shift: float = 0.0


class ProvenanceEntry(PriorModel):
    """One upstream dataset and the parameters it contributed."""

    source: str
    kind: Literal["real", "synthetic", "bootstrap_defaults"]
    license: str = "unknown"
    rows: int | None = Field(default=None, ge=0)
    used_for: list[str] = Field(default_factory=list)
    snapshot_date: str | None = None
    sha256: str | None = None


class PriorBundle(PriorModel):
    """Complete, validated parameter set consumed by the synthetic generator."""

    schema_version: Literal[1] = 1
    generated_at: str
    provenance: list[ProvenanceEntry] = Field(min_length=1)
    calibration: CalibrationPrior
    departments: dict[str, DepartmentPrior]
    tenure_hazard: TenureHazardPrior
    usage: UsagePrior
    decay: DecayPrior
    retention_logit: RetentionLogitPrior
    pricing: PricingPrior
    utilization: UtilizationPrior
    validation: dict[str, float] = Field(default_factory=dict)
    assumptions: dict[str, str] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _check_departments(self) -> Self:
        """Verify department shares form a distribution over canonical labels."""
        if not self.departments:
            raise ValueError("departments must not be empty")
        total = sum(department.share for department in self.departments.values())
        if abs(total - 1.0) > 1e-6:
            raise ValueError(f"department shares sum to {total:.6f}, expected 1.0")
        unknown = sorted(set(self.departments) - set(CANONICAL_DEPARTMENTS))
        if unknown:
            raise ValueError(f"unknown department labels: {unknown}")
        return self

    @property
    def provenance_kind(self) -> str:
        """Return ``bootstrap_defaults`` when no measured dataset backs this bundle."""
        kinds = {entry.kind for entry in self.provenance}
        if kinds == {BOOTSTRAP_KIND}:
            return BOOTSTRAP_KIND
        return "measured"

    def sha256(self) -> str:
        """Return a stable content digest used for training lineage."""
        payload = json.dumps(
            self.model_dump(mode="json"), sort_keys=True, separators=(",", ":")
        ).encode("utf-8")
        return hashlib.sha256(payload).hexdigest()

    def to_json(self) -> str:
        """Serialise the bundle as canonical, diff-friendly JSON."""
        return json.dumps(self.model_dump(mode="json"), indent=2, sort_keys=True) + "\n"

    @classmethod
    def defaults(cls) -> PriorBundle:
        """Return the bootstrap bundle carrying the legacy hand-tuned constants.

        These values are assumptions, not measurements. They exist so the
        pipeline is runnable before an extraction job has ever executed, and
        every consumer logs that it is operating on unmeasured priors.
        """
        return cls(
            generated_at="2026-11-28T00:00:00+00:00",
            provenance=[
                ProvenanceEntry(
                    source="zellovest/legacy-hand-tuned-constants",
                    kind=BOOTSTRAP_KIND,
                    license="internal",
                    rows=None,
                    used_for=[
                        "department_mix",
                        "tenure_hazard",
                        "usage_rate",
                        "decay_curve",
                        "retention_logit",
                    ],
                )
            ],
            calibration=CalibrationPrior(
                target_retention_rate=0.70,
                intercept_shift=0.0,
            ),
            departments={
                "Engineering": DepartmentPrior(
                    share=0.34, annual_churn_rate=0.08, annual_growth_rate=0.10
                ),
                "Sales": DepartmentPrior(
                    share=0.24, annual_churn_rate=0.24, annual_growth_rate=0.08
                ),
                "Marketing": DepartmentPrior(
                    share=0.15, annual_churn_rate=0.16, annual_growth_rate=0.06
                ),
                "Operations": DepartmentPrior(
                    share=0.12, annual_churn_rate=0.14, annual_growth_rate=0.05
                ),
                "Finance": DepartmentPrior(
                    share=0.08, annual_churn_rate=0.09, annual_growth_rate=0.04
                ),
                "HR": DepartmentPrior(share=0.07, annual_churn_rate=0.11, annual_growth_rate=0.04),
            },
            tenure_hazard=TenureHazardPrior(
                bucket_edges_months=[0.0, 6.0, 12.0, 24.0, 36.0, 60.0, 999.0],
                monthly_hazard=[0.0210, 0.0140, 0.0095, 0.0065, 0.0042, 0.0030],
            ),
            usage=UsagePrior(
                rate_mean=5.5,
                rate_dispersion=0.0,
                category_multiplier={
                    "Sales": 1.0,
                    "Collaboration": 1.0,
                    "Communication": 1.0,
                    "Design": 1.0,
                    "Engineering": 1.0,
                    "Marketing": 1.0,
                    "Operations": 1.0,
                    "Finance": 1.0,
                    "Other": 1.0,
                },
            ),
            decay=DecayPrior(midpoint_days=82.5, steepness_days=25.0, floor=0.04),
            retention_logit=RetentionLogitPrior(
                form="persona",
                persona_bases={
                    "power": 2.8,
                    "occasional": 1.1,
                    "abandoning": -1.4,
                    "zombie": -3.1,
                },
                beta_tenure_mature=0.25,
                beta_tenure_new=-0.15,
                beta_dept_churn=-3.2,
                noise_std=0.55,
            ),
            pricing=PricingPrior(
                log_mean=6.4,
                log_std=0.55,
                by_category={
                    "Sales": 1800.0,
                    "Collaboration": 180.0,
                    "Communication": 240.0,
                    "Design": 900.0,
                    "Engineering": 252.0,
                    "Marketing": 1200.0,
                    "Operations": 480.0,
                    "Finance": 600.0,
                    "Other": 400.0,
                },
            ),
            utilization=UtilizationPrior(
                active_seat_ratio_mean=0.78,
                active_seat_ratio_std=0.08,
            ),
            validation={},
            assumptions={
                "scope": "Bootstrap constants are unmeasured and do not validate accuracy.",
                "onboarding": "Assignment delay and engagement drift are modeled assumptions.",
            },
        )


def bundle_from_dict(payload: dict[str, Any]) -> PriorBundle:
    """Validate a raw JSON mapping into a :class:`PriorBundle`."""
    return cast(PriorBundle, PriorBundle.model_validate(payload))
