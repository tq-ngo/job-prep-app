import asyncio
import hashlib
import html as html_lib
import logging
import random
import re
import uuid
from datetime import datetime, timedelta
from email.utils import parsedate_to_datetime
from typing import Dict, List, Optional
from urllib.parse import urlparse

from app.config import settings
from app.core.datetime_utils import as_utc, utc_now, utc_today_start
from app.core.events import (
    NEWS_KIND_CREATED,
    NEWS_KIND_FAILED,
    NEWS_KIND_PRUNED,
    NEWS_KIND_SUMMARIZED,
    news_event_payload,
    publish_news_event,
)
from app.tasks.celery_app import celery_app
from app.tasks.runtime import HARD_LIMIT_GRACE, run_async

logger = logging.getLogger(__name__)

NEWS_CRAWL_TIMEOUT = 600
GOOGLE_NEWS_TIMEOUT = 900
NEWS_LOCK_TTL_SECONDS = 1800
MAX_GOOGLE_NEWS_STORIES = 15
MAX_SUMMARY_THROTTLE_RETRIES = 5
STUCK_NEWS_AFTER_MINUTES = 15
NEWS_QUEUE_DEPTH_MINUTES = 2

GOOGLE_NEWS_FEEDS = (
    "https://news.google.com/rss/search?q=(%22software+engineering%22+OR+%22artificial+intelligence%22+OR+%22cloud+computing%22+OR+cybersecurity+OR+semiconductor+OR+OpenAI+OR+Anthropic+OR+%22tech+startup%22+OR+programming)+when:1d&hl=en-US&gl=US&ceid=US:en",
    "https://news.google.com/rss/headlines/section/topic/TECHNOLOGY?hl=en-US&gl=US&ceid=US:en",
)

_NON_TECH_NOISE_RE = re.compile(
    r"\b(wordle|connections\s+hints?|strands\s+hints?|mini\s+crossword|black\s+friday\s+deals?|cyber\s+monday\s+deals?)\b",
    re.IGNORECASE,
)


async def _best_effort_publish_news(payload: dict) -> None:
    from app.core.redis import worker_redis_ctx

    try:
        async with worker_redis_ctx() as redis:
            await publish_news_event(redis, payload)
    except Exception as exc:
        logger.warning("Failed to publish news SSE event (%s): %s", payload.get("kind"), exc)


async def purge_old_news(session, today_start: Optional[datetime] = None) -> int:
    """Delete articles scraped prior to the current UTC calendar day."""
    from sqlalchemy import delete
    from app.models.news import NewsArticle

    cutoff = today_start or utc_today_start()
    result = await session.execute(
        delete(NewsArticle).where(NewsArticle.scraped_at < cutoff).returning(NewsArticle.id)
    )
    deleted_ids = result.fetchall()
    await session.commit()
    count = len(deleted_ids)
    if count:
        logger.info("Pruned %d news articles from previous days", count)
        await _best_effort_publish_news({"kind": NEWS_KIND_PRUNED, "count": count})
    return count


