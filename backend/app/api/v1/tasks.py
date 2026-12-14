import asyncio
from typing import Any, List, Optional
import uuid

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from pydantic import BaseModel
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.v1.auth import get_current_user, require_admin, require_csrf
from app.core.database import get_session
from app.core.datetime_utils import utc_now
from app.core.rate_limit import limiter
from app.core import redis as core_redis
from app.core.task_owner import owns_all, record_task_owner
from app.core.url_guard import UnsafeUrlError, validate_crawl_url
from app.models.job import Job
from app.models.news import NewsArticle
from app.models.users import User
from app.tasks.celery_app import celery_app
from app.tasks.dlq import RETRYABLE_TASKS, get_dlq_entry, list_dlq_entries, remove_dlq_entry

router = APIRouter()

MAX_TASK_IDS = 10


class DLQEntryRead(BaseModel):
    entry_id: str
    task_id: str
    task_name: str
    queue: str
    args: List[Any] = []
    kwargs: dict = {}
    error_type: str
    error_message: str
    request_id: Optional[str] = None
    failed_at: str


class DLQListResponse(BaseModel):
    items: List[DLQEntryRead]
    total: int
    limit: int
    offset: int


class TaskStatusResponse(BaseModel):
    task_id: str
    status: str
    result: Optional[Any] = None
    error: Optional[str] = None
    meta: Optional[Any] = None


@router.get("/dlq", response_model=DLQListResponse)
@limiter.limit("60/minute")
async def list_dead_letter_tasks(
    request: Request,
    response: Response,
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0, le=500),
    current_user: User = Depends(require_admin),
):
    """List durable dead-lettered Celery task failures (admin only)."""
    response.headers["Cache-Control"] = "private, no-store"
    redis = await core_redis.get_redis_pool()
    entries, total = await list_dlq_entries(redis, limit=limit, offset=offset)
    return DLQListResponse(
        items=[DLQEntryRead(**entry) for entry in entries],
        total=total,
        limit=limit,
        offset=offset,
    )


@router.post("/dlq/{entry_id}/retry", status_code=202)
@limiter.limit("30/minute")
async def retry_dead_letter_task(
    request: Request,
    response: Response,
    entry_id: str,
    session: AsyncSession = Depends(get_session),
    current_user: User = Depends(require_admin),
    _: None = Depends(require_csrf),
):
    """Re-enqueue a dead-lettered Celery task after allowlist and SSRF validation."""
    redis = await core_redis.get_redis_pool()
    found = await get_dlq_entry(redis, entry_id)
    if found is None:
        raise HTTPException(status_code=404, detail="Dead-letter entry not found")
    raw_json, entry = found

    task_name = entry.get("task_name", "")
    if task_name not in RETRYABLE_TASKS:
        raise HTTPException(
            status_code=422,
            detail=f"Task {task_name!r} is not eligible for retry",
        )

    args = list(entry.get("args") or [])
    kwargs = dict(entry.get("kwargs") or {})

    if task_name in ("app.tasks.news_tasks.crawl_news_site", "app.tasks.job_tasks.scrape_linkedin"):
        target_url = args[0] if args else kwargs.get("url") or kwargs.get("search_url")
        if not isinstance(target_url, str) or not target_url.strip():
            raise HTTPException(status_code=422, detail="Dead-letter entry is missing target URL")
        try:
            safe_url = await asyncio.to_thread(validate_crawl_url, target_url)
        except UnsafeUrlError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        if args:
            args[0] = safe_url
        elif "url" in kwargs:
            kwargs["url"] = safe_url
        else:
            kwargs["search_url"] = safe_url
    elif task_name == "app.tasks.job_tasks.enrich_job_with_ai":
        raw_jid = args[0] if args else kwargs.get("job_id")
        try:
            jid = uuid.UUID(str(raw_jid))
        except (TypeError, ValueError):
            raise HTTPException(status_code=422, detail="Dead-letter entry has invalid job_id")
        now = utc_now()
        claim_res = await session.execute(
            update(Job)
            .where(Job.id == jid, Job.scrape_status.in_(("raw", "failed")))
            .values(scrape_status="queued", queued_at=now)
            .returning(Job.id)
        )
        if claim_res.scalar_one_or_none() is None:
            raise HTTPException(
                status_code=409,
                detail="Job is not in a retryable ('raw' or 'failed') state",
            )
        await session.commit()
        args = [str(jid), now.isoformat()]
        kwargs = {}
    elif task_name == "app.tasks.news_tasks.summarize_article":
        raw_aid = args[0] if args else kwargs.get("article_id")
        try:
            aid = uuid.UUID(str(raw_aid))
        except (TypeError, ValueError):
            raise HTTPException(status_code=422, detail="Dead-letter entry has invalid article_id")
        now = utc_now()
        claim_res = await session.execute(
            update(NewsArticle)
            .where(
                NewsArticle.id == aid,
                NewsArticle.enriched_at.is_(None),
                NewsArticle.summary_status.in_(("raw", "failed")),
            )
            .values(summary_status="queued", queued_at=now)
            .returning(NewsArticle.id)
        )
        if claim_res.scalar_one_or_none() is None:
            raise HTTPException(
                status_code=409,
                detail="Article is not in a retryable ('raw' or 'failed') state",
            )
        await session.commit()
        args = [str(aid), now.isoformat()]
        kwargs = {}

    task = await asyncio.to_thread(
        celery_app.send_task,
        task_name,
        args=args,
        kwargs=kwargs,
    )
    await record_task_owner([task.id], current_user.id)
    await remove_dlq_entry(redis, raw_json)

    status_url = f"/api/v1/tasks/{task.id}"
    response.headers["Location"] = status_url
    return {
        "status": "accepted",
        "entry_id": entry_id,
        "task_id": task.id,
        "task_name": task_name,
        "status_url": status_url,
    }


@router.delete("/dlq/{entry_id}")
@limiter.limit("60/minute")
async def delete_dead_letter_task(
    request: Request,
    entry_id: str,
    current_user: User = Depends(require_admin),
    _: None = Depends(require_csrf),
):
    """Acknowledge and remove a dead-letter entry without retrying."""
    redis = await core_redis.get_redis_pool()
    found = await get_dlq_entry(redis, entry_id)
    if found is None:
        raise HTTPException(status_code=404, detail="Dead-letter entry not found")
    raw_json, _ = found
    await remove_dlq_entry(redis, raw_json)
    return {"status": "deleted", "entry_id": entry_id}


@router.get("/{task_id}", response_model=TaskStatusResponse)
@limiter.limit("120/minute")
async def get_task_status(
    request: Request,
    response: Response,
    task_id: str,
    current_user: User = Depends(get_current_user),
):
    """
    Poll Celery task state by ID. Supports comma-separated task IDs for batch tracking.
    Only the user who started the task(s) may poll them; anyone else gets 404.
    """
    response.headers["Cache-Control"] = "private, no-store"
    task_ids = [tid.strip() for tid in task_id.split(",") if tid.strip()]
    if not task_ids:
        raise HTTPException(status_code=422, detail="No valid task IDs provided")
    if len(task_ids) > MAX_TASK_IDS:
        raise HTTPException(status_code=422, detail=f"At most {MAX_TASK_IDS} task IDs per request")
    if not await owns_all(task_ids, current_user.id):
        raise HTTPException(status_code=404, detail="Task not found")

    return await asyncio.to_thread(_task_status, task_id, task_ids)


def _task_status(task_id: str, task_ids: List[str]) -> dict:
    if len(task_ids) == 1:
        task = celery_app.AsyncResult(task_ids[0])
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
        res = celery_app.AsyncResult(tid)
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
