"""
Live job events, published to a Redis Stream and served by api/v1/sse.py.

Two kinds, both under the SSE event name `job`:

    created   emitted by scraping/db_sync.py right after a posting is first
              inserted — seconds after the crawl sees it.
    enriched  emitted by tasks/job_tasks.py once Gemini has extracted skills.

Events used to be published only after enrichment, which is rate-limited to
~2 jobs/minute, so a 125-job crawl reached the "live" board over about an
hour. `created` restores the real-time path; `enriched` carries the skills
needed for skill-filtered alert streams.
"""
import asyncio
import json
import logging
import re
import time
from typing import Any, Callable, Mapping, Optional, Set, Tuple

from app.core.redis import create_sse_redis

logger = logging.getLogger(__name__)

JOBS_STREAM = "jobs:events"
# Bounded so the backlog can't grow without limit. ~10k events is far more
# than any client needs to catch up on after a reconnect.
JOBS_STREAM_MAXLEN = 10_000

KIND_CREATED = "created"
KIND_ENRICHED = "enriched"

NEWS_STREAM = "news:events"
NEWS_STREAM_MAXLEN = 500
NEWS_KIND_CREATED = "created"
NEWS_KIND_SUMMARIZED = "summarized"
NEWS_KIND_FAILED = "failed"
NEWS_KIND_PRUNED = "pruned"

SSE_KEEPALIVE_SECONDS = 25
MAX_STREAMS_PER_USER = 3
MAX_SUBSCRIBER_QUEUE = 512
STREAM_STALE_SECONDS = SSE_KEEPALIVE_SECONDS * 3
_STREAMS_PREFIX = "sse:streams:"

# Sentinel placed in a subscriber queue when a slow consumer overflows.
QUEUE_OVERFLOW = object()

_STREAM_ID_RE = re.compile(r"^\d{1,20}-\d{1,20}$")


def encode_event_envelope(payload: dict) -> dict[str, str]:
    """Encode an event payload into the Redis Stream field envelope."""
    return {"data": json.dumps(payload)}


def decode_event_envelope(fields: Mapping[str, Any]) -> dict:
    """Decode a Redis Stream field envelope back into an event payload dict."""
    try:
        raw = fields["data"]
    except (KeyError, TypeError) as exc:
        raise ValueError("Missing 'data' field in event envelope") from exc
    try:
        data = json.loads(raw)
    except (ValueError, TypeError) as exc:
        raise ValueError("Invalid JSON in event envelope") from exc
    if not isinstance(data, dict):
        raise ValueError("Event envelope payload must be a JSON object")
    return data


def sanitize_last_event_id(raw: Optional[str]) -> Optional[str]:
    """Return a usable Redis Stream cursor, or None to start from new events."""
    return raw if raw and _STREAM_ID_RE.match(raw) else None


def parse_stream_id(stream_id: str) -> Tuple[int, int]:
    """Parse a Redis Stream ID (`<ms>-<seq>`) into a comparable integer tuple."""
    ms_str, seq_str = stream_id.split("-", 1)
    return int(ms_str), int(seq_str)


async def publish_event(redis, stream_name: str, payload: dict, *, maxlen: int) -> str:
    """Append an encoded event payload to a Redis Stream and return its ID."""
    return await redis.xadd(
        stream_name,
        encode_event_envelope(payload),
        maxlen=maxlen,
        approximate=True,
    )


async def publish_job_event(redis, payload: dict) -> str:
    """Append an event to the jobs stream. Returns its id."""
    return await publish_event(redis, JOBS_STREAM, payload, maxlen=JOBS_STREAM_MAXLEN)


async def publish_news_event(redis, payload: dict) -> str:
    """Append a news lifecycle event to the news Redis stream."""
    return await publish_event(redis, NEWS_STREAM, payload, maxlen=NEWS_STREAM_MAXLEN)


async def replay_stream_events(
    redis,
    stream_name: str,
    last_event_id: str,
    *,
    count: int = 200,
) -> list[Tuple[str, dict]]:
    """Fetch missed events after `last_event_id` via a non-blocking XREAD."""
    entries = await redis.xread({stream_name: last_event_id}, count=count)
    replayed: list[Tuple[str, dict]] = []
    if not entries:
        return replayed
    for _stream, messages in entries:
        for message_id, fields in messages:
            try:
                replayed.append((message_id, decode_event_envelope(fields)))
            except ValueError:
                logger.warning(
                    "Skipping malformed replayed SSE entry %s on %s",
                    message_id,
                    stream_name,
                )
    return replayed


async def acquire_stream_slot(
    redis,
    user_key: str,
    stream_id: str,
    *,
    max_streams: int = MAX_STREAMS_PER_USER,
    stale_seconds: int = STREAM_STALE_SECONDS,
    now: Optional[float] = None,
) -> bool:
    """Count this stream against the user's concurrent cap; return False if over it."""
    key = _STREAMS_PREFIX + user_key
    ts = time.time() if now is None else now
    async with redis.pipeline(transaction=True) as pipe:
        pipe.zadd(key, {stream_id: ts})
        pipe.zremrangebyscore(key, "-inf", ts - stale_seconds)
        pipe.zcard(key)
        pipe.expire(key, stale_seconds)
        _, _, count, _ = await pipe.execute()
    if count > max_streams:
        await redis.zrem(key, stream_id)
        return False
    return True