def parse_google_news_rss(
    xml_text: str,
    *,
    today_start: Optional[datetime] = None,
    limit: int = MAX_GOOGLE_NEWS_STORIES,
) -> List[Dict[str, Optional[str]]]:
    """Parse Google News RSS items from today (UTC), deduplicating by link."""
    from bs4 import BeautifulSoup

    if not xml_text or not xml_text.strip():
        return []

    cutoff = today_start or utc_today_start()
    soup = BeautifulSoup(xml_text, "xml")
    items: List[Dict[str, Optional[str]]] = []
    seen_links: set[str] = set()

    for item in soup.find_all("item"):
        title_el = item.find("title")
        link_el = item.find("link")
        if not title_el or not link_el:
            continue
        title = title_el.get_text(strip=True)
        link = link_el.get_text(strip=True)
        if not title or not link or link in seen_links:
            continue
        if _NON_TECH_NOISE_RE.search(title):
            continue

        pub_str = item.find("pubDate").get_text(strip=True) if item.find("pubDate") else ""
        published_at: Optional[datetime] = None
        if pub_str:
            try:
                published_at = as_utc(parsedate_to_datetime(pub_str))
            except (TypeError, ValueError):
                published_at = None

        # Only keep stories published today (UTC); drop older RSS entries.
        if published_at is not None and published_at < cutoff:
            continue

        source_el = item.find("source")
        source_name = source_el.get_text(strip=True) if source_el else None
        source_url = source_el.get("url") if source_el else None

        desc_raw = item.find("description").get_text() if item.find("description") else ""
        desc_text = ""
        if desc_raw:
            desc_soup = BeautifulSoup(desc_raw, "html.parser")
            desc_text = desc_soup.get_text(" ", strip=True)

        seen_links.add(link)
        items.append(
            {
                "title": title,
                "link": link,
                "published_at": published_at.isoformat() if published_at else None,
                "source_name": source_name,
                "source_url": source_url,
                "snippet": desc_text,
            }
        )
        if len(items) >= limit:
            break

    return items


def _looks_like_google_news_shell(html: str, url: str = "") -> bool:
    """Detect Google News JS redirect / consent shells that lack article content."""
    lower = html.lower()
    host = (urlparse(url).hostname or "").lower()
    if host == "news.google.com" or host.endswith(".news.google.com"):
        if "<article" not in lower or "<title>google news</title>" in lower:
            return True
    if "<title>google news</title>" in lower:
        return True
    if "enable javascript" in lower and "<article" not in lower:
        return True
    return False


def _build_rss_fallback_html(item: Dict[str, Optional[str]]) -> str:
    """Construct clean HTML from RSS metadata when the target site blocks scraping."""
    safe_title = html_lib.escape(item.get("title") or "Technology News")
    safe_source = html_lib.escape(item.get("source_name") or "Google News")
    safe_snippet = html_lib.escape(item.get("snippet") or safe_title)
    pub = html_lib.escape(item.get("published_at") or utc_now().isoformat())
    return (
        "<!doctype html><html><head>"
        f"<meta property='og:title' content='{safe_title}'/>"
        f"<meta property='article:published_time' content='{pub}'/>"
        f"<meta name='author' content='{safe_source}'/>"
        f"<meta name='description' content='{safe_snippet}'/>"
        "</head><body><article>"
        f"<h1>{safe_title}</h1>"
        f"<p>{safe_snippet}</p>"
        f"<p>Reported by {safe_source}.</p>"
        "</article></body></html>"
    )


async def save_article_and_queue_summary(url: str, html: str, session):
    """Persist an article, emit a live SSE creation event, and claim+queue summarization."""
    from sqlalchemy import update
    from app.models.news import NewsArticle
    from app.scraping.news_parser import process_and_save_article

    article = await process_and_save_article(url, html, session)
    if article is None:
        return None

    claim_iso: Optional[str] = None
    if article.enriched_at is None and article.summary_status in ("raw", "failed"):
        claim_ts = utc_now()
        claimed = (
            await session.execute(
                update(NewsArticle)
                .where(
                    NewsArticle.id == article.id,
                    NewsArticle.enriched_at.is_(None),
                    NewsArticle.summary_status.in_(("raw", "failed")),
                )
                .values(summary_status="queued", queued_at=claim_ts)
                .returning(NewsArticle)
            )
        ).scalar_one_or_none()
        await session.commit()
        if claimed is not None:
            article = claimed
            claim_iso = as_utc(claim_ts).isoformat()

    await _best_effort_publish_news(news_event_payload(article, NEWS_KIND_CREATED))

    if claim_iso is not None:
        try:
            await asyncio.to_thread(summarize_article.delay, str(article.id), claim_iso)
        except Exception:
            await session.execute(
                update(NewsArticle)
                .where(
                    NewsArticle.id == article.id,
                    NewsArticle.summary_status == "queued",
                    NewsArticle.queued_at == as_utc(datetime.fromisoformat(claim_iso)),
                )
                .values(summary_status="raw", queued_at=None)
            )
            await session.commit()
            raise
    return article


