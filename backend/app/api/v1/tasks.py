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
from app.core.task_ops import (
    TaskOpsError,
    aggregate_task_status,
    owns_all,
    replay_dlq_entry,
)
from app.models.users import User
from app.tasks.celery_app import celery_app
from app.tasks.dlq import get_dlq_entry, list_dlq_entries, remove_dlq_entry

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
    try:
        result = await replay_dlq_entry(
            entry_id,
            session=session,
            user_id=current_user.id,
            redis=redis,
            send_task_fn=celery_app.send_task,
        )
    except TaskOpsError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail)
    response.headers["Location"] = result["status_url"]
    return result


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

    return await asyncio.to_thread(
        aggregate_task_status, task_id, task_ids, result_lookup=celery_app.AsyncResult
    )
