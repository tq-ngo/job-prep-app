import uuid
from datetime import timedelta

import pytest
from cachetools import LRUCache
from sqlmodel import select

from app.core.datetime_utils import utc_now
from app.models.job import Job
from app.scraping.categorize import CATEGORY_FAANG
from app.scraping.db_sync import DatabaseSyncService, JOBS_COUNT_VERSION_KEY


@pytest.mark.pipeline
async def test_sync_batch_deduplicates_enriches_links_and_caches(mock_db_session, fake_redis):
    fetched_batches = []

    async def fake_fetch_descriptions(records):
        fetched_batches.append([(r["external_id"], r["source"]) for r in records])
        for r in records:
            r["description"] = "Full description for " + r["title"]
            r["description_source"] = "greenhouse"
        return len(records)

    raw_records = [
        {
            "external_id": "apple-101",
            "source": "github",
            "company": "Apple",
            "title": "iOS Intern",
            "location": "Cupertino, CA",
            "apply_url": "https://jobs.apple.com/us/details/101",
        },
        {
            # Intra-batch duplicate for (apple-101, github) should collapse to last entry
            "external_id": "apple-101",
            "source": "github",
            "company": "Apple",
            "title": "iOS Intern",
            "location": "Cupertino, CA",
            "apply_url": "https://jobs.apple.com/us/details/101",
        },
        {
            # Cross-source duplicate of the same Apple role on LinkedIn
            "external_id": "li-apple-101",
            "source": "linkedin",
            "company": "Apple",
            "title": "iOS Intern",
            "location": "Cupertino, CA",
            "apply_url": "https://www.linkedin.com/jobs/view/101",
        },
    ]

    svc = DatabaseSyncService(mock_db_session, seen_cache=LRUCache(maxsize=100))
    stats = await svc.sync_batch(
        raw_records,
        fake_fetch_descriptions,
        redis=fake_redis,
        cache_redis=fake_redis,
    )

    assert stats["inserted"] == 2
    assert stats["updated"] == 0
    assert stats["skipped"] == 0
    assert stats["descriptions"] == 2
    assert stats["linked"] == 1
    assert len(fetched_batches) == 1
    assert sorted(fetched_batches[0]) == [("apple-101", "github"), ("li-apple-101", "linkedin")]
    assert await fake_redis.get(JOBS_COUNT_VERSION_KEY) == "1"

    rows = (await mock_db_session.execute(select(Job).order_by(Job.source))).scalars().all()
    assert len(rows) == 2
    by_source = {row.source: row for row in rows}
    assert by_source["github"].category == CATEGORY_FAANG
    assert by_source["github"].company_domain == "apple.com"
    assert by_source["github"].canonical_hash == by_source["linkedin"].canonical_hash
    assert len(by_source["github"].canonical_hash) == 64
    canonical_rows = [r for r in rows if r.canonical_id is None]
    duplicate_rows = [r for r in rows if r.canonical_id is not None]
    assert len(canonical_rows) == 1
    assert len(duplicate_rows) == 1
    assert duplicate_rows[0].canonical_id == canonical_rows[0].id

    # Re-syncing the same batch hits L1/L2 cache and skips description fetching.
    stats2 = await svc.sync_batch(
        raw_records,
        fake_fetch_descriptions,
        redis=fake_redis,
        cache_redis=fake_redis,
    )
    assert stats2["inserted"] == 0
    assert stats2["updated"] == 0
    assert stats2["skipped"] == 2
    assert stats2["descriptions"] == 0
    assert len(fetched_batches) == 1


