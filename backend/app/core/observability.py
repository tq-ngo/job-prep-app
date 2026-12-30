"""
ASGI request observability middleware, background metrics flusher, and `/metrics` route.
"""
import asyncio
import hmac
import logging
import time
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.core.database import get_session
from app.core.logging_config import get_or_create_request_id, request_id_var
from app.core.metrics import (
    METRICS_FLUSH_INTERVAL_SECONDS,
    flush_metrics_async,
    record_http_request,
    render_prometheus_metrics,
)
from app.core.redis import get_state_redis

logger = logging.getLogger("app.access")
metrics_router = APIRouter()

_QUIET_ACCESS_PATHS = frozenset({"/health", "/readyz", "/metrics"})


class ObservabilityMiddleware:
    """
    Pure ASGI middleware (safe for StreamingResponse / SSE) that:
    - Propagates or generates `X-Request-ID` across request context & response headers.
    - Records per-route HTTP request counts & latency histograms.
    - Emits structured access logs enriched with `request_id` and `duration_ms`.
    """

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        incoming_req_id: Optional[str] = None
        for key, value in scope.get("headers") or ():
            if key.lower() == b"x-request-id":
                incoming_req_id = value.decode("latin-1", errors="ignore")
                break

        request_id = get_or_create_request_id(incoming_req_id)
        token = request_id_var.set(request_id)

        start = time.perf_counter()
        status_code = 500
        method = scope.get("method", "GET")
        raw_path = scope.get("path", "/")

        async def send_with_request_id(message):
            nonlocal status_code
            if message["type"] == "http.response.start":
                status_code = int(message.get("status", 500))
                headers = [
                    (k, v)
                    for k, v in (message.get("headers") or [])
                    if k.lower() != b"x-request-id"
                ]
                headers.append((b"x-request-id", request_id.encode("ascii")))
                message = {**message, "headers": headers}
            await send(message)

        try:
            await self.app(scope, receive, send_with_request_id)
        finally:
            duration = max(0.0, time.perf_counter() - start)
            route = scope.get("route")
            route_path = getattr(route, "path", None) or (
                raw_path if raw_path in _QUIET_ACCESS_PATHS else "unmatched"
            )
            if route_path != "/metrics":
                record_http_request(
                    method=method,
                    path=route_path,
                    status=status_code,
                    duration_seconds=duration,
                    include_duration=not route_path.startswith("/api/v1/stream/"),
                )

            log_fn = logger.debug if route_path in _QUIET_ACCESS_PATHS else logger.info
            log_fn(
                "%s %s -> %d (%.1fms)",
                method,
                raw_path,
                status_code,
                duration * 1000.0,
                extra={
                    "fields": {
                        "method": method,
                        "path": raw_path,
                        "route": route_path,
                        "status": status_code,
                        "duration_ms": round(duration * 1000.0, 2),
                    }
                },
            )
            request_id_var.reset(token)


async def metrics_flush_loop() -> None:
    """Periodically flush local HTTP/SSE metrics deltas to Redis."""
    try:
        while True:
            await asyncio.sleep(METRICS_FLUSH_INTERVAL_SECONDS)
            await flush_metrics_async(include_sse=True)
    except asyncio.CancelledError:
        await flush_metrics_async(include_sse=True)
        raise


def _verify_metrics_bearer(request: Request) -> None:
    expected = settings.METRICS_TOKEN.strip()
    if not expected:
        return
    auth = (request.headers.get("authorization") or "").strip()
    prefix = "Bearer "
    if not auth.startswith(prefix):
        raise HTTPException(status_code=401, detail="Metrics authentication required")
    provided = auth[len(prefix) :].strip()
    if not hmac.compare_digest(provided, expected):
        raise HTTPException(status_code=403, detail="Invalid metrics token")


@metrics_router.get("/metrics", include_in_schema=False)
async def prometheus_metrics(
    request: Request,
    session: AsyncSession = Depends(get_session),
    state_redis=Depends(get_state_redis),
):
    """Expose Prometheus 0.0.4 metrics for internal scraping."""
    if not settings.METRICS_ENABLED:
        raise HTTPException(status_code=404, detail="Not found")
    _verify_metrics_bearer(request)
    body = await render_prometheus_metrics(session=session, redis=state_redis)
    return Response(
        content=body,
        media_type="text/plain; version=0.0.4; charset=utf-8",
        headers={"Cache-Control": "no-store"},
    )