@celery_app.task(
    name="app.tasks.news_tasks.crawl_news_site",
    bind=True,
    ignore_result=False,
    time_limit=NEWS_CRAWL_TIMEOUT + HARD_LIMIT_GRACE,
)
def crawl_news_site(self, url: str):
    return run_async(_crawl_news_site, self, url, timeout=NEWS_CRAWL_TIMEOUT)


async def _crawl_news_site(self, url: str):
    logger.info("Crawling news site: %s", url)

    from app.core.database import create_worker_session_ctx
    from app.core.locks import acquire_lock, release_lock
    from app.core.redis import create_worker_redis
    from app.scraping.http_scraper import http_scraper

    redis = create_worker_redis()
    url_digest = hashlib.sha256(url.encode("utf-8")).hexdigest()[:24]
    lock_key = f"scrape_lock:news:{url_digest}"
    lock_token = await acquire_lock(redis, lock_key, NEWS_LOCK_TTL_SECONDS)
    if not lock_token:
        await redis.aclose(close_connection_pool=True)
        return {"status": "skipped", "reason": "lock_held"}

    try:
        parsed = urlparse(url)
        is_index_page = parsed.path in ("", "/", "/news", "/latest", "/index.html")

        if is_index_page:
            from app.scraping.bfs_crawler import BFSNewsCrawler, CrawlConfig

            config = CrawlConfig(
                seed_url=url,
                allowed_host_suffix=parsed.netloc,
                max_pages=6,
                max_depth=1,
            )
            crawler = BFSNewsCrawler(config)
            stats = await crawler.run()
            logger.info("BFS crawl completed for %s: %s", url, stats)
            return stats

        res = await http_scraper.fetch(url)
        if not res or not res.text:
            logger.error("Failed to fetch content from %s", url)
            return {"status": "failed", "url": url}

        async with create_worker_session_ctx() as session:
            article = await save_article_and_queue_summary(url, res.text, session)
            if article:
                return {"status": "success", "article_id": str(article.id), "title": article.title}
            return {"status": "failed", "message": "Could not parse or save article"}
    finally:
        await release_lock(redis, lock_key, lock_token)
        await redis.aclose(close_connection_pool=True)


@celery_app.task(
    name="app.tasks.news_tasks.scrape_google_news",
    bind=True,
    time_limit=GOOGLE_NEWS_TIMEOUT + HARD_LIMIT_GRACE,
)
def scrape_google_news(self):
    return run_async(_scrape_google_news, self, timeout=GOOGLE_NEWS_TIMEOUT)


async def _scrape_google_news(self):
    logger.info("Crawling Google Daily Top News")

    from app.core.database import create_worker_session_ctx
    from app.core.locks import acquire_lock, release_lock
    from app.core.redis import create_worker_redis
    from app.scraping.http_scraper import http_scraper
    from app.scraping.news_parser import find_article

    redis = create_worker_redis()
    lock_key = "scrape_lock:google_news"
    lock_token = await acquire_lock(redis, lock_key, NEWS_LOCK_TTL_SECONDS)
    if not lock_token:
        await redis.aclose(close_connection_pool=True)
        return {"status": "skipped", "reason": "lock_held"}

    try:
        today_start = utc_today_start()
        async with create_worker_session_ctx() as session:
            pruned = await purge_old_news(session, today_start)

        candidates: List[Dict[str, Optional[str]]] = []
        seen_links: set[str] = set()
        for feed_url in GOOGLE_NEWS_FEEDS:
            xml_text = await http_scraper.fetch_page(feed_url)
            if not xml_text:
                continue
            for item in parse_google_news_rss(
                xml_text, today_start=today_start, limit=MAX_GOOGLE_NEWS_STORIES
            ):
                if item["link"] not in seen_links:
                    seen_links.add(item["link"])
                    candidates.append(item)
                if len(candidates) >= MAX_GOOGLE_NEWS_STORIES:
                    break
            if len(candidates) >= MAX_GOOGLE_NEWS_STORIES:
                break

        stats = {"pruned": pruned, "scraped": 0, "fresh": 0, "failed": 0, "found": len(candidates)}
        for item in candidates:
            link = item["link"] or ""
            try:
                async with create_worker_session_ctx() as session:
                    existing = await find_article(link, session)
                    if existing and as_utc(existing.scraped_at) >= today_start and existing.enriched_at:
                        stats["fresh"] += 1
                        continue

                html = await http_scraper.fetch_page(link)
                if not html or _looks_like_google_news_shell(html, link):
                    html = _build_rss_fallback_html(item)

                async with create_worker_session_ctx() as session:
                    if await save_article_and_queue_summary(link, html, session):
                        stats["scraped"] += 1
                    else:
                        stats["failed"] += 1
            except Exception as exc:
                stats["failed"] += 1
                logger.warning("Google News story failed (%s): %s", link, exc)

        logger.info("Google News daily crawl complete: %s", stats)
        return stats
    finally:
        await release_lock(redis, lock_key, lock_token)
        await redis.aclose(close_connection_pool=True)


