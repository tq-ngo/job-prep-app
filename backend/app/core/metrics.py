"""
Lightweight Prometheus 0.0.4 metrics registry with Redis multi-worker aggregation.

Supports multi-worker Uvicorn (WEB_CONCURRENCY > 1) and separate Celery worker
containers without extra third-party dependencies or filesystem multiprocess locks:
- FastAPI HTTP request counters & latency histograms buffer in memory (~1 us per
  request) and flush periodically (plus on `/metrics` scrape) to Redis hashes.
- Celery worker events (task lifecycle, Gemini 429s/throttles, circuit-breaker
  opens) flush at task completion via `flush_metrics_sync()`.
- If Redis is unreachable, `/metrics` degrades gracefully to process-local counts.
"""
import json
import logging
import os
import socket
import threading
import time
from typing import Any, Dict, Iterable, Optional, Tuple

import redis as sync_redis
import redis.asyncio as aioredis
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.core import redis as core_redis

logger = logging.getLogger(__name__)

HISTOGRAM_BUCKETS: Tuple[float, ...] = (
    0.005,
    0.01,
    0.025,
    0.05,
    0.1,
    0.25,
    0.5,
    1.0,
    2.5,
    5.0,
    10.0,
)

_HTTP_COUNTERS_KEY = "metrics:http:counters"
_HTTP_HIST_BUCKETS_KEY = "metrics:http:hist_buckets"
_HTTP_HIST_SUM_KEY = "metrics:http:hist_sum"
_HTTP_HIST_COUNT_KEY = "metrics:http:hist_count"
_EVENT_COUNTERS_KEY = "metrics:events:counters"
_SSE_WORKERS_KEY = "metrics:sse:workers"
_OPEN_DOMAINS_SET_KEY = "cb:v1:open_domains"
_DLQ_LIST_KEY = "celery:dlq"
_CELERY_QUEUES = ("default", "scraping", "ai")

_SSE_STALE_SECONDS = 90.0
_METRICS_FLUSH_INTERVAL_SECONDS = 5.0
_WORKER_INSTANCE_ID = f"{socket.gethostname()}:{os.getpid()}"

_lock = threading.Lock()
_pending_http_counters: Dict[str, int] = {}
_pending_http_hist_buckets: Dict[str, int] = {}
_pending_http_hist_sums: Dict[str, float] = {}
_pending_http_hist_counts: Dict[str, int] = {}
_pending_event_counters: Dict[str, int] = {}

_local_http_counters: Dict[str, int] = {}
_local_http_hist_buckets: Dict[str, int] = {}
_local_http_hist_sums: Dict[str, float] = {}
_local_http_hist_counts: Dict[str, int] = {}
_local_event_counters: Dict[str, int] = {}

_sse_local_counts: Dict[str, int] = {"jobs": 0, "news": 0}


def reset_metrics_state() -> None:
    """Clear all in-memory pending and fallback metric buffers (used in tests)."""
    with _lock:
        _pending_http_counters.clear()
        _pending_http_hist_buckets.clear()
        _pending_http_hist_sums.clear()
        _pending_http_hist_counts.clear()
        _pending_event_counters.clear()
        _local_http_counters.clear()
        _local_http_hist_buckets.clear()
        _local_http_hist_sums.clear()
        _local_http_hist_counts.clear()
        _local_event_counters.clear()
        _sse_local_counts["jobs"] = 0
        _sse_local_counts["news"] = 0


def _enc(parts: Iterable[Any]) -> str:
    return json.dumps([str(p) for p in parts], separators=(",", ":"))


def _inc_pair(
    pending: Dict[str, int], local: Dict[str, int], key: str, delta: int = 1
) -> None:
    pending[key] = pending.get(key, 0) + delta
    local[key] = local.get(key, 0) + delta


def record_http_request(
    *,
    method: str,
    path: str,
    status: int,
    duration_seconds: float,
    include_duration: bool = True,
) -> None:
    """Record an HTTP request completion in thread-safe local buffers."""
    m = method.upper()
    c_key = _enc((m, path, status))
    with _lock:
        _inc_pair(_pending_http_counters, _local_http_counters, c_key, 1)
        if include_duration:
            base_key = _enc((m, path))
            _pending_http_hist_sums[base_key] = (
                _pending_http_hist_sums.get(base_key, 0.0) + duration_seconds
            )
            _local_http_hist_sums[base_key] = (
                _local_http_hist_sums.get(base_key, 0.0) + duration_seconds
            )
            _inc_pair(_pending_http_hist_counts, _local_http_hist_counts, base_key, 1)
            for bound in HISTOGRAM_BUCKETS:
                if duration_seconds <= bound:
                    b_key = _enc((m, path, bound))
                    _inc_pair(_pending_http_hist_buckets, _local_http_hist_buckets, b_key, 1)
            inf_key = _enc((m, path, "+Inf"))
            _inc_pair(_pending_http_hist_buckets, _local_http_hist_buckets, inf_key, 1)


