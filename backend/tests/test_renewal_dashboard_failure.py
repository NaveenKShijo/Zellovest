"""Ensure renewal data failures do not appear as a clear dashboard."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException

from zellovest_agentic.api.routers.negotiation import list_upcoming_renewals


@pytest.mark.asyncio
async def test_renewal_database_failure_is_not_an_empty_list():
    """A failed query must be distinguishable from having no renewals."""
    session = SimpleNamespace(execute=AsyncMock(side_effect=RuntimeError("offline")))
    with pytest.raises(HTTPException) as error:
        await list_upcoming_renewals(
            tenant_id=None, days_ahead=120, badge="all", auto_renew_only=False,
            search=None, current_user=SimpleNamespace(tenant_id="test-tenant"), session=session,
        )
    assert error.value.status_code == 503

@pytest.mark.asyncio
async def test_missing_notice_and_commercial_values_are_not_invented(monkeypatch):
    """An incomplete contract must expose gaps rather than invented numbers."""
    from datetime import UTC, datetime, timedelta
    from uuid import uuid4
    from zellovest_agentic.api.routers import negotiation

    contract = SimpleNamespace(
        id=uuid4(), vendor_id=uuid4(), contract_number="C-1", title="Subscription",
        renewal_date=datetime.now(UTC).date() + timedelta(days=100), end_date=None,
        notice_period_days=None, auto_renew=True, termination_clause=None,
    )
    vendor = SimpleNamespace(name="Vendor")
    results = [
        SimpleNamespace(all=lambda: [(contract, vendor)]),
        SimpleNamespace(all=lambda: []),
        SimpleNamespace(all=lambda: []),
        SimpleNamespace(scalars=lambda: SimpleNamespace(all=lambda: [])),
    ]
    session = SimpleNamespace(execute=AsyncMock(side_effect=results))
    monkeypatch.setattr(negotiation, "acompute_vendor_utilization", AsyncMock(return_value={
        "utilization_pct": None, "has_telemetry": False, "active_users_30d": 0,
    }))
    rows = await list_upcoming_renewals(
        tenant_id=None, days_ahead=None, badge="all", auto_renew_only=False,
        search=None, current_user=SimpleNamespace(tenant_id="test-tenant"), session=session,
    )
    assert rows[0].notice_deadline_date is None
    assert rows[0].days_until_notice_deadline is None
    assert rows[0].annual_spend is None
    assert rows[0].spend_yoy_pct is None
    assert rows[0].badge == "120d"
