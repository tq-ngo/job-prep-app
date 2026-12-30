"""Unit tests for P1 scalability, security, data, and resilience optimizations."""
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy.pool import NullPool

from app.config import Settings
from app.core import database
from app.scraping.bfs_crawler import BFSNewsCrawler, CrawlConfig
from app.tasks.runtime import run_async


def _settings(**overrides) -> Settings:
    defaults = dict(
        _env_file=None,
        DATABASE_URL="postgresql+asyncpg://u:p@postgres:5432/jobprep",
        REDIS_URL="redis://x:6379/0",
        CELERY_BROKER_URL="redis://redis-broker:6379/0",
        CELERY_RESULT_BACKEND="redis://redis-broker:6379/1",
        SECRET_KEY="k" * 40,
    )
    defaults.update(overrides)
    return Settings(**defaults)


@pytest.mark.unit
def test_pgbouncer_detection_and_engine_kwargs(monkeypatch):
    s_direct = _settings()
    assert s_direct.use_pgbouncer is False

    s_port = _settings(DATABASE_URL="postgresql+asyncpg://u:p@db-proxy:6432/jobprep")
    assert s_port.use_pgbouncer is True

    s_flag = _settings(DB_PGBOUNCER_ENABLED=True)
    assert s_flag.use_pgbouncer is True

    monkeypatch.setattr(database, "settings", s_flag)
    kwargs = database._engine_kwargs(pool_size=2, max_overflow=2, use_null_pool=True)
    assert kwargs["poolclass"] is NullPool
    assert kwargs["connect_args"]["statement_cache_size"] == 0
    assert "pool_size" not in kwargs


@pytest.mark.unit
def test_run_async_reuses_one_worker_engine_per_task_loop_and_disposes(monkeypatch):
    created = []
    disposed = []

    class _FakeSession:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

    class _FakeEngine:
        async def dispose(self):
            disposed.append(self)

    def _fake_build():
        eng = _FakeEngine()
        created.append(eng)
        return eng, _FakeSession

    monkeypatch.setattr(database, "_build_worker_engine", _fake_build)

    async def _task_body():
        async with database.create_worker_session_ctx() as s1:
            assert isinstance(s1, _FakeSession)
        async with database.create_worker_session_ctx() as s2:
            assert isinstance(s2, _FakeSession)
        async with database.create_worker_session_ctx() as s3:
            assert isinstance(s3, _FakeSession)

    run_async(_task_body)
    assert len(created) == 1
    assert len(disposed) == 1
    assert len(database._worker_engines) == 0


@pytest.mark.unit
async def test_bfs_crawler_closes_session_before_http_fetch(monkeypatch):
    events = []

    class _Session:
        def in_transaction(self):
            return True

        async def rollback(self):
            events.append("rollback")

    class _Ctx:
        async def __aenter__(self):
            events.append("db_open")
            return _Session()

        async def __aexit__(self, *args):
            events.append("db_close")
            return False

    async def _fake_fetch(url):
        events.append(("fetch", url))
        return MagicMock(text="<html><body><article><p>Valid article body content long enough.</p></article></body></html>")

    async def _fake_is_seen(url, session):
        events.append("is_seen")
        return False

    async def _fake_mark_seen(url, session, source_type="news"):
        events.append("mark_seen")

    async def _fake_save(self, article, session):
        events.append("save_article")

    monkeypatch.setattr("app.scraping.bfs_crawler.create_worker_session_ctx", lambda: _Ctx())
    monkeypatch.setattr("app.scraping.bfs_crawler.http_scraper.fetch", _fake_fetch)
    monkeypatch.setattr("app.scraping.bfs_crawler.dedup_engine.is_seen", _fake_is_seen)
    monkeypatch.setattr("app.scraping.bfs_crawler.dedup_engine.mark_seen", _fake_mark_seen)
    monkeypatch.setattr(BFSNewsCrawler, "_save_article", _fake_save)

    crawler = BFSNewsCrawler(
        CrawlConfig(
            seed_url="https://example.com/",
            allowed_host_suffix="example.com",
            max_depth=1,
            max_pages=2,
            per_url_delay_seconds=0,
        )
    )
    # Seed links discovered at depth 0
    monkeypatch.setattr(crawler, "_extract_links", lambda base, html: ["https://example.com/news/post-1"])

    stats = await crawler.run()
    assert stats["visited"] == 2
    assert stats["new"] == 1
    # Verify depth-1 DB lookup closed BEFORE fetch, and DB write opened AFTER fetch.
    seen_close_idx = events.index("db_close")
    fetch_post_idx = events.index(("fetch", "https://example.com/news/post-1"))
    save_idx = events.index("save_article")
    assert seen_close_idx < fetch_post_idx < save_idx


