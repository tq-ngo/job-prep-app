import asyncio
import hashlib
import json
import logging
import uuid
from typing import List, Literal, Optional

from fastapi import APIRouter, Body, Depends, Header, HTTPException, Query, Request, Response
from pydantic import BaseModel, Field
from redis.exceptions import RedisError
from sqlalchemy import Text, and_, case, inspect as sa_inspect, or_, type_coerce, update
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import defer
from sqlmodel import func, select

from app.api.v1.auth import get_current_user, require_admin, require_csrf
from app.core.database import get_session
from app.core.http_hygiene import (
    IdempotencyGuard,
    build_weak_etag,
    etag_matches,
    not_modified_response,
)
from app.core.rate_limit import limiter
from app.core.redis import get_cache_redis
from app.core.task_owner import record_task_owner
from app.models.job import Job
from app.models.users import User
from app.schemas.job import JobListItem, JobListResponse, JobRead
from app.scraping.db_sync import JOBS_COUNT_VERSION_KEY
from app.scraping.sponsorship import classify_sponsorship
from app.tasks.job_tasks import process_raw_jobs_batch, scrape_github, scrape_linkedin

logger = logging.getLogger(__name__)
router = APIRouter()

POPULAR_TECH_SKILLS = [
    "Python", "React", "TypeScript", "JavaScript", "Java", "C++", "Go", "Rust",
    "C", "SQL", "PostgreSQL", "AWS", "Docker", "Kubernetes", "Linux", "Node.js",
    "GraphQL", "Next.js", "Tailwind CSS", "Redis", "Kafka", "PyTorch", "TensorFlow",
    "Spark", "FastAPI", "Django", "Flask", "Spring Boot", "Git", "CI/CD", "GCP",
    "Azure", "Terraform", "MongoDB", "NoSQL", "Pandas", "NumPy", "Swift", "Kotlin",
    "Android", "iOS", "Microservices", "REST APIs", "System Design", "Distributed Systems"
]

_CANONICAL_SKILLS = {skill.lower(): skill for skill in POPULAR_TECH_SKILLS}


def _skill_variants(raw_skill: str) -> List[str]:
    """Return deduplicated casing variants for GIN-indexed JSONB `@>` matching."""
    cleaned = raw_skill.strip()
    if not cleaned:
        return []
    candidates = [
        cleaned,
        _CANONICAL_SKILLS.get(cleaned.lower(), ""),
        cleaned.lower(),
        cleaned.upper(),
        cleaned.title(),
    ]
    seen: set[str] = set()
    variants: List[str] = []
    for cand in candidates:
        if cand and cand not in seen:
            seen.add(cand)
            variants.append(cand)
    return variants