async def refresh_stream_slot(
    redis,
    user_key: str,
    stream_id: str,
    *,
    stale_seconds: int = STREAM_STALE_SECONDS,
    now: Optional[float] = None,
) -> None:
    """Refresh an active stream's heartbeat timestamp and prune stale entries."""
    key = _STREAMS_PREFIX + user_key
    ts = time.time() if now is None else now
    async with redis.pipeline(transaction=False) as pipe:
        pipe.zadd(key, {stream_id: ts})
        pipe.zremrangebyscore(key, "-inf", ts - stale_seconds)
        pipe.expire(key, stale_seconds)
        await pipe.execute()


async def release_stream_slot(redis, user_key: str, stream_id: str) -> None:
    """Best-effort release of a user's stream slot on disconnect."""
    try:
        await redis.zrem(_STREAMS_PREFIX + user_key, stream_id)
    except Exception:
        pass


class StreamHub:
    """Single-reader Redis Stream broadcaster for one API worker process."""

    def __init__(
        self,
        stream_name: str,
        *,
        redis_factory: Optional[Callable[[], Any]] = None,
        block_timeout_seconds: int = SSE_KEEPALIVE_SECONDS,
        max_subscriber_queue: int = MAX_SUBSCRIBER_QUEUE,
    ):
        self.stream_name = stream_name
        self._redis_factory = redis_factory
        self._block_timeout_seconds = block_timeout_seconds
        self._max_subscriber_queue = max_subscriber_queue
        self._subscribers: Set[asyncio.Queue] = set()
        self._lock: Optional[asyncio.Lock] = None
        self._lock_loop: Optional[asyncio.AbstractEventLoop] = None
        self._reader_task: Optional[asyncio.Task] = None
        self._cursor: str = "$"

    @property
    def is_running(self) -> bool:
        """Whether the background Redis Stream reader task is currently active."""
        return self._reader_task is not None and not self._reader_task.done()

    def _get_lock(self) -> asyncio.Lock:
        loop = asyncio.get_running_loop()
        if self._lock is None or self._lock_loop is not loop:
            self._lock = asyncio.Lock()
            self._lock_loop = loop
        return self._lock

    def _make_redis(self):
        if self._redis_factory is not None:
            return self._redis_factory()
        return create_sse_redis(self._block_timeout_seconds)

    async def subscribe(self) -> asyncio.Queue:
        queue: asyncio.Queue = asyncio.Queue(maxsize=self._max_subscriber_queue)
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
                    q.put_nowait(QUEUE_OVERFLOW)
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
                        block=self._block_timeout_seconds * 1000,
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
                            data = decode_event_envelope(fields)
                        except ValueError:
                            logger.warning(
                                "Skipping malformed SSE entry %s on %s",
                                message_id,
                                self.stream_name,
                            )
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


jobs_hub = StreamHub(JOBS_STREAM)
news_hub = StreamHub(NEWS_STREAM)


async def close_stream_hubs() -> None:
    """Stop per-worker stream reader tasks on shutdown."""
    await asyncio.gather(jobs_hub.close(), news_hub.close(), return_exceptions=True)


def news_event_payload(article, kind: str) -> dict:
    """Serialize a NewsArticle row into an SSE event payload."""
    return {
        "kind": kind,
        "id": str(article.id),
        "title": article.title,
        "url": article.url,
        "source_domain": article.source_domain,
        "published_at": article.published_at.isoformat() if getattr(article, "published_at", None) else None,
        "scraped_at": article.scraped_at.isoformat() if getattr(article, "scraped_at", None) else None,
        "summary": article.summary,
        "categories": list(article.categories or []) if article.categories is not None else None,
        "tags": list(article.tags or []) if article.tags is not None else None,
        "enriched_at": article.enriched_at.isoformat() if getattr(article, "enriched_at", None) else None,
        "summary_status": getattr(article, "summary_status", "raw"),
    }


def job_event_payload(job, kind: str, skills=None) -> dict:
    """Serialize a Job row (or a row-like object) into an event payload."""
    return {
        "kind": kind,
        "id": str(job.id),
        "title": job.title,
        "company": job.company,
        "company_domain": getattr(job, "company_domain", None),
        "location": job.location,
        "skills": list(skills or (job.skills if hasattr(job, "skills") and job.skills else [])),
        "apply_url": job.apply_url,
        "source": job.source,
        "is_remote": job.is_remote,
        "sponsorship_status": getattr(job, "sponsorship_status", None),
        "sponsorship_label": getattr(job, "sponsorship_label", None),
        "category": getattr(job, "category", None),
        "posted_at": job.posted_at.isoformat() if getattr(job, "posted_at", None) else None,
        "salary_min": getattr(job, "salary_min", None),
        "salary_max": getattr(job, "salary_max", None),
        "salary_currency": getattr(job, "salary_currency", None),
        "salary_period": getattr(job, "salary_period", None),
        "seniority_level": getattr(job, "seniority_level", None),
        "employment_type": getattr(job, "employment_type", None),
        "enriched_at": job.enriched_at.isoformat() if getattr(job, "enriched_at", None) else None,
    }