@pytest.mark.unit
def test_build_job_filters_emits_jsonb_containment_on_postgres():
    from sqlalchemy.dialects import postgresql
    from sqlmodel import select
    from app.core.job_catalog import build_job_filters
    from app.models.job import Job

    filters, _ = build_job_filters(is_postgres=True, skill="python", q="graphql")
    sql = str(select(Job).where(*filters).compile(dialect=postgresql.dialect()))
    assert "@>" in sql
    assert "LIKE" not in sql or "jobs.skills LIKE" not in sql
    assert "jobs.skills::text" not in sql.lower()
    assert "CAST(jobs.skills AS TEXT)" not in sql


@pytest.mark.unit
def test_settings_validates_linkedin_proxy_and_webhook_urls():
    ok = _settings(
        LINKEDIN_PROXY_URLS="http://p1:8080, socks5://p2:1080",
        LINKEDIN_COOKIES="c1, c2",
        LINKEDIN_LI_AT="c2",
        LINKEDIN_ALERT_WEBHOOK_URL="https://alerts.example.com/hook",
    )
    assert ok.linkedin_proxy_pool == ["http://p1:8080", "socks5://p2:1080"]
    assert ok.linkedin_cookie_pool == ["c1", "c2"]

    with pytest.raises(ValueError, match="LINKEDIN_PROXY_URLS"):
        _settings(LINKEDIN_PROXY_URLS="ftp://bad-proxy:21")

    with pytest.raises(ValueError, match="LINKEDIN_ALERT_WEBHOOK_URL"):
        _settings(LINKEDIN_ALERT_WEBHOOK_URL="ftp://bad-webhook")


@pytest.mark.unit
async def test_tls_impersonate_scraper_rotates_proxy_urls_across_attempts(monkeypatch):
    from types import SimpleNamespace
    from app.scraping.http_scraper import TLSImpersonateScraper

    monkeypatch.setattr("app.scraping.http_scraper.asyncio.sleep", AsyncMock())
    monkeypatch.setattr("app.scraping.http_scraper.circuit_breaker.allow_request", AsyncMock(return_value=True))
    monkeypatch.setattr("app.scraping.http_scraper.circuit_breaker.record_success", AsyncMock())
    monkeypatch.setattr("app.scraping.http_scraper.circuit_breaker.record_failure", AsyncMock())

    target = MagicMock()
    target.url = "https://www.linkedin.com/jobs-guest/jobs/api/jobPosting/123"
    target.curl_resolve = MagicMock(return_value=["www.linkedin.com:443:1.2.3.4"])
    monkeypatch.setattr("app.scraping.http_scraper.resolve_crawl_target", lambda url: target)

    seen_proxies: list = []
    seen_curl_opts: list = []
    responses = [
        SimpleNamespace(status_code=429, headers={}, content=b"", text=""),
        SimpleNamespace(status_code=200, headers={}, content=b"<html>ok</html>", text="<html>ok</html>"),
        SimpleNamespace(status_code=200, headers={}, content=b"<html>ok2</html>", text="<html>ok2</html>"),
    ]

    def _fake_get(url, **kwargs):
        seen_proxies.append(kwargs.get("proxies"))
        seen_curl_opts.append(kwargs.get("curl_options"))
        return responses.pop(0)

    monkeypatch.setattr("app.scraping.http_scraper.requests.get", _fake_get)

    scraper = TLSImpersonateScraper(proxy_urls=["http://p1:8080", "http://p2:8080"])
    first = await scraper.fetch_page(target.url, max_retries=2, base_backoff=0.0)
    second = await scraper.fetch_page(target.url, max_retries=1, base_backoff=0.0)

    assert first == "<html>ok</html>"
    assert second == "<html>ok2</html>"
    assert seen_proxies == [
        {"http": "http://p1:8080", "https": "http://p1:8080"},
        {"http": "http://p2:8080", "https": "http://p2:8080"},
        {"http": "http://p1:8080", "https": "http://p1:8080"},
    ]
    assert seen_curl_opts == [None, None, None]