def _escape_like(value: str) -> str:
    return value.strip().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def build_job_filters(
    *,
    is_postgres: bool,
    source: Optional[str] = None,
    is_remote: Optional[bool] = None,
    min_salary: Optional[int] = None,
    q: Optional[str] = None,
    category: Optional[str] = None,
    work_type: Optional[str] = None,
    sponsorship: Optional[str] = None,
    skill: Optional[str] = None,
) -> tuple[list, dict]:
    """
    Build shared SQLAlchemy WHERE filters for active, canonical jobs.

    Used by both `/api/v1/jobs/` and `/api/v1/search/semantic` so filter
    semantics (sponsorship normalization, work_type, JSONB skill matching)
    cannot drift across endpoints.
    """
    filters: list = [Job.is_active == True, Job.canonical_id.is_(None)]  # noqa: E712

    if source:
        filters.append(Job.source == source)

    if is_remote is not None:
        filters.append(Job.is_remote == is_remote)

    if work_type:
        wt = work_type.lower().strip()
        if wt == "remote":
            filters.append(or_(Job.is_remote == True, Job.location.ilike("%remote%")))  # noqa: E712
        elif wt == "hybrid":
            filters.append(or_(Job.location.ilike("%hybrid%"), Job.title.ilike("%hybrid%")))
        else:
            filters.append(
                and_(
                    or_(Job.is_remote == False, Job.is_remote.is_(None)),  # noqa: E712
                    or_(
                        Job.location.is_(None),
                        and_(~Job.location.ilike("%remote%"), ~Job.location.ilike("%hybrid%")),
                    ),
                )
            )

    normalized_sponsorship = None
    if sponsorship:
        sp = sponsorship.lower().strip()
        if sp in ("sponsorship_available", "f1_eligible", "cpt_opt", "h1b"):
            normalized_sponsorship = "sponsorship_available"
        elif sp in ("requires_citizenship", "citizenship"):
            normalized_sponsorship = "citizenship"
        elif sp in ("no_sponsorship", "not_sponsored", "none"):
            normalized_sponsorship = "no_sponsorship"
        else:
            raise HTTPException(status_code=422, detail=f"Invalid sponsorship filter: {sponsorship!r}")
        filters.append(Job.sponsorship_status == normalized_sponsorship)

    sk_clean = None
    if skill and skill.strip():
        sk_clean = _escape_like(skill)
        if is_postgres:
            skill_clauses = [type_coerce(Job.skills, JSONB).contains([v]) for v in _skill_variants(skill)]
            skill_clauses.append(Job.title.ilike(f"%{sk_clean}%", escape="\\"))
            filters.append(or_(*skill_clauses))
        else:
            filters.append(
                or_(
                    Job.skills.cast(Text).ilike(f'%"{sk_clean}"%', escape="\\"),
                    Job.skills.cast(Text).ilike(f'%{sk_clean}%', escape="\\"),
                    Job.title.ilike(f"%{sk_clean}%", escape="\\"),
                )
            )

    if min_salary is not None:
        filters.append(Job.salary_min >= min_salary)

    search_term = None
    if q and q.strip():
        search_term = _escape_like(q)
        if is_postgres:
            q_clauses = [
                Job.title.ilike(f"%{search_term}%", escape="\\"),
                Job.company.ilike(f"%{search_term}%", escape="\\"),
                *(type_coerce(Job.skills, JSONB).contains([v]) for v in _skill_variants(q)),
            ]
            filters.append(or_(*q_clauses))
        else:
            filters.append(
                or_(
                    Job.title.ilike(f"%{search_term}%", escape="\\"),
                    Job.company.ilike(f"%{search_term}%", escape="\\"),
                    Job.skills.cast(Text).ilike(f'%{search_term}%', escape="\\"),
                )
            )

    if category:
        filters.append(Job.category == category)

    return filters, {
        "search_term": search_term,
        "sk_clean": sk_clean,
        "normalized_sponsorship": normalized_sponsorship,
    }


def _loaded_description(j: Job) -> str:
    """Return description only if already loaded in memory; never trigger a deferred lazy load."""
    state = sa_inspect(j, raiseerr=False)
    if state is not None:
        return state.dict.get("description") or ""
    return getattr(j, "description", None) or ""


def to_job_list_item(j: Job) -> JobListItem:
    """Safely build a JobListItem using loaded attributes and persisted sponsorship status."""
    if j.sponsorship_status is not None or j.sponsorship_label is not None:
        spons_status = j.sponsorship_status
        spons_label = j.sponsorship_label
    else:
        spons = classify_sponsorship(j.title, _loaded_description(j))
        spons_status = spons["status"]
        spons_label = spons["label"]
    loc = (j.location or "").lower()
    wt = "remote" if (j.is_remote or "remote" in loc) else ("hybrid" if "hybrid" in loc else "onsite")
    return JobListItem(
        id=j.id,
        external_id=j.external_id,
        source=j.source,
        source_url=j.source_url,
        title=j.title,
        company=j.company,
        company_domain=getattr(j, "company_domain", None),
        location=j.location,
        apply_url=j.apply_url,
        salary_min=j.salary_min,
        salary_max=j.salary_max,
        salary_currency=j.salary_currency,
        salary_period=j.salary_period,
        category=j.category,
        skills=j.skills,
        seniority_level=j.seniority_level,
        employment_type=j.employment_type,
        is_remote=j.is_remote,
        work_type=wt,
        sponsorship_status=spons_status,
        sponsorship_label=spons_label,
        terms=j.terms,
        posted_at=j.posted_at,
        scraped_at=j.scraped_at,
        enriched_at=j.enriched_at,
        is_active=j.is_active,
    )


