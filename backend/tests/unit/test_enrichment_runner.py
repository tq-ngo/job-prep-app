"""Unit tests for the shared 3-phase AI enrichment runner and batch dispatcher."""

import asyncio
from contextlib import asynccontextmanager
from datetime import timedelta
from unittest.mock import AsyncMock, MagicMock, patch
import uuid

import pytest

from app.ai.gemini_client import (
    GeminiConfigError,
    GeminiThrottled,
    GeminiTransientError,
    GeminiTruncatedError,
)
from app.core.datetime_utils import utc_now
from app.core.enrichment_claim import JOB_CLAIMS, NEWS_CLAIMS
from app.models.job import Job
from app.models.news import NewsArticle
from app.tasks.enrichment_runner import (
    EnrichmentResult,
    claim_and_dispatch_batch,
    run_ai_enrichment,
)
from app.tasks.news_tasks import save_article_and_queue_summary


def _make_job(**overrides) -> Job:
    defaults = dict(
        external_id=f"ext-{uuid.uuid4().hex[:8]}",
        source="github",
        title="SWE Intern",
        company="Acme",
        location="Remote",
        apply_url="https://example.com/apply",
        description="Build distributed Python services.",
        scrape_status="raw",
        is_active=True,
        canonical_id=None,
    )
    defaults.update(overrides)
    return Job(**defaults)


def _task_stub(retries: int = 0, max_retries: int = 2):
    task = MagicMock()
    task.request.retries = retries
    task.request.id = "runner-test-task"
    task.max_retries = max_retries
    task.retry.side_effect = RuntimeError("celery-retry")
    return task


def _session_factory(session):
    @asynccontextmanager
    async def _ctx():
        yield session

    return _ctx


def _redis_factory(fake_redis):
    @asynccontextmanager
    async def _ctx():
        yield fake_redis

    return _ctx


@pytest.mark.unit
async def test_run_ai_enrichment_completes_three_phase_flow_and_notifies(mock_db_session, fake_redis):
    job = _make_job()
    mock_db_session.add(job)
    await mock_db_session.commit()
    _, claim_ts = await JOB_CLAIMS.claim_one(mock_db_session, job.id)

    completed_rows = []

    async def work(snapshot, ctx):
        await ctx.checkpoint({"skills": ["Python"]})
        return EnrichmentResult(values={"skills": ["Python", "SQL"]}, final_status="enriched")

    async def on_completed(updated, result, redis):
        completed_rows.append((updated.id, result.final_status))

    status = await run_ai_enrichment(
        store=JOB_CLAIMS,
        row_id=job.id,
        claim=claim_ts.isoformat(),
        task=_task_stub(),
        session_factory=_session_factory(mock_db_session),
        redis_factory=_redis_factory(fake_redis),
        snapshot_fn=lambda row: row.title,
        work_fn=work,
        on_completed=on_completed,
    )

    assert status == "enriched"
    assert completed_rows == [(job.id, "enriched")]
    refreshed = await mock_db_session.get(Job, job.id)
    assert refreshed.scrape_status == "enriched"
    assert refreshed.skills == ["Python", "SQL"]
    assert refreshed.queued_at is None


@pytest.mark.unit
async def test_run_ai_enrichment_releases_claim_on_cancellation(mock_db_session, fake_redis):
    job = _make_job()
    mock_db_session.add(job)
    await mock_db_session.commit()
    _, claim_ts = await JOB_CLAIMS.claim_one(mock_db_session, job.id)

    async def cancelled_work(snapshot, ctx):
        raise asyncio.CancelledError()

    with pytest.raises(asyncio.CancelledError):
        await run_ai_enrichment(
            store=JOB_CLAIMS,
            row_id=job.id,
            claim=claim_ts.isoformat(),
            task=_task_stub(),
            session_factory=_session_factory(mock_db_session),
            redis_factory=_redis_factory(fake_redis),
            snapshot_fn=lambda row: row.title,
            work_fn=cancelled_work,
        )

    refreshed = await mock_db_session.get(Job, job.id)
    assert refreshed.scrape_status == "raw"
    assert refreshed.queued_at is None


@pytest.mark.unit
async def test_run_ai_enrichment_handles_daily_quota_and_transient_retries(mock_db_session, fake_redis):
    job = _make_job()
    mock_db_session.add(job)
    await mock_db_session.commit()
    _, claim_ts = await JOB_CLAIMS.claim_one(mock_db_session, job.id)

    async def daily_quota_work(snapshot, ctx):
        raise GeminiTransientError("daily quota", retry_after=120, is_daily_quota=True)

    status = await run_ai_enrichment(
        store=JOB_CLAIMS,
        row_id=job.id,
        claim=claim_ts.isoformat(),
        task=_task_stub(),
        session_factory=_session_factory(mock_db_session),
        redis_factory=_redis_factory(fake_redis),
        snapshot_fn=lambda row: row.title,
        work_fn=daily_quota_work,
    )
    assert status == "throttled"
    assert await fake_redis.ttl("gemini:daily_cooldown:background") > 0
    refreshed = await mock_db_session.get(Job, job.id)
    assert refreshed.scrape_status == "raw"


