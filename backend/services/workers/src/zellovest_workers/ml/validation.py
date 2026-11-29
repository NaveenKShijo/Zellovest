"""Statistical diagnostics for synthetic priors, independent of renewal accuracy.

Marginal comparisons require explicitly aligned grains and units. A customer
usage frequency or subscription usage count is not automatically a seat login.
Sensitivity measures robustness to assumptions, not performance on real users.
"""

from __future__ import annotations

import argparse
import json
from datetime import date
from itertools import product
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
from scipy.stats import ks_2samp, spearmanr
from zellovest_shared.logging_conf import get_logger

from zellovest_workers.ml.priors.schema import PriorBundle

logger = get_logger(__name__)


def compare_marginals(
    synthetic: pd.DataFrame,
    holdout: pd.DataFrame,
    *,
    limits: dict[str, float] | None = None,
) -> dict[str, Any]:
    """Compare independently held-out, unit-compatible feature marginals.

    Raw source rows must be adapted before this call. No joining, unit inference,
    or imputation is performed, and unusable inputs fail rather than score zero.
    """
    thresholds = limits or {"logins_30d": 0.10, "days_since_last_login": 0.12}
    metrics: dict[str, float] = {}
    passed = True
    for column, threshold in thresholds.items():
        if column not in synthetic or column not in holdout:
            raise ValueError(f"missing aligned holdout feature {column}")
        left = pd.to_numeric(synthetic[column], errors="raise").to_numpy(dtype=float)
        right = pd.to_numeric(holdout[column], errors="raise").to_numpy(dtype=float)
        if (
            not left.size
            or not right.size
            or not (np.isfinite(left).all() and np.isfinite(right).all())
        ):
            raise ValueError(f"empty or non-finite holdout feature {column}")
        distance = float(ks_2samp(left, right).statistic)
        metrics[f"ks_{column}"] = distance
        passed &= distance < threshold
    if "department" in synthetic and "department" in holdout:
        left_mix = synthetic["department"].value_counts(normalize=True)
        right_mix = holdout["department"].value_counts(normalize=True)
        labels = left_mix.index.union(right_mix.index)
        tvd = float(
            (left_mix.reindex(labels, fill_value=0) - right_mix.reindex(labels, fill_value=0))
            .abs()
            .sum()
            / 2.0
        )
        metrics["department_tvd"] = tvd
        passed &= tvd < 0.05
    return {
        "passed": bool(passed),
        "metrics": metrics,
        "synthetic_rows": len(synthetic),
        "holdout_rows": len(holdout),
    }


