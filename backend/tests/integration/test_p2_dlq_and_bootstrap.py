"""Unit and integration tests for P2.2 (Celery DLQ, failed-job retry, and bootstrap decoupling)."""
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from celery.exceptions import Retry
import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.datetime_utils import utc_now
from app.models.job import Job
from app.models.news import NewsArticle
from app.tasks.bootstrap import bootstrap_if_empty
from app.tasks.celery_app import _on_task_failure
from app.tasks.dlq import DLQ_LIST_KEY, build_dlq_entry, record_dlq_entry_sync


@pytest.mark.unit
def test_dlq_builder_redacts_credentials_and_caps_error_length():
    entry = build_dlq_entry(
        task_id="t-1",
        task_name="app.tasks.job_tasks.scrape_linkedin",
        queue="scraping",
        args=["https://user:secretpass@example.com/feed"],
        kwargs={"li_at": "MYSECRETCOOKIE"},
        exception=RuntimeError("db failed postgresql://u:pw@db/prod " + ("x" * 700)),
        request_id="req-99",
    )
    assert "secretpass" not in entry["args"][0]
    assert "pw@" not in entry["error_message"]
    assert entry["error_message"].endswith("...")
    assert entry["request_id"] == "req-99"


@pytest.mark.unit
def test_task_failure_signal_ignores_retry_and_pushes_bounded_dlq(monkeypatch):
    pushed = []

    class _FakePipe:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def lpush(self, key, payload):
            pushed.append(("lpush", key, payload))

        def ltrim(self, key, start, stop):
            pushed.append(("ltrim", key, start, stop))

        def execute(self):
            return [1, True]

    fake_sync_redis = MagicMock()
    fake_sync_redis.pipeline.return_value = _FakePipe()

    sender = SimpleNamespace(name="app.tasks.job_tasks.scrape_github", queue="scraping")

    # Retries are NOT dead-lettered.
    with patch("app.tasks.celery_app.record_dlq_entry_sync") as dlq_mock:
        _on_task_failure(sender=sender, task_id="t-retry", exception=Retry("retrying"))
        assert dlq_mock.call_count == 0

    entry = record_dlq_entry_sync(
        task_id="t-fail-1",
        task_name="app.tasks.job_tasks.scrape_github",
        queue="scraping",
        args=[],
        kwargs={},
        exception=RuntimeError("boom"),
        redis_client=fake_sync_redis,
    )
    assert entry is not None
    assert pushed[0][0] == "lpush" and pushed[0][1] == DLQ_LIST_KEY
    assert pushed[1] == ("ltrim", DLQ_LIST_KEY, 0, 499)