def _claimed_news(stmt, article_id: uuid.UUID, claimed_at: Optional[datetime]):
    from app.models.news import NewsArticle

    stmt = stmt.where(NewsArticle.id == article_id, NewsArticle.summary_status == "queued")
    if claimed_at is not None:
        stmt = stmt.where(NewsArticle.queued_at == claimed_at)
    return stmt


def _holds_news_claim(article, claimed_at: Optional[datetime]) -> bool:
    if article.enriched_at is not None or article.summary_status != "queued":
        return False
    return claimed_at is None or as_utc(article.queued_at) == claimed_at


async def _end_news_claim(
    article_id: uuid.UUID,
    claimed_at: Optional[datetime],
    status: str,
):
    """Transition a still-claimed NewsArticle to `status` ('raw' or 'failed')."""
    from sqlalchemy import update
    from app.core.database import create_worker_session_ctx
    from app.models.news import NewsArticle

    async with create_worker_session_ctx() as session:
        updated = (
            await session.execute(
                _claimed_news(update(NewsArticle), article_id, claimed_at)
                .values(summary_status=status, queued_at=None)
                .returning(NewsArticle)
            )
        ).scalar_one_or_none()
        await session.commit()
        return updated


@celery_app.task(
    name="app.tasks.news_tasks.summarize_article",
    bind=True,
    max_retries=3,
    queue="ai",
    rate_limit=settings.GEMINI_RATE_LIMIT,
)
def summarize_article(
    self,
    article_id: str,
    claim: Optional[str] = None,
    throttle_attempt: int = 0,
):
    return run_async(_summarize_article, self, article_id, claim, throttle_attempt)


