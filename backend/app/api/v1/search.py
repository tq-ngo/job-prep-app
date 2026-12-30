import hashlib
import logging
from typing import Literal, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from redis.exceptions import RedisError
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import defer
from sqlmodel import func, select

from app.ai.embedder import generate_embedding
from app.ai.gemini_client import (
    GeminiTransientError,
    acquire_gemini_slots,
    set_daily_quota_cooldown,
)
from app.api.v1.auth import get_current_user
from app.config import settings
from app.core.cache import get_or_load_json
from app.core.database import get_session
from app.core.job_catalog import (
    InvalidJobFilterError,
    build_job_filters,
    is_postgres_session,
    to_job_list_item,
)
from app.core.rate_limit import limiter
from app.core.redis import get_cache_redis, get_redis_pool, get_state_redis  # noqa: F401
from app.models.job import Job
from app.models.users import User
from app.schemas.job import JobListResponse

logger = logging.getLogger(__name__)

router = APIRouter()

_EMBED_CACHE_PREFIX = "emb:q:"
_EMBED_CACHE_TTL = 24 * 3600
_MAX_SEMANTIC_PAGES = 20


def _normalize_query(query_text: str) -> str:
    return " ".join(query_text.lower().split())


async def _query_embedding(
    query_text: str,
    *,
    cache_redis=None,
    state_redis=None,
) -> list[float]:
    normalized = _normalize_query(query_text)
    key = (
        f"{_EMBED_CACHE_PREFIX}{settings.EMBEDDING_MODEL}:"
        f"{hashlib.sha256(normalized.encode()).hexdigest()}"
    )
    if cache_redis is None:
        try:
            cache_redis = await get_cache_redis()
        except RedisError as exc:
            logger.warning("Embedding cache init failed; continuing without cache: %s", exc)
            cache_redis = None

    async def _load_embedding() -> list[float]:
        resolved_state = state_redis if state_redis is not None else await get_redis_pool()
        await acquire_gemini_slots(resolved_state, 1, priority="search")
        try:
            embedding = await generate_embedding(normalized, task_type="RETRIEVAL_QUERY")
        except GeminiTransientError as exc:
            if exc.is_daily_quota:
                await set_daily_quota_cooldown(
                    resolved_state, exc.retry_after or 900, scope="search"
                )
            raise
        return list(embedding)

    return await get_or_load_json(
        cache_redis,
        key,
        ttl=_EMBED_CACHE_TTL,
        loader=_load_embedding,
        label="Embedding cache",
    )


@router.get("/semantic", response_model=JobListResponse)
@limiter.limit("10/minute")
async def semantic_search(
    request: Request,
    response: Response,
    query_text: str = Query(
        ...,
        min_length=2,
        max_length=200,
        description="E.g., 'A frontend job using React and Tailwind' or paste a resume snippet",
    ),
    page: int = Query(default=1, ge=1, le=_MAX_SEMANTIC_PAGES),
    page_size: int = Query(default=20, ge=1, le=50),
    source: Optional[Literal["github", "linkedin"]] = Query(default=None, description="Filter by source"),
    is_remote: Optional[bool] = Query(default=None),
    min_salary: Optional[int] = Query(default=None, ge=0, le=10_000_000),
    category: Optional[Literal["FAANG+", "Quant", "Others"]] = Query(default=None, description="Filter by category"),
    work_type: Optional[Literal["remote", "hybrid", "onsite"]] = Query(default=None, description="Filter by work type"),
    sponsorship: Optional[str] = Query(default=None, max_length=32, description="Filter by sponsorship"),
    skill: Optional[str] = Query(default=None, max_length=50, description="Filter by technical skill"),
    session: AsyncSession = Depends(get_session),
    cache_redis=Depends(get_cache_redis),
    state_redis=Depends(get_state_redis),
    current_user: User = Depends(get_current_user),
):
    """
    Semantic Vector Search powered by pgvector.
    """
    response.headers["Cache-Control"] = "private, no-store"

    normalized = _normalize_query(query_text)
    if len(normalized) < 2:
        raise HTTPException(
            status_code=422,
            detail="Query must contain at least 2 non-whitespace characters",
        )

    is_postgres = is_postgres_session(session)
    try:
        filters, _ = build_job_filters(
            is_postgres=is_postgres,
            source=source,
            is_remote=is_remote,
            min_salary=min_salary,
            category=category,
            work_type=work_type,
            sponsorship=sponsorship,
            skill=skill,
        )
    except InvalidJobFilterError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    if not settings.GEMINI_API_KEY:
        raise HTTPException(status_code=503, detail="Semantic search is not configured")

    try:
        query_embedding = await _query_embedding(
            normalized, cache_redis=cache_redis, state_redis=state_redis
        )
    except GeminiTransientError as exc:
        logger.warning("Query embedding throttled: %s", exc)
        headers = {"Retry-After": str(exc.retry_after)} if exc.retry_after else None
        raise HTTPException(
            status_code=503, detail="Semantic search is busy, try again shortly", headers=headers
        )
    except Exception:
        logger.exception("Query embedding failed")
        raise HTTPException(status_code=503, detail="Semantic search is unavailable")

    offset = (page - 1) * page_size

    # Raise HNSW ef_search on Postgres (higher when post-filters are active).
    if is_postgres:
        has_extra_filters = len(filters) > 2
        ef_search = 200 if has_extra_filters else 100
        await session.execute(text(f"SET LOCAL hnsw.ef_search = {ef_search}"))

    stmt = (
        select(Job)
        .options(defer(Job.embedding), defer(Job.description))
        .where(*filters)
        .where(Job.embedding != None)  # noqa: E711
        .order_by(Job.embedding.cosine_distance(query_embedding))
        .offset(offset)
        .limit(page_size)
    )

    count_stmt = (
        select(func.count(Job.id))
        .where(*filters)
        .where(Job.embedding != None)  # noqa: E711
    )

    jobs_result = await session.execute(stmt)
    count_result = await session.execute(count_stmt)

    jobs = jobs_result.scalars().all()
    raw_total = count_result.scalar() or 0
    max_total = _MAX_SEMANTIC_PAGES * page_size
    total = min(raw_total, max_total)
    pages = max(1, (total + page_size - 1) // page_size) if total > 0 else 1
    items = [to_job_list_item(j) for j in jobs]

    return JobListResponse(
        items=items,
        total=total,
        page=page,
        page_size=page_size,
        pages=pages,
        capped=raw_total > max_total,
    )
