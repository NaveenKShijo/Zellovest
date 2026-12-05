"""Custom local authentication router on the ingestion gateway.

The frontend proxy (``next.config.ts`` rewrites ``/api/v1/*``) points at
this service, so login/me/invites must be reachable here — the user rows
live in the shared ``users``/``invitations`` tables, identical to
procurement-core. Public signup is removed: the configured first account
uses an emailed one-time setup link, and later accounts claim invitations.
"""

from datetime import UTC, datetime, timedelta
import os
from urllib.parse import quote

from fastapi import APIRouter, Depends, HTTPException, Query, status
from fastapi.security import HTTPBearer
from starlette.concurrency import run_in_threadpool
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from zellovest_shared.db.models import Invitation, PasswordResetToken, User
from zellovest_shared.logging_conf import get_logger
from zellovest_shared.security.auth import (
    DEFAULT_INVITE_TTL_DAYS,
    create_user,
    generate_invite_token,
    get_invite_by_token,
    get_user_by_email,
    get_user_by_id,
    hash_invite_token,
    generate_password_reset_token,
    get_password_reset_by_token,
    hash_password_reset_token,
    normalize_email,
    validate_email,
)
from zellovest_shared.security.jwt import create_refresh_token, create_user_access_token
from zellovest_shared.security.passwords import hash_password, verify_password
from zellovest_ingestion.api.deps import get_current_user, get_db_session
from zellovest_ingestion.config import get_ingestion_api_settings
from zellovest_ingestion.services.password_reset_email import (
    send_initial_setup_email,
    send_password_reset_email,
)
from zellovest_ingestion.schemas.auth import (
    AuthResponse,
    InviteAcceptRequest,
    InviteCreateRequest,
    InviteResponse,
    InviteValidateResponse,
    InitialSetupRequest,
    LoginRequest,
    PasswordResetCompleteRequest,
    PasswordResetRequest,
    RefreshRequest,
    SetupLinkResponse,
    SetupStatusResponse,
    UserResponse,
)

logger = get_logger(__name__)
router = APIRouter(prefix="/auth", tags=["auth"])
bearer_scheme = HTTPBearer(auto_error=False)


def _invite_ttl_days() -> int:
    """Invite lifetime in days (env-overridable, safe default of 7)."""
    try:
        return max(1, int(os.environ.get("INVITE_TOKEN_TTL_DAYS", DEFAULT_INVITE_TTL_DAYS)))
    except ValueError:
        return DEFAULT_INVITE_TTL_DAYS


INVITE_TTL_DAYS = _invite_ttl_days()
PASSWORD_RESET_TTL_MINUTES = 30
INITIAL_SETUP_TTL_MINUTES = 30


def _to_user_response(user: User) -> UserResponse:
    """Map a User row to its public profile shape."""
    return UserResponse(
        id=str(user.id),
        email=user.email,
        name=user.name,
        role=user.role,
        tenant_id=user.tenant_id,
        is_demo=bool(getattr(user, "is_demo", False)),
    )


def _demo_email() -> str:
    """Sandbox identity (env-overridable, documented default)."""
    from zellovest_shared.security.auth import normalize_email as _normalize

    return _normalize(os.environ.get("DEMO_EMAIL", "demo@zellovest.ai"))


async def _get_or_create_demo_user(session: AsyncSession) -> User:
    """Find the demo account, auto-creating it on first sandbox entry.

    The password is a random untyped secret: nobody logs in *as* the demo
    with credentials — entry is only via ``POST /auth/demo``, which needs
    no password. A pre-existing row with the demo email (e.g. seeded by
    ``scripts/seed_user.py --demo``) is adopted and flagged ``is_demo``.
    """
    import secrets as _secrets

    email = _demo_email()
    user = await get_user_by_email(session, email)
    if user is None:
        user = await create_user(
            session,
            email=email,
            password=_secrets.token_urlsafe(32),
            name="Demo Explorer",
        )
        await session.commit()
        await session.refresh(user)
    if not getattr(user, "is_demo", False):
        user.is_demo = True  # type: ignore[attr-defined]
        await session.commit()
    return user


