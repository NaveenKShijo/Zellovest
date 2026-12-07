"""Google Drive OAuth lifecycle router: connect + callback + status.

Mirrors the Ramp OAuth router (``integrations.py``) for the Drive provider —
the "polling" leg of Drive ingestion (OAuth connection that polling, webhook
watch setup, and pull sync all build on):

- ``POST /api/v1/integrations/google-drive/connect`` — Google authorize URL.
- ``GET /api/v1/integrations/google-drive/callback`` — code exchange, token
  persistence, best-effort ``changes.watch`` setup.
- ``GET /api/v1/integrations/google-drive/status`` — connection + watch health.
"""

from datetime import UTC, datetime, timedelta
import json
from urllib.parse import urlparse

import redis
from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import RedirectResponse
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from zellovest_shared.db.models import TenantIntegration, effective_connection_status
from zellovest_shared.db.repository import adelete_integration, aupsert_integration
from zellovest_shared.logging_conf import get_logger
from zellovest_shared.schemas.integrations import (
    ConnectRequest,
    ConnectResponse,
    DisconnectRequest,
    DisconnectResponse,
)
from zellovest_shared.security.crypto import decrypt_token, encrypt_token, generate_nonce
from zellovest_shared.security.oauth_state import consume_state, create_state

from zellovest_ingestion.api.deps import get_app_settings, get_db_session, get_redis_client
from zellovest_ingestion.config import IngestionAPISettings
from zellovest_ingestion.services.drive_oauth import (
    DEFAULT_DRIVE_SCOPES,
    DriveOAuthExchangeError,
    build_drive_authorize_url,
    exchange_drive_code_for_tokens,
)
from zellovest_ingestion.services.integration_tokens import has_refresh_token
from zellovest_ingestion.services.drive_watch import (
    DRIVE_PROVIDER,
    ensure_drive_watch,
    get_drive_watch,
    teardown_drive_watch,
)

logger = get_logger(__name__)
router = APIRouter(prefix="/integrations/google-drive", tags=["integrations"])

STATUS_CACHE_TTL_SECONDS = 60


def _status_cache_key(tenant_id: str, provider: str = DRIVE_PROVIDER) -> str:
    """Redis key for caching integration connection status."""
    return f"integration:status:{tenant_id}:{provider}"


# Must match the redirect URI registered on the Google Cloud OAuth client.
ACCEPTED_CALLBACK_SUFFIXES = ("/api/v1/integrations/google-drive/callback",)


def _require_drive_oauth_config(settings: IngestionAPISettings) -> None:
    """Fail fast when Google Drive OAuth env vars are missing or malformed.

    Building an authorize URL with an empty ``client_id`` / ``redirect_uri``
    makes Google return an opaque ``400 invalid_request`` page; surfacing the
    misconfiguration here gives the UI an actionable error instead.

    Args:
        settings: Current ingestion API settings.

    Raises:
        HTTPException: 400 when credentials or the callback URI are missing,
            or when the redirect path does not match the registered callback.
    """
    if (
        not settings.google_drive_client_id
        or not settings.google_drive_client_secret
        or not settings.google_drive_redirect_uri
    ):
        raise HTTPException(
            status_code=400,
            detail=(
                "Google Drive OAuth is not configured (need GOOGLE_DRIVE_CLIENT_ID, "
                "GOOGLE_DRIVE_CLIENT_SECRET, GOOGLE_DRIVE_REDIRECT_URI); update "
                "backend/.env and restart the ingestion API"
            ),
        )
    callback_path = urlparse(settings.google_drive_redirect_uri).path or ""
    if not callback_path.endswith(ACCEPTED_CALLBACK_SUFFIXES):
        raise HTTPException(
            status_code=400,
            detail=(
                f"GOOGLE_DRIVE_REDIRECT_URI path must end with "
                f"{ACCEPTED_CALLBACK_SUFFIXES[0]!r} (got "
                f"{settings.google_drive_redirect_uri!r}); fix backend/.env, "
                "register the exact same URL on the Google Cloud OAuth client, "
                "and restart the ingestion API"
            ),
        )


