import pytest
from app.scraping.db_sync import DatabaseSyncService, _key, _member
from app.scraping.categorize import CATEGORY_FAANG


@pytest.mark.pipeline
def test_collapse_intra_batch_deduplication():
    # Construct batch containing duplicate (external_id, source)
    raw_records = [
        {"external_id": "job-1", "source": "github", "title": "SWE 1"},
        {
            "external_id": "job-1",
            "source": "github",
            "title": "SWE 1 (updated)",
        },  # duplicate
        {"external_id": "job-2", "source": "github", "title": "SWE 2"},
        {
            "external_id": "job-1",
            "source": "linkedin",
            "title": "SWE 1",
        },  # distinct source
    ]

    collapsed = DatabaseSyncService._collapse_intra_batch(raw_records)
    # job-1 github should be collapsed to 1 entry
    assert len(collapsed) == 3
    keys = [_key(r) for r in collapsed]
    assert ("job-1", "github") in keys
    assert ("job-2", "github") in keys
    assert ("job-1", "linkedin") in keys


@pytest.mark.pipeline
def test_attach_fingerprints_and_classifications():
    records = [
        {
            "external_id": "apple-101",
            "source": "github",
            "company": "Apple",
            "title": "iOS Intern",
            "location": "Cupertino, CA",
            "apply_url": "https://jobs.apple.com/us/details/101",
        }
    ]

    DatabaseSyncService._attach_fingerprints(records)
    r = records[0]

    # Fingerprint attached
    assert "canonical_hash" in r
    assert len(r["canonical_hash"]) == 64

    # Categorization attached
    assert r["category"] == CATEGORY_FAANG

    # Company domain attached
    assert r["company_domain"] == "apple.com"


@pytest.mark.pipeline
def test_key_and_member_helpers():
    record = {"external_id": "test-123", "source": "linkedin"}
    k = _key(record)
    assert k == ("test-123", "linkedin")
    assert _member(k) == "linkedin:test-123"



@pytest.mark.pipeline
async def test_deactivate_unseen_github_relinks_canonical_and_invalidates_count_cache(
    mock_db_session, fake_redis
):
    import uuid
    from datetime import timedelta
    from app.core.datetime_utils import utc_now
    from app.models.job import Job
    from app.scraping.db_sync import JOBS_COUNT_VERSION_KEY
    from app.scraping.dedup import dedup_engine

    readme_a = "https://raw.githubusercontent.com/example/a/README.md"
    readme_b = "https://raw.githubusercontent.com/example/b/README.md"
    h = dedup_engine.generate_fingerprint("Stripe", "SWE Intern", "SF")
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
    import uuid
    from datetime import timedelta
    from app.core.datetime_utils import utc_now
    from app.models.job import Job
    from app.scraping.db_sync import JOBS_COUNT_VERSION_KEY
    from app.scraping.dedup import dedup_engine

    h = dedup_engine.generate_fingerprint("Acme", "SWE Intern", "NYC")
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
