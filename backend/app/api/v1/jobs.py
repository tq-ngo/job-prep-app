import uuid
from typing import List, Literal, Optional

from fastapi import APIRouter, Body, Depends, Header, HTTPException, Query, Request, Response
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.v1.auth import get_current_user, require_admin, require_csrf
from app.core.database import get_session
from app.core.enrichment_claim import JOB_CLAIMS
from app.core.http_hygiene import (
    build_weak_etag,
    etag_matches,
    not_modified_response,
)
from app.core.job_catalog import (
    InvalidJobFilterError,
    get_active_job,
    list_active_jobs,
    list_failed_jobs as query_failed_jobs,
    suggest_skills,
)
from app.core.rate_limit import limiter
from app.core.redis import get_cache_redis, get_state_redis
from app.core.task_ops import dispatch_idempotent, enqueue_owned_tasks, status_url_for
from app.models.job import Job
from app.models.users import User
from app.schemas.job import JobListResponse, JobRead
from app.tasks.job_tasks import process_raw_jobs_batch, scrape_github, scrape_linkedin

router = APIRouter()


@router.get("/skills", response_model=List[str])
@limiter.limit("60/minute")
async def list_skills(
    request: Request,
    response: Response,
    q: Optional[str] = Query(default=None, max_length=50, description="Prefix or keyword to search"),
    limit: int = Query(default=20, ge=1, le=50),
    session: AsyncSession = Depends(get_session),
    cache_redis=Depends(get_cache_redis),
    current_user: User = Depends(get_current_user),
):
    """Suggests technical skills for autocomplete based on skills extracted from jobs."""
    response.headers["Cache-Control"] = "private, no-store"
    return await suggest_skills(session, cache_redis, q=q, limit=limit)


@router.get("/", response_model=JobListResponse)
@limiter.limit("120/minute")
async def list_jobs(
    request: Request,
    response: Response,
    page: int = Query(default=1, ge=1, le=100, description="Page number (1-indexed)"),
    page_size: int = Query(default=30, ge=1, le=100, description="Items per page"),
    source: Optional[Literal["github", "linkedin"]] = Query(default=None, description="Filter by source"),
    is_remote: Optional[bool] = Query(default=None),
    min_salary: Optional[int] = Query(default=None, ge=0, le=10_000_000),
    q: Optional[str] = Query(default=None, max_length=200, description="Search term for title or company"),
    category: Optional[Literal["FAANG+", "Quant", "Others"]] = Query(default=None, description="Filter by category"),
    work_type: Optional[Literal["remote", "hybrid", "onsite"]] = Query(default=None, description="Filter by work type"),
    sponsorship: Optional[str] = Query(default=None, max_length=32, description="Filter by sponsorship"),
    skill: Optional[str] = Query(default=None, max_length=50, description="Filter by technical skill"),
    sort_by: Literal["date", "relevance"] = Query(default="date", description="Sort order"),
    session: AsyncSession = Depends(get_session),
    cache_redis=Depends(get_cache_redis),
    current_user: User = Depends(get_current_user),
):
    response.headers["Cache-Control"] = "private, no-store"
    try:
        return await list_active_jobs(
            session,
            cache_redis,
            page=page,
            page_size=page_size,
            source=source,
            is_remote=is_remote,
            min_salary=min_salary,
            q=q,
            category=category,
            work_type=work_type,
            sponsorship=sponsorship,
            skill=skill,
            sort_by=sort_by,
        )
    except InvalidJobFilterError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@router.post("/scrape/{source}", status_code=202)