def _expiry_minutes() -> int:
    """Read JWT expiry from app settings (defaults to 60)."""
    try:
        return get_ingestion_api_settings().jwt_expire_minutes
    except Exception:
        return 60


def _invite_error() -> HTTPException:
    """Enumeration-safe error for invalid/used/expired invite links."""
    return HTTPException(
        status_code=status.HTTP_404_NOT_FOUND, detail="This invite link is invalid or expired."
    )


async def _initial_setup_available(session: AsyncSession) -> bool:
    """Return whether a configured initial account can still be created."""
    settings = get_ingestion_api_settings()
    if not settings.initial_admin_email or not settings.email_smtp_host or not settings.email_from:
        return False
    result = await session.execute(select(User.id).where(User.is_demo.is_(False)).limit(1))
    return result.first() is None


@router.get("/setup/status", response_model=SetupStatusResponse)
async def initial_setup_status(
    session: AsyncSession = Depends(get_db_session),
) -> SetupStatusResponse:
    """Expose whether first account setup is configured and still open."""
    return SetupStatusResponse(available=await _initial_setup_available(session))


@router.post("/setup/link", response_model=SetupLinkResponse, status_code=status.HTTP_202_ACCEPTED)
async def request_initial_setup_link(
    session: AsyncSession = Depends(get_db_session),
) -> SetupLinkResponse:
    """Email a single-use setup link to the deployment's configured owner."""
    settings = get_ingestion_api_settings()
    await session.execute(text("SELECT pg_advisory_xact_lock(734291851)"))
    if not await _initial_setup_available(session):
        raise HTTPException(status_code=404, detail="Initial setup is unavailable.")
    email = normalize_email(settings.initial_admin_email)
    if not validate_email(email):
        logger.error("initial_setup_email_invalid")
        raise HTTPException(status_code=503, detail="Initial setup is not configured correctly.")

    now = datetime.now(UTC)
    raw_token = generate_invite_token()
    # Null inviter marks this as a first-account setup token. Older links are
    # expired before replacing them; the recipient address is config-owned.
    pending = await session.execute(
        select(Invitation).where(
            Invitation.invited_by_user_id.is_(None),
            Invitation.accepted_at.is_(None),
            Invitation.expires_at > now,
        )
    )
    if pending.scalars().first() is not None:
        await session.rollback()
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="A setup link was recently sent. Check the configured account email.",
        )
    invitation = Invitation(
        email=email,
        token_hash=hash_invite_token(raw_token),
        invited_by_user_id=None,
        tenant_id=os.environ.get("TENANT_ID", "default-org"),
        expires_at=now + timedelta(minutes=INITIAL_SETUP_TTL_MINUTES),
    )
    session.add(invitation)
    link = f"{settings.frontend_url.rstrip('/')}/setup?token={quote(raw_token)}"
    try:
        await session.commit()
        await run_in_threadpool(send_initial_setup_email, settings, email, link)
    except Exception as exc:
        invitation.expires_at = datetime.now(UTC)
        await session.commit()
        logger.error("initial_setup_email_failed", error_class=type(exc).__name__)
        raise HTTPException(
            status_code=502, detail="Unable to send the setup email. Please try again later."
        ) from exc
    logger.info("initial_setup_link_sent")
    return SetupLinkResponse(
        message="If setup is available, a link has been sent to the configured account email."
    )


@router.get("/setup/validate", response_model=InviteValidateResponse)
async def validate_initial_setup_link(
    token: str = Query(min_length=16, max_length=128),
    session: AsyncSession = Depends(get_db_session),
) -> InviteValidateResponse:
    """Validate a live first-account setup token without revealing state."""
    invitation = await get_invite_by_token(session, token)
    now = datetime.now(UTC)
    expires_at = invitation.expires_at if invitation else None
    if expires_at is not None and expires_at.tzinfo is None:
        expires_at = expires_at.replace(tzinfo=UTC)
    if (
        invitation is None
        or invitation.invited_by_user_id is not None
        or invitation.accepted_at is not None
        or expires_at <= now
        or not await _initial_setup_available(session)
    ):
        raise _invite_error()
    return InviteValidateResponse(email=invitation.email, expires_at=expires_at.isoformat())


