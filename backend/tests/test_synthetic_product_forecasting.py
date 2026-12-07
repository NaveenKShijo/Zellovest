"""Exercise synthetic product scenarios through feature creation and optimization."""

from datetime import date, timedelta
from uuid import uuid4

import numpy as np

from zellovest_workers.tasks.synthetic_product_forecasting import build_synthetic_forecast


class RecordingPredictor:
    """Capture the features presented to a deterministic fake model."""

    model_version = "test-model"

    def __init__(self):
        """Initialize the recorded inference inputs."""
        self.rows = []

    def predict(self, rows):
        """Return an identical retention probability for each synthetic seat."""
        self.rows = rows
        return np.full(len(rows), 0.8)


def test_scenario_is_repeatable_and_product_scoped():
    """A second calculation uses the same scenario and coherent activity windows."""
    today = date(2026, 12, 7)
    line = {
        "contract_id": str(uuid4()), "contract_line_id": str(uuid4()),
        "contract_term_id": str(uuid4()), "days_until_renewal": 90,
        "renewal_date": (today + timedelta(days=90)).isoformat(),
    }
    predictor = RecordingPredictor()
    first = build_synthetic_forecast(line, "demo-tenant", today, predictor)
    assert predictor.rows
    assert all(row["logins_30d"] <= row["logins_60d"] <= row["logins_90d"]
               for row in predictor.rows)
    second = build_synthetic_forecast(line, "demo-tenant", today, predictor)
    assert first["current_seats"] > 0
    assert (first["scenario_seed"], first["current_seats"], first["recommended_seats"]) == (
        second["scenario_seed"], second["current_seats"], second["recommended_seats"]
    )
    assert first["contract_line_id"] != first["contract_id"]


def test_long_horizon_reaches_model_without_being_silently_clipped():
    """The saved horizon and the model input both preserve the actual renewal."""
    today = date(2026, 12, 7)
    line = {
        "contract_id": str(uuid4()), "contract_line_id": str(uuid4()),
        "contract_term_id": str(uuid4()), "days_until_renewal": 200,
        "renewal_date": (today + timedelta(days=200)).isoformat(),
    }
    predictor = RecordingPredictor()
    result = build_synthetic_forecast(line, "demo-tenant", today, predictor)
    assert result["horizon_days"] == 200
    assert all(row["renewal_horizon_days"] == 200 for row in predictor.rows)
