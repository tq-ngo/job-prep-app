"""
Server-Sent Events hub for live job-board and news updates.

Each API worker maintains at most ONE Redis XREAD reader task per stream
(`_jobs_hub`, `_news_hub`) and fans out parsed events over bounded per-client
`asyncio.Queue`s. `Last-Event-ID` reconnect replays use a non-blocking XREAD
on the shared Redis pool after subscribing so zero events are dropped across
the replay/live handoff.
"""
import asyncio
from contextlib import aclosing
import json
import logging
import re
import time
import uuid
from typing import Any, Callable, Optional, Set, Tuple

from fastapi import APIRouter, Cookie, HTTPException, Query, Request
from fastapi.responses import StreamingResponse
from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import select

from app.core.auth_cookies import ACCESS_COOKIE
from app.core.database import AsyncSessionLocal
from app.core.events import JOBS_STREAM, KIND_ENRICHED, NEWS_STREAM, publish_job_event  # noqa: F401
from app.core.metrics import sse_stream_closed, sse_stream_opened
from app.core.rate_limit import limiter
from app.core.redis import create_sse_redis, get_redis_pool
from app.core.security import TOKEN_TYPE_ACCESS, TokenError, decode_token
from app.core.user_cache import (
    check_revocation_and_get_profile,
    invalidate_user_profile,
    set_cached_user_profile,
)
from app.models.users import User

logger = logging.getLogger(__name__)
router = APIRouter()

SSE_KEEPALIVE_SECONDS = 25
AUTH_RECHECK_SECONDS = 60

MAX_STREAMS_PER_USER = 3
MAX_SSE_SKILLS = 30
MAX_SUBSCRIBER_QUEUE = 512
_STREAM_STALE_SECONDS = SSE_KEEPALIVE_SECONDS * 3
_STREAMS_PREFIX = "sse:streams:"

_STREAM_ID_RE = re.compile(r"^\d{1,20}-\d{1,20}$")

# Short-lived session factory used for initial cache-miss checks AND periodic
# re-checks so no Postgres connection is ever held open across StreamingResponse.
_session_factory = AsyncSessionLocal

# Sentinel placed in a subscriber queue when a slow consumer overflows.
_QUEUE_OVERFLOW = object()


def _parse_stream_id(stream_id: str) -> Tuple[int, int]:
    ms_str, seq_str = stream_id.split("-", 1)
    return int(ms_str), int(seq_str)


class _StreamHub:
    """Single-reader Redis Stream broadcaster for one API worker process."""

    def __init__(self, stream_name: str, redis_factory: Optional[Callable[[], Any]] = None):
        self.stream_name = stream_name
        self._redis_factory = redis_factory
        self._subscribers: Set[asyncio.Queue] = set()
        self._lock: Optional[asyncio.Lock] = None
        self._lock_loop: Optional[asyncio.AbstractEventLoop] = None
        self._reader_task: Optional[asyncio.Task] = None
        self._cursor: str = "$"

    def _get_lock(self) -> asyncio.Lock:
        loop = asyncio.get_running_loop()
        if self._lock is None or self._lock_loop is not loop:
            self._lock = asyncio.Lock()
            self._lock_loop = loop
        return self._lock

    def _make_redis(self):
        if self._redis_factory is not None:
            return self._redis_factory()
        return create_sse_redis(SSE_KEEPALIVE_SECONDS)

    async def subscribe(self) -> asyncio.Queue:
        queue: asyncio.Queue = asyncio.Queue(maxsize=MAX_SUBSCRIBER_QUEUE)
        async with self._get_lock():
            self._subscribers.add(queue)
            if self._reader_task is None or self._reader_task.done():
                self._cursor = "$"
                self._reader_task = asyncio.create_task(
                    self._reader_loop(), name=f"sse-hub:{self.stream_name}"
                )
        return queue

    async def unsubscribe(self, queue: asyncio.Queue) -> None:
        task_to_stop: Optional[asyncio.Task] = None
        async with self._get_lock():
            self._subscribers.discard(queue)
            if not self._subscribers and self._reader_task is not None:
                task_to_stop = self._reader_task
                self._reader_task = None
        if task_to_stop is not None:
            task_to_stop.cancel()
            try:
                await task_to_stop
            except (asyncio.CancelledError, Exception):
                pass

    async def close(self) -> None:
        task_to_stop: Optional[asyncio.Task] = None
        async with self._get_lock():
            self._subscribers.clear()
            if self._reader_task is not None:
                task_to_stop = self._reader_task
                self._reader_task = None
        if task_to_stop is not None:
            task_to_stop.cancel()
            try:
                await task_to_stop
            except (asyncio.CancelledError, Exception):
                pass

    def _fan_out(self, message_id: str, payload: dict) -> None:
        item = (message_id, payload)
        for q in list(self._subscribers):
            if q.full():
                # Drain and signal slow consumer to reconnect with Last-Event-ID.
                while not q.empty():
                    try:
                        q.get_nowait()
                    except asyncio.QueueEmpty:
                        break
                try:
                    q.put_nowait(_QUEUE_OVERFLOW)
                except asyncio.QueueFull:
                    pass
                continue
            try:
                q.put_nowait(item)
            except asyncio.QueueFull:
                pass

    async def _reader_loop(self) -> None:
        redis = None
        backoff = 0.5
        try:
            while self._subscribers:
                if redis is None:
                    redis = self._make_redis()
                try:
                    entries = await redis.xread(
                        {self.stream_name: self._cursor},
                        count=50,
                        block=SSE_KEEPALIVE_SECONDS * 1000,
                    )
                    backoff = 0.5
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    logger.warning("SSE hub read failed on %s: %s", self.stream_name, exc)
                    if redis is not None:
                        try:
                            await redis.aclose(close_connection_pool=True)
                        except Exception:
                            pass
                        redis = None
                    await asyncio.sleep(backoff)
                    backoff = min(backoff * 2, 5.0)
                    continue

                if not entries:
                    continue

                for _stream, messages in entries:
                    for message_id, fields in messages:
                        self._cursor = message_id
                        try:
                            data = json.loads(fields["data"])
                        except (ValueError, KeyError):
                            logger.warning("Skipping malformed SSE entry %s on %s", message_id, self.stream_name)
                            continue
                        self._fan_out(message_id, data)
        except asyncio.CancelledError:
            pass
        finally:
            if redis is not None:
                try:
                    await redis.aclose(close_connection_pool=True)
                except Exception:
                    pass


