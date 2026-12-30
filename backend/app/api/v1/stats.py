"""
Public, aggregate-only board statistics for the marketing page.
"""
from typing import Optional

from fastapi import APIRouter, Depends, Request, Response
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_session
from app.core.http_hygiene import build_weak_etag, etag_matches, not_modified_response
from app.core.job_catalog import PUBLIC_STATS_CACHE_SECONDS, get_public_stats
from app.core.rate_limit import limiter
from app.core.redis import get_cache_redis

router = APIRouter()


class PublicStatsResponse(BaseModel):
    active_jobs: int
    added_24h: int
    companies: int
    last_crawl_at: Optional[str] = None


@router.get("/", response_model=PublicStatsResponse)
@limiter.limit("60/minute")
async def public_stats(
    request: Request,
    response: Response,
    session: AsyncSession = Depends(get_session),
    cache_redis=Depends(get_cache_redis),
):
    cache_control = f"public, max-age={PUBLIC_STATS_CACHE_SECONDS}"
    response.headers["Cache-Control"] = cache_control

    stats = await get_public_stats(
        session, cache_redis, cache_seconds=PUBLIC_STATS_CACHE_SECONDS
    )

    etag = build_weak_etag(stats)
    if etag_matches(request.headers.get("if-none-match"), etag):
        return not_modified_response(etag=etag, cache_control=cache_control)
    response.headers["ETag"] = etag
    return stats