@pytest.mark.unit
async def test_run_ai_enrichment_handles_config_truncated_and_fallback_policies(mock_db_session, fake_redis):
    job = _make_job()
    mock_db_session.add(job)
    await mock_db_session.commit()
    _, claim_ts = await JOB_CLAIMS.claim_one(mock_db_session, job.id)

    failed_ids = []

    async def truncated_work(snapshot, ctx):
        raise GeminiTruncatedError("MAX_TOKENS")

    async def on_failed(row, redis):
        failed_ids.append(row.id)

    with pytest.raises(GeminiTruncatedError):
        await run_ai_enrichment(
            store=JOB_CLAIMS,
            row_id=job.id,
            claim=claim_ts.isoformat(),
            task=_task_stub(),
            session_factory=_session_factory(mock_db_session),
            redis_factory=_redis_factory(fake_redis),
            snapshot_fn=lambda row: row.title,
            work_fn=truncated_work,
            on_failed=on_failed,
        )

    assert failed_ids == [job.id]
    refreshed = await mock_db_session.get(Job, job.id)
    assert refreshed.scrape_status == "failed"

    # Test fallback_fn on NewsArticle (whose schema supports 'fallback' status).
    article = NewsArticle(
        url=f"https://example.com/news/{uuid.uuid4().hex[:8]}",
        url_sha256=uuid.uuid4().hex * 2,
        title="Fallback Story",
        source_domain="example.com",
        summary_status="raw",
        scraped_at=utc_now(),
    )
    mock_db_session.add(article)
    await mock_db_session.commit()
    _, claim_ts2 = await NEWS_CLAIMS.claim_one(mock_db_session, article.id)

    async def throttled_work(snapshot, ctx):
        raise GeminiThrottled("daily", retry_after=900, is_daily_quota=True)

    status = await run_ai_enrichment(
        store=NEWS_CLAIMS,
        row_id=article.id,
        claim=claim_ts2.isoformat(),
        task=_task_stub(),
        session_factory=_session_factory(mock_db_session),
        redis_factory=_redis_factory(fake_redis),
        snapshot_fn=lambda row: row.title,
        work_fn=throttled_work,
        fallback_fn=lambda snapshot: EnrichmentResult(
            values={"summary": "Extractive fallback", "categories": ["News"], "tags": ["Tech"]},
            final_status="fallback",
        ),
    )
    assert status == "fallback"
    refreshed2 = await mock_db_session.get(NewsArticle, article.id)
    assert refreshed2.summary_status == "fallback"
    assert refreshed2.summary == "Extractive fallback"


@pytest.mark.unit
async def test_claim_and_dispatch_batch_rolls_back_failed_dispatches(mock_db_session):
    j1 = _make_job()
    j2 = _make_job()
    stale = _make_job(scrape_status="queued", queued_at=utc_now() - timedelta(minutes=90))
    mock_db_session.add_all([j1, j2, stale])
    await mock_db_session.commit()

    dispatched: list[uuid.UUID] = []
    attempts = 0

    async def flaky_dispatch(row_id: uuid.UUID, claim_iso: str) -> None:
        nonlocal attempts
        attempts += 1
        if attempts == 2:
            raise RuntimeError("broker down")
        dispatched.append(row_id)

    result = await claim_and_dispatch_batch(
        store=JOB_CLAIMS,
        session_factory=_session_factory(mock_db_session),
        dispatch_fn=flaky_dispatch,
        limit=10,
        capacity=5,
        reap_stale_after_minutes=60,
    )

    assert result.reaped == 1
    assert result.claimed == 3
    assert result.enqueued == 2
    # The single failed dispatch was rolled back to 'raw'.
    counts = await JOB_CLAIMS.count_by_status(mock_db_session)
    assert counts["queued"] == 2
    assert counts["raw"] == 1


@pytest.mark.unit
async def test_save_article_and_queue_summary_uses_claim_and_dispatch_and_rolls_back(
    mock_db_session,
):
    html = (
        "<html><head><title>AI Systems Breakthrough</title></head>"
        "<body><article><h1>AI Systems Breakthrough</h1>"
        "<p>Engineers published a major distributed systems benchmark today for cloud inference.</p>"
        "</article></body></html>"
    )
    url = f"https://example.com/news/{uuid.uuid4().hex[:8]}"

    with patch("app.tasks.news_tasks._best_effort_publish_news", AsyncMock()), patch(
        "app.tasks.news_tasks.summarize_article.delay", side_effect=RuntimeError("broker down")
    ):
        with pytest.raises(RuntimeError, match="broker down"):
            await save_article_and_queue_summary(url, html, mock_db_session)

    # Article exists but its claim was rolled back to 'raw' by NEWS_CLAIMS.claim_and_dispatch.
    counts = await NEWS_CLAIMS.count_by_status(mock_db_session)
    assert counts["raw"] == 1
    assert counts["queued"] == 0