_jobs_hub = _StreamHub(JOBS_STREAM)
_news_hub = _StreamHub(NEWS_STREAM)


async def close_sse_hubs() -> None:
    """Stop per-worker SSE stream reader tasks on shutdown."""
    await asyncio.gather(_jobs_hub.close(), _news_hub.close(), return_exceptions=True)


def _authorize(raw_token: Optional[str]) -> dict:
    if not raw_token:
        raise HTTPException(status_code=401, detail="Authentication required")
    try:
        return decode_token(raw_token, TOKEN_TYPE_ACCESS)
    except TokenError:
        raise HTTPException(status_code=401, detail="Invalid or expired token")


async def _is_active_user(
    session: AsyncSession, email: str, expected_version: Optional[int] = None
) -> bool:
    user = (
        await session.execute(select(User).where(User.email == email))
    ).scalar_one_or_none()
    if user is None or not user.is_active:
        await invalidate_user_profile(email)
        return False
    if expected_version is not None and user.token_version != expected_version:
        await invalidate_user_profile(email)
        return False
    await set_cached_user_profile(user)
    return True


async def _register_stream(redis, user_key: str, stream_id: str) -> bool:
    """Count this stream against the user's cap; False if over it."""
    key = _STREAMS_PREFIX + user_key
    now = time.time()
    async with redis.pipeline(transaction=True) as pipe:
        pipe.zadd(key, {stream_id: now})
        pipe.zremrangebyscore(key, "-inf", now - _STREAM_STALE_SECONDS)
        pipe.zcard(key)
        pipe.expire(key, _STREAM_STALE_SECONDS)
        _, _, count, _ = await pipe.execute()
    if count > MAX_STREAMS_PER_USER:
        await redis.zrem(key, stream_id)
        return False
    return True


def sanitize_last_event_id(raw: Optional[str]) -> Optional[str]:
    """Return a usable stream cursor, or None to start from new events."""
    return raw if raw and _STREAM_ID_RE.match(raw) else None


async def _replay_since(stream_name: str, last_event_id: str) -> list[Tuple[str, dict]]:
    """Fetch missed events after `last_event_id` via a non-blocking XREAD on the shared pool."""
    redis = await get_redis_pool()
    entries = await redis.xread({stream_name: last_event_id}, count=200)
    replayed: list[Tuple[str, dict]] = []
    if not entries:
        return replayed
    for _stream, messages in entries:
        for message_id, fields in messages:
            try:
                replayed.append((message_id, json.loads(fields["data"])))
            except (ValueError, KeyError):
                logger.warning("Skipping malformed replayed SSE entry %s on %s", message_id, stream_name)
    return replayed


