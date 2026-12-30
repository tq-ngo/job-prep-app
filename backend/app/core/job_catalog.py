"""Deep job catalog module: visibility predicates, dialect-aware filtering, queries, and DTO mapping."""

from __future__ import annotations

import hashlib
import json
import logging
import uuid
from datetime import timedelta
from typing import Any, List, Optional

from redis.exceptions import RedisError
from sqlalchemy import Text, and_, case, inspect as sa_inspect, or_, type_coerce
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import defer
from sqlmodel import func, select

from app.core.cache import get_or_load_json
from app.core.datetime_utils import utc_now
from app.models.job import Job
from app.schemas.job import JobListItem, JobListResponse, JobRead
from app.scraping.db_sync import JOBS_COUNT_VERSION_KEY
from app.scraping.sponsorship import classify_sponsorship

logger = logging.getLogger(__name__)

ACTIVE_CANONICAL_FILTERS = (Job.is_active == True, Job.canonical_id.is_(None))  # noqa: E712

MAX_UI_JOBS = 500
SKILLS_CACHE_KEY = "popular_skills_cache"
PUBLIC_STATS_CACHE_KEY = "public:stats"
PUBLIC_STATS_CACHE_SECONDS = 60

POPULAR_TECH_SKILLS = [
    "Python", "React", "TypeScript", "JavaScript", "Java", "C++", "Go", "Rust",
    "C", "SQL", "PostgreSQL", "AWS", "Docker", "Kubernetes", "Linux", "Node.js",
    "GraphQL", "Next.js", "Tailwind CSS", "Redis", "Kafka", "PyTorch", "TensorFlow",
    "Spark", "FastAPI", "Django", "Flask", "Spring Boot", "Git", "CI/CD", "GCP",
    "Azure", "Terraform", "MongoDB", "NoSQL", "Pandas", "NumPy", "Swift", "Kotlin",
    "Android", "iOS", "Microservices", "REST APIs", "System Design", "Distributed Systems",
]

_CANONICAL_SKILLS = {skill.lower(): skill for skill in POPULAR_TECH_SKILLS}

_SPONSORSHIP_ALIASES = {
    "sponsorship_available": "sponsorship_available",
    "f1_eligible": "sponsorship_available",
    "cpt_opt": "sponsorship_available",
    "h1b": "sponsorship_available",
    "requires_citizenship": "citizenship",
    "citizenship": "citizenship",
    "no_sponsorship": "no_sponsorship",
    "not_sponsored": "no_sponsorship",
    "none": "no_sponsorship",
}


class InvalidJobFilterError(ValueError):
    """Raised when a caller supplies an unsupported job filter value."""