@pytest.mark.unit
async def test_linkedin_scraper_and_jd_extractor_use_proxy_and_cookie_pools(monkeypatch):
    from app.config import settings
    from app.scraping import jd_extractor
    from app.scraping.parsers.linkedin import LinkedInScraper

    scraper = LinkedInScraper(proxy_urls=["http://p1:8080", "http://p2:8080"])
    assert scraper.http_scraper.proxy_urls == ["http://p1:8080", "http://p2:8080"]

    seen_cookies: list[str] = []

    async def _fake_fetch(url, headers=None, **kwargs):
        seen_cookies.append((headers or {}).get("Cookie", ""))
        return '<a href="https://www.linkedin.com/jobs/view/software-intern-at-acme-111"></a>'

    monkeypatch.setattr(scraper.http_scraper, "fetch_page", _fake_fetch)
    monkeypatch.setattr("app.scraping.parsers.linkedin.asyncio.sleep", AsyncMock())

    await scraper.fetch_jobs(
        "https://www.linkedin.com/jobs/search/?keywords=swe",
        max_pages=3,
        cookie_pool=["cookie-a", "cookie-b"],
    )
    assert seen_cookies == ["li_at=cookie-a", "li_at=cookie-b", "li_at=cookie-a"]

    # jd_extractor switches _from_linkedin to a proxy-configured scraper when set.
    monkeypatch.setattr(settings, "LINKEDIN_PROXY_URLS", "http://p1:8080,http://p2:8080")
    proxied = jd_extractor._get_linkedin_http_scraper()
    assert proxied is not jd_extractor.http_scraper
    assert proxied.proxy_urls == ["http://p1:8080", "http://p2:8080"]

    sample_jd = (
        "Build resilient distributed systems and high-throughput backend pipelines in Python and Go. "
        "Collaborate across infrastructure and data teams to ship reliable cloud software at scale "
        "with strong automated testing, observability, and clean modular architectures."
    )
    with patch.object(
        proxied,
        "fetch_page",
        AsyncMock(return_value=f'<div class="show-more-less-html__markup"><p>{sample_jd}</p></div>'),
    ) as mock_fetch:
        md = await jd_extractor._from_linkedin("987654")
    assert mock_fetch.await_count == 1
    assert "Build resilient distributed systems" in (md or "")

    monkeypatch.setattr(settings, "LINKEDIN_PROXY_URLS", "")
    assert jd_extractor._get_linkedin_http_scraper() is jd_extractor.http_scraper