async def _refresh_heartbeat(streams_key: str, stream_id: str) -> None:
    redis = await get_redis_pool()
    now = time.time()
    async with redis.pipeline(transaction=False) as pipe:
        pipe.zadd(streams_key, {stream_id: now})
        pipe.zremrangebyscore(streams_key, "-inf", now - _STREAM_STALE_SECONDS)
        pipe.expire(streams_key, _STREAM_STALE_SECONDS)
        await pipe.execute()


async def _cleanup_stream_slot(streams_key: str, stream_id: str) -> None:
    try:
        redis = await get_redis_pool()
        await redis.zrem(streams_key, stream_id)
    except Exception:
        pass


async def _check_session_active(raw_token: str) -> None:
    payload = decode_token(raw_token, TOKEN_TYPE_ACCESS)
    token_ver = payload.get("ver")
    is_revoked, cached_profile = await check_revocation_and_get_profile(payload)
    if is_revoked:
        raise TokenError("revoked")
    if cached_profile is not None:
        if not cached_profile.is_active:
            raise TokenError("user disabled")
        if token_ver is not None and cached_profile.token_version != token_ver:
            raise TokenError("token version mismatch")
        return
    async with _session_factory() as session:
        if not await _is_active_user(session, payload["sub"], token_ver):
            raise TokenError("user disabled")


def _matches_job_skills(job_data: dict, user_skills: set) -> bool:
    if not user_skills:
        return True
    if job_data.get("kind", KIND_ENRICHED) != KIND_ENRICHED:
        return False
    job_skills = {s.lower() for s in (job_data.get("skills") or [])}
    return bool(user_skills & job_skills)


async def _stream_from_hub(
    *,
    request: Request,
    hub: _StreamHub,
    event_name: str,
    raw_token: str,
    last_event_id: Optional[str],
    user_key: str,
    stream_id: str,
    filter_fn: Optional[Callable[[dict], bool]] = None,
):
    """Shared SSE generator backed by a per-worker `_StreamHub`."""
    streams_key = _STREAMS_PREFIX + user_key
    loop = asyncio.get_running_loop()
    last_auth_check = loop.time()
    last_heartbeat = 0.0
    last_emitted: Optional[Tuple[int, int]] = (
        _parse_stream_id(last_event_id) if last_event_id else None
    )

    stream_metric_key = "jobs" if event_name == "job" else "news"
    sse_stream_opened(stream_metric_key)
    queue = await hub.subscribe()
    try:
        yield "retry: 3000\n\n"

        if last_event_id:
            try:
                replayed = await _replay_since(hub.stream_name, last_event_id)
            except Exception as exc:
                logger.warning("SSE replay failed on %s: %s", hub.stream_name, exc)
                return
            for message_id, payload in replayed:
                parsed_id = _parse_stream_id(message_id)
                if last_emitted is not None and parsed_id <= last_emitted:
                    continue
                last_emitted = parsed_id
                if filter_fn is None or filter_fn(payload):
                    yield f"id: {message_id}\nevent: {event_name}\ndata: {json.dumps(payload)}\n\n"

        while True:
            if await request.is_disconnected():
                break

            now = loop.time()
            if now - last_heartbeat >= SSE_KEEPALIVE_SECONDS:
                await _refresh_heartbeat(streams_key, stream_id)
                last_heartbeat = now

            if now - last_auth_check > AUTH_RECHECK_SECONDS:
                try:
                    await _check_session_active(raw_token)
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

            if item is _QUEUE_OVERFLOW:
                logger.info("SSE consumer overflow on %s; closing for replay reconnect", event_name)
                break

            message_id, payload = item
            parsed_id = _parse_stream_id(message_id)
            if last_emitted is not None and parsed_id <= last_emitted:
                continue
            last_emitted = parsed_id
            if filter_fn is None or filter_fn(payload):
                yield f"id: {message_id}\nevent: {event_name}\ndata: {json.dumps(payload)}\n\n"

    except asyncio.CancelledError:
        logger.info("SSE connection closed by client (%s)", event_name)
    finally:
        sse_stream_closed(stream_metric_key)
        await _cleanup_stream_slot(streams_key, stream_id)
        await hub.unsubscribe(queue)


