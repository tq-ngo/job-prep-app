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
    from app.core.enrichment_claim import NEWS_CLAIMS
    from app.scraping.news_parser import process_and_save_article

    article = await process_and_save_article(url, html, session)
    if article is None:
        return None

    published = False

    async def _dispatch(article_id: uuid.UUID, claim_iso: str) -> None:
        nonlocal published
        article.summary_status = "queued"
        await _best_effort_publish_news(news_event_payload(article, NEWS_KIND_CREATED))
        published = True
        await asyncio.to_thread(summarize_article.delay, str(article_id), claim_iso)

    if article.enriched_at is None and article.summary_status in ("raw", "failed"):
        dispatched = await NEWS_CLAIMS.claim_and_dispatch(
            session,
            article.id,
            _dispatch,
            from_statuses=("raw", "failed"),
        )
        if dispatched is not None:
            article, _ = dispatched

    if not published:
        await _best_effort_publish_news(news_event_payload(article, NEWS_KIND_CREATED))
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
    from app.core.locks import distributed_lock
    from app.core.redis import worker_redis_ctx
    from app.scraping.http_scraper import http_scraper

    url_digest = hashlib.sha256(url.encode("utf-8")).hexdigest()[:24]
    lock_key = f"scrape_lock:news:{url_digest}"

    async with worker_redis_ctx() as redis:
        async with distributed_lock(redis, lock_key, NEWS_LOCK_TTL_SECONDS) as acquired:
            if not acquired:
                return {"status": "skipped", "reason": "lock_held"}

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
    from app.core.locks import distributed_lock
    from app.core.redis import worker_redis_ctx
    from app.scraping.http_scraper import http_scraper
    from app.scraping.news_parser import find_article

    lock_key = "scrape_lock:google_news"
    async with worker_redis_ctx() as redis:
        async with distributed_lock(redis, lock_key, NEWS_LOCK_TTL_SECONDS) as acquired:
            if not acquired:
                return {"status": "skipped", "reason": "lock_held"}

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
    from app.ai.gemini_client import GeminiThrottled, acquire_gemini_slots
    from app.core.database import create_worker_session_ctx
    from app.core.enrichment_claim import NEWS_CLAIMS
    from app.core.redis import worker_redis_ctx
    from app.scraping.news_parser import extractive_summary, summarize_with_ai
    from app.tasks.enrichment_runner import (
        EnrichmentContext,
        EnrichmentResult,
        run_ai_enrichment,
    )

    aid = uuid.UUID(article_id)

    def _snapshot(article) -> tuple[str, str]:
        return article.title or "", article.content_clean or article.summary or ""

    def _fallback(snap: tuple[str, str]) -> EnrichmentResult:
        title, content = snap
        summary, categories, tags = extractive_summary(title, content)
        return EnrichmentResult(
            values={"summary": summary, "categories": categories, "tags": tags},
            final_status="fallback",
        )

    async def _work(snap: tuple[str, str], ctx: EnrichmentContext) -> EnrichmentResult:
        title, content = snap
        if not settings.GEMINI_API_KEY:
            logger.info("GEMINI_API_KEY is empty; using extractive fallback for article %s", article_id)
            return _fallback(snap)
        if not content or len(content) < 50:
            return EnrichmentResult(
                values={
                    "summary": "No sufficient content to summarize.",
                    "categories": ["News"],
                    "tags": ["Tech"],
                },
                final_status="fallback",
            )
        await ctx.acquire_slots(1, priority="background")
        summary, categories, tags = await summarize_with_ai(
            title, content, fallback_on_transient=False
        )
        return EnrichmentResult(
            values={"summary": summary, "categories": categories, "tags": tags},
            final_status="enriched",
        )

    async def _on_throttled(
        snap: tuple[str, str], claimed_at: Optional[datetime], exc: GeminiThrottled
    ) -> Optional[str]:
        if throttle_attempt >= MAX_SUMMARY_THROTTLE_RETRIES:
            logger.warning(
                "Summary for %s exceeded max throttle retries (%d); using extractive fallback",
                article_id,
                MAX_SUMMARY_THROTTLE_RETRIES,
            )
            return None
        new_claim = utc_now()
        async with create_worker_session_ctx() as session:
            reclaimed = await NEWS_CLAIMS.checkpoint(
                session, aid, claimed_at, {"queued_at": new_claim}
            )
        if not reclaimed:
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
            async with create_worker_session_ctx() as session:
                await NEWS_CLAIMS.release(session, aid, new_claim, status="raw")
            raise
        return "throttled"

    async def _on_completed(updated_article, result: EnrichmentResult, redis) -> None:
        await _best_effort_publish_news(news_event_payload(updated_article, NEWS_KIND_SUMMARIZED))

    async def _on_failed(failed_article, redis) -> None:
        await _best_effort_publish_news(news_event_payload(failed_article, NEWS_KIND_FAILED))

    return await run_ai_enrichment(
        store=NEWS_CLAIMS,
        row_id=aid,
        claim=claim,
        task=self,
        session_factory=create_worker_session_ctx,
        redis_factory=worker_redis_ctx,
        snapshot_fn=_snapshot,
        work_fn=_work,
        missing_result="skipped",
        auto_claim_raw=True,
        config_error_release_status="failed",
        acquire_slots_fn=acquire_gemini_slots,
        fallback_fn=_fallback,
        on_throttled=_on_throttled,
        on_completed=_on_completed,
        on_failed=_on_failed,
        item_label="Article",
    )


@celery_app.task(
    name="app.tasks.news_tasks.process_pending_news_summaries",
    bind=True,
    queue="ai",
)
def process_pending_news_summaries(self, batch_size: int = 5):
    return run_async(_process_pending_news_summaries, self, batch_size)


async def _process_pending_news_summaries(self, batch_size: int = 5):
    """Reap stuck queued articles and claim today's raw articles for summarization."""
    from app.core.database import create_worker_session_ctx
    from app.core.enrichment_claim import NEWS_CLAIMS, tasks_per_minute
    from app.models.news import NewsArticle
    from app.tasks.enrichment_runner import claim_and_dispatch_batch

    today_start = utc_today_start()
    capacity = max(1, round(tasks_per_minute(settings.GEMINI_RATE_LIMIT) * NEWS_QUEUE_DEPTH_MINUTES))

    async def _dispatch(aid: uuid.UUID, claim_iso: str) -> None:
        await asyncio.to_thread(summarize_article.delay, str(aid), claim_iso)

    batch = await claim_and_dispatch_batch(
        store=NEWS_CLAIMS,
        session_factory=create_worker_session_ctx,
        dispatch_fn=_dispatch,
        limit=batch_size,
        capacity=capacity,
        extra_queued_filters=(NewsArticle.scraped_at >= today_start,),
        extra_raw_filters=(NewsArticle.scraped_at >= today_start,),
        order_by=NewsArticle.scraped_at.desc(),
        reap_stale_after_minutes=STUCK_NEWS_AFTER_MINUTES,
        item_label="summary",
    )

    if batch.queue_full:
        return f"Reaped {batch.reaped}; Queue full ({batch.queued_before} queued)"
    if not batch.claimed:
        return f"Reaped {batch.reaped}; No pending news"

    if batch.reaped or batch.enqueued:
        logger.info("News summary sweep: reaped=%d enqueued=%d", batch.reaped, batch.enqueued)
    return f"Reaped {batch.reaped}; Enqueued {batch.enqueued} news summaries"
