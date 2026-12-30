import pytest

from app.scraping.dedup import (
    JobDeduplicator,
    NewsUrlDeduplicator,
    canonicalize_url,
    generate_fingerprint,
    normalize_text,
    url_hash,
)


@pytest.mark.unit
def test_canonicalize_url_strips_tracking():
    raw_url = (
        "HTTP://Jobs.Amazon.com/pv/123/?"
        "utm_source=linkedin&utm_medium=feed&ref=banner&job_id=456&trk=direct"
    )
    assert canonicalize_url(raw_url) == "https://jobs.amazon.com/pv/123?job_id=456"
    assert JobDeduplicator.canonicalize_url(raw_url) == "https://jobs.amazon.com/pv/123?job_id=456"


@pytest.mark.unit
def test_canonicalize_url_trailing_slashes_and_casing():
    raw_url = "HTTPS://WWW.EXAMPLE.COM/Careers/SWE-Intern/"
    assert canonicalize_url(raw_url) == "https://www.example.com/Careers/SWE-Intern"


@pytest.mark.unit
def test_normalize_text():
    assert (
        normalize_text("  Apple, Inc. - Software (Intern)  ")
        == "apple inc software intern"
    )
    assert normalize_text("") == ""
    assert normalize_text(None) == ""
    assert JobDeduplicator.normalize_text("  Stripe  ") == "stripe"


@pytest.mark.unit
def test_generate_fingerprint_deterministic_and_space_invariant():
    fp1 = generate_fingerprint(
        company="Stripe",
        title="Software Engineer Intern",
        location="San Francisco, CA",
    )
    fp2 = JobDeduplicator.generate_fingerprint(
        company="  stripe  ",
        title="Software   Engineer Intern!",
        location="San Francisco CA",
    )
    assert fp1 == fp2
    assert len(fp1) == 64  # SHA-256 hex length
    assert len(url_hash("https://example.com/news/1?utm_source=x")) == 64


@pytest.mark.unit
def test_job_deduplicator_is_pure_and_stateless():
    assert not hasattr(JobDeduplicator, "is_seen")
    assert not hasattr(JobDeduplicator, "mark_seen")


@pytest.mark.unit
async def test_news_url_deduplicator_three_layer_lookup_and_ttl(mock_db_session, fake_redis):
    now = [1_000_000.0]
    url = "https://techcrunch.com/2026/01/01/ai-launch/?utm_source=rss"
    same_url_clean = "https://techcrunch.com/2026/01/01/ai-launch"

    dedup = NewsUrlDeduplicator(redis=fake_redis, clock=lambda: now[0])
    assert await dedup.is_seen(url, mock_db_session) is False

    # Mark seen writes durably to DB, L2 Redis, and L1 LRU
    await dedup.mark_seen(url, mock_db_session, source_type="news")
    assert await dedup.is_seen(same_url_clean, mock_db_session) is True

    # Fresh instance (cold L1) still sees it via L2 Redis
    dedup_l2 = NewsUrlDeduplicator(redis=fake_redis, clock=lambda: now[0])
    assert await dedup_l2.is_seen(same_url_clean, mock_db_session) is True

    # Advance clock past TTL and use a fresh instance: L2 expires, falls through to L3 DB
    now[0] += NewsUrlDeduplicator.URL_SEEN_TTL_SECONDS + 10
    dedup_l3 = NewsUrlDeduplicator(redis=fake_redis, clock=lambda: now[0])
    assert await dedup_l3.is_seen(same_url_clean, mock_db_session) is True