@router.post("/connect", response_model=ConnectResponse, status_code=200)
def connect(
    body: ConnectRequest | None = None,
    settings: IngestionAPISettings = Depends(get_app_settings),
    redis_client: redis.Redis = Depends(get_redis_client),
) -> ConnectResponse:
    """Generate the Google OAuth authorization URL with provider-bound CSRF state.

    Args:
        body: Optional tenant binding and scopes for this OAuth flow.

    Returns:
        Authorization URL + single-use state token.
    """
    _require_drive_oauth_config(settings)
    tenant_id = body.tenant_id if (body and body.tenant_id) else "default-org"
    scopes = body.scopes if (body and body.scopes) else DEFAULT_DRIVE_SCOPES
    state = create_state(
        redis_client, tenant_id, settings.oauth_state_ttl_seconds, provider=DRIVE_PROVIDER
    )
    url = build_drive_authorize_url(
        settings.google_drive_auth_url,
        client_id=settings.google_drive_client_id,
        redirect_uri=settings.google_drive_redirect_uri,
        state=state,
        scopes=scopes,
    )
    logger.info("drive_oauth_connect_issued", tenant_id=tenant_id, scopes=scopes)
    return ConnectResponse(
        authorization_url=url, state=state, expires_in=settings.oauth_state_ttl_seconds
    )