async def job_event_generator(
    request: Request,
    user_skills: set,
    raw_token: str,
    last_event_id: Optional[str],
    user_key: str,
    stream_id: str,
):
    """Yield job SSE frames from the per-worker hub, replaying after `last_event_id`."""
    async with aclosing(
        _stream_from_hub(
            request=request,
            hub=_jobs_hub,
            event_name="job",
            raw_token=raw_token,
            last_event_id=last_event_id,
            user_key=user_key,
            stream_id=stream_id,
            filter_fn=(lambda d: _matches_job_skills(d, user_skills)) if user_skills else None,
        )
    ) as stream:
        async for chunk in stream:
            yield chunk


async def _verify_sse_caller(access_token: Optional[str]) -> Tuple[dict, str]:
    """Authenticate an SSE caller, verify active status, and register a stream slot."""
    payload = _authorize(access_token)
    token_ver = payload.get("ver")
    is_revoked, cached_profile = await check_revocation_and_get_profile(payload)
    if is_revoked:
        raise HTTPException(status_code=401, detail="Token revoked")
    if cached_profile is not None:
        if not cached_profile.is_active:
            raise HTTPException(status_code=401, detail="Account unavailable")
        if token_ver is not None and cached_profile.token_version != token_ver:
            raise HTTPException(status_code=401, detail="Token revoked")
    else:
        async with _session_factory() as session:
            if not await _is_active_user(session, payload["sub"], token_ver):
                raise HTTPException(status_code=401, detail="Account unavailable")

    stream_id = uuid.uuid4().hex
    if not await _register_stream(await get_redis_pool(), payload["sub"], stream_id):
        raise HTTPException(status_code=429, detail="Too many open live-update streams")
    return payload, stream_id


async def news_event_generator(
    request: Request,
    raw_token: str,
    last_event_id: Optional[str],
    user_key: str,
    stream_id: str,
):
    """Yield news SSE frames from the per-worker hub, replaying after `last_event_id`."""
    async with aclosing(
        _stream_from_hub(
            request=request,
            hub=_news_hub,
            event_name="news",
            raw_token=raw_token,
            last_event_id=last_event_id,
            user_key=user_key,
            stream_id=stream_id,
        )
    ) as stream:
        async for chunk in stream:
            yield chunk


@router.get("/jobs/alerts")
@limiter.limit("30/minute")
async def stream_job_alerts(
    request: Request,
    skills: str = Query("", max_length=2000, description="Comma-separated skills to track"),
    last_event_id: Optional[str] = Query(
        None, max_length=64, description="Resume cursor from last received event ID"
    ),
    access_token: Optional[str] = Cookie(default=None, alias=ACCESS_COOKIE),
):
    """
    Live job feed authenticated by the HttpOnly access-token cookie.

    NOTE: Deliberately does NOT inject `Depends(get_session)`: in FastAPI
    >=0.118, yield dependencies stay open until StreamingResponse completes,
    which held a Postgres connection open for the entire lifetime of every
    SSE stream on a profile cache miss.
    """
    payload, stream_id = await _verify_sse_caller(access_token)

    parsed_skills = set(
        [s.strip().lower() for s in skills.split(",") if s.strip()][:MAX_SSE_SKILLS]
    )
    effective_last_id = sanitize_last_event_id(
        request.headers.get("last-event-id") or last_event_id
    )

    return StreamingResponse(
        job_event_generator(
            request, parsed_skills, access_token, effective_last_id, payload["sub"], stream_id
        ),
        media_type="text/event-stream",
        headers={
            "X-Accel-Buffering": "no",
            "Cache-Control": "private, no-cache, no-store",
            "Connection": "keep-alive",
        },
    )


@router.get("/news")
@limiter.limit("30/minute")
async def stream_news_events(
    request: Request,
    last_event_id: Optional[str] = Query(
        None, max_length=64, description="Resume cursor from last received event ID"
    ),
    access_token: Optional[str] = Cookie(default=None, alias=ACCESS_COOKIE),
):
    """Live daily news feed authenticated by the HttpOnly access-token cookie."""
    payload, stream_id = await _verify_sse_caller(access_token)
    effective_last_id = sanitize_last_event_id(
        request.headers.get("last-event-id") or last_event_id
    )
    return StreamingResponse(
        news_event_generator(request, access_token, effective_last_id, payload["sub"], stream_id),
        media_type="text/event-stream",
        headers={
            "X-Accel-Buffering": "no",
            "Cache-Control": "private, no-cache, no-store",
            "Connection": "keep-alive",
        },
    )
