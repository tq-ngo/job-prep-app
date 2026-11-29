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
    from app.api.v1.jobs import build_job_filters
    from app.models.job import Job

    filters, _ = build_job_filters(is_postgres=True, skill="python", q="graphql")
    sql = str(select(Job).where(*filters).compile(dialect=postgresql.dialect()))
    assert "@>" in sql
    assert "LIKE" not in sql or "jobs.skills LIKE" not in sql
    assert "jobs.skills::text" not in sql.lower()
    assert "CAST(jobs.skills AS TEXT)" not in sql
