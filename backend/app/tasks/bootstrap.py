"""
One-shot post-migration database bootstrap CLI.

Replaces startup DB counting and Celery enqueueing inside FastAPI `lifespan`
so API replicas boot cleanly without scanning tables or depending on the
Celery broker during rolling restarts.
"""
import asyncio
import logging

from sqlmodel import select

from app.core.database import create_worker_session_ctx
from app.core.datetime_utils import utc_today_start
from app.core.locks import acquire_lock
from app.core.logging_config import configure_logging
from app.core.redis import worker_redis_ctx
from app.models.job import Job
from app.models.news import NewsArticle
from app.tasks.runtime import run_async

logger = logging.getLogger(__name__)


async def bootstrap_if_empty(*, enqueue: bool = True) -> dict[str, bool]:
    """
    Enqueue initial GitHub job crawl and today's Google News crawl if empty.

    Uses O(1) `LIMIT 1` existence checks instead of `COUNT(*)` and closes the
    PostgreSQL session before touching Redis or the Celery broker.
    """
    async with create_worker_session_ctx() as session:
        has_jobs = (
            await session.execute(select(Job.id).limit(1))
        ).scalar_one_or_none() is not None
        has_today_news = (
            await session.execute(
                select(NewsArticle.id)
                .where(NewsArticle.scraped_at >= utc_today_start())
                .limit(1)
            )
        ).scalar_one_or_none() is not None

    github_enqueued = False
    news_enqueued = False

    if has_jobs and has_today_news:
        logger.info("Bootstrap skipped: jobs and today's news are already present")
        return {"github_enqueued": False, "news_enqueued": False}

    async with worker_redis_ctx() as redis:
        if not has_jobs and await acquire_lock(redis, "bootstrap:initial_github_scrape", 300):
            if enqueue:
                from app.tasks.job_tasks import scrape_github

                await asyncio.to_thread(scrape_github.delay)
            github_enqueued = True
            logger.info("Enqueued initial GitHub scrape bootstrap")

        if not has_today_news and await acquire_lock(redis, "bootstrap:daily_google_news", 300):
            if enqueue:
                from app.tasks.news_tasks import scrape_google_news

                await asyncio.to_thread(scrape_google_news.delay)
            news_enqueued = True
            logger.info("Enqueued daily Google News bootstrap")

    return {"github_enqueued": github_enqueued, "news_enqueued": news_enqueued}


def main() -> int:
    configure_logging()
    result = run_async(bootstrap_if_empty, timeout=60)
    logger.info("Bootstrap completed: %s", result)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