@router.post("/setup/complete", response_model=AuthResponse, status_code=status.HTTP_201_CREATED)
async def complete_initial_setup(
    body: InitialSetupRequest,
    session: AsyncSession = Depends(get_db_session),
) -> AuthResponse:
    """Create and sign in the first procurement team member exactly once."""
    # Serialize claims so two requests cannot both pass the empty-user check.
    await session.execute(text("SELECT pg_advisory_xact_lock(734291851)"))
    invitation = await get_invite_by_token(session, body.token)
    now = datetime.now(UTC)
    expires_at = invitation.expires_at if invitation else None
    if expires_at is not None and expires_at.tzinfo is None:
        expires_at = expires_at.replace(tzinfo=UTC)
    if (
        invitation is None
        or invitation.invited_by_user_id is not None
        or invitation.accepted_at is not None
        or expires_at <= now
        or not await _initial_setup_available(session)
        or normalize_email(invitation.email)
        != normalize_email(get_ingestion_api_settings().initial_admin_email)
    ):
        raise _invite_error()
    try:
        user = await create_user(
            session,
            email=invitation.email,
            password=body.password,
            name=body.name,
            tenant_id=invitation.tenant_id,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    invitation.accepted_at = now
    await session.commit()
    await session.refresh(user)
    logger.info("initial_account_created", user_id=str(user.id))
    token = create_user_access_token(str(user.id), user.email, user.tenant_id, user.role)
    return AuthResponse(
        access_token=token,
        expires_in_minutes=_expiry_minutes(),
        refresh_token=create_refresh_token(str(user.id), user.email, user.tenant_id),
        user=_to_user_response(user),
    )


@router.post("/login", response_model=AuthResponse)
async def login(
    body: LoginRequest,
    session: AsyncSession = Depends(get_db_session),
) -> AuthResponse:
    """Authenticate and receive a JWT access token."""
    email = normalize_email(body.email)
    user = await get_user_by_email(session, email)
    password_ok = user is not None and verify_password(body.password, user.password_hash)
    if user is None or not user.is_active or not password_ok:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid email or password."
        )
    logger.info("user_logged_in", email=email)
    token = create_user_access_token(str(user.id), user.email, user.tenant_id, user.role)
    return AuthResponse(
        access_token=token,
        expires_in_minutes=_expiry_minutes(),
        refresh_token=create_refresh_token(str(user.id), user.email, user.tenant_id),
        user=_to_user_response(user),
    )


@router.post("/password/forgot", status_code=status.HTTP_202_ACCEPTED)
async def request_password_reset(
    body: PasswordResetRequest,
    session: AsyncSession = Depends(get_db_session),
) -> dict[str, str]:
    """Send a one-time reset link without revealing whether an account exists."""
    settings = get_ingestion_api_settings()
    if not settings.email_smtp_host or not settings.email_from:
        logger.error("password_reset_email_not_configured")
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Password reset email is not configured. Contact your administrator.",
        )
    email = normalize_email(body.email)
    user = await get_user_by_email(session, email)
    if user is not None and user.is_active and not getattr(user, "is_demo", False):
        now = datetime.now(UTC)
        raw_token = generate_password_reset_token()
        session.add(
            PasswordResetToken(
                user_id=user.id,
                token_hash=hash_password_reset_token(raw_token),
                expires_at=now + timedelta(minutes=PASSWORD_RESET_TTL_MINUTES),
            )
        )
        link = f"{settings.frontend_url.rstrip('/')}/reset-password?token={quote(raw_token)}"
        try:
            await run_in_threadpool(
                send_password_reset_email, settings, user.email, link
            )
        except Exception as exc:
            logger.error(
                "password_reset_email_failed",
                error_class=type(exc).__name__,
                error=str(exc),
            )
            await session.rollback()
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail="Unable to send reset email. Please try again later.",
            ) from exc
        await session.commit()
        logger.info("password_reset_email_sent")
    return {"message": "If an active account exists for that email, a reset link has been sent."}