def to_job_read(j: Job) -> JobRead:
    """Safely build a JobRead for single-job drawer view with full description."""
    if j.sponsorship_status is not None or j.sponsorship_label is not None:
        spons_status = j.sponsorship_status
        spons_label = j.sponsorship_label
    else:
        spons = classify_sponsorship(j.title, j.description or "")
        spons_status = spons["status"]
        spons_label = spons["label"]
    loc = (j.location or "").lower()
    wt = "remote" if (j.is_remote or "remote" in loc) else ("hybrid" if "hybrid" in loc else "onsite")
    return JobRead(
        id=j.id,
        external_id=j.external_id,
        source=j.source,
        source_url=j.source_url,
        title=j.title,
        company=j.company,
        company_domain=getattr(j, "company_domain", None),
        location=j.location,
        description=j.description,
        apply_url=j.apply_url,
        salary_min=j.salary_min,
        salary_max=j.salary_max,
        salary_currency=j.salary_currency,
        salary_period=j.salary_period,
        category=j.category,
        skills=j.skills,
        seniority_level=j.seniority_level,
        employment_type=j.employment_type,
        is_remote=j.is_remote,
        work_type=wt,
        sponsorship_status=spons_status,
        sponsorship_label=spons_label,
        terms=j.terms,
        posted_at=j.posted_at,
        scraped_at=j.scraped_at,
        enriched_at=j.enriched_at,
        is_active=j.is_active,
    )