@pytest.mark.integration
async def test_admin_dlq_list_retry_and_delete_endpoints(
    client: AsyncClient,
    auth_headers: dict,
    admin_auth_headers: dict,
    fake_redis,
    mock_db_session: AsyncSession,
):
    import json

    # Non-admin users are rejected.
    non_admin = await client.get("/api/v1/tasks/dlq", cookies=auth_headers["cookies"])
    assert non_admin.status_code == 403

    failed_job = Job(
        external_id="dlq-job-1",
        source="github",
        title="Backend Intern",
        company="Acme",
        apply_url="https://acme.com/jobs/1",
        scrape_status="failed",
        is_active=True,
    )
    mock_db_session.add(failed_job)
    await mock_db_session.commit()
    await mock_db_session.refresh(failed_job)

    disallowed_entry = build_dlq_entry(
        task_id="bad-t",
        task_name="app.tasks.evil.run_shell",
        queue="default",
        args=[],
        kwargs={},
        exception=RuntimeError("bad"),
    )
    news_ssrf_entry = build_dlq_entry(
        task_id="news-ssrf",
        task_name="app.tasks.news_tasks.crawl_news_site",
        queue="scraping",
        args=["http://127.0.0.1:8080/internal"],
        kwargs={},
        exception=RuntimeError("blocked"),
    )
    enrich_entry = build_dlq_entry(
        task_id="enrich-t",
        task_name="app.tasks.job_tasks.enrich_job_with_ai",
        queue="ai",
        args=[str(failed_job.id), "2026-01-01T00:00:00+00:00"],
        kwargs={},
        exception=RuntimeError("truncated"),
    )

    for e in (disallowed_entry, news_ssrf_entry, enrich_entry):
        await fake_redis.lpush(DLQ_LIST_KEY, json.dumps(e))

    listed = await client.get("/api/v1/tasks/dlq", cookies=admin_auth_headers["cookies"])
    assert listed.status_code == 200
    assert listed.json()["total"] == 3
    assert len(listed.json()["items"]) == 3

    # Disallowed task cannot be retried (422).
    bad_retry = await client.post(
        f"/api/v1/tasks/dlq/{disallowed_entry['entry_id']}/retry",
        cookies=admin_auth_headers["cookies"],
        headers=admin_auth_headers["headers"],
    )
    assert bad_retry.status_code == 422

    # SSRF target is blocked on retry (400).
    ssrf_retry = await client.post(
        f"/api/v1/tasks/dlq/{news_ssrf_entry['entry_id']}/retry",
        cookies=admin_auth_headers["cookies"],
        headers=admin_auth_headers["headers"],
    )
    assert ssrf_retry.status_code == 400

    # Retrying enrich_job_with_ai re-claims the job (`failed` -> `queued`) and removes DLQ entry.
    send_mock = MagicMock(return_value=SimpleNamespace(id="requeued-task-1"))
    with patch("app.api.v1.tasks.celery_app.send_task", send_mock):
        ok_retry = await client.post(
            f"/api/v1/tasks/dlq/{enrich_entry['entry_id']}/retry",
            cookies=admin_auth_headers["cookies"],
            headers=admin_auth_headers["headers"],
        )
    assert ok_retry.status_code == 202
    assert ok_retry.headers["location"] == "/api/v1/tasks/requeued-task-1"
    assert send_mock.call_count == 1
    assert send_mock.call_args.args[0] == "app.tasks.job_tasks.enrich_job_with_ai"

    await mock_db_session.refresh(failed_job)
    assert failed_job.scrape_status == "queued"
    assert failed_job.queued_at is not None

    # Retrying summarize_article re-claims a failed NewsArticle ('failed' -> 'queued').
    failed_news = NewsArticle(
        title="Failed News",
        url="https://news.example.com/failed-dlq",
        url_sha256="c" * 64,
        source_domain="news.example.com",
        summary_status="failed",
        scraped_at=utc_now(),
    )
    mock_db_session.add(failed_news)
    await mock_db_session.commit()
    await mock_db_session.refresh(failed_news)

    news_dlq_entry = build_dlq_entry(
        task_id="news-t",
        task_name="app.tasks.news_tasks.summarize_article",
        queue="ai",
        args=[str(failed_news.id)],
        kwargs={},
        exception=RuntimeError("503"),
    )
    await fake_redis.lpush(DLQ_LIST_KEY, json.dumps(news_dlq_entry))

    send_news_mock = MagicMock(return_value=SimpleNamespace(id="requeued-news-1"))
    with patch("app.api.v1.tasks.celery_app.send_task", send_news_mock):
        news_retry = await client.post(
            f"/api/v1/tasks/dlq/{news_dlq_entry['entry_id']}/retry",
            cookies=admin_auth_headers["cookies"],
            headers=admin_auth_headers["headers"],
        )
    assert news_retry.status_code == 202
    assert send_news_mock.call_args.args[0] == "app.tasks.news_tasks.summarize_article"
    await mock_db_session.refresh(failed_news)
    assert failed_news.summary_status == "queued"
    assert failed_news.queued_at is not None

    # Delete remaining disallowed entry.
    deleted = await client.delete(
        f"/api/v1/tasks/dlq/{disallowed_entry['entry_id']}",
        cookies=admin_auth_headers["cookies"],
        headers=admin_auth_headers["headers"],
    )
    assert deleted.status_code == 200
    assert await fake_redis.llen(DLQ_LIST_KEY) == 1


