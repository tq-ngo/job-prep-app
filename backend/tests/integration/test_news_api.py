from contextlib import asynccontextmanager
from datetime import timedelta
from email.utils import format_datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from httpx import AsyncClient
from sqlmodel import select

from app.ai.gemini_client import GeminiConfigError, GeminiThrottled, GeminiTransientError, GeminiTruncatedError
from app.config import settings
from app.core.datetime_utils import utc_now, utc_today_start
from app.models.news import NewsArticle
from app.tasks import news_tasks
from app.tasks.news_tasks import (
    _process_pending_news_summaries,
    _summarize_article,
    parse_google_news_rss,
    purge_old_news,
)


@pytest.mark.unit
def test_parse_google_news_rss_keeps_today_and_drops_previous_days():
    now = utc_now()
    yesterday = now - timedelta(days=2)
    xml = f"""<?xml version="1.0" encoding="UTF-8"?>
    <rss version="2.0">
      <channel>
        <item>
          <title>Today AI Chip Breakthrough - TechPub</title>
          <link>https://news.google.com/rss/articles/today-1</link>
          <pubDate>{format_datetime(now)}</pubDate>
          <source url="https://techpub.example">TechPub</source>
          <description>&lt;p&gt;Major datacenter expansion announced.&lt;/p&gt;</description>
        </item>
        <item>
          <title>Wordle today: The answer and hints - PuzzleSite</title>
          <link>https://news.google.com/rss/articles/noise-1</link>
          <pubDate>{format_datetime(now)}</pubDate>
          <source url="https://puzzlesite.example">PuzzleSite</source>
          <description>Daily puzzle hints.</description>
        </item>
        <item>
          <title>Old Yesterday Story - OldPub</title>
          <link>https://news.google.com/rss/articles/old-1</link>
          <pubDate>{format_datetime(yesterday)}</pubDate>
          <source url="https://oldpub.example">OldPub</source>
          <description>Yesterday headline.</description>
        </item>
      </channel>
    </rss>
    """
    items = parse_google_news_rss(xml, today_start=utc_today_start(), limit=10)
    assert len(items) == 1
    assert items[0]["title"] == "Today AI Chip Breakthrough - TechPub"
    assert items[0]["link"] == "https://news.google.com/rss/articles/today-1"


@pytest.mark.integration
async def test_news_allows_regular_user_url_submit_and_only_serves_today(
    client: AsyncClient, auth_headers, mock_db_session
):
    today_article = NewsArticle(
        url="https://example.com/today",
        url_sha256="a" * 64,
        title="Today Headline",
        source_domain="example.com",
        scraped_at=utc_now(),
    )
    yesterday_article = NewsArticle(
        url="https://example.com/old",
        url_sha256="b" * 64,
        title="Yesterday Headline",
        source_domain="example.com",
        scraped_at=utc_today_start() - timedelta(hours=2),
    )
    mock_db_session.add(today_article)
    mock_db_session.add(yesterday_article)
    await mock_db_session.commit()

    res = await client.get("/api/v1/news/", cookies=auth_headers["cookies"])
    assert res.status_code == 200
    payload = res.json()
    assert [a["title"] for a in payload] == ["Today Headline"]
    assert payload[0]["summary_status"] == "raw"

    # Purge removes old-day rows cleanly.
    deleted = await purge_old_news(mock_db_session, utc_today_start())
    assert deleted == 1
    remaining = (await mock_db_session.execute(select(NewsArticle))).scalars().all()
    assert [r.title for r in remaining] == ["Today Headline"]

    # Regular authenticated user can submit a custom article URL.
    fake_task = MagicMock(id="task-news-user-1")
    with patch("app.api.v1.news.validate_crawl_url", return_value="https://example.com/article"), patch(
        "app.api.v1.news.crawl_news_site.delay", return_value=fake_task
    ):
        post_res = await client.post(
            "/api/v1/news/scrape",
            json={"url": "https://example.com/article"},
            cookies=auth_headers["cookies"],
            headers=auth_headers["headers"],
        )
    assert post_res.status_code == 202
    assert post_res.headers["location"] == "/api/v1/tasks/task-news-user-1"
    assert post_res.json()["task_id"] == "task-news-user-1"
    assert post_res.json()["status_url"] == "/api/v1/tasks/task-news-user-1"

    # Manual LinkedIn refresh endpoint was removed.
    old_refresh = await client.post(
        "/api/v1/news/scrape/linkedin",
        cookies=auth_headers["cookies"],
        headers=auth_headers["headers"],
    )
    assert old_refresh.status_code in (404, 405)


