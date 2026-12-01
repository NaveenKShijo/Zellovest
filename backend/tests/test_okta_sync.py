"""Okta batch-pull tests: client pagination, dispatcher, worker validation."""

import uuid as _uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest


def test_parse_next_after() -> None:
    """Link header `rel=next` yields the `after` cursor; else None."""
    from zellovest_shared.workers.okta_client import parse_next_after

    assert (
        parse_next_after(
            '<https://x.okta.com/api/v1/users?after=abc123&limit=200>; rel="next", '
            '<https://x.okta.com/api/v1/users?after=abc123>; rel="self"'
        )
        == "abc123"
    )
    assert parse_next_after(None) is None
    assert parse_next_after('<https://x.okta.com/api/v1/users>; rel="self"') is None


def test_okta_client_fetch_users_page(monkeypatch) -> None:
    """fetch_page sends SSWS auth + limit/after and returns (records, cursor)."""
    from zellovest_shared.workers import okta_client as client_module
    from zellovest_shared.workers.okta_client import OktaClient

    seen: dict = {}

    class FakeResp:
        status_code = 200
        headers = {
            "Link": '<https://x.okta.com/api/v1/users?after=nxt1&limit=2>; rel="next"'
        }

        def json(self):
            return [{"id": "00u1"}, {"id": "00u2"}]

    class FakeHTTP:
        def __init__(self, *args, **kwargs):
            pass

        def request(self, method, url, headers=None, params=None):
            seen.update(method=method, url=url, headers=headers, params=params)
            return FakeResp()

    monkeypatch.setattr(client_module.httpx, "Client", FakeHTTP)
    client = OktaClient("x.okta.com", "token-123")
    records, nxt = client.fetch_page("users", cursor="cur0", page_size=2)
    assert len(records) == 2
    assert nxt == "nxt1"
    assert seen["params"] == {"limit": 2, "after": "cur0"}
    assert seen["headers"]["Authorization"] == "SSWS token-123"
    assert seen["url"] == "https://x.okta.com/api/v1/users"


def test_okta_client_rejects_unknown_entity() -> None:
    """fetch_page raises PermanentOktaError for unknown collections."""
    import pytest

    from zellovest_shared.workers.okta_client import OktaClient, PermanentOktaError

    client = OktaClient.__new__(OktaClient)  # skip httpx init; validation happens first
    with pytest.raises(PermanentOktaError, match="Unknown Okta entity"):
        client.fetch_page("license_usage")


def test_okta_client_401_is_permanent(monkeypatch) -> None:
    """401 (bad token/scope) must not be retried."""
    from zellovest_shared.workers import okta_client as client_module
    from zellovest_shared.workers.okta_client import OktaClient, PermanentOktaError

    class FakeResp:
        status_code = 401
        headers = {}
        text = "Unauthorized"

        def json(self):
            raise AssertionError("must not parse body on error")

    class FakeHTTP:
        def __init__(self, *args, **kwargs):
            pass

        def request(self, *args, **kwargs):
            return FakeResp()

    monkeypatch.setattr(client_module.httpx, "Client", FakeHTTP)
    client = OktaClient("x.okta.com", "bad-token")
    with pytest.raises(PermanentOktaError, match="401"):
        client.fetch_page("users")


def test_dispatch_okta_sync_rejects_unknown_entities():
    """Dispatcher validates entity names before touching the DB."""
    import asyncio

    from zellovest_ingestion.services.sync_dispatcher import dispatch_okta_sync

    async def go():
        with pytest.raises(ValueError, match="Unknown Okta entities"):
            await dispatch_okta_sync(AsyncMock(), tenant_id="t1", entities=["nope"])

    asyncio.run(go())


def test_dispatch_okta_sync_enqueues(monkeypatch):
    """Dispatcher resolves cursor, writes checkpoint, enqueues by task name."""
    import asyncio

    from zellovest_ingestion.services import sync_dispatcher as dispatcher

    async def fake_latest(session, tenant_id=None, entity=None):
        assert tenant_id == "t1"
        return "stored-after"

    async def fake_create(session, **kwargs):
        assert kwargs["entity"].value == "events"
        assert kwargs["cursor_token"] == "stored-after"
        return (SimpleNamespace(sync_id=_uuid.uuid4()), True)

    monkeypatch.setattr(
        "zellovest_shared.db.repository.aget_latest_success_cursor", fake_latest
    )
    monkeypatch.setattr(dispatcher, "acreate_pending_checkpoint", fake_create)
    monkeypatch.setattr(dispatcher, "_enqueue_okta", lambda kwargs: "task-okta-9")

    async def go():
        sync_id, task_id, created = await dispatcher.dispatch_okta_sync(
            AsyncMock(), tenant_id="t1", entities=["logs"]
        )
        assert task_id == "task-okta-9"
        assert created is True
        assert str(sync_id)

    asyncio.run(go())