@router.get("/skills", response_model=List[str])
@limiter.limit("60/minute")
async def list_skills(
    request: Request,
    response: Response,
    q: Optional[str] = Query(default=None, max_length=50, description="Prefix or keyword to search"),
    limit: int = Query(default=20, ge=1, le=50),
    session: AsyncSession = Depends(get_session),
    current_user: User = Depends(get_current_user),
):
    """Suggests technical skills for autocomplete based on skills extracted from jobs."""
    response.headers["Cache-Control"] = "private, no-store"
    cache_key = "popular_skills_cache"
    cache_redis = None
    cached = None
    try:
        cache_redis = await get_cache_redis()
        cached = await cache_redis.get(cache_key)
    except RedisError as exc:
        logger.warning("Skills cache read failed; querying database: %s", exc)

    if cached:
        all_skills = json.loads(cached)
    else:
        result = await session.execute(
            select(Job.skills)
            .where(Job.is_active == True, Job.canonical_id.is_(None), Job.skills.is_not(None))  # noqa: E712
            .order_by(Job.scraped_at.desc(), Job.id)
            .limit(500)
        )
        seen_lower: dict[str, str] = {}
        for row in result.scalars().all():
            if isinstance(row, list):
                for s in row:
                    if isinstance(s, str):
                        cleaned = s.strip()
                        if cleaned and len(cleaned) <= 40:
                            seen_lower.setdefault(cleaned.lower(), cleaned)
        all_skills = sorted(seen_lower.values(), key=lambda s: s.lower())
        if cache_redis is not None:
            try:
                ttl = 300 if all_skills else 30
                await cache_redis.setex(cache_key, ttl, json.dumps(all_skills))
            except RedisError as exc:
                logger.warning("Skills cache write failed: %s", exc)

    if not q or not q.strip():
        return all_skills[:limit]

    query = q.strip().lower()
    prefix_matches = [s for s in all_skills if s.lower().startswith(query)]
    substr_matches = [s for s in all_skills if query in s.lower() and not s.lower().startswith(query)]
    return (prefix_matches + substr_matches)[:limit]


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
    current_user: User = Depends(get_current_user),
):
    response.headers["Cache-Control"] = "private, no-store"
    offset = (page - 1) * page_size
    bind = session.get_bind()
    is_postgres = bind is not None and bind.dialect.name == "postgresql"
    filters, meta = build_job_filters(
        is_postgres=is_postgres,
        source=source,
        is_remote=is_remote,
        min_salary=min_salary,
        q=q,
        category=category,
        work_type=work_type,
        sponsorship=sponsorship,
        skill=skill,
    )
    search_term = meta["search_term"]
    sk_clean = meta["sk_clean"]
    normalized_sponsorship = meta["normalized_sponsorship"]

    query = select(Job).options(defer(Job.embedding), defer(Job.description)).where(*filters)
    count_query = select(func.count(Job.id)).where(*filters)

    MAX_UI_JOBS = 500
    # Hash structured JSON (excluding sort_by, which never changes COUNT(*))
    # and embed an O(1) version counter so invalidation never calls KEYS.
    filter_payload = json.dumps(
        {
            "source": source,
            "is_remote": is_remote,
            "min_salary": min_salary,
            "q": search_term,
            "category": category,
            "work_type": work_type,
            "sponsorship": normalized_sponsorship,
            "skill": sk_clean,
        },
        sort_keys=True,
    )
    filter_digest = hashlib.sha256(filter_payload.encode("utf-8")).hexdigest()[:32]

    cache_redis = None
    cache_key = None
    cached_total = None
    try:
        cache_redis = await get_cache_redis()
        ver = await cache_redis.get(JOBS_COUNT_VERSION_KEY) or "0"
        cache_key = f"jobs_count:v{ver}:{filter_digest}"
        cached_total = await cache_redis.get(cache_key)
    except RedisError as exc:
        logger.warning("Jobs count cache read failed; querying database: %s", exc)

    if cached_total is not None:
        raw_total = int(cached_total)
    else:
        count_result = await session.execute(count_query)
        raw_total = count_result.scalar() or 0
        if cache_redis is not None and cache_key is not None:
            try:
                await cache_redis.set(cache_key, raw_total, ex=30)
            except RedisError as exc:
                logger.warning("Jobs count cache write failed: %s", exc)

    total = min(raw_total, MAX_UI_JOBS)
    capped = raw_total > MAX_UI_JOBS
    pages = (total + page_size - 1) // page_size if total > 0 else 1

    if offset >= total:
        return JobListResponse(
            items=[],
            total=total,
            page=page,
            page_size=page_size,
            pages=pages,
            capped=capped,
        )

    remaining = total - offset
    if sort_by == "relevance":
        if search_term:
            query = query.order_by(
                case((Job.title.ilike(f"%{search_term}%", escape="\\"), 1), else_=2),
                Job.posted_at.desc().nulls_last(),
                Job.id,
            )
        else:
            query = query.order_by(
                case((Job.category == "FAANG+", 1), (Job.category == "Quant", 2), else_=3),
                Job.posted_at.desc().nulls_last(),
                Job.id,
            )
    else:
        query = query.order_by(Job.posted_at.desc().nulls_last(), Job.id)

    query = query.offset(offset).limit(min(page_size, remaining))

    jobs_result = await session.execute(query)
    jobs = jobs_result.scalars().all()
    items = [to_job_list_item(j) for j in jobs]

    return JobListResponse(
        items=items,
        total=total,
        page=page,
        page_size=page_size,
        pages=pages,
        capped=capped,
    )