async def _summarize_article(
    self,
    article_id: str,
    claim: Optional[str] = None,
    throttle_attempt: int = 0,
):
    from sqlalchemy import update
    from app.ai.gemini_client import (
        GeminiConfigError,
        GeminiThrottled,
        GeminiTransientError,
        GeminiTruncatedError,
        acquire_gemini_slots,
        set_daily_quota_cooldown,
    )
    from app.core.database import create_worker_session_ctx
    from app.core.redis import worker_redis_ctx
    from app.models.news import NewsArticle
    from app.scraping.news_parser import extractive_summary, summarize_with_ai

    aid = uuid.UUID(article_id)
    claimed_at = as_utc(datetime.fromisoformat(claim)) if claim else None

    # 1. Short read session — verify/acquire claim and close before Gemini network I/O.
    async with create_worker_session_ctx() as session:
        article = await session.get(NewsArticle, aid)
        if article is None:
            return "skipped"
        if claimed_at is None and article.enriched_at is None and article.summary_status == "raw":
            claimed_at = utc_now()
            article = (
                await session.execute(
                    update(NewsArticle)
                    .where(
                        NewsArticle.id == aid,
                        NewsArticle.enriched_at.is_(None),
                        NewsArticle.summary_status == "raw",
                    )
                    .values(summary_status="queued", queued_at=claimed_at)
                    .returning(NewsArticle)
                )
            ).scalar_one_or_none()
            await session.commit()
            if article is None:
                return "skipped"
        elif not _holds_news_claim(article, claimed_at):
            return "skipped"
        title = article.title or ""
        content = article.content_clean or article.summary or ""

    # 2. Gemini summarization with no open DB transaction.
    final_status = "enriched"
    try:
        if not settings.GEMINI_API_KEY:
            logger.info("GEMINI_API_KEY is empty; using extractive fallback for article %s", article_id)
            summary, categories, tags = extractive_summary(title, content)
            final_status = "fallback"
        elif not content or len(content) < 50:
            summary, categories, tags = "No sufficient content to summarize.", ["News"], ["Tech"]
            final_status = "fallback"
        else:
            try:
                async with worker_redis_ctx() as redis:
                    await acquire_gemini_slots(redis, 1, priority="background")
                summary, categories, tags = await summarize_with_ai(
                    title, content, fallback_on_transient=False
                )
            except GeminiThrottled as exc:
                if exc.is_daily_quota:
                    summary, categories, tags = extractive_summary(title, content)
                    final_status = "fallback"
                elif throttle_attempt < MAX_SUMMARY_THROTTLE_RETRIES:
                    new_claim = utc_now()
                    async with create_worker_session_ctx() as session:
                        reclaimed = (
                            await session.execute(
                                _claimed_news(update(NewsArticle), aid, claimed_at)
                                .values(queued_at=new_claim)
                                .returning(NewsArticle.id)
                            )
                        ).scalar_one_or_none()
                        await session.commit()
                    if reclaimed is None:
                        return "superseded"
                    try:
                        await asyncio.to_thread(
                            summarize_article.apply_async,
                            kwargs={
                                "article_id": article_id,
                                "claim": new_claim.isoformat(),
                                "throttle_attempt": throttle_attempt + 1,
                            },
                            countdown=exc.retry_after or 60,
                        )
                    except Exception:
                        await _end_news_claim(aid, new_claim, "raw")
                        raise
                    return "throttled"
                else:
                    logger.warning(
                        "Summary for %s exceeded max throttle retries (%d); using extractive fallback",
                        article_id,
                        MAX_SUMMARY_THROTTLE_RETRIES,
                    )
                    summary, categories, tags = extractive_summary(title, content)
                    final_status = "fallback"
            except GeminiTransientError as exc:
                if exc.is_daily_quota:
                    async with worker_redis_ctx() as redis:
                        await set_daily_quota_cooldown(redis, exc.retry_after or 900, scope="background")
                    summary, categories, tags = extractive_summary(title, content)
                    final_status = "fallback"
                elif self.request.retries < self.max_retries:
                    countdown = (exc.retry_after or 30) + random.randint(2, 10)
                    raise self.retry(exc=exc, countdown=countdown)
                else:
                    logger.warning("Summary for %s fell back to extractive after retries", article_id)
                    summary, categories, tags = extractive_summary(title, content)
                    final_status = "fallback"
            except (GeminiConfigError, GeminiTruncatedError) as exc:
                logger.error("AI summary failed terminally for article %s: %s", article_id, exc)
                failed_article = await _end_news_claim(aid, claimed_at, "failed")
                if failed_article is not None:
                    await _best_effort_publish_news(news_event_payload(failed_article, NEWS_KIND_FAILED))
                raise
            except Exception as exc:
                logger.error("Unexpected error summarizing article %s: %s", article_id, exc)
                if self.request.retries < self.max_retries:
                    raise self.retry(exc=exc, countdown=30)
                failed_article = await _end_news_claim(aid, claimed_at, "failed")
                if failed_article is not None:
                    await _best_effort_publish_news(news_event_payload(failed_article, NEWS_KIND_FAILED))
                raise

        # 3. Short conditional write session.
        async with create_worker_session_ctx() as session:
            updated_article = (
                await session.execute(
                    _claimed_news(update(NewsArticle), aid, claimed_at)
                    .values(
                        summary=summary,
                        categories=categories,
                        tags=tags,
                        enriched_at=utc_now(),
                        summary_status=final_status,
                        queued_at=None,
                    )
                    .returning(NewsArticle)
                )
            ).scalar_one_or_none()
            await session.commit()

        if updated_article is None:
            return "superseded"

        await _best_effort_publish_news(news_event_payload(updated_article, NEWS_KIND_SUMMARIZED))
        return final_status
    except asyncio.CancelledError:
        try:
            await _end_news_claim(aid, claimed_at, "raw")
        except Exception:
            pass
        raise


