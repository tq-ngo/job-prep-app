import asyncio
import contextlib
import logging
from contextlib import asynccontextmanager
from fastapi import Depends, FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from slowapi.errors import RateLimitExceeded
from slowapi.middleware import SlowAPIMiddleware
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.core.database import assert_schema_current, engine, get_session
from app.core.logging_config import configure_logging, init_sentry
from app.core.observability import ObservabilityMiddleware, metrics_flush_loop, metrics_router
from app.core.rate_limit import limiter
from app.ai.gemini_client import verify_model
from app.api.v1 import jobs, news, search, auth, tasks, sse, stats
from app.core import redis as core_redis
from app.core.redis import close_redis_pool

configure_logging()
init_sentry()

logger = logging.getLogger(__name__)


async def _json_rate_limit_handler(request: Request, exc: RateLimitExceeded) -> JSONResponse:
    return JSONResponse(
        status_code=429,
        content={"detail": f"Rate limit exceeded: {exc.detail}"},
    )


@asynccontextmanager
async def lifespan(app: FastAPI):
    """FastAPI lifespan: startup verification and graceful shutdown."""
    logger.info("Starting Job Prep Platform...")

    await assert_schema_current()
    await verify_model()

    logger.info("Startup complete")
    app.state.draining = False
    flush_task = asyncio.create_task(metrics_flush_loop(), name="metrics-flush-loop")

    try:
        yield
    finally:
        app.state.draining = True
        logger.info("Shutting down...")
        flush_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await flush_task
        await sse.close_sse_hubs()
        await close_redis_pool()
        await engine.dispose()
        logger.info("Shutdown complete")


def create_app() -> FastAPI:
    docs_enabled = not settings.is_production
    app = FastAPI(
        title="Job Prep Platform",
        version="1.0.0",
        docs_url="/docs" if docs_enabled else None,
        redoc_url="/redoc" if docs_enabled else None,
        openapi_url="/openapi.json" if docs_enabled else None,
        lifespan=lifespan,
    )

    app.state.limiter = limiter
    app.state.draining = False
    app.add_exception_handler(RateLimitExceeded, _json_rate_limit_handler)
    app.add_middleware(SlowAPIMiddleware)

    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.cors_origins,
        allow_credentials=True,
        allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
        allow_headers=[
            "Content-Type",
            "Authorization",
            "X-CSRF-Token",
            "Last-Event-ID",
            "Idempotency-Key",
            "X-Request-ID",
        ],
        expose_headers=["X-Request-ID", "Location", "ETag"],
    )
    app.add_middleware(ObservabilityMiddleware)

    app.include_router(metrics_router)

    app.include_router(auth.router, prefix="/api/v1/auth", tags=["Auth"])
    app.include_router(jobs.router, prefix="/api/v1/jobs", tags=["Jobs"])
    app.include_router(news.router, prefix="/api/v1/news", tags=["News"])
    app.include_router(search.router, prefix="/api/v1/search", tags=["Search"])
    app.include_router(sse.router, prefix="/api/v1/stream", tags=["SSE"])
    app.include_router(tasks.router, prefix="/api/v1/tasks", tags=["Tasks"])
    app.include_router(stats.router, prefix="/api/v1/stats", tags=["Stats"])

    @app.get("/health")
    async def health_check():
        """Liveness probe."""
        return {"status": "ok"}

    @app.get("/readyz")
    async def readiness_check(request: Request, session: AsyncSession = Depends(get_session)):
        """Readiness probe verifying non-draining state, Postgres, and Redis connectivity."""
        if getattr(request.app.state, "draining", False):
            return JSONResponse(status_code=503, content={"status": "draining"})
        try:
            await session.execute(text("SELECT 1"))
            redis = await core_redis.get_redis_pool()
            if not await redis.ping():
                raise RuntimeError("Redis ping returned false")
        except Exception as exc:
            logger.warning("Readiness check failed: %s", exc)
            return JSONResponse(status_code=503, content={"status": "unavailable"})
        return {"status": "ready"}

    return app


app = create_app()