def run_sensitivity(
    priors: PriorBundle,
    *,
    reference_date: date,
    seed: int = 47,
    training_tenants: int = 2,
    decay_multipliers: tuple[float, ...] = (0.7, 1.0, 1.3),
    cost_spreads: tuple[float, ...] = (0.7, 1.0, 1.3),
) -> dict[str, Any]:
    """Refit over a grid and compare gain rankings and seat recommendations.

    All challengers are evaluated on the same baseline holdout. The thresholds
    (rho >= .8 and mean relative seat change <= .1) are initial diagnostics, not
    claims about an unknown customer distribution. No cloud writes occur.
    """
    from zellovest_workers.ml.benchmark_generator import (
        build_features_from_telemetry,
        generate_multi_cohort_benchmark,
    )
    from zellovest_workers.ml.optimizer import optimize_commitment
    from zellovest_workers.ml.train_vertex import (
        FEATURE_COLUMNS,
        _split_frame,
        apply_calibration,
        train_challenger,
    )

    def features(bundle: PriorBundle) -> pd.DataFrame:
        """Generate the same cohort identities and random seed for each scenario."""
        tables, _ = generate_multi_cohort_benchmark(
            num_training_tenants=training_tenants,
            seed=seed,
            reference_today=reference_date,
            priors=bundle,
        )
        return build_features_from_telemetry(tables, reference_today=reference_date)

    baseline_frame = features(priors)
    _, _, anchor = _split_frame(baseline_frame, seed)
    scenarios = [(1.0, 1.0), *product(decay_multipliers, cost_spreads)]
    rows = []
    baseline_gain: np.ndarray | None = None
    baseline_seats: np.ndarray | None = None
    for decay_scale, cost_scale in dict.fromkeys(scenarios):
        payload = priors.model_dump(mode="json")
        payload["decay"]["midpoint_days"] *= decay_scale
        payload["pricing"]["log_std"] *= cost_scale
        candidate = PriorBundle.model_validate(payload)
        frame = baseline_frame if (decay_scale, cost_scale) == (1.0, 1.0) else features(candidate)
        booster, calibration, metrics, _ = train_challenger(frame, random_state=seed)
        gain = np.asarray(booster.feature_importance(importance_type="gain"), dtype=float)
        probabilities = apply_calibration(
            booster.predict(anchor[list(FEATURE_COLUMNS)]), calibration
        )
        scored = anchor.assign(_probability=probabilities)
        recommendations = []
        for _, cohort in scored.groupby(
            [
                "tenant_id",
                "vendor_id",
                "renewal_date",
                "renewal_horizon_days",
            ],
            sort=True,
        ):
            result = optimize_commitment(
                cohort["_probability"].tolist(),
                float(cohort["annual_seat_cost"].median()),
                float(cohort["trueup_penalty_rate"].median()),
            )
            recommendations.append(result.recommended_seats)
        seats = np.asarray(recommendations, dtype=float)
        if baseline_gain is None:
            baseline_gain, baseline_seats = gain, seats
        assert baseline_seats is not None
        rho = float(spearmanr(baseline_gain, gain).statistic)
        change = float(np.mean(np.abs(seats - baseline_seats) / np.maximum(baseline_seats, 1)))
        rows.append(
            {
                "decay_multiplier": decay_scale,
                "cost_spread": cost_scale,
                "importance_rho": rho,
                "mean_relative_seat_change": change,
                "synthetic_roc_auc": metrics.roc_auc,
            }
        )
    passed = all(
        row["importance_rho"] >= 0.8 and row["mean_relative_seat_change"] <= 0.1 for row in rows
    )
    logger.info("prior_sensitivity_evaluated", passed=passed, scenarios=len(rows))
    return {"passed": passed, "scenarios": rows, "evaluation_scope": "synthetic_holdout_only"}


def main(argv: list[str] | None = None) -> int:
    """Write fidelity and/or sensitivity diagnostics without publishing a model."""
    from zellovest_workers.ml.priors.registry import load_priors

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--synthetic-features", type=Path)
    parser.add_argument("--holdout-features", type=Path)
    parser.add_argument("--sensitivity", action="store_true")
    parser.add_argument("--priors", type=Path)
    parser.add_argument("--reference-date", type=date.fromisoformat, default=date(2026, 11, 28))
    parser.add_argument("--training-tenants", type=int, default=2)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args(argv)
    if bool(args.synthetic_features) != bool(args.holdout_features):
        parser.error("both synthetic and independently held-out feature files are required")
    if not args.synthetic_features and not args.sensitivity:
        parser.error("request a marginal comparison or --sensitivity")
    reports = {}
    try:
        if args.synthetic_features:
            reports["fidelity"] = compare_marginals(
                pd.read_parquet(args.synthetic_features), pd.read_parquet(args.holdout_features)
            )
        if args.sensitivity:
            reports["sensitivity"] = run_sensitivity(
                load_priors(args.priors, strict=True),
                reference_date=args.reference_date,
                training_tenants=args.training_tenants,
            )
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(json.dumps(reports, indent=2, allow_nan=False), encoding="utf-8")
    except Exception as exc:
        logger.error("prior_validation_failed", error=str(exc), error_type=type(exc).__name__)
        return 1
    return 0 if all(report["passed"] for report in reports.values()) else 1


if __name__ == "__main__":
    raise SystemExit(main())