@router.post("/scrape/{source}", status_code=202)
@limiter.limit("10/minute")
async def trigger_scrape(
    request: Request,
    response: Response,
    source: str,
    idempotency_key: Optional[str] = Header(default=None, alias="Idempotency-Key"),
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

    guard = IdempotencyGuard(
        scope="jobs_scrape",
        user_id=current_user.id,
        idempotency_key=idempotency_key,
        fingerprint_payload={"source": source},
    )
    replay = await guard.begin()
    if replay is not None:
        if replay.location:
            response.headers["Location"] = replay.location
        return replay.body

    try:
        if source == "all":
            task_ids = []
            for src_name, src_task in task_map.items():
                if src_name == "github":
                    task = await asyncio.to_thread(src_task.delay)
                else:
                    task = await asyncio.to_thread(
                        src_task.delay,
                        "https://www.linkedin.com/jobs/search/?keywords=software+engineer+intern",
                    )
                task_ids.append({"source": src_name, "task_id": task.id})
            await record_task_owner([t["task_id"] for t in task_ids], current_user.id)
            combined_task_id = ",".join([t["task_id"] for t in task_ids])
            status_url = f"/api/v1/tasks/{combined_task_id}"
            body = {
                "status": "accepted",
                "task_id": combined_task_id,
                "tasks": task_ids,
                "message": f"Triggered {len(task_ids)} scrapers (each will self-skip if already running)",
                "status_url": status_url,
            }
        else:
            if source == "linkedin":
                task = await asyncio.to_thread(
                    task_map[source].delay,
                    "https://www.linkedin.com/jobs/search/?keywords=software+engineer+intern",
                )
            else:
                task = await asyncio.to_thread(task_map[source].delay)
            await record_task_owner([task.id], current_user.id)
            status_url = f"/api/v1/tasks/{task.id}"
            body = {
                "status": "accepted",
                "task_id": task.id,
                "message": f"Scraping {source} in background (will self-skip if already running)",
                "status_url": status_url,
            }
    except Exception:
        await guard.release()
        raise

    await guard.complete(body=body, location=status_url)
    response.headers["Location"] = status_url
    return body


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
    filters = [Job.scrape_status == "failed"]
    if active_only:
        filters.append(Job.is_active == True)  # noqa: E712
    if source:
        filters.append(Job.source == source)

    total = (await session.execute(select(func.count(Job.id)).where(*filters))).scalar_one()
    pages = (total + page_size - 1) // page_size if total > 0 else 1
    offset = (page - 1) * page_size
    if offset >= total:
        return JobListResponse(items=[], total=total, page=page, page_size=page_size, pages=pages)

    stmt = (
        select(Job)
        .options(defer(Job.embedding), defer(Job.description))
        .where(*filters)
        .order_by(Job.scraped_at.desc(), Job.id)
        .offset(offset)
        .limit(page_size)
    )
    rows = (await session.execute(stmt)).scalars().all()
    return JobListResponse(
        items=[to_job_list_item(j) for j in rows],
        total=total,
        page=page,
        page_size=page_size,
        pages=pages,
    )


@router.post("/failed/retry")
@limiter.limit("20/minute")
async def retry_failed_jobs(
    request: Request,
    response: Response,
    payload: FailedJobsRetryRequest = Body(default_factory=FailedJobsRetryRequest),
    session: AsyncSession = Depends(get_session),
    current_user: User = Depends(require_admin),
    _: None = Depends(require_csrf),
):
    """Move failed jobs back to `raw` and optionally enqueue a batch enrichment run."""
    filters = [Job.scrape_status == "failed", Job.is_active == True]  # noqa: E712
    if payload.job_ids:
        filters.append(Job.id.in_(payload.job_ids))

    candidate_ids = (
        await session.execute(
            select(Job.id)
            .where(*filters)
            .order_by(Job.scraped_at.desc(), Job.id)
            .limit(payload.limit)
        )
    ).scalars().all()

    if not candidate_ids:
        return {"requeued": 0, "job_ids": [], "task_id": None, "status_url": None}

    updated_ids = (
        await session.execute(
            update(Job)
            .where(Job.id.in_(candidate_ids), Job.scrape_status == "failed")
            .values(scrape_status="raw", queued_at=None)
            .returning(Job.id)
        )
    ).scalars().all()
    await session.commit()

    task_id = None
    status_url = None
    if updated_ids and payload.enqueue:
        batch_size = min(max(len(updated_ids), 1), 100)
        task = await asyncio.to_thread(process_raw_jobs_batch.delay, batch_size)
        await record_task_owner([task.id], current_user.id)
        task_id = task.id
        status_url = f"/api/v1/tasks/{task.id}"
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
    job = await session.get(Job, job_id)
    if not job or not job.is_active:
        raise HTTPException(status_code=404, detail="Job not found")
    payload = to_job_read(job)
    etag = build_weak_etag(payload)
    if etag_matches(request.headers.get("if-none-match"), etag):
        return not_modified_response(etag=etag, cache_control=cache_control)
    response.headers["Cache-Control"] = cache_control
    response.headers["ETag"] = etag
    return payload