@pytest.mark.pipeline
async def test_sync_batch_reactivates_inactive_job_and_invalidates_count_cache(
    mock_db_session, fake_redis
):
    fetched = []

    async def fake_fetch(records):
        fetched.extend(records)
        for r in records:
            r["description"] = "Some job description"
        return len(records)

    batch = [
        {
            "external_id": "stripe-1",
            "source": "github",
            "company": "Stripe",
            "title": "Backend Intern",
            "location": "Remote",
            "apply_url": "https://stripe.com/jobs/1",
        }
    ]
    svc = DatabaseSyncService(mock_db_session, seen_cache=LRUCache(maxsize=100))
    first = await svc.sync_batch(batch, fake_fetch, redis=fake_redis, cache_redis=fake_redis)
    assert first["inserted"] == 1
    assert await fake_redis.get(JOBS_COUNT_VERSION_KEY) == "1"

    # Mark inactive as if dropped from feed
    job = (await mock_db_session.execute(select(Job))).scalar_one()
    job.is_active = False
    await mock_db_session.commit()

    # Re-syncing reactivates without re-fetching JD and bumps count cache version
    second = await svc.sync_batch(batch, fake_fetch, redis=fake_redis, cache_redis=fake_redis)
    assert second["skipped"] == 1
    assert second["inserted"] == 0
    assert len(fetched) == 1
    assert await fake_redis.get(JOBS_COUNT_VERSION_KEY) == "2"

    mock_db_session.expunge_all()
    refreshed = (await mock_db_session.execute(select(Job))).scalar_one()
    assert refreshed.is_active is True


@pytest.mark.pipeline
async def test_sync_batch_retries_missing_description_after_cooldown(
    mock_db_session, fake_redis
):
    attempts = [0]

    async def flaky_fetch(records):
        attempts[0] += 1
        if attempts[0] == 1:
            return 0  # JD fetch failed on first attempt
        for r in records:
            r["description"] = "Recovered JD body"
        return len(records)

    batch = [
        {
            "external_id": "acme-99",
            "source": "github",
            "company": "Acme",
            "title": "SWE Intern",
            "location": "NYC",
            "apply_url": "https://acme.com/jobs/99",
        }
    ]
    svc = DatabaseSyncService(mock_db_session, seen_cache=LRUCache(maxsize=100))

    # First sync fails to fetch JD; row is inserted with description=None
    s1 = await svc.sync_batch(batch, flaky_fetch, redis=fake_redis, cache_redis=fake_redis)
    assert s1["inserted"] == 1
    assert s1["descriptions"] == 0

    # Immediate re-sync respects 7-day cooldown (skips fetch)
    s2 = await svc.sync_batch(batch, flaky_fetch, redis=fake_redis, cache_redis=fake_redis)
    assert s2["skipped"] == 1
    assert attempts[0] == 1

    # Once description_fetched_at is older than 7 days, sync_batch retries JD extraction
    job = (await mock_db_session.execute(select(Job))).scalar_one()
    job.description_fetched_at = utc_now() - timedelta(days=8)
    await mock_db_session.commit()

    s3 = await svc.sync_batch(batch, flaky_fetch, redis=fake_redis, cache_redis=fake_redis)
    assert s3["updated"] == 1
    assert s3["descriptions"] == 1
    assert attempts[0] == 2

    mock_db_session.expunge_all()
    refreshed = (await mock_db_session.execute(select(Job))).scalar_one()
    assert refreshed.description == "Recovered JD body"


