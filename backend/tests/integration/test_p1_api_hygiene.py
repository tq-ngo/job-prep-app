"""Integration tests for P1.6 HTTP hygiene (ETag/304, Location, Idempotency-Key, JSON body)."""
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.datetime_utils import utc_now
from app.models.job import Job


@pytest.mark.integration
async def test_get_job_supports_weak_etag_and_304(
    client: AsyncClient, auth_headers: dict, mock_db_session: AsyncSession
):
    job = Job(
        external_id="etag-job-1",
        source="github",
        title="Software Engineer Intern",
        company="Example Corp",
        location="Remote",
        apply_url="https://example.com/apply/1",
        description="Build distributed services.",
        skills=["Python", "FastAPI"],
        scraped_at=utc_now(),
        first_seen_at=utc_now(),
        is_active=True,
    )
    mock_db_session.add(job)
    await mock_db_session.commit()
    await mock_db_session.refresh(job)

    first = await client.get(
        f"/api/v1/jobs/{job.id}",
        cookies=auth_headers["cookies"],
    )
    assert first.status_code == 200
    assert first.headers["cache-control"] == "private, no-cache"
    etag = first.headers["etag"]
    assert etag.startswith('W/"')

    revalidated = await client.get(
        f"/api/v1/jobs/{job.id}",
        cookies=auth_headers["cookies"],
        headers={"If-None-Match": etag},
    )
    assert revalidated.status_code == 304
    assert revalidated.content == b""
    assert revalidated.headers["etag"] == etag
    assert revalidated.headers["cache-control"] == "private, no-cache"

    # Weak comparison also matches strong/comma-delimited client forms.
    strong_form = etag.removeprefix("W/")
    revalidated_multi = await client.get(
        f"/api/v1/jobs/{job.id}",
        cookies=auth_headers["cookies"],
        headers={"If-None-Match": f'W/"stale", {strong_form}'},
    )
    assert revalidated_multi.status_code == 304

    # Updating the job invalidates the ETag and returns 200 with a fresh tag.
    job.title = "Senior SWE Intern"
    await mock_db_session.commit()

    updated = await client.get(
        f"/api/v1/jobs/{job.id}",
        cookies=auth_headers["cookies"],
        headers={"If-None-Match": etag},
    )
    assert updated.status_code == 200
    assert updated.headers["etag"] != etag


@pytest.mark.integration
async def test_public_stats_supports_weak_etag_and_304(
    client: AsyncClient, mock_db_session: AsyncSession
):
    first = await client.get("/api/v1/stats/")
    assert first.status_code == 200
    assert first.headers["cache-control"] == "public, max-age=60"
    etag = first.headers["etag"]
    assert etag.startswith('W/"')

    # Second hit comes from Redis cache and matches If-None-Match -> 304.
    second = await client.get(
        "/api/v1/stats/",
        headers={"If-None-Match": etag},
    )
    assert second.status_code == 304
    assert second.content == b""
    assert second.headers["etag"] == etag
    assert second.headers["cache-control"] == "public, max-age=60"


@pytest.mark.integration
async def test_jobs_scrape_sets_location_and_enforces_idempotency_key(
    client: AsyncClient, admin_auth_headers: dict
):
    fake_github_task = SimpleNamespace(id="task-gh-1")
    fake_linkedin_task = SimpleNamespace(id="task-li-1")
    gh_mock = MagicMock(return_value=fake_github_task)
    li_mock = MagicMock(return_value=fake_linkedin_task)

    with patch("app.api.v1.jobs.scrape_github.delay", gh_mock), patch(
        "app.api.v1.jobs.scrape_linkedin.delay", li_mock
    ):
        headers = {**admin_auth_headers["headers"], "Idempotency-Key": "idem-gh-001"}
        res1 = await client.post(
            "/api/v1/jobs/scrape/github",
            cookies=admin_auth_headers["cookies"],
            headers=headers,
        )
        assert res1.status_code == 202
        assert res1.headers["location"] == "/api/v1/tasks/task-gh-1"
        assert res1.json()["status_url"] == "/api/v1/tasks/task-gh-1"
        assert gh_mock.call_count == 1

        # Replaying the exact same Idempotency-Key returns the original task without re-enqueuing.
        res2 = await client.post(
            "/api/v1/jobs/scrape/github",
            cookies=admin_auth_headers["cookies"],
            headers=headers,
        )
        assert res2.status_code == 202
        assert res2.headers["location"] == "/api/v1/tasks/task-gh-1"
        assert res2.json() == res1.json()
        assert gh_mock.call_count == 1

        # Reusing the same Idempotency-Key with a different source conflicts (409).
        conflict = await client.post(
            "/api/v1/jobs/scrape/linkedin",
            cookies=admin_auth_headers["cookies"],
            headers=headers,
        )
        assert conflict.status_code == 409
        assert li_mock.call_count == 0

        # `source=all` sets combined Location and status_url.
        res_all = await client.post(
            "/api/v1/jobs/scrape/all",
            cookies=admin_auth_headers["cookies"],
            headers={**admin_auth_headers["headers"], "Idempotency-Key": "idem-all-001"},
        )
        assert res_all.status_code == 202
        expected_loc = "/api/v1/tasks/task-gh-1,task-li-1"
        assert res_all.headers["location"] == expected_loc
        assert res_all.json()["status_url"] == expected_loc


@pytest.mark.integration
async def test_news_scrape_requires_json_body_and_supports_idempotency_key(
    client: AsyncClient, auth_headers: dict
):
    # Query-string-only call is rejected once `url` moved into the JSON body.
    legacy = await client.post(
        "/api/v1/news/scrape?url=https://example.com/a",
        cookies=auth_headers["cookies"],
        headers=auth_headers["headers"],
    )
    assert legacy.status_code == 422

    delay_mock = MagicMock(side_effect=[SimpleNamespace(id="news-t-1"), SimpleNamespace(id="news-t-2")])
    with patch("app.api.v1.news.validate_crawl_url", side_effect=lambda u: u), patch(
        "app.api.v1.news.crawl_news_site.delay", delay_mock
    ):
        headers = {**auth_headers["headers"], "Idempotency-Key": "idem-news-1"}
        res1 = await client.post(
            "/api/v1/news/scrape",
            json={"url": "https://example.com/article-1"},
            cookies=auth_headers["cookies"],
            headers=headers,
        )
        assert res1.status_code == 202
        assert res1.headers["location"] == "/api/v1/tasks/news-t-1"
        assert res1.json()["status_url"] == "/api/v1/tasks/news-t-1"
        assert delay_mock.call_count == 1

        # Replay returns original response & Location without calling delay again.
        res2 = await client.post(
            "/api/v1/news/scrape",
            json={"url": "https://example.com/article-1"},
            cookies=auth_headers["cookies"],
            headers=headers,
        )
        assert res2.status_code == 202
        assert res2.headers["location"] == "/api/v1/tasks/news-t-1"
        assert res2.json() == res1.json()
        assert delay_mock.call_count == 1

        # Reusing key with another URL yields 409 Conflict.
        conflict = await client.post(
            "/api/v1/news/scrape",
            json={"url": "https://example.com/article-2"},
            cookies=auth_headers["cookies"],
            headers=headers,
        )
        assert conflict.status_code == 409
        assert delay_mock.call_count == 1
