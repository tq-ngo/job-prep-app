"""Unit tests for the consolidated EnrichmentClaimStore module (Jobs & News)."""

from datetime import timedelta
import uuid

import pytest

from app.core.enrichment_claim import JOB_CLAIMS, NEWS_CLAIMS, tasks_per_minute
from app.core.datetime_utils import as_utc, utc_now
from app.models.job import Job
from app.models.news import NewsArticle


def _make_job(**overrides) -> Job:
    defaults = dict(
        external_id=f"ext-{uuid.uuid4().hex[:8]}",
        source="github",
        title="SWE Intern",
        company="Acme",
        location="Remote",
        apply_url="https://example.com/apply",
        scrape_status="raw",
        is_active=True,
        canonical_id=None,
    )
    defaults.update(overrides)
    return Job(**defaults)


def _make_article(**overrides) -> NewsArticle:
    url = overrides.get("url", f"https://example.com/news/{uuid.uuid4().hex[:8]}")
    defaults = dict(
        url=url,
        url_sha256=uuid.uuid4().hex * 2,
        title="Tech Headline",
        source_domain="example.com",
        summary_status="raw",
    )
    defaults.update(overrides)
    return NewsArticle(**defaults)


def test_tasks_per_minute_parses_celery_rate_limits():
    assert tasks_per_minute("10/m") == 10.0
    assert tasks_per_minute("2/s") == 120.0
    assert tasks_per_minute("60/h") == 1.0
    assert tasks_per_minute("5") == 300.0
    assert tasks_per_minute("") == 1.0
    assert tasks_per_minute("invalid") == 1.0


@pytest.mark.asyncio
async def test_claim_one_verify_complete_and_superseded(mock_db_session):
    job = _make_job()
    mock_db_session.add(job)
    await mock_db_session.commit()

    claimed = await JOB_CLAIMS.claim_one(mock_db_session, job.id)
    assert claimed is not None
    row, claim_ts = claimed
    assert row.scrape_status == "queued"
    assert JOB_CLAIMS.holds(row, claim_ts)

    # Second claim while already queued must fail
    assert await JOB_CLAIMS.claim_one(mock_db_session, job.id) is None

    # Stale token cannot complete
    stale_ts = claim_ts - timedelta(seconds=5)
    assert await JOB_CLAIMS.complete(mock_db_session, job.id, stale_ts, {"skills": ["Python"]}) is None

    # Matching token completes and clears queued_at
    done = await JOB_CLAIMS.complete(mock_db_session, job.id, claim_ts, {"skills": ["Python"]})
    assert done is not None
    assert done.scrape_status == "enriched"
    assert done.queued_at is None
    assert done.enriched_at is not None
    assert done.skills == ["Python"]


@pytest.mark.asyncio
async def test_claim_and_dispatch_rolls_back_on_broker_error(mock_db_session):
    article = _make_article(summary_status="failed")
    mock_db_session.add(article)
    await mock_db_session.commit()

    async def failing_dispatch(_aid, _claim_iso):
        raise RuntimeError("broker down")

    with pytest.raises(RuntimeError, match="broker down"):
        await NEWS_CLAIMS.claim_and_dispatch(mock_db_session, article.id, failing_dispatch)

    refreshed = await mock_db_session.get(NewsArticle, article.id)
    assert refreshed is not None
    assert refreshed.summary_status == "raw"
    assert refreshed.queued_at is None


@pytest.mark.asyncio
async def test_claim_batch_respects_capacity_and_filters(mock_db_session):
    j_active = _make_job(scrape_status="raw", is_active=True, canonical_id=None)
    j_inactive = _make_job(scrape_status="raw", is_active=False, canonical_id=None)
    j_queued = _make_job(scrape_status="queued", queued_at=utc_now())
    mock_db_session.add_all([j_active, j_inactive, j_queued])
    await mock_db_session.commit()

    # Capacity 2 with 1 already queued -> at most 1 claimed, only active canonical
    queued_before, claimed = await JOB_CLAIMS.claim_batch(
        mock_db_session,
        limit=10,
        capacity=2,
        extra_raw_filters=(Job.is_active == True, Job.canonical_id.is_(None)),  # noqa: E712
        order_by=Job.first_seen_at.desc(),
    )
    assert queued_before == 1
    assert len(claimed) == 1
    assert claimed[0][0] == j_active.id


@pytest.mark.asyncio
async def test_reap_stale_requeue_failed_and_count_by_status(mock_db_session):
    now = utc_now()
    stale = _make_job(scrape_status="queued", queued_at=now - timedelta(minutes=90))
    fresh = _make_job(scrape_status="queued", queued_at=now - timedelta(minutes=5))
    failed = _make_job(scrape_status="failed")
    mock_db_session.add_all([stale, fresh, failed])
    await mock_db_session.commit()

    reaped = await JOB_CLAIMS.reap_stale(mock_db_session, stale_after_minutes=60)
    assert reaped == 1

    counts = await JOB_CLAIMS.count_by_status(mock_db_session)
    assert counts == {"raw": 1, "queued": 1, "enriched": 0, "failed": 1}

    requeued = await JOB_CLAIMS.requeue_failed(
        mock_db_session,
        extra_filters=(Job.is_active == True,),  # noqa: E712
        order_by=(Job.scraped_at.desc(), Job.id),
    )
    assert requeued == [failed.id]
    assert (await JOB_CLAIMS.count_by_status(mock_db_session))["failed"] == 0


@pytest.mark.asyncio
async def test_news_claim_rejects_already_enriched(mock_db_session):
    art = _make_article(summary_status="raw", enriched_at=utc_now())
    mock_db_session.add(art)
    await mock_db_session.commit()

    assert await NEWS_CLAIMS.claim_one(mock_db_session, art.id) is None
    assert not NEWS_CLAIMS.holds(art, None)
