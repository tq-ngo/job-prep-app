import uuid
from datetime import datetime, timezone

import pytest
from sqlalchemy.dialects import postgresql, sqlite
from sqlalchemy.orm import defer
from sqlmodel import select

from app.core.job_catalog import (
    ACTIVE_CANONICAL_FILTERS,
    InvalidJobFilterError,
    build_job_filters,
    get_public_stats,
    list_active_jobs,
    suggest_skills,
    to_job_list_item,
    to_job_read,
)
from app.models.job import Job
from app.scraping.db_sync import invalidate_jobs_count_cache
from redis.exceptions import RedisError


@pytest.mark.unit
def test_build_job_filters_always_enforces_active_canonical_predicate():
    filters, meta = build_job_filters(is_postgres=False)
    assert len(filters) == len(ACTIVE_CANONICAL_FILTERS)
    sql = str(select(Job).where(*filters).compile(dialect=sqlite.dialect()))
    assert "jobs.is_active" in sql
    assert "jobs.canonical_id IS NULL" in sql
    assert meta == {
        "search_term": None,
        "sk_clean": None,
        "normalized_sponsorship": None,
    }


@pytest.mark.unit
def test_build_job_filters_dialect_aware_skill_and_query():
    pg_filters, _ = build_job_filters(is_postgres=True, skill="python", q="graphql")
    pg_sql = str(select(Job).where(*pg_filters).compile(dialect=postgresql.dialect()))
    assert "@>" in pg_sql
    assert "CAST(jobs.skills AS TEXT)" not in pg_sql

    sqlite_filters, _ = build_job_filters(is_postgres=False, skill="python", q="graphql")
    sqlite_sql = str(select(Job).where(*sqlite_filters).compile(dialect=sqlite.dialect()))
    assert "CAST(jobs.skills AS TEXT)" in sqlite_sql
    assert "ESCAPE" in sqlite_sql


@pytest.mark.unit
@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("sponsorship_available", "sponsorship_available"),
        ("f1_eligible", "sponsorship_available"),
        ("cpt_opt", "sponsorship_available"),
        ("h1b", "sponsorship_available"),
        ("requires_citizenship", "citizenship"),
        ("citizenship", "citizenship"),
        ("no_sponsorship", "no_sponsorship"),
        ("not_sponsored", "no_sponsorship"),
        ("none", "no_sponsorship"),
    ],
)
def test_build_job_filters_normalizes_sponsorship_aliases(raw: str, expected: str):
    _, meta = build_job_filters(is_postgres=False, sponsorship=raw)
    assert meta["normalized_sponsorship"] == expected


@pytest.mark.unit
def test_build_job_filters_rejects_unknown_sponsorship():
    with pytest.raises(InvalidJobFilterError, match="Invalid sponsorship filter"):
        build_job_filters(is_postgres=False, sponsorship="invalid_value")


@pytest.mark.unit
def test_build_job_filters_escapes_wildcards_in_search_and_skill():
    _, meta = build_job_filters(is_postgres=False, q="100%_real\\deal", skill="C++_100%")
    assert meta["search_term"] == r"100\%\_real\\deal"
    assert meta["sk_clean"] == r"C++\_100\%"


@pytest.mark.unit
def test_to_job_list_item_and_to_job_read_share_unified_mapping():
    now = datetime(2026, 6, 1, 12, 0, tzinfo=timezone.utc)
    job = Job(
        id=uuid.uuid4(),
        external_id="stripe-1",
        source="github",
        source_url="https://github.com/example/README.md",
        title="Software Engineer Intern",
        company="Stripe",
        company_domain="stripe.com",
        location="San Francisco, CA (Hybrid)",
        apply_url="https://stripe.com/jobs/1",
        description="Build payments infrastructure. Visa sponsorship is available for H-1B.",
        salary_min=55,
        salary_max=65,
        salary_currency="USD",
        salary_period="hour",
        category="Others",
        skills=["Python", "Go"],
        seniority_level="Intern",
        employment_type="Internship",
        is_remote=False,
        sponsorship_status="sponsorship_available",
        sponsorship_label="Sponsorship Available",
        terms=["Summer 2026"],
        posted_at=now,
        scraped_at=now,
        enriched_at=now,
        is_active=True,
    )

    item = to_job_list_item(job)
    read = to_job_read(job)

    assert item.work_type == "hybrid"
    assert read.work_type == "hybrid"
    assert read.description == job.description
    assert not hasattr(item, "description")
    # Every JobListItem field on JobRead must match identically.
    assert read.model_dump(exclude={"description"}) == item.model_dump()


@pytest.mark.unit
async def test_to_job_list_item_does_not_lazy_load_deferred_description(mock_db_session):
    job = Job(
        id=uuid.uuid4(),
        external_id="defer-1",
        source="github",
        title="SWE Intern",
        company="Acme",
        location="Remote",
        apply_url="https://acme.com/jobs/1",
        description="Must be a US Citizen.",
        is_remote=True,
        sponsorship_status=None,
        sponsorship_label=None,
        is_active=True,
    )
    mock_db_session.add(job)
    await mock_db_session.commit()
    mock_db_session.expunge_all()

    loaded = (
        await mock_db_session.execute(
            select(Job).options(defer(Job.description)).where(Job.id == job.id)
        )
    ).scalar_one()

    item = to_job_list_item(loaded)
    assert item.work_type == "remote"
    # Deferred description was not loaded, so untagged job stays unclassified rather than raising MissingGreenlet.
    assert item.sponsorship_status is None
    assert item.sponsorship_label is None


