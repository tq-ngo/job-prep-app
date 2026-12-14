"""
Unified Task Operations module: single task registry, owner-tracked dispatch,
idempotent HTTP enqueue, DLQ replay, status aggregation, and queue readouts.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any, Awaitable, Callable, Dict, Iterable, List, Optional, Sequence
import uuid

import redis.asyncio as aioredis
from fastapi import Response
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.core.enrichment_claim import JOB_CLAIMS, NEWS_CLAIMS
from app.core.http_hygiene import IdempotencyGuard
from app.core.redis import get_redis_pool
from app.core.url_guard import UnsafeUrlError, validate_crawl_url
from app.tasks.dlq import DLQ_LIST_KEY, get_dlq_entry, remove_dlq_entry

logger = logging.getLogger(__name__)

# ── Single task registry ─────────────────────────────────────────────────

CELERY_QUEUES: tuple[str, ...] = ("default", "scraping", "ai")

TASK_ROUTES: Dict[str, Dict[str, str]] = {
    "app.tasks.job_tasks.scrape_github": {"queue": "scraping"},
    "app.tasks.job_tasks.scrape_linkedin": {"queue": "scraping"},
    "app.tasks.job_tasks.enrich_job_with_ai": {"queue": "ai"},
    "app.tasks.job_tasks.process_raw_jobs_batch": {"queue": "ai"},
    "app.tasks.job_tasks.requeue_stuck_jobs": {"queue": "ai"},
    "app.tasks.job_tasks.deactivate_stale_jobs": {"queue": "default"},
    "app.tasks.job_tasks.backfill_descriptions": {"queue": "scraping"},
    "app.tasks.news_tasks.crawl_news_site": {"queue": "scraping"},
    "app.tasks.news_tasks.summarize_article": {"queue": "ai"},
    "app.tasks.news_tasks.process_pending_news_summaries": {"queue": "ai"},
    "app.tasks.news_tasks.scrape_google_news": {"queue": "scraping"},
}

RETRYABLE_TASKS: frozenset[str] = frozenset(TASK_ROUTES.keys())

_URL_TAKING_TASKS = frozenset(
    {
        "app.tasks.news_tasks.crawl_news_site",
        "app.tasks.job_tasks.scrape_linkedin",
    }
)

# ── Task ownership ───────────────────────────────────────────────────────

_OWNER_PREFIX = "task:owner:"
_OWNER_TTL_SECONDS = 24 * 3600


class TaskOpsError(Exception):
    """Domain error mapped directly to an HTTP status code by routers."""

    def __init__(self, status_code: int, detail: str) -> None:
        super().__init__(detail)
        self.status_code = status_code
        self.detail = detail


def status_url_for(task_ids: Sequence[str] | str) -> str:
    combined = task_ids if isinstance(task_ids, str) else ",".join(task_ids)
    return f"/api/v1/tasks/{combined}"


async def record_task_owner(
    task_ids: Iterable[str],
    user_id: int,
    *,
    redis=None,
) -> None:
    ids = list(task_ids)
    if not ids:
        return
    client = redis if redis is not None else await get_redis_pool()
    async with client.pipeline(transaction=False) as pipe:
        for task_id in ids:
            pipe.setex(f"{_OWNER_PREFIX}{task_id}", _OWNER_TTL_SECONDS, str(user_id))
        await pipe.execute()


async def owns_all(
    task_ids: Iterable[str],
    user_id: int,
    *,
    redis=None,
) -> bool:
    ids = list(task_ids)
    if not ids:
        return False
    client = redis if redis is not None else await get_redis_pool()
    owners = await client.mget([f"{_OWNER_PREFIX}{task_id}" for task_id in ids])
    expected = str(user_id)
    return all(
        (o.decode() if isinstance(o, bytes) else o) == expected for o in owners
    )


# ── Owner-tracked dispatch & idempotent HTTP choreography ────────────────


async def enqueue_owned_tasks(
    calls: Sequence[Callable[[], Any]],
    *,
    user_id: int,
    redis=None,
) -> List[str]:
    """Run one or more Celery enqueue callables in a worker thread and record ownership."""
    task_ids: List[str] = []
    for call in calls:
        task = await asyncio.to_thread(call)
        task_ids.append(task.id)
    await record_task_owner(task_ids, user_id, redis=redis)
    return task_ids


async def dispatch_idempotent(
    response: Response,
    *,
    scope: str,
    user_id: int,
    idempotency_key: Optional[str],
    fingerprint_payload: Dict[str, Any],
    dispatch_and_build: Callable[[], Awaitable[tuple[Dict[str, Any], str]]],
) -> Dict[str, Any]:
    """Run an idempotent HTTP task dispatch, managing replay, rollback, and Location header."""
    guard = IdempotencyGuard(
        scope=scope,
        user_id=user_id,
        idempotency_key=idempotency_key,
        fingerprint_payload=fingerprint_payload,
    )
    replay = await guard.begin()
    if replay is not None:
        if replay.location:
            response.headers["Location"] = replay.location
        return replay.body

    try:
        body, location = await dispatch_and_build()
    except Exception:
        await guard.release()
        raise

    await guard.complete(body=body, location=location)
    response.headers["Location"] = location
    return body


# ── DLQ replay ───────────────────────────────────────────────────────────


async def replay_dlq_entry(
    entry_id: str,
    *,
    session: AsyncSession,
    user_id: int,
    redis=None,
    send_task_fn: Optional[Callable[..., Any]] = None,
) -> Dict[str, Any]:
    """Validate, re-claim (if AI enrichment), re-enqueue, and remove a DLQ entry."""
    client = redis if redis is not None else await get_redis_pool()
    found = await get_dlq_entry(client, entry_id)
    if found is None:
        raise TaskOpsError(404, "Dead-letter entry not found")
    raw_json, entry = found

    task_name = entry.get("task_name", "")
    if task_name not in RETRYABLE_TASKS:
        raise TaskOpsError(422, f"Task {task_name!r} is not eligible for retry")

    if send_task_fn is None:
        from app.tasks.celery_app import celery_app

        send_task_fn = celery_app.send_task

    args = list(entry.get("args") or [])
    kwargs = dict(entry.get("kwargs") or {})

    async def _send(send_args: list, send_kwargs: dict):
        return await asyncio.to_thread(
            send_task_fn,
            task_name,
            args=send_args,
            kwargs=send_kwargs,
        )

    if task_name in _URL_TAKING_TASKS:
        target_url = args[0] if args else kwargs.get("url") or kwargs.get("search_url")
        if not isinstance(target_url, str) or not target_url.strip():
            raise TaskOpsError(422, "Dead-letter entry is missing target URL")
        try:
            safe_url = await asyncio.to_thread(validate_crawl_url, target_url)
        except UnsafeUrlError as exc:
            raise TaskOpsError(400, str(exc))
        if args:
            args[0] = safe_url
        elif "url" in kwargs:
            kwargs["url"] = safe_url
        else:
            kwargs["search_url"] = safe_url
        task = await _send(args, kwargs)
    elif task_name == "app.tasks.job_tasks.enrich_job_with_ai":
        raw_jid = args[0] if args else kwargs.get("job_id")
        try:
            jid = uuid.UUID(str(raw_jid))
        except (TypeError, ValueError):
            raise TaskOpsError(422, "Dead-letter entry has invalid job_id")
        dispatched = await JOB_CLAIMS.claim_and_dispatch(
            session, jid, lambda rid, claim_iso: _send([str(rid), claim_iso], {})
        )
        if dispatched is None:
            raise TaskOpsError(409, "Job is not in a retryable ('raw' or 'failed') state")
        _, task = dispatched
    elif task_name == "app.tasks.news_tasks.summarize_article":
        raw_aid = args[0] if args else kwargs.get("article_id")
        try:
            aid = uuid.UUID(str(raw_aid))
        except (TypeError, ValueError):
            raise TaskOpsError(422, "Dead-letter entry has invalid article_id")
        dispatched = await NEWS_CLAIMS.claim_and_dispatch(
            session, aid, lambda rid, claim_iso: _send([str(rid), claim_iso], {})
        )
        if dispatched is None:
            raise TaskOpsError(409, "Article is not in a retryable ('raw' or 'failed') state")
        _, task = dispatched
    else:
        task = await _send(args, kwargs)

    await record_task_owner([task.id], user_id, redis=client)
    await remove_dlq_entry(client, raw_json)

    status_url = status_url_for(task.id)
    return {
        "status": "accepted",
        "entry_id": entry_id,
        "task_id": task.id,
        "task_name": task_name,
        "status_url": status_url,
    }


# ── Status aggregation ───────────────────────────────────────────────────


def aggregate_task_status(
    task_id: str,
    task_ids: List[str],
    *,
    result_lookup: Optional[Callable[[str], Any]] = None,
) -> Dict[str, Any]:
    """Inspect one or more Celery task IDs and return a normalized status payload."""
    if result_lookup is None:
        from app.tasks.celery_app import celery_app

        result_lookup = celery_app.AsyncResult

    if len(task_ids) == 1:
        task = result_lookup(task_ids[0])
        res_val = (
            task.result
            if task.state == "SUCCESS"
            and isinstance(task.result, (dict, list, str, int, float, bool))
            else (str(task.result) if task.state == "SUCCESS" else None)
        )
        return {
            "task_id": task_ids[0],
            "status": task.state,
            "result": res_val,
            "error": "Task execution failed" if task.state == "FAILURE" else None,
            "meta": task.info if task.state == "PROGRESS" and isinstance(task.info, dict) else None,
        }

    states = []
    progress_metas = []
    results = []
    failed_count = 0
    revoked_count = 0

    for tid in task_ids:
        res = result_lookup(tid)
        states.append(res.state)
        if res.state == "SUCCESS":
            results.append(res.result)
        elif res.state == "FAILURE":
            failed_count += 1
        elif res.state == "REVOKED":
            revoked_count += 1
        elif res.state == "PROGRESS" and isinstance(res.info, dict):
            progress_metas.append(res.info)

    terminal_states = {"SUCCESS", "FAILURE", "REVOKED"}
    if all(s in terminal_states for s in states):
        if failed_count == len(task_ids):
            overall_status = "FAILURE"
            err_msg = "All tasks failed"
        elif revoked_count == len(task_ids):
            overall_status = "REVOKED"
            err_msg = "All tasks were revoked"
        elif failed_count > 0 or revoked_count > 0:
            overall_status = "PARTIAL_FAILURE"
            err_msg = f"{failed_count} failed, {revoked_count} revoked"
        else:
            overall_status = "SUCCESS"
            err_msg = None

        return {
            "task_id": task_id,
            "status": overall_status,
            "result": {
                "completed": len(results),
                "failed": failed_count,
                "revoked": revoked_count,
                "details": [str(r) for r in results],
            },
            "error": err_msg,
            "meta": {"percent": 100, "message": "All scrapers finished"},
        }

    if progress_metas:
        avg_percent = sum(m.get("percent", 0) for m in progress_metas) // len(task_ids)
        latest_msg = progress_metas[-1].get("message", "Scrapers running...")
        return {
            "task_id": task_id,
            "status": "PROGRESS",
            "result": None,
            "error": None,
            "meta": {"percent": avg_percent, "message": f"Syncing: {latest_msg}"},
        }

    return {
        "task_id": task_id,
        "status": "STARTED",
        "result": None,
        "error": None,
        "meta": {"percent": 10, "message": f"Running {len(task_ids)} scrapers..."},
    }


# ── Diagnostic readouts (owned here, consumed by observability) ──────────


async def get_dlq_depth(redis) -> int:
    """Return the current number of entries in the Celery dead-letter list."""
    return int(await redis.llen(DLQ_LIST_KEY))


async def get_broker_queue_depths_async(broker_url: Optional[str] = None) -> Dict[str, int]:
    """Query Celery broker queue lengths asynchronously (best-effort, empty dict on failure)."""
    client = None
    try:
        client = aioredis.from_url(
            broker_url or settings.CELERY_BROKER_URL,
            decode_responses=True,
            socket_connect_timeout=1.0,
            socket_timeout=1.0,
        )
        async with client.pipeline(transaction=False) as pipe:
            for queue_name in CELERY_QUEUES:
                pipe.llen(queue_name)
            lengths = await pipe.execute()
        return {queue: int(length) for queue, length in zip(CELERY_QUEUES, lengths)}
    except Exception as exc:
        logger.debug("Broker queue depth readout failed: %s", exc)
        return {}
    finally:
        if client is not None:
            try:
                await client.aclose()
            except Exception:
                pass