@limiter.limit("10/minute")
async def trigger_scrape(
    request: Request,
    response: Response,
    source: str,
    idempotency_key: Optional[str] = Header(default=None, alias="Idempotency-Key"),
    state_redis=Depends(get_state_redis),
    current_user: User = Depends(require_admin),
    _: None = Depends(require_csrf),
):
    """Administrative endpoint to manually trigger a background scrape job."""
    task_map = {
        "github": scrape_github,
        "linkedin": scrape_linkedin,
    }

    if source != "all" and source not in task_map:
        raise HTTPException(
            status_code=422,
            detail=f"Unknown source '{source}'. Valid: {list(task_map.keys()) + ['all']}",
        )

    linkedin_url = "https://www.linkedin.com/jobs/search/?keywords=software+engineer+intern"

    async def _dispatch():
        if source == "all":
            ordered_sources = list(task_map.keys())
            calls = [
                (lambda fn=task_map[s], s_name=s: fn.delay(linkedin_url) if s_name == "linkedin" else fn.delay())
                for s in ordered_sources
            ]
            ids = await enqueue_owned_tasks(calls, user_id=current_user.id, redis=state_redis)
            task_entries = [{"source": s, "task_id": tid} for s, tid in zip(ordered_sources, ids)]
            combined_task_id = ",".join(ids)
            status_url = status_url_for(ids)
            return {
                "status": "accepted",
                "task_id": combined_task_id,
                "tasks": task_entries,
                "message": f"Triggered {len(task_entries)} scrapers (each will self-skip if already running)",
                "status_url": status_url,
            }, status_url

        call = (
            (lambda: task_map[source].delay(linkedin_url))
            if source == "linkedin"
            else (lambda: task_map[source].delay())
        )
        (tid,) = await enqueue_owned_tasks([call], user_id=current_user.id, redis=state_redis)
        status_url = status_url_for(tid)
        return {
            "status": "accepted",
            "task_id": tid,
            "message": f"Scraping {source} in background (will self-skip if already running)",
            "status_url": status_url,
        }, status_url

    return await dispatch_idempotent(
        response,
        scope="jobs_scrape",
        user_id=current_user.id,
        idempotency_key=idempotency_key,
        fingerprint_payload={"source": source},
        dispatch_and_build=_dispatch,
        redis=state_redis,
    )


class FailedJobsRetryRequest(BaseModel):
    job_ids: Optional[List[uuid.UUID]] = Field(default=None, max_length=100)
    limit: int = Field(default=50, ge=1, le=200)
    enqueue: bool = True


@router.get("/failed", response_model=JobListResponse)
@limiter.limit("60/minute")
async def list_failed_jobs(
    request: Request,
    response: Response,
    page: int = Query(default=1, ge=1, le=100),
    page_size: int = Query(default=30, ge=1, le=100),
    source: Optional[Literal["github", "linkedin"]] = Query(default=None),
    active_only: bool = Query(default=True),
    session: AsyncSession = Depends(get_session),
    current_user: User = Depends(require_admin),
):
    """List jobs whose AI enrichment entered `scrape_status='failed'` (admin only)."""
    response.headers["Cache-Control"] = "private, no-store"
    return await query_failed_jobs(
        session,
        page=page,
        page_size=page_size,
        source=source,
        active_only=active_only,
    )


@router.post("/failed/retry")
@limiter.limit("20/minute")
async def retry_failed_jobs(
    request: Request,
    response: Response,
    payload: FailedJobsRetryRequest = Body(default_factory=FailedJobsRetryRequest),
    session: AsyncSession = Depends(get_session),
    state_redis=Depends(get_state_redis),
    current_user: User = Depends(require_admin),
    _: None = Depends(require_csrf),
):
    """Move failed jobs back to `raw` and optionally enqueue a batch enrichment run."""
    updated_ids = await JOB_CLAIMS.requeue_failed(
        session,
        row_ids=payload.job_ids,
        limit=payload.limit,
        extra_filters=(Job.is_active == True,),  # noqa: E712
        order_by=(Job.scraped_at.desc(), Job.id),
    )
    if not updated_ids:
        return {"requeued": 0, "job_ids": [], "task_id": None, "status_url": None}

    task_id = None
    status_url = None
    if updated_ids and payload.enqueue:
        batch_size = min(max(len(updated_ids), 1), 100)
        (task_id,) = await enqueue_owned_tasks(
            [lambda: process_raw_jobs_batch.delay(batch_size)],
            user_id=current_user.id,
            redis=state_redis,
        )
        status_url = status_url_for(task_id)
        response.status_code = 202
        response.headers["Location"] = status_url

    return {
        "requeued": len(updated_ids),
        "job_ids": [str(jid) for jid in updated_ids],
        "task_id": task_id,
        "status_url": status_url,
    }


@router.get("/{job_id}", response_model=JobRead)
@limiter.limit("120/minute")
async def get_job(
    request: Request,
    response: Response,
    job_id: uuid.UUID,
    session: AsyncSession = Depends(get_session),
    current_user: User = Depends(get_current_user),
):
    """Get a single active job by ID."""
    cache_control = "private, no-cache"
    payload = await get_active_job(session, job_id)
    if payload is None:
        raise HTTPException(status_code=404, detail="Job not found")
    etag = build_weak_etag(payload)
    if etag_matches(request.headers.get("if-none-match"), etag):
        return not_modified_response(etag=etag, cache_control=cache_control)
    response.headers["Cache-Control"] = cache_control
    response.headers["ETag"] = etag
    return payload
