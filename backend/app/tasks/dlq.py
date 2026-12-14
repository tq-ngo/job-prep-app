"""
Durable Redis-backed Dead-Letter Queue (DLQ) for terminal Celery task failures.

Celery task results expire after `result_expires` (1800s), losing tracebacks
and arguments of failed tasks. Terminal failures are captured here on
`task_failure` into a bounded durable Redis list (`celery:dlq`) with secrets
scrubbed, and surfaced via admin-only inspection / retry endpoints.
"""
import json
import logging
from typing import Any, Dict, List, Optional, Tuple
import uuid

import redis as sync_redis

from app.config import settings
from app.core.datetime_utils import utc_now
from app.core.logging_config import redact_secrets, request_id_var

logger = logging.getLogger(__name__)

DLQ_LIST_KEY = "celery:dlq"
DLQ_MAX_ENTRIES = 500
_MAX_ERROR_CHARS = 500
_MAX_ARG_CHARS = 300

RETRYABLE_TASKS = frozenset(
    {
        "app.tasks.job_tasks.scrape_github",
        "app.tasks.job_tasks.scrape_linkedin",
        "app.tasks.job_tasks.enrich_job_with_ai",
        "app.tasks.job_tasks.process_raw_jobs_batch",
        "app.tasks.job_tasks.requeue_stuck_jobs",
        "app.tasks.job_tasks.deactivate_stale_jobs",
        "app.tasks.job_tasks.backfill_descriptions",
        "app.tasks.news_tasks.crawl_news_site",
        "app.tasks.news_tasks.scrape_google_news",
        "app.tasks.news_tasks.summarize_article",
        "app.tasks.news_tasks.process_pending_news_summaries",
    }
)


def _sanitize_value(value: Any) -> Any:
    if isinstance(value, str):
        cleaned = redact_secrets(value)
        return cleaned[:_MAX_ARG_CHARS] + ("..." if len(cleaned) > _MAX_ARG_CHARS else "")
    if isinstance(value, (int, float, bool)) or value is None:
        return value
    if isinstance(value, (list, tuple)):
        return [_sanitize_value(v) for v in list(value)[:20]]
    if isinstance(value, dict):
        return {
            str(k): _sanitize_value(v)
            for k, v in list(value.items())[:20]
        }
    cleaned = redact_secrets(str(value))
    return cleaned[:_MAX_ARG_CHARS] + ("..." if len(cleaned) > _MAX_ARG_CHARS else "")


def build_dlq_entry(
    *,
    task_id: Optional[str],
    task_name: str,
    queue: Optional[str],
    args: Any,
    kwargs: Any,
    exception: Optional[BaseException],
    request_id: Optional[str] = None,
) -> Dict[str, Any]:
    err_type = type(exception).__name__ if exception is not None else "TaskError"
    raw_msg = redact_secrets(str(exception or ""))
    err_msg = raw_msg[:_MAX_ERROR_CHARS] + ("..." if len(raw_msg) > _MAX_ERROR_CHARS else "")
    return {
        "entry_id": uuid.uuid4().hex,
        "task_id": str(task_id or ""),
        "task_name": str(task_name or "unknown"),
        "queue": str(queue or "default"),
        "args": _sanitize_value(list(args) if args else []),
        "kwargs": _sanitize_value(dict(kwargs) if kwargs else {}),
        "error_type": err_type,
        "error_message": err_msg,
        "request_id": request_id or request_id_var.get(),
        "failed_at": utc_now().isoformat(),
    }


def record_dlq_entry_sync(
    *,
    task_id: Optional[str],
    task_name: str,
    queue: Optional[str] = None,
    args: Any = None,
    kwargs: Any = None,
    exception: Optional[BaseException] = None,
    request_id: Optional[str] = None,
    redis_client=None,
) -> Optional[Dict[str, Any]]:
    """Push a sanitized dead-letter record onto Redis synchronously (never raises)."""
    entry = build_dlq_entry(
        task_id=task_id,
        task_name=task_name,
        queue=queue,
        args=args,
        kwargs=kwargs,
        exception=exception,
        request_id=request_id,
    )
    owns_client = redis_client is None
    client = redis_client
    try:
        if client is None:
            client = sync_redis.Redis.from_url(
                settings.REDIS_URL,
                decode_responses=True,
                socket_connect_timeout=1.0,
                socket_timeout=1.0,
            )
        payload = json.dumps(entry, default=str)
        with client.pipeline(transaction=True) as pipe:
            pipe.lpush(DLQ_LIST_KEY, payload)
            pipe.ltrim(DLQ_LIST_KEY, 0, DLQ_MAX_ENTRIES - 1)
            pipe.execute()
        return entry
    except Exception as exc:
        logger.warning("Could not record Celery DLQ entry for %s: %s", task_name, exc)
        return None
    finally:
        if owns_client and client is not None:
            try:
                client.close()
            except Exception as close_exc:
                logger.debug("Ignoring DLQ Redis client close error: %s", close_exc)


async def list_dlq_entries(
    redis, *, limit: int = 50, offset: int = 0
) -> Tuple[List[Dict[str, Any]], int]:
    """Return paginated DLQ entries (newest first) and total depth."""
    total = int(await redis.llen(DLQ_LIST_KEY))
    if total == 0 or offset >= total:
        return [], total
    end = offset + limit - 1
    raw_items = await redis.lrange(DLQ_LIST_KEY, offset, end)
    entries: List[Dict[str, Any]] = []
    for raw in raw_items:
        try:
            entries.append(json.loads(raw))
        except (ValueError, TypeError):
            logger.warning("Skipping malformed DLQ entry")
    return entries, total


async def get_dlq_entry(redis, entry_id: str) -> Optional[Tuple[str, Dict[str, Any]]]:
    """Find a DLQ entry by entry_id. Returns (raw_json, parsed_dict) or None."""
    raw_items = await redis.lrange(DLQ_LIST_KEY, 0, DLQ_MAX_ENTRIES - 1)
    for raw in raw_items:
        try:
            parsed = json.loads(raw)
        except (ValueError, TypeError):
            continue
        if parsed.get("entry_id") == entry_id:
            return raw, parsed
    return None


async def remove_dlq_entry(redis, raw_json: str) -> bool:
    """Remove a specific DLQ entry by its exact serialized payload."""
    removed = await redis.lrem(DLQ_LIST_KEY, 1, raw_json)
    return bool(removed)