def record_gemini_rate_limit(kind: str) -> None:
    """Record a Gemini upstream rate limit or transient quota event."""
    key = _enc(("gemini_rate_limit", kind))
    with _lock:
        _inc_pair(_pending_event_counters, _local_event_counters, key, 1)


def record_gemini_throttle(priority: str, reason: str) -> None:
    """Record a Gemini call throttled by Redis budget or daily cooldown."""
    key = _enc(("gemini_throttle", priority, reason))
    with _lock:
        _inc_pair(_pending_event_counters, _local_event_counters, key, 1)


def record_circuit_breaker_open() -> None:
    """Record a domain circuit-breaker transition to OPEN."""
    key = _enc(("circuit_breaker_open",))
    with _lock:
        _inc_pair(_pending_event_counters, _local_event_counters, key, 1)


def record_celery_task_event(task_name: str, status: str) -> None:
    """Record a Celery task lifecycle transition (started|succeeded|failed|retried)."""
    short_name = task_name.rsplit(".", 1)[-1]
    key = _enc(("celery_task", short_name, status))
    with _lock:
        _inc_pair(_pending_event_counters, _local_event_counters, key, 1)


def sse_stream_opened(stream: str) -> None:
    with _lock:
        _sse_local_counts[stream] = _sse_local_counts.get(stream, 0) + 1


def sse_stream_closed(stream: str) -> None:
    with _lock:
        _sse_local_counts[stream] = max(0, _sse_local_counts.get(stream, 0) - 1)


def _drain_pending() -> Tuple[
    Dict[str, int], Dict[str, int], Dict[str, float], Dict[str, int], Dict[str, int], Dict[str, int]
]:
    with _lock:
        http_c = dict(_pending_http_counters)
        http_hb = dict(_pending_http_hist_buckets)
        http_hs = dict(_pending_http_hist_sums)
        http_hc = dict(_pending_http_hist_counts)
        ev_c = dict(_pending_event_counters)
        sse_snap = dict(_sse_local_counts)

        _pending_http_counters.clear()
        _pending_http_hist_buckets.clear()
        _pending_http_hist_sums.clear()
        _pending_http_hist_counts.clear()
        _pending_event_counters.clear()
    return http_c, http_hb, http_hs, http_hc, ev_c, sse_snap


def _restore_pending(
    http_c: Dict[str, int],
    http_hb: Dict[str, int],
    http_hs: Dict[str, float],
    http_hc: Dict[str, int],
    ev_c: Dict[str, int],
) -> None:
    with _lock:
        for k, v in http_c.items():
            _pending_http_counters[k] = _pending_http_counters.get(k, 0) + v
        for k, v in http_hb.items():
            _pending_http_hist_buckets[k] = _pending_http_hist_buckets.get(k, 0) + v
        for k, v in http_hs.items():
            _pending_http_hist_sums[k] = _pending_http_hist_sums.get(k, 0.0) + v
        for k, v in http_hc.items():
            _pending_http_hist_counts[k] = _pending_http_hist_counts.get(k, 0) + v
        for k, v in ev_c.items():
            _pending_event_counters[k] = _pending_event_counters.get(k, 0) + v