@router.get("/callback")
async def callback(
    request: Request,
    code: str = Query(min_length=1),
    state: str = Query(min_length=1),
    settings: IngestionAPISettings = Depends(get_app_settings),
    redis_client: redis.Redis = Depends(get_redis_client),
    session: AsyncSession = Depends(get_db_session),
):
    """Handle the OAuth redirect: verify state, exchange code, persist tokens.

    Tokens are AES-256-GCM encrypted before persistence; raw secrets are
    never logged or returned. A ``changes.watch`` push channel is then created
    best-effort (failures only warn — pull sync keeps working).

    For browser visits (Accept: text/html), redirects back to the Next.js UI
    at /integrations with the connection status query param.
    For API consumers, returns a JSON response.

    Raises:
        HTTPException: 400 on invalid/expired state, 502 on provider failure.
    """
    accept_header = request.headers.get("accept", "")
    is_browser_request = "text/html" in accept_header

    tenant_id = consume_state(redis_client, state, expected_provider=DRIVE_PROVIDER)
    if tenant_id is None:
        logger.warning("drive_oauth_callback_bad_state")
        if is_browser_request:
            return RedirectResponse(
                url=f"{settings.frontend_url}/integrations?status=error&message=invalid_or_expired_state",
                status_code=302,
            )
        raise HTTPException(status_code=400, detail="invalid or expired state")

    try:
        tokens = await exchange_drive_code_for_tokens(
            settings.google_drive_token_url,
            client_id=settings.google_drive_client_id,
            client_secret=settings.google_drive_client_secret,
            code=code,
            redirect_uri=settings.google_drive_redirect_uri,
        )
    except DriveOAuthExchangeError as exc:
        logger.warning("drive_oauth_callback_exchange_failed", tenant_id=tenant_id, error=str(exc))
        if is_browser_request:
            return RedirectResponse(
                url=f"{settings.frontend_url}/integrations?status=error&message=token_exchange_failed",
                status_code=302,
            )
        raise HTTPException(status_code=502, detail=str(exc)) from exc

    now = datetime.now(UTC)
    expires_at = now + timedelta(seconds=tokens.expires_in) if tokens.expires_in else None
    # Google may omit a refresh token when the user authorizes this app again.
    # Preserve the existing grant in that case; never replace a usable refresh
    # token with an encrypted empty string.
    key = settings.credentials_encryption_key
    refresh_token = (tokens.refresh_token or "").strip()
    if not refresh_token:
        existing_result = await session.execute(
            select(TenantIntegration).where(
                TenantIntegration.tenant_id == tenant_id,
                TenantIntegration.provider == DRIVE_PROVIDER,
            )
        )
        existing_integration = existing_result.scalar_one_or_none()
        existing_refresh_token = ""
        if (
            existing_integration is not None
            and existing_integration.encrypted_refresh_token
            and existing_integration.refresh_nonce
        ):
            try:
                existing_refresh_token = decrypt_token(
                    existing_integration.encrypted_refresh_token,
                    existing_integration.refresh_nonce,
                    key,
                )
            except Exception as exc:
                logger.warning(
                    "drive_oauth_existing_refresh_token_unreadable",
                    tenant_id=tenant_id,
                    error_class=type(exc).__name__,
                )

        if existing_refresh_token.strip() and existing_integration is not None:
            refresh_ct = existing_integration.encrypted_refresh_token
            refresh_nonce = existing_integration.refresh_nonce
            refresh_token_persisted = True
        else:
            logger.warning(
                "drive_oauth_callback_refresh_token_missing",
                tenant_id=tenant_id,
            )
            if is_browser_request:
                return RedirectResponse(
                    url=(
                        f"{settings.frontend_url}/integrations?status=error&"
                        "message=refresh_token_not_granted"
                    ),
                    status_code=302,
                )
            raise HTTPException(
                status_code=502,
                detail=(
                    "Google did not grant offline access. Remove Zellovest from "
                    "your Google Account's third-party access, then connect again."
                ),
            )
    else:
        refresh_ct, refresh_nonce = encrypt_token(refresh_token, key)
        refresh_token_persisted = True

    # Each token gets its own nonce (migration 0009), so the worker can
    # decrypt both credentials independently when renewing an access token.
    access_nonce = generate_nonce()
    access_ct, _ = encrypt_token(tokens.access_token, key, access_nonce)
    await aupsert_integration(
        session,
        tenant_id=tenant_id,
        provider=DRIVE_PROVIDER,
        encrypted_access_token=access_ct,
        encrypted_refresh_token=refresh_ct,
        access_nonce=access_nonce,
        refresh_nonce=refresh_nonce,
        token_expires_at=expires_at,
        scopes=tokens.scopes,
    )
    await session.commit()

    if redis_client is not None:
        try:
            redis_client.delete(_status_cache_key(tenant_id, DRIVE_PROVIDER))
        except Exception:
            pass

    logger.info(
        "drive_oauth_callback_stored",
        tenant_id=tenant_id,
        scopes=tokens.scopes,
        refresh_token_received=bool((tokens.refresh_token or "").strip()),
        refresh_token_persisted=refresh_token_persisted,
    )

    # Best-effort push-channel setup so Drive change events arrive at
    # POST /api/v1/webhooks/google-drive. Never fails the OAuth flow.
    ensure_drive_watch(
        redis_client,
        tenant_id=tenant_id,
        access_token=tokens.access_token,
        webhook_callback_url=settings.google_drive_webhook_callback_url,
        webhook_token=settings.google_drive_webhook_token or None,
    )

    if is_browser_request:
        return RedirectResponse(
            url=f"{settings.frontend_url}/integrations?status=connected&provider=google-drive&tenant_id={tenant_id}",
            status_code=302,
        )
    return {"connected": True, "tenant_id": tenant_id, "provider": "google-drive"}


