"""Configuration shared by the isolated public demo services."""

import asyncio
import os
import secrets
import uuid

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from zellovest_shared.db.core import Tenant
from zellovest_shared.db.models import User
from zellovest_shared.logging_conf import get_logger
from zellovest_shared.security.passwords import hash_password

DEMO_DATABASE = "zellovest_demo"
DEMO_ROLE = "zellovest_demo"
DEMO_TENANT = "default-org"
DEMO_TENANT_NAME = "Linden Systems Demo"
logger = get_logger(__name__)


class DemoUnavailableError(RuntimeError):
    """The dedicated demo database is unavailable or incorrectly configured."""


def demo_enabled() -> bool:
    """Return whether this deployment explicitly enables the public demo."""
    return os.environ.get("ZELLOVEST_DEMO_MODE", "").strip().lower() == "true"


def demo_user_allowed(user: User) -> bool:
    """Reject old demo identities when the public demo is disabled."""
    return not getattr(user, "is_demo", False) or demo_enabled()


async def create_demo_visitor(session: AsyncSession) -> User:
    """Create a visitor identity only inside the seeded, dedicated demo DB."""
    if not demo_enabled():
        raise DemoUnavailableError("Demo mode is disabled")
    try:
        identity = await session.execute(text("SELECT current_database(), current_user"))
        database, role = identity.one()
        tenant = (
            (
                await session.execute(
                    select(Tenant).where(
                        Tenant.tenant_id == DEMO_TENANT, Tenant.name == DEMO_TENANT_NAME
                    )
                )
            )
            .scalars()
            .first()
        )
        if database != DEMO_DATABASE or role != DEMO_ROLE or tenant is None:
            raise ValueError("Demo database identity or seed marker did not match")
        user_id = uuid.uuid4()
        password_hash = await asyncio.to_thread(hash_password, secrets.token_urlsafe(32))
        user = User(
            id=user_id,
            tenant_id=DEMO_TENANT,
            email=f"visitor-{user_id.hex}@demo.invalid",
            name="Demo Explorer",
            password_hash=password_hash,
            role="procurement_member",
            is_active=True,
            is_demo=True,
        )
        session.add(user)
        await session.commit()
        await session.refresh(user)
        return user
    except Exception as exc:
        await session.rollback()
        logger.error("demo_session_creation_failed", error_class=type(exc).__name__)
        raise DemoUnavailableError("The demo is temporarily unavailable") from exc


def blocked_demo_ingestion_request(path: str, method: str) -> bool:
    """Prevent public visitors from connecting external services or uploading files."""
    path = path.rstrip("/")
    if path.startswith(("/api/v1/webhooks", "/api/v1/sync")):
        return True
    if path == "/okta/callback" or path == "/api/v1/okta/callback":
        return True
    if path.startswith("/api/v1/integrations"):
        return method != "GET" or not path.endswith("/status")
    if path.startswith("/api/v1/uploads"):
        return method not in {"GET", "HEAD"}
    if path.startswith("/api/v1/documents/") and method == "DELETE":
        return True
    if path.startswith(("/api/v1/auth/setup", "/api/v1/auth/password", "/api/v1/auth/invites")):
        return True
    if method == "POST" and path in {
        "/api/v1/maverick-spend/trigger",
        "/api/v1/maverick-spend/contract-products/reindex",
    }:
        return True
    return False


def blocked_demo_agentic_request(path: str, method: str) -> bool:
    """Block cloud-dependent background jobs and arbitrary evaluation in the demo."""
    return method == "POST" and path.rstrip("/") in {
        "/api/v1/negotiation/seed-contracts",
        "/api/v1/negotiation/seat-forecasts/refresh",
        "/api/v1/negotiation/synthetic-seat-forecasts",
        "/api/v1/rag/evaluate",
        "/api/v1/rag/upload",
    }