async def flush_metrics_async(
    redis_client=None, *, include_sse: bool = True
) -> None:
    """Flush buffered deltas to Redis hashes so all workers aggregate cleanly."""
    http_c, http_hb, http_hs, http_hc, ev_c, sse_snap = _drain_pending()
    has_deltas = bool(http_c or http_hb or http_hs or http_hc or ev_c)
    if not has_deltas and not include_sse:
        return

    try:
        client = redis_client or await core_redis.get_redis_pool()
        async with client.pipeline(transaction=False) as pipe:
            for k, v in http_c.items():
                pipe.hincrby(_HTTP_COUNTERS_KEY, k, v)
            for k, v in http_hb.items():
                pipe.hincrby(_HTTP_HIST_BUCKETS_KEY, k, v)
            for k, v in http_hs.items():
                pipe.hincrbyfloat(_HTTP_HIST_SUM_KEY, k, v)
            for k, v in http_hc.items():
                pipe.hincrby(_HTTP_HIST_COUNT_KEY, k, v)
            for k, v in ev_c.items():
                pipe.hincrby(_EVENT_COUNTERS_KEY, k, v)
            if include_sse:
                pipe.hset(
                    _SSE_WORKERS_KEY,
                    _WORKER_INSTANCE_ID,
                    json.dumps(
                        {
                            "jobs": sse_snap.get("jobs", 0),
                            "news": sse_snap.get("news", 0),
                            "ts": time.time(),
                        }
                    ),
                )
            await pipe.execute()
    except Exception as exc:
        if has_deltas:
            _restore_pending(http_c, http_hb, http_hs, http_hc, ev_c)
        logger.debug("Metrics async flush skipped: %s", exc)


def flush_metrics_sync(redis_url: Optional[str] = None) -> None:
    """Flush buffered Celery worker event deltas synchronously at task end."""
    http_c, http_hb, http_hs, http_hc, ev_c, _ = _drain_pending()
    if not (http_c or http_hb or http_hs or http_hc or ev_c):
        return

    client = None
    try:
        client = sync_redis.Redis.from_url(
            redis_url or settings.REDIS_URL,
            decode_responses=True,
            socket_connect_timeout=1.0,
            socket_timeout=1.0,
        )
        with client.pipeline(transaction=False) as pipe:
            for k, v in http_c.items():
                pipe.hincrby(_HTTP_COUNTERS_KEY, k, v)
            for k, v in http_hb.items():
                pipe.hincrby(_HTTP_HIST_BUCKETS_KEY, k, v)
            for k, v in http_hs.items():
                pipe.hincrbyfloat(_HTTP_HIST_SUM_KEY, k, v)
            for k, v in http_hc.items():
                pipe.hincrby(_HTTP_HIST_COUNT_KEY, k, v)
            for k, v in ev_c.items():
                pipe.hincrby(_EVENT_COUNTERS_KEY, k, v)
            pipe.execute()
    except Exception as exc:
        _restore_pending(http_c, http_hb, http_hs, http_hc, ev_c)
        logger.debug("Metrics sync flush skipped: %s", exc)
    finally:
        if client is not None:
            try:
                client.close()
            except Exception:
                pass


async def _fetch_broker_queue_depths() -> Dict[str, int]:
    """Query pending list lengths on the Celery broker Redis with a tight timeout."""
    client = None
    try:
        client = aioredis.Redis.from_url(
            settings.CELERY_BROKER_URL,
            decode_responses=True,
            socket_connect_timeout=0.5,
            socket_timeout=0.5,
        )
        async with client.pipeline(transaction=False) as pipe:
            for q in _CELERY_QUEUES:
                pipe.llen(q)
            lengths = await pipe.execute()
        return {q: int(n) for q, n in zip(_CELERY_QUEUES, lengths)}
    except Exception as exc:
        logger.debug("Broker queue depth metric read skipped: %s", exc)
        return {}
    finally:
        if client is not None:
            try:
                await client.aclose(close_connection_pool=True)
            except TypeError:
                await client.aclose()
            except Exception:
                pass


async def _fetch_job_status_counts(session: Optional[AsyncSession]) -> Dict[str, int]:
    if session is None:
        return {}
    try:
        from app.models.job import Job

        rows = (
            await session.execute(
                select(Job.scrape_status, func.count(Job.id)).group_by(Job.scrape_status)
            )
        ).all()
        counts = {"raw": 0, "queued": 0, "enriched": 0, "failed": 0}
        for status_val, cnt in rows:
            if status_val in counts:
                counts[status_val] = int(cnt)
        return counts
    except Exception as exc:
        logger.debug("Job status metric query skipped: %s", exc)
        return {}


def _escape_label(value: Any) -> str:
    return (
        str(value)
        .replace("\\", "\\\\")
        .replace("\n", "\\n")
        .replace('"', '\\"')
    )


def _fmt_labels(labels: Dict[str, Any]) -> str:
    if not labels:
        return ""
    pairs = [f'{k}="{_escape_label(v)}"' for k, v in labels.items()]
    return "{" + ",".join(pairs) + "}"


def _append_metric_header(lines: list[str], name: str, metric_type: str, help_text: str) -> None:
    lines.append(f"# HELP {name} {help_text}")
    lines.append(f"# TYPE {name} {metric_type}")