def test_sync_producers_route_without_importing_workers(monkeypatch):
    """Okta, Drive, Ramp, and webhook producers name the ingestion queue explicitly."""
    from zellovest_ingestion.services import dispatcher, sync_dispatcher

    calls = []

    def send(name, kwargs, *, queue):
        """Capture a task publication."""
        calls.append((name, kwargs, queue))
        return "task-id"

    monkeypatch.setattr(sync_dispatcher, "enqueue_task", send)
    monkeypatch.setattr(dispatcher, "enqueue_task", send)
    assert sync_dispatcher._enqueue_okta({"tenant_id": "t1"}) == "task-id"
    assert sync_dispatcher._enqueue_drive({"tenant_id": "t1"}) == "task-id"
    assert sync_dispatcher._enqueue("ramp", "bills", {"tenant_id": "t1"}) == "task-id"
    assert dispatcher._enqueue("ramp_webhook", {"tenant_id": "t1"}) == "task-id"
    assert [item[0] for item in calls] == [
        "zellovest.workers.tasks.ingestion.sync_okta_batch",
        "zellovest.workers.tasks.ingestion.sync_drive_changes",
        "zellovest.workers.tasks.ingestion.sync_ramp_bills",
        "zellovest.workers.tasks.ingestion.handle_ramp_webhook_event",
    ]
    assert all(item[2] == "ingestion_tasks" for item in calls)


@pytest.mark.asyncio
async def test_failed_publication_marks_checkpoint_failed(monkeypatch):
    """A broker failure cannot leave an open checkpoint blocking a later sync."""
    from zellovest_ingestion.services import sync_dispatcher
    from zellovest_shared.db.models import SyncStatus

    session = AsyncMock()
    checkpoint = SimpleNamespace()
    mark = AsyncMock()
    monkeypatch.setattr(sync_dispatcher, "amark_checkpoint", mark)

    def fail():
        """Simulate a broker failure."""
        raise ConnectionError("broker unavailable")

    with pytest.raises(ConnectionError):
        await sync_dispatcher._publish_checkpoint(session, checkpoint, fail)
    assert session.commit.await_count == 2
    assert mark.await_args.kwargs["status"] == SyncStatus.FAILED


@pytest.mark.asyncio
async def test_backfill_does_not_reuse_incremental_log_cursor(monkeypatch):
    """A requested historical window starts at the requested date."""
    from zellovest_ingestion.services import sync_dispatcher

    latest = AsyncMock(return_value="later-cursor")
    monkeypatch.setattr("zellovest_shared.db.repository.aget_latest_success_cursor", latest)
    checkpoint = SimpleNamespace(sync_id=_uuid.uuid4())
    create = AsyncMock(return_value=(checkpoint, True))
    monkeypatch.setattr(sync_dispatcher, "acreate_pending_checkpoint", create)
    sent = []
    monkeypatch.setattr(sync_dispatcher, "_enqueue_okta", lambda kwargs: sent.append(kwargs) or "job")
    await sync_dispatcher.dispatch_okta_sync(
        AsyncMock(), tenant_id="t1", since="2026-01-01T00:00:00Z",
    )
    latest.assert_not_awaited()
    assert sent[0]["cursor"] is None
    assert sent[0]["since"] == "2026-01-01T00:00:00Z"
    assert sent[0]["until"].endswith("Z")


def test_okta_reset_header_is_converted_from_epoch_to_delay(monkeypatch):
    """A 429 retries near the reset time instead of waiting an epoch-sized delay."""
    from zellovest_shared.workers import okta_client

    response = SimpleNamespace(status_code=429, headers={"x-rate-limit-reset": "1030"})
    http = SimpleNamespace(request=lambda *args, **kwargs: response)
    monkeypatch.setattr(okta_client.httpx, "Client", lambda **kwargs: http)
    monkeypatch.setattr(okta_client.time, "time", lambda: 1000)
    client = okta_client.OktaClient("example.okta.com", "token")
    with pytest.raises(okta_client.RateLimitError) as exc:
        client.fetch_page("logs")
    assert exc.value.retry_after_seconds == 31