@router.post("/password/reset", status_code=status.HTTP_204_NO_CONTENT)
async def reset_password(
    body: PasswordResetCompleteRequest,
    session: AsyncSession = Depends(get_db_session),
) -> None:
    """Consume a valid reset token and replace the user's password hash."""
    reset_token = await get_password_reset_by_token(session, body.token)
    now = datetime.now(UTC)
    expires_at = reset_token.expires_at if reset_token else None
    if expires_at is not None and expires_at.tzinfo is None:
        expires_at = expires_at.replace(tzinfo=UTC)
    if reset_token is None or reset_token.used_at is not None or expires_at <= now:
        raise HTTPException(status_code=404, detail="This reset link is invalid or expired.")
    user_result = await session.execute(select(User).where(User.id == reset_token.user_id))
    user = user_result.scalars().first()
    if user is None or not user.is_active:
        raise HTTPException(status_code=404, detail="This reset link is invalid or expired.")
    reset_token.used_at = now
    user.password_hash = hash_password(body.password)
    await session.commit()
    logger.info("user_password_reset", user_id=str(user.id))


@router.post("/demo", response_model=AuthResponse)
async def demo_login(
    session: AsyncSession = Depends(get_db_session),
) -> AuthResponse:
    """One-click sandbox entry (public, no credentials, no friction).

    Finds or auto-creates the demo account and returns its JWT, so the
    frontend demo button never needs an email, a password, or a seeded
    row to exist beforehand. The demo account itself is fenced by the
    ``is_demo`` invite guard below.
    """
    user = await _get_or_create_demo_user(session)
    logger.info("demo_session_issued", email=user.email)
    token = create_user_access_token(str(user.id), user.email, user.tenant_id, user.role)
    return AuthResponse(
        access_token=token,
        expires_in_minutes=_expiry_minutes(),
        refresh_token=create_refresh_token(str(user.id), user.email, user.tenant_id),
        user=_to_user_response(user),
    )


@router.post("/refresh", response_model=AuthResponse)
async def refresh_token(
    body: RefreshRequest,
    session: AsyncSession = Depends(get_db_session),
) -> AuthResponse:
    """Rotate an expired access token using a valid refresh token.

    Validates the refresh token's signature + expiry and that its
    ``token_type`` claim is ``refresh``. On success mints a new access
    token and a new refresh token (rotation). Tokens are stateless in V1,
    so the previous refresh token remains valid until its own expiry; a
    Redis ``jti`` denylist can make rotation strictly single-use later.

    Args:
        body: ``refresh_token`` — the long-lived refresh JWT.
        session: Async DB session (used to confirm the user still exists
            and is active).

    Returns:
        New ``access_token`` + ``refresh_token`` + user profile.

    Raises:
        HTTPException: 401 when the refresh token is missing, expired,
            malformed, or the wrong type; 404 when the user no longer
            exists or is inactive.
    """
    from zellovest_shared.security.jwt import decode_token

    payload = decode_token(body.refresh_token)
    user_id = payload.user_id if payload is not None else None
    if payload is None or payload.token_type != "refresh" or not user_id:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or expired refresh token. Please sign in again.",
        )

    # Confirm the user still exists and is active (revocation without a
    # denylist: deactivated users can't refresh even with a valid token).
    user = await get_user_by_id(session, user_id)
    if user is None or not user.is_active:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Account not found or inactive. Please sign in again.",
        )

    new_access = create_user_access_token(
        str(user.id), user.email, user.tenant_id, user.role
    )
    new_refresh = create_refresh_token(str(user.id), user.email, user.tenant_id)
    logger.info("token_refreshed", user_id=str(user.id))
    return AuthResponse(
        access_token=new_access,
        expires_in_minutes=_expiry_minutes(),
        refresh_token=new_refresh,
        user=_to_user_response(user),
    )