@pytest.mark.unit
async def test_summarize_article_retry_fallback_and_terminal_failures(
    mock_db_session, fake_redis, monkeypatch
):
    @asynccontextmanager
    async def _db_ctx():
        yield mock_db_session

    @asynccontextmanager
    async def _redis_ctx():
        yield fake_redis

    monkeypatch.setattr("app.core.database.create_worker_session_ctx", _db_ctx)
    monkeypatch.setattr("app.core.redis.worker_redis_ctx", _redis_ctx)
    monkeypatch.setattr(settings, "GEMINI_API_KEY", "test-key")

    def _task_stub(retries: int = 0):
        t = MagicMock()
        t.max_retries = 3
        t.request.retries = retries
        t.retry.side_effect = RuntimeError("celery-retry")
        return t

    long_body = "OpenAI and cloud partners announced major infrastructure expansion. " * 3

    # 1. Transient error before max_retries triggers self.retry() without marking failed.
    a1 = NewsArticle(
        url="https://example.com/news-retry",
        url_sha256="1" * 64,
        title="Transient Retry",
        content_clean=long_body,
        source_domain="example.com",
        summary_status="queued",
        queued_at=utc_now(),
        scraped_at=utc_now(),
    )
    mock_db_session.add(a1)
    await mock_db_session.commit()
    await mock_db_session.refresh(a1)

    with patch("app.scraping.news_parser.summarize_with_ai", AsyncMock(side_effect=GeminiTransientError("503", retry_after=15))), patch(
        "app.ai.gemini_client.acquire_gemini_slots", AsyncMock()
    ):
        task1 = _task_stub(retries=0)
        with pytest.raises(RuntimeError, match="celery-retry"):
            await _summarize_article(task1, str(a1.id), a1.queued_at.isoformat())
        task1.retry.assert_called_once()
        # 2. Exhausting retries falls back cleanly to extractive_summary and sets enriched_at.
        task2 = _task_stub(retries=3)
        res = await _summarize_article(task2, str(a1.id), a1.queued_at.isoformat())
    assert res == "fallback"
    await mock_db_session.refresh(a1)
    assert a1.summary_status == "fallback"
    assert a1.enriched_at is not None

    # 3. Daily-quota GeminiThrottled falls back immediately instead of sleeping 75m.
    a2 = NewsArticle(
        url="https://example.com/news-quota",
        url_sha256="2" * 64,
        title="Daily Quota",
        content_clean=long_body,
        source_domain="example.com",
        summary_status="queued",
        queued_at=utc_now(),
        scraped_at=utc_now(),
    )
    mock_db_session.add(a2)
    await mock_db_session.commit()
    await mock_db_session.refresh(a2)

    with patch(
        "app.ai.gemini_client.acquire_gemini_slots",
        AsyncMock(side_effect=GeminiThrottled("daily", retry_after=900, is_daily_quota=True)),
    ):
        res_quota = await _summarize_article(_task_stub(), str(a2.id), a2.queued_at.isoformat())
    assert res_quota == "fallback"
    await mock_db_session.refresh(a2)
    assert a2.summary_status == "fallback"
    assert a2.enriched_at is not None

    # 4. GeminiTruncatedError / GeminiConfigError mark summary_status='failed', publish SSE, and re-raise.
    a3 = NewsArticle(
        url="https://example.com/news-truncated",
        url_sha256="3" * 64,
        title="Truncated",
        content_clean=long_body,
        source_domain="example.com",
        summary_status="queued",
        queued_at=utc_now(),
        scraped_at=utc_now(),
    )
    a4 = NewsArticle(
        url="https://example.com/news-config",
        url_sha256="4" * 64,
        title="Config Error",
        content_clean=long_body,
        source_domain="example.com",
        summary_status="queued",
        queued_at=utc_now(),
        scraped_at=utc_now(),
    )
    mock_db_session.add_all([a3, a4])
    await mock_db_session.commit()
    await mock_db_session.refresh(a3)
    await mock_db_session.refresh(a4)

    with patch("app.ai.gemini_client.acquire_gemini_slots", AsyncMock()), patch(
        "app.scraping.news_parser.summarize_with_ai", AsyncMock(side_effect=GeminiTruncatedError("MAX_TOKENS"))
    ):
        with pytest.raises(GeminiTruncatedError):
            await _summarize_article(_task_stub(), str(a3.id), a3.queued_at.isoformat())
    await mock_db_session.refresh(a3)
    assert a3.summary_status == "failed"
    assert a3.enriched_at is None
    assert a3.queued_at is None

    with patch("app.ai.gemini_client.acquire_gemini_slots", AsyncMock()), patch(
        "app.scraping.news_parser.summarize_with_ai", AsyncMock(side_effect=GeminiConfigError("bad key"))
    ):
        with pytest.raises(GeminiConfigError):
            await _summarize_article(_task_stub(), str(a4.id), a4.queued_at.isoformat())
    await mock_db_session.refresh(a4)
    assert a4.summary_status == "failed"
    assert a4.enriched_at is None

    # 5. Empty GEMINI_API_KEY skips API calls and produces extractive fallback.
    a5 = NewsArticle(
        url="https://example.com/news-nokey",
        url_sha256="5" * 64,
        title="No Key",
        content_clean=long_body,
        source_domain="example.com",
        summary_status="raw",
        scraped_at=utc_now(),
    )
    mock_db_session.add(a5)
    await mock_db_session.commit()
    await mock_db_session.refresh(a5)

    monkeypatch.setattr(settings, "GEMINI_API_KEY", "")
    res_nokey = await _summarize_article(_task_stub(), str(a5.id))
    assert res_nokey == "fallback"
    await mock_db_session.refresh(a5)
    assert a5.summary_status == "fallback"
    assert a5.enriched_at is not None


