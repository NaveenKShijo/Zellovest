"""Run product forecasts using isolated, reproducible synthetic telemetry."""

from __future__ import annotations

import hashlib
from datetime import UTC, date, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy.dialects.postgresql import insert
from zellovest_shared.db.intelligence import SyntheticProductForecast
from zellovest_shared.db.session import get_session_factory
from zellovest_shared.logging_conf import get_logger

from zellovest_workers.celery_app import QUEUE_ANALYTICS, celery_app
from zellovest_workers.ml.benchmark_generator import (
    ToolSpec,
    build_features_from_telemetry,
    generate_company_telemetry,
)
from zellovest_workers.ml.forecast_contract_inventory import list_contract_lines
from zellovest_workers.ml.optimizer import optimize_commitment
from zellovest_workers.tasks.seat_forecasting import RetentionPredictor, load_latest_model

logger = get_logger(__name__)


def build_synthetic_forecast(
    line: dict[str, Any], tenant_id: str, today: date, predictor: RetentionPredictor,
) -> dict[str, Any]:
    """Generate a consistent product scenario, then score and optimize its seats."""
    seed = int.from_bytes(hashlib.sha256(
        f"{tenant_id}:{line['contract_line_id']}".encode()
    ).digest()[:4], "big")
    days = line["days_until_renewal"]
    if days < 0:
        raise ValueError("Cannot forecast an expired contract")
    simulated_days = max(1, min(days, 120))
    simulated_renewal = today + timedelta(days=simulated_days)
    product = line["contract_line_id"]
    tool = ToolSpec(
        product, "Other", 500.0, 0.25, 5.0,
        ("Engineering", "Sales", "Marketing", "Finance", "HR", "Operations"),
    )
    bundle = generate_company_telemetry(
        tenant_id=tenant_id, headcount=100, renewal_dates=(simulated_renewal,),
        tools=(tool,), seed=seed, reference_today=today,
    )
    features = build_features_from_telemetry(
        bundle, horizons=(simulated_days,), reference_today=today,
    )
    if features.empty:
        raise ValueError(
            f"Synthetic scenario has no active seats for contract line {product}"
        )
    # The true horizon is used for inference, including explicit extrapolation.
    features["renewal_horizon_days"] = max(1, days)
    rows = features.to_dict(orient="records")
    probabilities = predictor.predict(rows)
    result = optimize_commitment(
        probabilities, float(rows[0]["annual_seat_cost"]), 0.25,
        departments=[str(row["department"]) for row in rows],
        horizon_days=max(1, days),
    )
    return {
        "id": uuid4(), "tenant_id": tenant_id,
        "contract_id": UUID(line["contract_id"]),
        "contract_line_id": UUID(product),
        "contract_term_id": UUID(line["contract_term_id"]),
        "renewal_date": date.fromisoformat(line["renewal_date"]),
        "forecast_date": today, "horizon_days": days,
        "current_seats": result.current_seats,
        "recommended_seats": result.recommended_seats,
        "model_version": predictor.model_version, "scenario_seed": seed,
        "created_at": datetime.now(UTC),
    }


@celery_app.task(
    name="zellovest.workers.tasks.forecasting.synthetic_products",
    bind=True,
    queue=QUEUE_ANALYTICS,
)
def forecast_synthetic_products(self, tenant_id: str, contract_id: str | None = None) -> dict:
    """Forecast active product lines and upsert only simulated results."""
    if not tenant_id.strip():
        raise ValueError("tenant_id is required")
    requested_id = str(UUID(contract_id)) if contract_id else None
    today = datetime.now(UTC).date()
    session = get_session_factory()()
    try:
        lines = list_contract_lines(session, tenant_id, today)
        lines = [line for line in lines if (
            line["contract_id"] == requested_id if requested_id
            else line["days_until_renewal"] <= 120
        )]
        if requested_id and not lines:
            raise ValueError("No active, upcoming contract lines found for this contract")
        if not lines:
            return {"forecasts_written": 0}
        self.update_state(state="PROGRESS", meta={"stage": "forecasting"})
        predictor = load_latest_model()
        for line in lines:
            values = build_synthetic_forecast(line, tenant_id, today, predictor)
            statement = insert(SyntheticProductForecast).values(**values)
            statement = statement.on_conflict_do_update(
                constraint="uq_synthetic_forecast_line",
                set_={
                    key: value for key, value in values.items()
                    if key not in ("id", "tenant_id", "contract_line_id")
                },
            )
            session.execute(statement)
        session.commit()
        logger.info("synthetic_product_forecasts_saved", tenant_id=tenant_id, count=len(lines))
        return {"forecasts_written": len(lines)}
    except Exception:
        session.rollback()
        logger.exception("synthetic_product_forecast_failed", tenant_id=tenant_id)
        raise
    finally:
        session.close()