@router.get("/me", response_model=UserResponse)
async def me(current_user: User = Depends(get_current_user)) -> UserResponse:
    """Return the profile for the presented Bearer token."""
    return _to_user_response(current_user)


@router.post("/invites", response_model=InviteResponse, status_code=status.HTTP_201_CREATED)
async def create_invite(
    body: InviteCreateRequest,
    current_user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_db_session),
) -> InviteResponse:
    """Invite a teammate: any authenticated member may invite (single role)."""
    if getattr(current_user, "is_demo", False):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Demo accounts cannot invite members.",
        )
    email = normalize_email(body.email)
    if not validate_email(email):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Invalid email address.",
        )
    if await get_user_by_email(session, email) is not None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="An account with this email already exists.",
        )
    now = datetime.now(UTC)
    pending = await session.execute(
        select(Invitation).where(
            Invitation.email == email,
            Invitation.accepted_at.is_(None),
            Invitation.expires_at > now,
        )
    )
    if pending.scalars().first() is not None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="A pending invite for this email already exists.",
        )
    raw_token = generate_invite_token()
    invitation = Invitation(
        email=email,
        token_hash=hash_invite_token(raw_token),
        invited_by_user_id=current_user.id,
        tenant_id=current_user.tenant_id,
        expires_at=now + timedelta(days=INVITE_TTL_DAYS),
    )
    session.add(invitation)
    await session.commit()
    logger.info("invite_created", email=email, invited_by=str(current_user.id))
    return InviteResponse(
        email=email,
        invite_token=raw_token,
        expires_at=invitation.expires_at.isoformat(),
    )


@router.get("/invites/validate", response_model=InviteValidateResponse)
async def validate_invite(
    token: str = Query(min_length=16, max_length=128),
    session: AsyncSession = Depends(get_db_session),
) -> InviteValidateResponse:
    """Check an invite link before showing the accept form (public)."""
    invitation = await get_invite_by_token(session, token)
    now = datetime.now(UTC)
    expires_at = invitation.expires_at if invitation else None
    if expires_at is not None and expires_at.tzinfo is None:
        expires_at = expires_at.replace(tzinfo=UTC)
    if invitation is None or invitation.accepted_at is not None or expires_at <= now:
        raise _invite_error()
    return InviteValidateResponse(email=invitation.email, expires_at=expires_at.isoformat())


@router.post("/invites/accept", response_model=AuthResponse, status_code=status.HTTP_201_CREATED)
async def accept_invite(
    body: InviteAcceptRequest,
    session: AsyncSession = Depends(get_db_session),
) -> AuthResponse:
    """Claim an invitation: creates the user, burns the token, logs in."""
    invitation = await get_invite_by_token(session, body.token)
    now = datetime.now(UTC)
    expires_at = invitation.expires_at if invitation else None
    if expires_at is not None and expires_at.tzinfo is None:
        expires_at = expires_at.replace(tzinfo=UTC)
    if invitation is None or invitation.accepted_at is not None or expires_at <= now:
        raise _invite_error()
    try:
        user = await create_user(
            session,
            email=invitation.email,
            password=body.password,
            name=body.name,
            tenant_id=invitation.tenant_id,
        )
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)
        ) from exc
    invitation.accepted_at = now
    await session.commit()
    await session.refresh(user)
    logger.info("invite_accepted", email=user.email)
    token = create_user_access_token(str(user.id), user.email, user.tenant_id, user.role)
    return AuthResponse(
        access_token=token,
        expires_in_minutes=_expiry_minutes(),
        refresh_token=create_refresh_token(str(user.id), user.email, user.tenant_id),
        user=_to_user_response(user),
    )