@pytest.mark.unit
async def test_process_pending_news_summaries_reaps_stuck_and_requeues(mock_db_session, monkeypatch):
    @asynccontextmanager
    async def _db_ctx():
        yield mock_db_session

    monkeypatch.setattr("app.core.database.create_worker_session_ctx", _db_ctx)
    monkeypatch.setattr(settings, "GEMINI_RATE_LIMIT", "2/m")

    stuck = NewsArticle(
        url="https://example.com/stuck",
        url_sha256="6" * 64,
        title="Stuck Article",
        source_domain="example.com",
        summary_status="queued",
        queued_at=utc_now() - timedelta(minutes=20),
        scraped_at=utc_now(),
    )
    raw_today = NewsArticle(
        url="https://example.com/raw-today",
        url_sha256="7" * 64,
        title="Raw Today",
        source_domain="example.com",
        summary_status="raw",
        scraped_at=utc_now(),
    )
    failed_today = NewsArticle(
        url="https://example.com/failed-today",
        url_sha256="8" * 64,
        title="Failed Today",
        source_domain="example.com",
        summary_status="failed",
        scraped_at=utc_now(),
    )
    mock_db_session.add_all([stuck, raw_today, failed_today])
    await mock_db_session.commit()

    with patch.object(news_tasks.summarize_article, "delay") as delay_mock:
        out = await _process_pending_news_summaries(MagicMock(), batch_size=5)

    assert out == "Reaped 1; Enqueued 2 news summaries"
    assert delay_mock.call_count == 2
    await mock_db_session.refresh(stuck)
    await mock_db_session.refresh(raw_today)
    await mock_db_session.refresh(failed_today)
    assert stuck.summary_status == "queued"
    assert raw_today.summary_status == "queued"
    assert failed_today.summary_status == "failed"
