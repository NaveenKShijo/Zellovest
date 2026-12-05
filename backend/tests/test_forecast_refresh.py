"""Tests for event-driven feature refresh and on-demand forecasting."""

from datetime import date
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session
from zellovest_agentic.api.deps import get_current_user
from zellovest_agentic.api.routers import negotiation
from zellovest_shared.db.intelligence import SeatForecast
from zellovest_workers.tasks import ingestion, seat_forecasting


@pytest.mark.parametrize("log_count", [0, 1])
def test_okta_sync_queues_refresh_only_for_new_logs(monkeypatch, log_count):
    """Only a successful sync with newly written logs schedules an ELT refresh."""
    session = Mock()
    client = Mock()
    client.fetch_page.return_value = ([{"id": "event"}] if log_count else [], None)
    send = Mock(return_value=SimpleNamespace(id="refresh-task"))
    monkeypatch.setattr(ingestion, "_settings", lambda: SimpleNamespace())
    monkeypatch.setattr(ingestion, "get_session_factory", lambda: lambda: session)
    monkeypatch.setattr(
        ingestion, "_resolve_okta_auth",
        lambda *args: {"domain": "example", "token": "x", "scheme": "SSWS"},
    )
    monkeypatch.setattr(ingestion, "OktaClient", lambda *args, **kwargs: client)
    monkeypatch.setattr(ingestion, "write_records_gz", lambda *args, **kwargs: "raw/log")
    monkeypatch.setattr(ingestion, "_raw_bucket", lambda settings: "raw")
    monkeypatch.setattr(ingestion, "_gcp_project", lambda settings: "project")
    monkeypatch.setattr(ingestion.celery_app, "send_task", send)
    ingestion.sync_okta_batch.run("tenant-one", entities=["logs"])
    assert send.call_count == log_count
    if log_count:
        assert send.call_args.kwargs["kwargs"] == {"tenant_id": "tenant-one"}


def test_manual_refresh_runs_features_before_forecasts(monkeypatch):
    """Forecasts only run after the Gold refresh succeeds."""
    events = []
    lock = Mock()
    lock.acquire.return_value = True
    monkeypatch.setenv("TENANT_ID", "tenant-one")
    monkeypatch.setattr(seat_forecasting, "get_settings", lambda: SimpleNamespace(redis_url="redis://x"))
    monkeypatch.setattr(seat_forecasting.redis.Redis, "from_url", lambda *_: SimpleNamespace(lock=lambda *a, **kw: lock))
    monkeypatch.setattr(seat_forecasting.FeaturePipelineConfig, "from_environment", lambda **_: "config")
    monkeypatch.setattr(seat_forecasting, "run_feature_pipeline", lambda _: events.append("features") or ["gold"])
    monkeypatch.setattr(seat_forecasting.refresh_seat_features, "update_state", lambda **_: None)
    monkeypatch.setattr(seat_forecasting.run_seat_forecast, "run", lambda tenant, horizon: events.append(horizon) or {"forecasts_written": 1})
    result = seat_forecasting.refresh_seat_features.run("tenant-one", run_forecasts=True)
    assert events == ["features", 120, 90, 60, 30]
    assert result["forecasts_written"] == 4
    lock.release.assert_called_once()


def test_refresh_failure_does_not_run_inference(monkeypatch):
    """A required feed failure stops refresh before inference can use stale features."""
    lock = Mock()
    lock.acquire.return_value = True
    infer = Mock()
    monkeypatch.setenv("TENANT_ID", "tenant-one")
    monkeypatch.setattr(seat_forecasting, "get_settings", lambda: SimpleNamespace(redis_url="redis://x"))
    monkeypatch.setattr(seat_forecasting.redis.Redis, "from_url", lambda *_: SimpleNamespace(lock=lambda *a, **kw: lock))
    monkeypatch.setattr(seat_forecasting.FeaturePipelineConfig, "from_environment", lambda **_: "config")
    monkeypatch.setattr(seat_forecasting.refresh_seat_features, "update_state", lambda **_: None)
    monkeypatch.setattr(seat_forecasting.run_seat_forecast, "run", infer)
    monkeypatch.setattr(seat_forecasting, "run_feature_pipeline", Mock(side_effect=ValueError("Missing required raw feeds")))
    with pytest.raises(ValueError, match="Missing required raw feeds"):
        seat_forecasting.refresh_seat_features.run("tenant-one", run_forecasts=True)
    infer.assert_not_called()
    lock.release.assert_called_once()


def test_second_forecast_same_day_updates_saved_values():
    """A manual rerun replaces the earlier same-day recommendation."""
    engine = create_engine("sqlite+pysqlite:///:memory:")
    SeatForecast.__table__.create(engine)
    vendor = uuid4()

    def record(recommended, *, method="lightgbm", data_quality="complete"):
        """Build one forecast for the same tenant and renewal cohort."""
        return seat_forecasting.ForecastRecord(
            tenant_id="tenant-one", vendor_id=vendor, department_id=None,
            department="Sales", forecast_date=date(2026, 11, 30),
            current_seats=10, recommended_seats=recommended, retention_curve={},
            confidence=0.9, shelfware_amount=0, trueup_risk_amount=0,
            savings_estimate=0, model_version="v1", method=method,
            data_quality=data_quality,
            forecast_confidence_tier="low" if method != "lightgbm" else "high",
        )

    with Session(engine, expire_on_commit=False) as session:
        first = seat_forecasting.persist_forecasts(session, [record(8)])
        second = seat_forecasting.persist_forecasts(
            session,
            [record(6, method="heuristic_contract_based", data_quality="insufficient_usage")],
        )
        rows = session.scalars(select(SeatForecast)).all()
        assert first == second
        assert len(rows) == 1 and rows[0].recommended_seats == 6
        assert rows[0].method == "heuristic_contract_based"
        assert rows[0].data_quality == "insufficient_usage"
        assert rows[0].forecast_confidence_tier == "low"


@pytest.mark.asyncio
async def test_refresh_api_scopes_status_to_authenticated_tenant(monkeypatch):
    """A tenant can queue a refresh and cannot inspect another tenant's task."""
    app = FastAPI()
    app.include_router(negotiation.router)
    app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(tenant_id="tenant-one")
    redis = Mock()
    app.state.redis = redis
    queue = Mock()
    monkeypatch.setattr(negotiation, "_forecast_queue", lambda _: queue)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post("/negotiation/seat-forecasts/refresh")
        assert response.status_code == 202
        task_id = response.json()["task_id"]
        assert queue.send_task.call_args.kwargs["kwargs"] == {
            "tenant_id": "tenant-one", "run_forecasts": True,
        }
        redis.get.return_value = b"other-tenant"
        assert (await client.get(f"/negotiation/seat-forecasts/refresh/{task_id}")).status_code == 404
        redis.get.return_value = b"tenant-one"
        queue.AsyncResult.return_value = SimpleNamespace(state="SUCCESS", result={"forecasts_written": 2})
        status = await client.get(f"/negotiation/seat-forecasts/refresh/{task_id}")
        assert status.json() == {"status": "completed", "forecasts_written": 2}