def is_postgres_session(session: AsyncSession) -> bool:
    """Return True when the session's bound dialect is PostgreSQL."""
    bind = session.get_bind()
    return bind is not None and bind.dialect.name == "postgresql"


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
    filters: list = list(ACTIVE_CANONICAL_FILTERS)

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
        normalized_sponsorship = _SPONSORSHIP_ALIASES.get(sp)
        if normalized_sponsorship is None:
            raise InvalidJobFilterError(f"Invalid sponsorship filter: {sponsorship!r}")
        filters.append(Job.sponsorship_status == normalized_sponsorship)

    sk_clean = None
    if skill and skill.strip():
        sk_clean = _escape_like(skill)
        if is_postgres:
            skill_clauses = [
                type_coerce(Job.skills, JSONB).contains([v]) for v in _skill_variants(skill)
            ]
            skill_clauses.append(Job.title.ilike(f"%{sk_clean}%", escape="\\"))
            filters.append(or_(*skill_clauses))
        else:
            filters.append(
                or_(
                    Job.skills.cast(Text).ilike(f'%"{sk_clean}"%', escape="\\"),
                    Job.skills.cast(Text).ilike(f"%{sk_clean}%", escape="\\"),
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
                    Job.skills.cast(Text).ilike(f"%{search_term}%", escape="\\"),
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


def _job_base_fields(j: Job, *, include_description: bool) -> dict[str, Any]:
    """Single source of truth for Job -> JobListItem/JobRead field projection."""
    if j.sponsorship_status is not None or j.sponsorship_label is not None:
        spons_status = j.sponsorship_status
        spons_label = j.sponsorship_label
    else:
        desc = (j.description or "") if include_description else _loaded_description(j)
        spons = classify_sponsorship(j.title, desc)
        spons_status = spons["status"]
        spons_label = spons["label"]

    loc = (j.location or "").lower()
    work_type = (
        "remote"
        if (j.is_remote or "remote" in loc)
        else ("hybrid" if "hybrid" in loc else "onsite")
    )

    return {
        "id": j.id,
        "external_id": j.external_id,
        "source": j.source,
        "source_url": j.source_url,
        "title": j.title,
        "company": j.company,
        "company_domain": getattr(j, "company_domain", None),
        "location": j.location,
        "apply_url": j.apply_url,
        "salary_min": j.salary_min,
        "salary_max": j.salary_max,
        "salary_currency": j.salary_currency,
        "salary_period": j.salary_period,
        "category": j.category,
        "skills": j.skills,
        "seniority_level": j.seniority_level,
        "employment_type": j.employment_type,
        "is_remote": j.is_remote,
        "work_type": work_type,
        "sponsorship_status": spons_status,
        "sponsorship_label": spons_label,
        "terms": j.terms,
        "posted_at": j.posted_at,
        "scraped_at": j.scraped_at,
        "enriched_at": j.enriched_at,
        "is_active": j.is_active,
    }


def to_job_list_item(j: Job) -> JobListItem:
    """Safely build a JobListItem using loaded attributes and persisted sponsorship status."""
    return JobListItem(**_job_base_fields(j, include_description=False))


def to_job_read(j: Job) -> JobRead:
    """Safely build a JobRead for single-job drawer view with full description."""
    return JobRead(**_job_base_fields(j, include_description=True), description=j.description)


async def suggest_skills(
    session: AsyncSession,
    cache_redis: Optional[Any],
    *,
    q: Optional[str] = None,
    limit: int = 20,
) -> List[str]:
    """Return autocomplete skills from recent active canonical jobs, cached fail-open."""

    async def _load_skills() -> List[str]:
        result = await session.execute(
            select(Job.skills)
            .where(*ACTIVE_CANONICAL_FILTERS, Job.skills.is_not(None))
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
        return sorted(seen_lower.values(), key=lambda s: s.lower())

    all_skills = await get_or_load_json(
        cache_redis,
        SKILLS_CACHE_KEY,
        ttl=lambda skills: 300 if skills else 30,
        loader=_load_skills,
        label="Skills cache",
    )

    if not q or not q.strip():
        return all_skills[:limit]

    query = q.strip().lower()
    prefix_matches = [s for s in all_skills if s.lower().startswith(query)]
    substr_matches = [s for s in all_skills if query in s.lower() and not s.lower().startswith(query)]
    return (prefix_matches + substr_matches)[:limit]


async def list_active_jobs(
    session: AsyncSession,
    cache_redis: Optional[Any],
    *,
    page: int = 1,
    page_size: int = 30,
    source: Optional[str] = None,
    is_remote: Optional[bool] = None,
    min_salary: Optional[int] = None,
    q: Optional[str] = None,
    category: Optional[str] = None,
    work_type: Optional[str] = None,
    sponsorship: Optional[str] = None,
    skill: Optional[str] = None,
    sort_by: str = "date",
) -> JobListResponse:
    """Query paginated active canonical jobs with versioned fail-open count caching."""
    offset = (page - 1) * page_size
    is_postgres = is_postgres_session(session)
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

    effective_cache = cache_redis
    ver = "0"
    if effective_cache is not None:
        try:
            ver = await effective_cache.get(JOBS_COUNT_VERSION_KEY) or "0"
        except RedisError as exc:
            logger.warning("Jobs count version read failed; bypassing cache: %s", exc)
            effective_cache = None

    cache_key = f"jobs_count:v{ver}:{filter_digest}"

    async def _load_count() -> int:
        count_result = await session.execute(count_query)
        return int(count_result.scalar() or 0)

    raw_total = int(
        await get_or_load_json(
            effective_cache,
            cache_key,
            ttl=30,
            loader=_load_count,
            label="Jobs count cache",
        )
    )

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


async def list_failed_jobs(
    session: AsyncSession,
    *,
    page: int = 1,
    page_size: int = 30,
    source: Optional[str] = None,
    active_only: bool = True,
) -> JobListResponse:
    """Query paginated jobs whose AI enrichment entered `scrape_status='failed'`."""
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


async def get_active_job(session: AsyncSession, job_id: uuid.UUID) -> Optional[JobRead]:
    """Load a single active job as JobRead, or None if missing or inactive."""
    job = await session.get(Job, job_id)
    if not job or not job.is_active:
        return None
    return to_job_read(job)


async def get_public_stats(
    session: AsyncSession,
    cache_redis: Optional[Any],
    *,
    cache_seconds: int = PUBLIC_STATS_CACHE_SECONDS,
) -> dict[str, Any]:
    """Compute public aggregate board stats over active canonical jobs, cached fail-open."""

    async def _load_stats() -> dict[str, Any]:
        since = utc_now() - timedelta(hours=24)
        active, added_24h, last_crawl, companies = (
            await session.execute(
                select(
                    func.count(Job.id),
                    func.count(Job.id).filter(Job.first_seen_at >= since),
                    func.max(Job.scraped_at),
                    func.count(func.distinct(Job.company)),
                ).where(*ACTIVE_CANONICAL_FILTERS)
            )
        ).one()
        return {
            "active_jobs": active or 0,
            "added_24h": added_24h or 0,
            "companies": companies or 0,
            "last_crawl_at": last_crawl.isoformat() if last_crawl else None,
        }

    return await get_or_load_json(
        cache_redis,
        PUBLIC_STATS_CACHE_KEY,
        ttl=cache_seconds,
        loader=_load_stats,
        label="Stats cache",
    )