def test_okta_log_cursor_is_not_sent_to_users_or_apps(monkeypatch):
    """A System Log cursor has no meaning for other Okta collections."""
    from zellovest_workers.tasks import ingestion

    seen = []
    client = MagicMock()
    client.fetch_page.side_effect = lambda entity, **kwargs: (seen.append((entity, kwargs["cursor"])) or ([], None))
    session = MagicMock()
    monkeypatch.setattr(ingestion, "_settings", lambda: SimpleNamespace())
    monkeypatch.setattr(ingestion, "get_session_factory", lambda: lambda: session)
    monkeypatch.setattr(
        ingestion, "_resolve_okta_auth",
        lambda *args: {"domain": "example", "token": "token", "scheme": "SSWS"},
    )
    monkeypatch.setattr(ingestion, "OktaClient", lambda *args, **kwargs: client)
    ingestion.sync_okta_batch.run("t1", entities=["users", "apps", "logs"], cursor="log-cursor")
    assert seen == [("users", None), ("apps", None), ("logs", "log-cursor")]
    client.close.assert_called_once()


def test_okta_bad_request_does_not_revoke_credentials(monkeypatch):
    """A bad pagination request fails its checkpoint without disconnecting Okta."""
    from zellovest_shared.db.models import SyncStatus
    from zellovest_shared.workers.okta_client import PermanentOktaError
    from zellovest_workers.tasks import ingestion

    checkpoint = SimpleNamespace()
    session = MagicMock()
    client = MagicMock()
    client.fetch_page.side_effect = PermanentOktaError("bad cursor", status_code=400)
    mark = MagicMock()
    revoke = MagicMock()
    monkeypatch.setattr(ingestion, "_settings", lambda: SimpleNamespace())
    monkeypatch.setattr(ingestion, "get_session_factory", lambda: lambda: session)
    monkeypatch.setattr(ingestion, "_get_checkpoint", lambda *args: checkpoint)
    monkeypatch.setattr(ingestion, "mark_checkpoint", mark)
    monkeypatch.setattr(ingestion, "_mark_provider_status", revoke)
    monkeypatch.setattr(
        ingestion, "_resolve_okta_auth",
        lambda *args: {"domain": "example", "token": "token", "scheme": "SSWS"},
    )
    monkeypatch.setattr(ingestion, "OktaClient", lambda *args, **kwargs: client)
    with pytest.raises(PermanentOktaError, match="bad cursor"):
        ingestion.sync_okta_batch.run("t1", entities=["logs"], sync_id="sync")
    revoke.assert_not_called()
    assert mark.call_args.kwargs["status"] == SyncStatus.FAILED


def test_okta_rate_limit_retry_does_not_mark_checkpoint_failed(monkeypatch):
    """A Celery retry remains a retry while the task awaits the reset time."""
    from celery.exceptions import Retry
    from zellovest_shared.db.models import SyncStatus
    from zellovest_shared.workers.okta_client import RateLimitError
    from zellovest_workers.tasks import ingestion

    checkpoint = SimpleNamespace()
    client = MagicMock()
    client.fetch_page.side_effect = RateLimitError("rate limit", retry_after_seconds=30)
    mark = MagicMock()
    monkeypatch.setattr(ingestion, "_settings", lambda: SimpleNamespace())
    monkeypatch.setattr(ingestion, "get_session_factory", lambda: lambda: MagicMock())
    monkeypatch.setattr(ingestion, "_get_checkpoint", lambda *args: checkpoint)
    monkeypatch.setattr(ingestion, "mark_checkpoint", mark)
    monkeypatch.setattr(
        ingestion, "_resolve_okta_auth",
        lambda *args: {"domain": "example", "token": "token", "scheme": "SSWS"},
    )
    monkeypatch.setattr(ingestion, "OktaClient", lambda *args, **kwargs: client)
    monkeypatch.setattr(ingestion.sync_okta_batch, "retry", MagicMock(side_effect=Retry()))
    with pytest.raises(Retry):
        ingestion.sync_okta_batch.run("t1", entities=["logs"], sync_id="sync")
    assert [call.kwargs["status"] for call in mark.call_args_list] == [SyncStatus.RUNNING]


def test_sync_okta_batch_rejects_unknown_entities():
    """Worker validates entity names synchronously (no DB touched)."""
    from zellovest_workers.tasks.ingestion import sync_okta_batch

    with pytest.raises(ValueError, match="Unknown Okta entities"):
        sync_okta_batch.run("t1", entities=["nope"])


def test_sync_okta_batch_registered() -> None:
    """Task registry contains the new batch task on the ingestion queue."""
    from zellovest_workers.celery_app import celery_app

    assert "zellovest.workers.tasks.ingestion.sync_okta_batch" in set(celery_app.tasks.keys())
