"""Agentic Reasoning & Ask AI Service - FastAPI Application.

Handles:
- Ask AI Natural Language Engine
- Negotiation Copilot Agent
- RAG Orchestration Layer
- Tool Calling Sandbox Engine
"""

import re
import uuid
from contextlib import asynccontextmanager

import redis
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from zellovest_shared.demo import blocked_demo_agentic_request, demo_enabled
from zellovest_shared.logging_conf import configure_logging, get_logger

from zellovest_agentic.agent import ActionService, AskAIAgent, ProcurementInvestigationAgent
from zellovest_agentic.api.routers import ask_ai, investigations, negotiation, rag, tools
from zellovest_agentic.config import get_agentic_reasoning_settings
from zellovest_agentic.mcp import McpPool

configure_logging()
logger = get_logger(__name__)


def _wire_agent(app: FastAPI, settings) -> None:
    """Attach the MCP pool and agent services to app state."""
    pool = getattr(app.state, "mcp_pool", None)
    if pool is None or getattr(app.state, "settings", None) is not settings:
        pool = McpPool(settings)
        app.state.mcp_pool = pool
        app.state.ask_ai_agent = AskAIAgent(settings, pool)
        app.state.action_service = ActionService(settings, pool)
        app.state.investigation_agent = ProcurementInvestigationAgent(pool)


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Attach settings, MCP host pool, agent, and Redis client to app state."""
    settings = getattr(app.state, "settings", None) or get_agentic_reasoning_settings()
    app.state.settings = settings
    _wire_agent(app, settings)
    try:
        app.state.redis = redis.Redis.from_url(settings.redis_url, decode_responses=False)
    except Exception as exc:
        logger.warning("redis_connect_failed", error_class=type(exc).__name__)
        app.state.redis = None
    yield


def create_app(settings=None) -> FastAPI:
    """Build the FastAPI application for Agentic Reasoning Service."""
    app = FastAPI(
        title="Zellovest Agentic Reasoning & Ask AI Service",
        version="0.1.0",
        lifespan=lifespan,
        docs_url="/docs",
        redoc_url="/redoc",
    )
    app.state.settings = settings or get_agentic_reasoning_settings()
    _wire_agent(app, app.state.settings)

    @app.middleware("http")
    async def correlation_id_middleware(request: Request, call_next):
        """Attach a request ID and guard cloud jobs in the demo deployment."""
        requested_id = request.headers.get("X-Request-Id", "")
        request_id = (
            requested_id
            if re.fullmatch(r"[A-Za-z0-9._-]{1,128}", requested_id)
            else uuid.uuid4().hex
        )
        request.state.request_id = request_id
        if demo_enabled() and blocked_demo_agentic_request(request.url.path, request.method):
            logger.info("demo_cloud_job_blocked", path=request.url.path, method=request.method)
            return JSONResponse(
                status_code=403,
                content={
                    "detail": (
                        "This operation is unavailable in the demo. Sample results are provided."
                    )
                },
                headers={"X-Request-Id": request_id},
            )
        response = await call_next(request)
        response.headers["X-Request-Id"] = request_id
        return response

    @app.exception_handler(Exception)
    async def unhandled_handler(request: Request, exc: Exception) -> JSONResponse:
        logger.error("unhandled_error", path=request.url.path, error_class=type(exc).__name__)
        return JSONResponse(status_code=500, content={"detail": "internal server error"})

    prefix = app.state.settings.api_v1_prefix
    app.include_router(ask_ai.router, prefix=prefix, tags=["ask_ai"])
    app.include_router(investigations.router, prefix=prefix, tags=["investigations"])
    app.include_router(negotiation.router, prefix=prefix, tags=["negotiation"])
    app.include_router(rag.router, prefix=prefix, tags=["rag"])
    app.include_router(tools.router, prefix=prefix, tags=["tools"])

    @app.get("/healthz", tags=["ops"])
    def healthz() -> dict:
        return {"status": "ok", "service": "agentic-reasoning"}

    @app.get("/readyz", tags=["ops"])
    def readyz(request: Request) -> JSONResponse:
        client = getattr(request.app.state, "redis", None)
        if client is None:
            return JSONResponse(status_code=503, content={"ready": False, "redis": "unconfigured"})
        try:
            client.ping()
        except Exception:
            return JSONResponse(status_code=503, content={"ready": False, "redis": "unreachable"})
        pool = getattr(request.app.state, "mcp_pool", None)
        mcp_health = pool.health() if pool is not None else {"servers": {}}
        return JSONResponse(
            status_code=200,
            content={
                "ready": True,
                "service": "agentic-reasoning",
                "mcp": mcp_health,
            },
        )

    return app


try:
    app = create_app()
except Exception:
    logger.exception("agentic_reasoning_init_failed")
    raise