async def render_prometheus_metrics(session: Optional[AsyncSession] = None) -> str:
    """Flush worker metrics and render Prometheus text exposition format 0.0.4."""
    await flush_metrics_async(include_sse=True)

    http_c: Dict[str, int] = {}
    http_hb: Dict[str, int] = {}
    http_hs: Dict[str, float] = {}
    http_hc: Dict[str, int] = {}
    ev_c: Dict[str, int] = {}
    sse_totals: Dict[str, int] = {"jobs": 0, "news": 0}
    open_breakers = 0
    dlq_depth = 0

    try:
        redis = await core_redis.get_redis_pool()
        async with redis.pipeline(transaction=False) as pipe:
            pipe.hgetall(_HTTP_COUNTERS_KEY)
            pipe.hgetall(_HTTP_HIST_BUCKETS_KEY)
            pipe.hgetall(_HTTP_HIST_SUM_KEY)
            pipe.hgetall(_HTTP_HIST_COUNT_KEY)
            pipe.hgetall(_EVENT_COUNTERS_KEY)
            pipe.hgetall(_SSE_WORKERS_KEY)
            pipe.smembers(_OPEN_DOMAINS_SET_KEY)
            pipe.llen(_DLQ_LIST_KEY)
            (
                raw_hc,
                raw_hb,
                raw_hs,
                raw_hcnt,
                raw_ev,
                raw_sse,
                open_domains,
                raw_dlq,
            ) = await pipe.execute()

        http_c = {k: int(v) for k, v in (raw_hc or {}).items()}
        http_hb = {k: int(v) for k, v in (raw_hb or {}).items()}
        http_hs = {k: float(v) for k, v in (raw_hs or {}).items()}
        http_hc = {k: int(v) for k, v in (raw_hcnt or {}).items()}
        ev_c = {k: int(v) for k, v in (raw_ev or {}).items()}
        dlq_depth = int(raw_dlq or 0)

        now = time.time()
        stale_worker_ids = []
        for worker_id, raw_val in (raw_sse or {}).items():
            try:
                parsed = json.loads(raw_val)
                if now - float(parsed.get("ts", 0)) > _SSE_STALE_SECONDS:
                    stale_worker_ids.append(worker_id)
                    continue
                sse_totals["jobs"] += int(parsed.get("jobs", 0))
                sse_totals["news"] += int(parsed.get("news", 0))
            except (ValueError, TypeError):
                stale_worker_ids.append(worker_id)
        if stale_worker_ids:
            await redis.hdel(_SSE_WORKERS_KEY, *stale_worker_ids)

        if open_domains:
            stale_domains = []
            async with redis.pipeline(transaction=False) as cb_pipe:
                domains_list = list(open_domains)
                for dom in domains_list:
                    cb_pipe.get(f"cb:v1:{dom}:state")
                states = await cb_pipe.execute()
            for dom, st in zip(domains_list, states):
                if st == "OPEN":
                    open_breakers += 1
                else:
                    stale_domains.append(dom)
            if stale_domains:
                await redis.srem(_OPEN_DOMAINS_SET_KEY, *stale_domains)
    except Exception as exc:
        logger.debug("Metrics Redis read fell back to local state: %s", exc)
        with _lock:
            http_c = dict(_local_http_counters)
            http_hb = dict(_local_http_hist_buckets)
            http_hs = dict(_local_http_hist_sums)
            http_hc = dict(_local_http_hist_counts)
            ev_c = dict(_local_event_counters)
            sse_totals = dict(_sse_local_counts)

    queue_depths = await _fetch_broker_queue_depths()
    job_statuses = await _fetch_job_status_counts(session)

    lines: list[str] = []

    _append_metric_header(
        lines,
        "jobprep_http_requests_total",
        "counter",
        "Total HTTP requests handled by FastAPI.",
    )
    for k in sorted(http_c):
        method, path, status = json.loads(k)
        lines.append(
            f"jobprep_http_requests_total{_fmt_labels({'method': method, 'path': path, 'status': status})} {http_c[k]}"
        )

    _append_metric_header(
        lines,
        "jobprep_http_request_duration_seconds",
        "histogram",
        "HTTP request latency in seconds (excludes long-lived SSE streams).",
    )
    for base_key in sorted(http_hc):
        method, path = json.loads(base_key)
        for bound in HISTOGRAM_BUCKETS:
            b_val = http_hb.get(_enc((method, path, bound)), 0)
            lines.append(
                f"jobprep_http_request_duration_seconds_bucket{_fmt_labels({'method': method, 'path': path, 'le': bound})} {b_val}"
            )
        inf_val = http_hb.get(_enc((method, path, "+Inf")), http_hc[base_key])
        lines.append(
            f"jobprep_http_request_duration_seconds_bucket{_fmt_labels({'method': method, 'path': path, 'le': '+Inf'})} {inf_val}"
        )
        lines.append(
            f"jobprep_http_request_duration_seconds_sum{_fmt_labels({'method': method, 'path': path})} {http_hs.get(base_key, 0.0):.6f}"
        )
        lines.append(
            f"jobprep_http_request_duration_seconds_count{_fmt_labels({'method': method, 'path': path})} {http_hc[base_key]}"
        )

    _append_metric_header(
        lines,
        "jobprep_sse_active_streams",
        "gauge",
        "Active SSE client connections across API workers.",
    )
    for stream_name in ("jobs", "news"):
        lines.append(
            f"jobprep_sse_active_streams{_fmt_labels({'stream': stream_name})} {sse_totals.get(stream_name, 0)}"
        )

    _append_metric_header(
        lines,
        "jobprep_celery_queue_depth",
        "gauge",
        "Pending messages in Celery Redis broker queues.",
    )
    for q in _CELERY_QUEUES:
        if q in queue_depths:
            lines.append(
                f"jobprep_celery_queue_depth{_fmt_labels({'queue': q})} {queue_depths[q]}"
            )

    gemini_rl_lines: list[str] = []
    gemini_th_lines: list[str] = []
    celery_task_lines: list[str] = []
    cb_opens_total = 0

    for k in sorted(ev_c):
        parts = json.loads(k)
        ev_type = parts[0]
        val = ev_c[k]
        if ev_type == "gemini_rate_limit" and len(parts) == 2:
            gemini_rl_lines.append(
                f"jobprep_gemini_rate_limits_total{_fmt_labels({'kind': parts[1]})} {val}"
            )
        elif ev_type == "gemini_throttle" and len(parts) == 3:
            gemini_th_lines.append(
                f"jobprep_gemini_throttles_total{_fmt_labels({'priority': parts[1], 'reason': parts[2]})} {val}"
            )
        elif ev_type == "circuit_breaker_open":
            cb_opens_total += val
        elif ev_type == "celery_task" and len(parts) == 3:
            celery_task_lines.append(
                f"jobprep_celery_tasks_total{_fmt_labels({'task': parts[1], 'status': parts[2]})} {val}"
            )

    _append_metric_header(
        lines,
        "jobprep_gemini_rate_limits_total",
        "counter",
        "Total Gemini upstream 429 / transient / daily quota responses.",
    )
    lines.extend(gemini_rl_lines)

    _append_metric_header(
        lines,
        "jobprep_gemini_throttles_total",
        "counter",
        "Total Gemini calls throttled by shared budget or daily cooldown.",
    )
    lines.extend(gemini_th_lines)

    _append_metric_header(
        lines,
        "jobprep_scraping_circuit_breaker_opens_total",
        "counter",
        "Total per-domain scraping circuit-breaker OPEN transitions.",
    )
    lines.append(f"jobprep_scraping_circuit_breaker_opens_total {cb_opens_total}")

    _append_metric_header(
        lines,
        "jobprep_celery_tasks_total",
        "counter",
        "Total Celery task lifecycle events across workers.",
    )
    lines.extend(celery_task_lines)

    _append_metric_header(
        lines,
        "jobprep_scraping_circuit_breaker_open",
        "gauge",
        "Number of currently open scraping circuit breakers.",
    )
    lines.append(f"jobprep_scraping_circuit_breaker_open {open_breakers}")

    _append_metric_header(
        lines,
        "jobprep_celery_dlq_depth",
        "gauge",
        "Current number of dead-lettered Celery failures awaiting review.",
    )
    lines.append(f"jobprep_celery_dlq_depth {dlq_depth}")

    if job_statuses:
        _append_metric_header(
            lines,
            "jobprep_jobs_by_status",
            "gauge",
            "Count of jobs in PostgreSQL grouped by scrape_status.",
        )
        for st in ("raw", "queued", "enriched", "failed"):
            lines.append(
                f"jobprep_jobs_by_status{_fmt_labels({'status': st})} {job_statuses.get(st, 0)}"
            )

    return "\n".join(lines) + "\n"