class _BrokenRedis:
    async def get(self, *_args, **_kwargs):
        raise RedisError("redis unavailable")

    async def setex(self, *_args, **_kwargs):
        raise RedisError("redis unavailable")


@pytest.mark.unit
async def test_suggest_skills_orders_prefix_before_substring_and_caches(mock_db_session, fake_redis):
    primary = Job(
        id=uuid.uuid4(),
        external_id="sk-1",
        source="github",
        title="SWE Intern",
        company="Acme",
        apply_url="https://acme.com/1",
        skills=["TypeScript", "Python", "PyTorch", "NumPy"],
        is_active=True,
        canonical_id=None,
    )
    inactive = Job(
        id=uuid.uuid4(),
        external_id="sk-2",
        source="github",
        title="Old Intern",
        company="Acme",
        apply_url="https://acme.com/2",
        skills=["Pydantic"],
        is_active=False,
        canonical_id=None,
    )
    mock_db_session.add_all([primary, inactive])
    await mock_db_session.commit()

    # Prefix matches ("Python", "PyTorch") come before substring match ("NumPy"); inactive excluded.
    matches = await suggest_skills(mock_db_session, fake_redis, q="py", limit=10)
    assert matches == ["Python", "PyTorch", "NumPy"]

    # Fail-open when cache Redis raises RedisError.
    fallback = await suggest_skills(mock_db_session, _BrokenRedis(), q="py", limit=10)
    assert fallback == ["Python", "PyTorch", "NumPy"]


@pytest.mark.unit
async def test_list_active_jobs_uses_versioned_count_cache_and_fails_open(mock_db_session, fake_redis):
    j1 = Job(
        id=uuid.uuid4(),
        external_id="cnt-1",
        source="github",
        title="Backend Intern",
        company="Stripe",
        apply_url="https://stripe.com/1",
        is_active=True,
        canonical_id=None,
    )
    mock_db_session.add(j1)
    await mock_db_session.commit()

    first = await list_active_jobs(mock_db_session, fake_redis)
    assert first.total == 1

    # Add a second job; without version bump, cached count still returns 1.
    j2 = Job(
        id=uuid.uuid4(),
        external_id="cnt-2",
        source="github",
        title="Frontend Intern",
        company="Stripe",
        apply_url="https://stripe.com/2",
        is_active=True,
        canonical_id=None,
    )
    mock_db_session.add(j2)
    await mock_db_session.commit()

    cached = await list_active_jobs(mock_db_session, fake_redis)
    assert cached.total == 1

    # Bumping the count cache version immediately surfaces the updated count.
    await invalidate_jobs_count_cache(fake_redis)
    refreshed = await list_active_jobs(mock_db_session, fake_redis)
    assert refreshed.total == 2

    # Fail-open when Redis errors.
    unboxed = await list_active_jobs(mock_db_session, _BrokenRedis())
    assert unboxed.total == 2


@pytest.mark.unit
async def test_get_public_stats_counts_active_canonical_only_and_fails_open(mock_db_session, fake_redis):
    primary = Job(
        id=uuid.uuid4(),
        external_id="st-1",
        source="github",
        title="SWE Intern",
        company="Stripe",
        apply_url="https://stripe.com/1",
        is_active=True,
        canonical_id=None,
    )
    mock_db_session.add(primary)
    await mock_db_session.flush()
    duplicate = Job(
        id=uuid.uuid4(),
        external_id="st-2",
        source="linkedin",
        title="SWE Intern",
        company="Stripe",
        apply_url="https://stripe.com/1",
        is_active=True,
        canonical_id=primary.id,
    )
    inactive = Job(
        id=uuid.uuid4(),
        external_id="st-3",
        source="github",
        title="Expired Intern",
        company="OldCo",
        apply_url="https://oldco.com/1",
        is_active=False,
        canonical_id=None,
    )
    mock_db_session.add_all([duplicate, inactive])
    await mock_db_session.commit()

    stats = await get_public_stats(mock_db_session, fake_redis)
    assert stats["active_jobs"] == 1
    assert stats["companies"] == 1
    assert stats["added_24h"] == 1
    assert stats["last_crawl_at"] is not None

    # Fail-open when Redis errors.
    fallback = await get_public_stats(mock_db_session, _BrokenRedis())
    assert fallback["active_jobs"] == 1


@pytest.mark.unit
def test_sibling_routes_do_not_import_from_jobs_route():
    import ast
    from pathlib import Path

    v1_dir = Path(__file__).resolve().parents[2] / "app" / "api" / "v1"
    for route_name in ("search.py", "stats.py"):
        tree = ast.parse((v1_dir / route_name).read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.module:
                assert not node.module.startswith("app.api.v1.jobs"), (
                    f"{route_name} must not import from {node.module}"
                )
