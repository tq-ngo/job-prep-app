"""
Thin Server-Sent Events HTTP adapter for live job-board and news updates.

Delegates Redis stream multiplexing, envelope encoding/decoding, replay, and
per-user stream-cap accounting to `app.core.events`.
"""
import asyncio
from contextlib import aclosing
import json
import logging
import uuid
from typing import Any, Callable, Optional, Tuple

from fastapi import APIRouter, Cookie, Depends, HTTPException, Query, Request
from fastapi.responses import StreamingResponse

from app.core.auth_cookies import ACCESS_COOKIE
from app.core.database import AsyncSessionLocal
from app.core.events import (
    KIND_ENRICHED,
    QUEUE_OVERFLOW,
    SSE_KEEPALIVE_SECONDS,
    StreamHub,
    acquire_stream_slot,
    close_stream_hubs,
    jobs_hub,
    news_hub,
    parse_stream_id,
    refresh_stream_slot,
    release_stream_slot,
    replay_stream_events,
    sanitize_last_event_id,
)
from app.core.metrics import sse_stream_closed, sse_stream_opened
from app.core.rate_limit import limiter
from app.core.redis import get_cache_redis, get_state_redis
from app.core.security import TokenError
from app.core.session_auth import SessionAuthError, verify_access_session

logger = logging.getLogger(__name__)
router = APIRouter()

AUTH_RECHECK_SECONDS = 60
MAX_SSE_SKILLS = 30

_SSE_HEADERS = {
    "X-Accel-Buffering": "no",
    "Cache-Control": "private, no-cache, no-store",
    "Connection": "keep-alive",
}


def get_sse_session_factory() -> Callable[[], Any]:
    """
    FastAPI dependency returning a lazy async session factory for SSE auth.

    Deliberately does NOT use `Depends(get_session)`: in FastAPI >=0.118, yield
    dependencies stay open until StreamingResponse completes, which would hold
    a Postgres connection open for the entire lifetime of every SSE stream.
    """
    return AsyncSessionLocal


async def close_sse_hubs() -> None:
    """Stop per-worker SSE stream reader tasks on shutdown."""
    await close_stream_hubs()


async def _check_session_active(
    raw_token: str,
    *,
    state_redis,
    cache_redis=None,
    session_factory: Callable[[], Any],
) -> None:
    try:
        await verify_access_session(
            raw_token,
            session_factory=session_factory,
            redis=state_redis,
            cache_redis=cache_redis,
        )
    except SessionAuthError as exc:
        raise TokenError(exc.reason)


def _matches_job_skills(job_data: dict, user_skills: set) -> bool:
    if not user_skills:
        return True
    if job_data.get("kind", KIND_ENRICHED) != KIND_ENRICHED:
        return False
    job_skills = {s.lower() for s in (job_data.get("skills") or [])}
    return bool(user_skills & job_skills)


def _format_sse_frame(message_id: str, event_name: str, payload: dict) -> str:
    return f"id: {message_id}\nevent: {event_name}\ndata: {json.dumps(payload)}\n\n"


async def _stream_from_hub(
    *,
    request: Request,
    hub: StreamHub,
    state_redis,
    cache_redis=None,
    session_factory: Callable[[], Any],
    event_name: str,
    raw_token: str,
    last_event_id: Optional[str],
    user_key: str,
    stream_id: str,
    filter_fn: Optional[Callable[[dict], bool]] = None,
):
    """Shared SSE generator backed by a per-worker `StreamHub`."""
    loop = asyncio.get_running_loop()
    last_auth_check = loop.time()
    last_heartbeat = 0.0
    last_emitted: Optional[Tuple[int, int]] = (
        parse_stream_id(last_event_id) if last_event_id else None
    )

    stream_metric_key = "jobs" if event_name == "job" else "news"
    sse_stream_opened(stream_metric_key)
    queue = await hub.subscribe()
    try:
        yield "retry: 3000\n\n"

        if last_event_id:
            try:
                replayed = await replay_stream_events(
                    state_redis, hub.stream_name, last_event_id
                )
            except Exception as exc:
                logger.warning("SSE replay failed on %s: %s", hub.stream_name, exc)
                return
            for message_id, payload in replayed:
                parsed_id = parse_stream_id(message_id)
                if last_emitted is not None and parsed_id <= last_emitted:
                    continue
                last_emitted = parsed_id
                if filter_fn is None or filter_fn(payload):
                    yield _format_sse_frame(message_id, event_name, payload)

        while True:
            if await request.is_disconnected():
                break

            now = loop.time()
            if now - last_heartbeat >= SSE_KEEPALIVE_SECONDS:
                await refresh_stream_slot(state_redis, user_key, stream_id)
                last_heartbeat = now

            if now - last_auth_check > AUTH_RECHECK_SECONDS:
                try:
                    await _check_session_active(
                        raw_token,
                        state_redis=state_redis,
                        cache_redis=cache_redis,
                        session_factory=session_factory,
                    )
                except TokenError:
                    logger.info("SSE closing (%s): token expired or revoked", event_name)
                    yield "event: auth-expired\ndata: {}\n\n"
                    break
                last_auth_check = now

            try:
                item = await asyncio.wait_for(queue.get(), timeout=SSE_KEEPALIVE_SECONDS)
            except asyncio.TimeoutError:
                yield ": ping\n\n"
                continue

            if item is QUEUE_OVERFLOW:
                logger.info(
                    "SSE consumer overflow on %s; closing for replay reconnect",
                    event_name,
                )
                break

            message_id, payload = item
            parsed_id = parse_stream_id(message_id)
            if last_emitted is not None and parsed_id <= last_emitted:
                continue
            last_emitted = parsed_id
            if filter_fn is None or filter_fn(payload):
                yield _format_sse_frame(message_id, event_name, payload)

    except asyncio.CancelledError:
        logger.info("SSE connection closed by client (%s)", event_name)
    finally:
        sse_stream_closed(stream_metric_key)
        await release_stream_slot(state_redis, user_key, stream_id)
        await hub.unsubscribe(queue)