@router.get("/status", status_code=200)
async def status(
    tenant_id: str = Query(default="default-org"),
    fresh: bool = Query(default=False),
    settings: IngestionAPISettings = Depends(get_app_settings),
    session: AsyncSession = Depends(get_db_session),
    redis_client: redis.Redis = Depends(get_redis_client),
) -> dict:
    """Check whether Google Drive can stay connected for this tenant.

    A decryptable refresh token keeps the integration active after the
    access token expires. The worker renews it on the next sync; missing
    or unreadable refresh credentials require reconnecting.
    """
    cache_key = _status_cache_key(tenant_id, DRIVE_PROVIDER)
    if not fresh and redis_client is not None:
        try:
            cached = redis_client.get(cache_key)
            if cached:
                raw_str = cached.decode("utf-8") if isinstance(cached, bytes) else str(cached)
                return json.loads(raw_str)
        except Exception:
            pass

    stmt = select(TenantIntegration).where(
        TenantIntegration.tenant_id == tenant_id,
        TenantIntegration.provider == DRIVE_PROVIDER,
    )
    result = await session.execute(stmt)
    integration = result.scalar_one_or_none()

    watch = get_drive_watch(redis_client, tenant_id)

    if integration is None:
        resp_data = {
            "connected": False,
            "provider": "google-drive",
            "tenant_id": tenant_id,
            "status": "DISCONNECTED",
            "scopes": [],
            "refresh_available": False,
            "updated_at": None,
            "watch": None,
        }
        if redis_client is not None:
            try:
                redis_client.set(cache_key, json.dumps(resp_data), ex=STATUS_CACHE_TTL_SECONDS)
            except Exception:
                pass
        return resp_data

    refresh_available = has_refresh_token(
        integration, settings.credentials_encryption_key
    )
    effective = effective_connection_status(
        integration.connection_status,
        integration.token_expires_at,
        refresh_token_available=refresh_available,
    )
    status_str = effective.value
    resp_data = {
        "connected": status_str.upper() == "ACTIVE",
        "provider": "google-drive",
        "tenant_id": tenant_id,
        "status": status_str,
        "scopes": integration.scopes or [],
        "refresh_available": refresh_available,
        "token_expires_at": (
            integration.token_expires_at.isoformat()
            if integration.token_expires_at
            else None
        ),
        "updated_at": integration.updated_at.isoformat() if integration.updated_at else None,
        "watch": watch,
    }
    if redis_client is not None:
        try:
            redis_client.set(cache_key, json.dumps(resp_data), ex=STATUS_CACHE_TTL_SECONDS)
        except Exception:
            pass
    return resp_data


@router.post("/disconnect", response_model=DisconnectResponse, status_code=200)
@router.delete("/disconnect", response_model=DisconnectResponse, status_code=200)
@router.delete("", response_model=DisconnectResponse, status_code=200)
async def disconnect(
    body: DisconnectRequest | None = None,
    tenant_id: str | None = Query(default=None),
    settings: IngestionAPISettings = Depends(get_app_settings),
    session: AsyncSession = Depends(get_db_session),
    redis_client: redis.Redis = Depends(get_redis_client),
) -> DisconnectResponse:
    """Disconnect Google Drive integration by deleting credentials and tearing down push watch.

    Attempts to decrypt the stored access token to call channels.stop on Google Drive,
    removes Redis watch mappings, and deletes the integration credentials row.

    Args:
        body: Optional request body specifying tenant_id.
        tenant_id: Optional query parameter for tenant_id.
        settings: Ingestion API settings for encryption key.
        session: Database session.
        redis_client: Redis client for push watch cleanup.

    Returns:
        Disconnect confirmation response.
    """
    resolved_tenant = (
        (body.tenant_id if body and body.tenant_id else None) or tenant_id or "default-org"
    )
    access_token: str | None = None
    stmt = select(TenantIntegration).where(
        TenantIntegration.tenant_id == resolved_tenant,
        TenantIntegration.provider == DRIVE_PROVIDER,
    )
    result = await session.execute(stmt)
    integration = result.scalar_one_or_none()
    if integration is not None:
        try:
            from zellovest_shared.security.crypto import decrypt_token

            access_token = decrypt_token(
                integration.encrypted_access_token,
                integration.access_nonce,
                settings.credentials_encryption_key,
            )
        except Exception:
            access_token = None

    teardown_drive_watch(redis_client, tenant_id=resolved_tenant, access_token=access_token)

    await adelete_integration(session, tenant_id=resolved_tenant, provider=DRIVE_PROVIDER)
    await session.commit()

    if redis_client is not None:
        try:
            redis_client.delete(_status_cache_key(resolved_tenant, DRIVE_PROVIDER))
        except Exception:
            pass

    logger.info("drive_integration_disconnected", tenant_id=resolved_tenant)
    return DisconnectResponse(
        tenant_id=resolved_tenant,
        provider="google-drive",
        disconnected=True,
        status="DISCONNECTED",
    )