@pytest.mark.pipeline
async def test_deactivate_unseen_github_relinks_canonical_and_invalidates_count_cache(
    mock_db_session, fake_redis
):
    from app.scraping.dedup import generate_fingerprint

    readme_a = "https://raw.githubusercontent.com/example/a/README.md"
    readme_b = "https://raw.githubusercontent.com/example/b/README.md"
    h = generate_fingerprint("Stripe", "SWE Intern", "SF")
    earlier = utc_now() - timedelta(days=2)

    dropped = Job(
        id=uuid.uuid4(),
        external_id="gh-dropped",
        source="github",
        source_url=readme_a,
        title="SWE Intern",
        company="Stripe",
        apply_url="https://stripe.com/jobs/1",
        canonical_hash=h,
        is_active=True,
        first_seen_at=earlier,
    )
    mock_db_session.add(dropped)
    await mock_db_session.flush()

    duplicate = Job(
        id=uuid.uuid4(),
        external_id="li-dup",
        source="linkedin",
        title="SWE Intern",
        company="Stripe",
        apply_url="https://stripe.com/jobs/1",
        canonical_hash=h,
        canonical_id=dropped.id,
        is_active=True,
    )
    kept = Job(
        id=uuid.uuid4(),
        external_id="gh-kept",
        source="github",
        source_url=readme_a,
        title="Backend Intern",
        company="Stripe",
        apply_url="https://stripe.com/jobs/2",
        is_active=True,
    )
    other_readme = Job(
        id=uuid.uuid4(),
        external_id="gh-other",
        source="github",
        source_url=readme_b,
        title="Frontend Intern",
        company="Stripe",
        apply_url="https://stripe.com/jobs/3",
        is_active=True,
    )
    mock_db_session.add_all([duplicate, kept, other_readme])
    await mock_db_session.commit()

    svc = DatabaseSyncService(mock_db_session, cache_redis=fake_redis)

    # Empty inputs are a safe no-op.
    assert await svc.deactivate_unseen_github([], ["gh-kept"]) == 0
    assert await svc.deactivate_unseen_github([readme_a], []) == 0
    assert await fake_redis.get(JOBS_COUNT_VERSION_KEY) is None

    count = await svc.deactivate_unseen_github([readme_a], ["gh-kept"])
    assert count == 1
    assert await fake_redis.get(JOBS_COUNT_VERSION_KEY) == "1"

    mock_db_session.expunge_all()
    assert (await mock_db_session.get(Job, dropped.id)).is_active is False
    assert (await mock_db_session.get(Job, kept.id)).is_active is True
    assert (await mock_db_session.get(Job, other_readme.id)).is_active is True
    # Linked duplicate is automatically promoted to canonical.
    assert (await mock_db_session.get(Job, duplicate.id)).canonical_id is None

    # Second run with nothing new to deactivate does not bump version again.
    assert await svc.deactivate_unseen_github([readme_a], ["gh-kept"]) == 0
    assert await fake_redis.get(JOBS_COUNT_VERSION_KEY) == "1"


@pytest.mark.pipeline
async def test_deactivate_stale_jobs_relinks_canonical_and_invalidates_count_cache(
    mock_db_session, fake_redis
):
    from app.scraping.dedup import generate_fingerprint

    h = generate_fingerprint("Acme", "SWE Intern", "NYC")
    old = utc_now() - timedelta(days=30)

    stale = Job(
        id=uuid.uuid4(),
        external_id="li-stale",
        source="linkedin",
        title="SWE Intern",
        company="Acme",
        apply_url="https://acme.com/jobs/1",
        canonical_hash=h,
        is_active=True,
        scraped_at=old,
        first_seen_at=old,
    )
    mock_db_session.add(stale)
    await mock_db_session.flush()

    fresh_dup = Job(
        id=uuid.uuid4(),
        external_id="gh-fresh",
        source="github",
        title="SWE Intern",
        company="Acme",
        apply_url="https://acme.com/jobs/1",
        canonical_hash=h,
        canonical_id=stale.id,
        is_active=True,
    )
    fresh_li = Job(
        id=uuid.uuid4(),
        external_id="li-fresh",
        source="linkedin",
        title="ML Intern",
        company="Acme",
        apply_url="https://acme.com/jobs/2",
        is_active=True,
    )
    mock_db_session.add_all([fresh_dup, fresh_li])
    await mock_db_session.commit()

    svc = DatabaseSyncService(mock_db_session, cache_redis=fake_redis)
    count = await svc.deactivate_stale_jobs("linkedin", max_age_days=21)
    assert count == 1
    assert await fake_redis.get(JOBS_COUNT_VERSION_KEY) == "1"

    mock_db_session.expunge_all()
    assert (await mock_db_session.get(Job, stale.id)).is_active is False
    assert (await mock_db_session.get(Job, fresh_li.id)).is_active is True
    # Active GitHub duplicate is automatically promoted to canonical.
    assert (await mock_db_session.get(Job, fresh_dup.id)).canonical_id is None