@pytest.mark.unit
async def test_linkedin_zero_job_streak_alerts_and_resets(
    monkeypatch, fake_redis, caplog, mock_db_session
):
    from contextlib import asynccontextmanager
    from types import SimpleNamespace
    from app.config import settings
    from app.tasks import job_tasks

    monkeypatch.setattr(settings, "LINKEDIN_PROXY_URLS", "http://p1:8080")
    monkeypatch.setattr(settings, "LINKEDIN_COOKIES", "c1,c2")
    monkeypatch.setattr(settings, "LINKEDIN_LI_AT", "")
    monkeypatch.setattr(settings, "LINKEDIN_ZERO_JOB_ALERT_THRESHOLD", 2)
    monkeypatch.setattr(settings, "LINKEDIN_ALERT_WEBHOOK_URL", "https://alerts.example.com/hook")

    fake_redis.aclose = AsyncMock()
    monkeypatch.setattr(job_tasks, "create_worker_redis", lambda: fake_redis)
    monkeypatch.setattr(job_tasks, "acquire_lock", AsyncMock(return_value="tok"))
    monkeypatch.setattr(job_tasks, "release_lock", AsyncMock())

    @asynccontextmanager
    async def _worker_session():
        yield mock_db_session

    monkeypatch.setattr(job_tasks, "create_worker_session_ctx", _worker_session)
    fake_sync = MagicMock()
    fake_sync.sync_batch = AsyncMock(
        return_value={"inserted": 1, "updated": 0, "skipped": 0, "linked": 0, "descriptions": 1}
    )
    monkeypatch.setattr(job_tasks, "DatabaseSyncService", lambda session: fake_sync)
    monkeypatch.setattr(
        job_tasks,
        "enrich_with_descriptions",
        AsyncMock(side_effect=lambda batch, *a, **k: (batch, 0)),
    )

    recorded_cookie_orders: list[list[str]] = []
    recorded_proxy_pools: list[list[str]] = []
    scripted_results = [
        [],
        [],
        [
            {
                "external_id": "12345678",
                "source": "linkedin",
                "title": "Software Engineer Intern",
                "company": "Acme",
                "location": "Remote",
                "apply_url": "https://www.linkedin.com/jobs/view/12345678",
            }
        ],
    ]

    class _FakeLinkedInScraper:
        def __init__(self, proxy_urls=None):
            recorded_proxy_pools.append(list(proxy_urls or []))

        async def fetch_jobs(self, *, base_search_url, li_at_cookie="", max_pages=5, progress_callback=None, cookie_pool=None):
            recorded_cookie_orders.append(list(cookie_pool or []))
            return scripted_results.pop(0)

    monkeypatch.setattr(job_tasks, "LinkedInScraper", _FakeLinkedInScraper)
    webhook_mock = AsyncMock()
    monkeypatch.setattr(job_tasks, "_send_linkedin_zero_job_alert", webhook_mock)

    dummy_self = SimpleNamespace(
        request=SimpleNamespace(id="task-li-alert"),
        update_state=MagicMock(),
    )

    with caplog.at_level("WARNING"):
        res1 = await job_tasks._scrape_linkedin(dummy_self, "https://www.linkedin.com/jobs/search/", "task-li-1")
        res2 = await job_tasks._scrape_linkedin(dummy_self, "https://www.linkedin.com/jobs/search/", "task-li-2")
        res3 = await job_tasks._scrape_linkedin(dummy_self, "https://www.linkedin.com/jobs/search/", "task-li-3")

    assert res1 == {"status": "failed", "reason": "no_jobs_returned", "consecutive_zero_runs": 1}
    assert res2 == {"status": "failed", "reason": "no_jobs_returned", "consecutive_zero_runs": 2}
    assert res3["inserted"] == 1
    assert webhook_mock.await_count == 1
    assert webhook_mock.await_args.kwargs == {"task_id": "task-li-2", "streak": 2, "threshold": 2}
    assert await fake_redis.get(job_tasks.LINKEDIN_ZERO_STREAK_KEY) is None
    assert recorded_proxy_pools == [["http://p1:8080"], ["http://p1:8080"], ["http://p1:8080"]]
    assert recorded_cookie_orders == [["c1", "c2"], ["c2", "c1"], ["c1", "c2"]]


@pytest.mark.unit
async def test_linkedin_alert_webhook_validates_ssrf_and_posts(monkeypatch):
    import respx
    import httpx
    from app.config import settings
    from app.core.url_guard import UnsafeUrlError
    from app.tasks import job_tasks

    monkeypatch.setattr(settings, "LINKEDIN_ALERT_WEBHOOK_URL", "http://127.0.0.1:9000/hook")
    monkeypatch.setattr("app.core.url_guard.validate_crawl_url", lambda u: (_ for _ in ()).throw(UnsafeUrlError("private")))
    # Unsafe URL is swallowed with warning rather than crashing the scrape task.
    await job_tasks._send_linkedin_zero_job_alert(task_id="t1", streak=3, threshold=3)

    monkeypatch.setattr(settings, "LINKEDIN_ALERT_WEBHOOK_URL", "https://hooks.example.com/notify")
    monkeypatch.setattr("app.core.url_guard.validate_crawl_url", lambda u: u)
    with respx.mock(assert_all_called=True) as mock_http:
        route = mock_http.post("https://hooks.example.com/notify").mock(
            return_value=httpx.Response(200, json={"ok": True})
        )
        await job_tasks._send_linkedin_zero_job_alert(task_id="t2", streak=3, threshold=3)
    assert route.called