@pytest.mark.integration
async def test_admin_failed_jobs_list_and_retry(
    client: AsyncClient,
    auth_headers: dict,
    admin_auth_headers: dict,
    mock_db_session: AsyncSession,
):
    non_admin = await client.get("/api/v1/jobs/failed", cookies=auth_headers["cookies"])
    assert non_admin.status_code == 403

    j1 = Job(
        external_id="failed-1",
        source="github",
        title="SWE Intern",
        company="Alpha",
        apply_url="https://alpha.example.com/1",
        scrape_status="failed",
        is_active=True,
    )
    j2 = Job(
        external_id="ok-1",
        source="github",
        title="ML Intern",
        company="Beta",
        apply_url="https://beta.example.com/1",
        scrape_status="enriched",
        is_active=True,
    )
    mock_db_session.add(j1)
    mock_db_session.add(j2)
    await mock_db_session.commit()
    await mock_db_session.refresh(j1)

    res = await client.get("/api/v1/jobs/failed", cookies=admin_auth_headers["cookies"])
    assert res.status_code == 200
    data = res.json()
    assert data["total"] == 1
    assert data["items"][0]["id"] == str(j1.id)

    batch_mock = MagicMock(return_value=SimpleNamespace(id="batch-retry-1"))
    with patch("app.api.v1.jobs.process_raw_jobs_batch.delay", batch_mock):
        retry_res = await client.post(
            "/api/v1/jobs/failed/retry",
            json={"job_ids": [str(j1.id)], "enqueue": True},
            cookies=admin_auth_headers["cookies"],
            headers=admin_auth_headers["headers"],
        )
    assert retry_res.status_code == 202
    assert retry_res.headers["location"] == "/api/v1/tasks/batch-retry-1"
    assert retry_res.json()["requeued"] == 1
    assert batch_mock.call_count == 1

    await mock_db_session.refresh(j1)
    assert j1.scrape_status == "raw"
    assert j1.queued_at is None


@pytest.mark.unit
async def test_bootstrap_cli_enqueues_once_when_empty_and_lifespan_is_decoupled(
    mock_db_session: AsyncSession, fake_redis, monkeypatch
):
    @asynccontextmanager
    async def _db_ctx():
        yield mock_db_session

    @asynccontextmanager
    async def _redis_ctx():
        yield fake_redis

    monkeypatch.setattr("app.tasks.bootstrap.create_worker_session_ctx", _db_ctx)
    monkeypatch.setattr("app.tasks.bootstrap.worker_redis_ctx", _redis_ctx)

    gh_delay = MagicMock()
    news_delay = MagicMock()
    with patch("app.tasks.job_tasks.scrape_github.delay", gh_delay), patch(
        "app.tasks.news_tasks.scrape_google_news.delay", news_delay
    ):
        first = await bootstrap_if_empty(enqueue=True)
        second = await bootstrap_if_empty(enqueue=True)

    assert first == {"github_enqueued": True, "news_enqueued": True}
    assert second == {"github_enqueued": False, "news_enqueued": False}
    assert gh_delay.call_count == 1
    assert news_delay.call_count == 1

    # When data already exists, bootstrap skips without even acquiring locks.
    await fake_redis.flushall()
    mock_db_session.add(
        Job(
            external_id="boot-1",
            source="github",
            title="Intern",
            company="Corp",
            apply_url="https://corp.example.com/1",
        )
    )
    mock_db_session.add(
        NewsArticle(
            title="Today Tech",
            url="https://news.example.com/1",
            url_sha256="a" * 64,
            source_domain="news.example.com",
            scraped_at=utc_now(),
        )
    )
    await mock_db_session.commit()

    third = await bootstrap_if_empty(enqueue=True)
    assert third == {"github_enqueued": False, "news_enqueued": False}


@pytest.mark.unit
async def test_fastapi_lifespan_does_not_enqueue_bootstrap_scrapes(monkeypatch):
    from app import main as app_main

    monkeypatch.setattr(app_main, "assert_schema_current", AsyncMock())
    monkeypatch.setattr(app_main, "verify_model", AsyncMock())
    monkeypatch.setattr(app_main, "close_redis_pool", AsyncMock())
    monkeypatch.setattr(app_main.sse, "close_sse_hubs", AsyncMock())
    monkeypatch.setattr(app_main, "engine", MagicMock(dispose=AsyncMock()))

    isolated_app = app_main.create_app()
    gh_delay = MagicMock()
    news_delay = MagicMock()
    with patch("app.tasks.job_tasks.scrape_github.delay", gh_delay), patch(
        "app.tasks.news_tasks.scrape_google_news.delay", news_delay
    ):
        async with app_main.lifespan(isolated_app):
            assert isolated_app.state.draining is False
        assert isolated_app.state.draining is True

    assert gh_delay.call_count == 0
    assert news_delay.call_count == 0