async def job_event_generator(
    request: Request,
    user_skills: set,
    raw_token: str,
    last_event_id: Optional[str],
    user_key: str,
    stream_id: str,
    *,
    state_redis,
    cache_redis=None,
    session_factory: Callable[[], Any] = AsyncSessionLocal,
    hub: StreamHub = jobs_hub,
):
    """Yield job SSE frames from the per-worker hub, replaying after `last_event_id`."""
    async with aclosing(
        _stream_from_hub(
            request=request,
            hub=hub,
            state_redis=state_redis,
            cache_redis=cache_redis,
            session_factory=session_factory,
            event_name="job",
            raw_token=raw_token,
            last_event_id=last_event_id,
            user_key=user_key,
            stream_id=stream_id,
            filter_fn=(lambda d: _matches_job_skills(d, user_skills))
            if user_skills
            else None,
        )
    ) as stream:
        async for chunk in stream:
            yield chunk


async def news_event_generator(
    request: Request,
    raw_token: str,
    last_event_id: Optional[str],
    user_key: str,
    stream_id: str,
    *,
    state_redis,
    cache_redis=None,
    session_factory: Callable[[], Any] = AsyncSessionLocal,
    hub: StreamHub = news_hub,
):
    """Yield news SSE frames from the per-worker hub, replaying after `last_event_id`."""
    async with aclosing(
        _stream_from_hub(
            request=request,
            hub=hub,
            state_redis=state_redis,
            cache_redis=cache_redis,
            session_factory=session_factory,
            event_name="news",
            raw_token=raw_token,
            last_event_id=last_event_id,
            user_key=user_key,
            stream_id=stream_id,
        )
    ) as stream:
        async for chunk in stream:
            yield chunk


async def _verify_sse_caller(
    access_token: Optional[str],
    *,
    state_redis,
    cache_redis=None,
    session_factory: Callable[[], Any],
) -> Tuple[dict, str]:
    """Authenticate an SSE caller, verify active status, and register a stream slot."""
    try:
        verified = await verify_access_session(
            access_token,
            session_factory=session_factory,
            redis=state_redis,
            cache_redis=cache_redis,
        )
    except SessionAuthError as exc:
        raise HTTPException(status_code=401, detail=exc.detail)
    payload = verified.payload

    stream_id = uuid.uuid4().hex
    if not await acquire_stream_slot(state_redis, payload["sub"], stream_id):
        raise HTTPException(status_code=429, detail="Too many open live-update streams")
    return payload, stream_id


@router.get("/jobs/alerts")
@limiter.limit("30/minute")
async def stream_job_alerts(
    request: Request,
    skills: str = Query("", max_length=2000, description="Comma-separated skills to track"),
    last_event_id: Optional[str] = Query(
        None, max_length=64, description="Resume cursor from last received event ID"
    ),
    access_token: Optional[str] = Cookie(default=None, alias=ACCESS_COOKIE),
    state_redis=Depends(get_state_redis),
    cache_redis=Depends(get_cache_redis),
    session_factory: Callable[[], Any] = Depends(get_sse_session_factory),
):
    """Live job feed authenticated by the HttpOnly access-token cookie."""
    payload, stream_id = await _verify_sse_caller(
        access_token,
        state_redis=state_redis,
        cache_redis=cache_redis,
        session_factory=session_factory,
    )

    parsed_skills = set(
        [s.strip().lower() for s in skills.split(",") if s.strip()][:MAX_SSE_SKILLS]
    )
    effective_last_id = sanitize_last_event_id(
        request.headers.get("last-event-id") or last_event_id
    )

    return StreamingResponse(
        job_event_generator(
            request,
            parsed_skills,
            access_token,
            effective_last_id,
            payload["sub"],
            stream_id,
            state_redis=state_redis,
            cache_redis=cache_redis,
            session_factory=session_factory,
        ),
        media_type="text/event-stream",
        headers=_SSE_HEADERS,
    )


@router.get("/news")
@limiter.limit("30/minute")
async def stream_news_events(
    request: Request,
    last_event_id: Optional[str] = Query(
        None, max_length=64, description="Resume cursor from last received event ID"
    ),
    access_token: Optional[str] = Cookie(default=None, alias=ACCESS_COOKIE),
    state_redis=Depends(get_state_redis),
    cache_redis=Depends(get_cache_redis),
    session_factory: Callable[[], Any] = Depends(get_sse_session_factory),
):
    """Live daily news feed authenticated by the HttpOnly access-token cookie."""
    payload, stream_id = await _verify_sse_caller(
        access_token,
        state_redis=state_redis,
        cache_redis=cache_redis,
        session_factory=session_factory,
    )
    effective_last_id = sanitize_last_event_id(
        request.headers.get("last-event-id") or last_event_id
    )
    return StreamingResponse(
        news_event_generator(
            request,
            access_token,
            effective_last_id,
            payload["sub"],
            stream_id,
            state_redis=state_redis,
            cache_redis=cache_redis,
            session_factory=session_factory,
        ),
        media_type="text/event-stream",
        headers=_SSE_HEADERS,
    )
