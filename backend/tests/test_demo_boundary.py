"""Checks for the explicit public demo boundary."""

from types import SimpleNamespace

import pytest
from zellovest_shared.demo import (
    DemoUnavailableError,
    blocked_demo_agentic_request,
    blocked_demo_ingestion_request,
    create_demo_visitor,
    demo_enabled,
    demo_user_allowed,
)


def test_demo_is_explicitly_enabled(monkeypatch: pytest.MonkeyPatch) -> None:
    """A missing or unrelated flag does not enable public entry."""
    monkeypatch.delenv("ZELLOVEST_DEMO_MODE", raising=False)
    assert not demo_enabled()
    monkeypatch.setenv("ZELLOVEST_DEMO_MODE", "true")
    assert demo_enabled()


def test_old_demo_identity_is_rejected_when_demo_is_disabled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Turning off demo entry also prevents old demo sessions from being reused."""
    monkeypatch.delenv("ZELLOVEST_DEMO_MODE", raising=False)
    assert not demo_user_allowed(SimpleNamespace(is_demo=True))  # type: ignore[arg-type]
    assert demo_user_allowed(SimpleNamespace(is_demo=False))  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_demo_refuses_a_non_demo_database(monkeypatch: pytest.MonkeyPatch) -> None:
    """Even an accidentally enabled flag cannot create visitors in a developer DB."""

    class Result:
        """Return a mismatched database identity and no marker."""

        def one(self):
            """Return a developer database identity."""
            return "zellovest", "zellovest"

        def scalars(self):
            """Return this fake scalar result."""
            return self

        def first(self):
            """Return no demo marker."""
            return

    class Session:
        """Record whether visitor creation was attempted."""

        added = False

        async def execute(self, _statement):
            """Return the mismatched identity."""
            return Result()

        async def rollback(self):
            """Discard pending changes."""

        def add(self, _value):
            """Record an unexpected user creation."""
            self.added = True

    monkeypatch.setenv("ZELLOVEST_DEMO_MODE", "true")
    session = Session()
    with pytest.raises(DemoUnavailableError):
        await create_demo_visitor(session)  # type: ignore[arg-type]
    assert not session.added


@pytest.mark.parametrize(
    ("path", "method"),
    [
        ("/api/v1/integrations/ramp/connect", "POST"),
        ("/api/v1/integrations/google-drive/callback", "GET"),
        ("/okta/callback", "GET"),
        ("/api/v1/uploads/init", "POST"),
        ("/api/v1/sync/ramp", "POST"),
        ("/api/v1/webhooks/ramp", "POST"),
        ("/api/v1/documents/example", "DELETE"),
        ("/api/v1/auth/invites", "POST"),
        ("/api/v1/maverick-spend/trigger", "POST"),
    ],
)
def test_demo_blocks_external_or_private_operations(path: str, method: str) -> None:
    """External connections and uploads cannot be reached directly."""
    assert blocked_demo_ingestion_request(path, method)


@pytest.mark.parametrize(
    ("path", "method"),
    [
        ("/api/v1/auth/demo", "POST"),
        ("/api/v1/integrations/ramp/status", "GET"),
        ("/api/v1/documents/example/content", "GET"),
        ("/api/v1/maverick-spend/example/status", "PATCH"),
        ("/api/v1/decision-feed/refresh", "POST"),
    ],
)
def test_demo_allows_sample_data_workflows(path: str, method: str) -> None:
    """Normal exploration and sample-data changes remain available."""
    assert not blocked_demo_ingestion_request(path, method)


def test_demo_blocks_cloud_forecasting_jobs() -> None:
    """Viewing saved sample forecasts remains possible without running cloud jobs."""
    assert blocked_demo_agentic_request("/api/v1/negotiation/synthetic-seat-forecasts", "POST")
    assert not blocked_demo_agentic_request("/api/v1/negotiation/synthetic-seat-forecasts", "GET")