@celery_app.task(
    name="app.tasks.news_tasks.process_pending_news_summaries",
    bind=True,
    queue="ai",
)
def process_pending_news_summaries(self, batch_size: int = 5):
    return run_async(_process_pending_news_summaries, self, batch_size)


async def _process_pending_news_summaries(self, batch_size: int = 5):
    """Reap stuck queued articles and claim today's raw articles for summarization."""
    from sqlalchemy import func, or_, select, update
    from app.models.news import NewsArticle
    from app.core.database import create_worker_session_ctx
    from app.tasks.job_tasks import _tasks_per_minute

    now = utc_now()
    today_start = utc_today_start()
    stuck_cutoff = now - timedelta(minutes=STUCK_NEWS_AFTER_MINUTES)
    capacity = max(1, round(_tasks_per_minute(settings.GEMINI_RATE_LIMIT) * NEWS_QUEUE_DEPTH_MINUTES))

    async with create_worker_session_ctx() as session:
        reaped_rows = (
            await session.execute(
                update(NewsArticle)
                .where(NewsArticle.summary_status == "queued")
                .where(NewsArticle.enriched_at.is_(None))
                .where(or_(NewsArticle.queued_at.is_(None), NewsArticle.queued_at < stuck_cutoff))
                .values(summary_status="raw", queued_at=None)
                .returning(NewsArticle.id)
            )
        ).fetchall()
        reaped = len(reaped_rows)

        queued = (
            await session.execute(
                select(func.count())
                .select_from(NewsArticle)
                .where(NewsArticle.summary_status == "queued")
                .where(NewsArticle.scraped_at >= today_start)
            )
        ).scalar_one()

        limit = min(batch_size, capacity - queued)
        if limit <= 0:
            await session.commit()
            return f"Reaped {reaped}; Queue full ({queued} queued)"

        candidate_ids = (
            await session.execute(
                select(NewsArticle.id)
                .where(NewsArticle.summary_status == "raw")
                .where(NewsArticle.enriched_at.is_(None))
                .where(NewsArticle.scraped_at >= today_start)
                .order_by(NewsArticle.scraped_at.desc())
                .limit(limit)
                .with_for_update(skip_locked=True)
            )
        ).scalars().all()

        if not candidate_ids:
            await session.commit()
            return f"Reaped {reaped}; No pending news"

        claim_ts = utc_now()
        claimed_ids = (
            await session.execute(
                update(NewsArticle)
                .where(NewsArticle.id.in_(candidate_ids))
                .values(summary_status="queued", queued_at=claim_ts)
                .returning(NewsArticle.id)
            )
        ).scalars().all()
        await session.commit()

    claim_iso = as_utc(claim_ts).isoformat()
    enqueued = 0
    for aid in claimed_ids:
        try:
            await asyncio.to_thread(summarize_article.delay, str(aid), claim_iso)
            enqueued += 1
        except Exception as exc:
            logger.warning("Failed to enqueue summary for %s: %s", aid, exc)
            await _end_news_claim(aid, claim_ts, "raw")

    if reaped or enqueued:
        logger.info("News summary sweep: reaped=%d enqueued=%d", reaped, enqueued)
    return f"Reaped {reaped}; Enqueued {enqueued} news summaries"
