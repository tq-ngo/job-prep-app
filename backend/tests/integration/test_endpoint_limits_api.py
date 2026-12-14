from unittest.mock import AsyncMock, patch

import pytest
from httpx import AsyncClient

from app.ai.gemini_client import GeminiTransientError
from app.config import settings


@pytest.fixture
def gemini_key(monkeypatch):
    monkeypatch.setattr(settings, "GEMINI_API_KEY", "test-key")


# ── Semantic search ─────────────────────────────────────────────────────

@pytest.mark.integration
@pytest.mark.parametrize(
    "params",
    [
        {"query_text": "x" * 201},
        {"query_text": "x"},
        {"query_text": "react", "page": 21},
    ],
)
async def test_search_rejects_out_of_bounds_params(client: AsyncClient, auth_headers, params):
    res = await client.get("/api/v1/search/semantic", params=params, cookies=auth_headers["cookies"])
    assert res.status_code == 422


@pytest.mark.integration
async def test_search_hides_embedding_errors(client: AsyncClient, auth_headers, gemini_key):
    with patch(
        "app.api.v1.search.generate_embedding",
        new=AsyncMock(side_effect=RuntimeError("API key AIza-secret invalid")),
    ):
        res = await client.get(
            "/api/v1/search/semantic", params={"query_text": "react"}, cookies=auth_headers["cookies"]
        )
    assert res.status_code == 503
    assert "AIza" not in res.text


@pytest.mark.integration
async def test_search_passes_through_retry_after(client: AsyncClient, auth_headers, gemini_key):
    with patch(
        "app.api.v1.search.generate_embedding",
        new=AsyncMock(side_effect=GeminiTransientError("429", retry_after=26)),
    ):
        res = await client.get(
            "/api/v1/search/semantic", params={"query_text": "react"}, cookies=auth_headers["cookies"]
        )
    assert res.status_code == 503
    assert res.headers["retry-after"] == "26"


@pytest.mark.integration
async def test_semantic_search_validates_shared_filters_before_embedding(client: AsyncClient, auth_headers, gemini_key):
    with patch("app.api.v1.search.generate_embedding", new=AsyncMock()) as embed:
        res = await client.get(
            "/api/v1/search/semantic",
            params={"query_text": "backend", "sponsorship": "bogus"},
            cookies=auth_headers["cookies"],
        )
    assert res.status_code == 422
    embed.assert_not_awaited()


@pytest.mark.integration
async def test_semantic_search_applies_shared_job_filters(client: AsyncClient, auth_headers, gemini_key, mock_db_session):
    import uuid
    from app.models.job import Job

    j1 = Job(
        id=uuid.uuid4(),
        external_id="sem-1",
        source="github",
        title="Backend Intern",
        company="Google",
        category="FAANG+",
        is_remote=False,
        sponsorship_status="sponsorship_available",
        skills=["Python", "FastAPI"],
        apply_url="https://google.com/jobs/1",
        is_active=True,
        canonical_id=None,
        embedding=[0.1] * 768,
    )
    j2 = Job(
        id=uuid.uuid4(),
        external_id="sem-2",
        source="linkedin",
        title="Quant Intern",
        company="Citadel",
        category="Quant",
        is_remote=True,
        sponsorship_status="no_sponsorship",
        skills=["C++"],
        apply_url="https://citadel.com/jobs/2",
        is_active=True,
        canonical_id=None,
        embedding=[0.1] * 768,
    )
    mock_db_session.add_all([j1, j2])
    await mock_db_session.commit()

    # On SQLite mock, stub cosine_distance ordering so we verify filter WHERE clauses.
    from pgvector.sqlalchemy import Vector
    from sqlalchemy import literal
    with patch("app.api.v1.search._query_embedding", new=AsyncMock(return_value=[0.1] * 768)), patch.object(
        Vector.Comparator, "cosine_distance", return_value=literal(0.0)
    ):
        res = await client.get(
            "/api/v1/search/semantic",
            params={
                "query_text": "software intern",
                "source": "github",
                "category": "FAANG+",
                "sponsorship": "sponsorship_available",
                "skill": "Python",
            },
            cookies=auth_headers["cookies"],
        )

    assert res.status_code == 200
    data = res.json()
    assert data["total"] == 1
    assert data["items"][0]["external_id"] == "sem-1"


@pytest.mark.unit
async def test_query_embeddings_are_cached(gemini_key):
    from app.api.v1.search import _query_embedding

    embed = AsyncMock(return_value=[0.1, 0.2])
    with patch("app.api.v1.search.generate_embedding", new=embed):
        first = await _query_embedding("React  Frontend")
        second = await _query_embedding("react frontend")  # same after normalizing

    assert first == second == [0.1, 0.2]
    embed.assert_awaited_once_with("react frontend", task_type="RETRIEVAL_QUERY")


# ── SSE ─────────────────────────────────────────────────────────────────

@pytest.mark.unit
@pytest.mark.parametrize(
    "raw, expected",
    [
        ("1730000000000-0", "1730000000000-0"),
        ("garbage", None),
        ("$", None),
        ("1-2-3", None),
        ("", None),
        (None, None),
    ],
)
def test_sse_last_event_id_is_sanitized(raw, expected):
    from app.api.v1.sse import sanitize_last_event_id

    assert sanitize_last_event_id(raw) == expected


@pytest.mark.unit
async def test_sse_caps_streams_per_user(fake_redis):
    from app.api.v1.sse import MAX_STREAMS_PER_USER, _register_stream

    for i in range(MAX_STREAMS_PER_USER):
        assert await _register_stream(fake_redis, "u@example.com", f"s{i}")
    assert not await _register_stream(fake_redis, "u@example.com", "one-too-many")
    # The refused stream doesn't hold a slot, and other users are unaffected.
    assert await fake_redis.zcard("sse:streams:u@example.com") == MAX_STREAMS_PER_USER
    assert await _register_stream(fake_redis, "other@example.com", "s0")


@pytest.mark.unit
async def test_sse_stale_streams_free_their_slots(fake_redis):
    from app.api.v1.sse import MAX_STREAMS_PER_USER, _refresh_heartbeat, _register_stream

    key = "sse:streams:u@example.com"
    # Streams whose process died without cleanup: heartbeats from 1970.
    await fake_redis.zadd(key, {f"dead{i}": 1.0 for i in range(MAX_STREAMS_PER_USER)})
    assert await _register_stream(fake_redis, "u@example.com", "fresh")

    # Heartbeat refresh on an active stream also prunes expired stale members.
    await fake_redis.zadd(key, {"leaked": 1.0})
    await _refresh_heartbeat(key, "fresh")
    assert await fake_redis.zscore(key, "leaked") is None
    assert await fake_redis.zscore(key, "fresh") is not None


@pytest.mark.integration
async def test_sse_refuses_disabled_user(client: AsyncClient, auth_headers, test_user, mock_db_session):
    test_user.is_active = False
    mock_db_session.add(test_user)
    await mock_db_session.commit()

    res = await client.get("/api/v1/stream/jobs/alerts", cookies=auth_headers["cookies"])
    assert res.status_code == 401


@pytest.mark.unit
async def test_sse_stream_hub_fans_out_with_single_reader_and_cleans_up():
    import asyncio
    import json
    from app.api.v1.sse import _StreamHub

    created_clients = 0

    class _FakeStreamRedis:
        def __init__(self):
            self.calls = 0
            self.closed = False

        async def xread(self, streams, count=50, block=None):
            self.calls += 1
            if self.calls == 1:
                await asyncio.sleep(0.01)
                return [
                    (
                        "jobs:events",
                        [
                            ("1730000000001-0", {"data": json.dumps({"kind": "created", "id": "j1"})}),
                            ("1730000000002-0", {"data": json.dumps({"kind": "enriched", "id": "j1", "skills": ["Python"]})}),
                        ],
                    )
                ]
            await asyncio.sleep(5)
            return []

        async def aclose(self, close_connection_pool=True):
            self.closed = True

    fake_reader = _FakeStreamRedis()

    def _factory():
        nonlocal created_clients
        created_clients += 1
        return fake_reader

    hub = _StreamHub("jobs:events", redis_factory=_factory)
    q1 = await hub.subscribe()
    q2 = await hub.subscribe()

    msg1_a = await asyncio.wait_for(q1.get(), timeout=1.0)
    msg1_b = await asyncio.wait_for(q2.get(), timeout=1.0)
    msg2_a = await asyncio.wait_for(q1.get(), timeout=1.0)
    msg2_b = await asyncio.wait_for(q2.get(), timeout=1.0)

    assert created_clients == 1
    assert msg1_a == msg1_b == ("1730000000001-0", {"kind": "created", "id": "j1"})
    assert msg2_a == msg2_b == ("1730000000002-0", {"kind": "enriched", "id": "j1", "skills": ["Python"]})

    await hub.unsubscribe(q1)
    assert hub._reader_task is not None and not hub._reader_task.done()
    await hub.unsubscribe(q2)
    assert hub._reader_task is None
    assert fake_reader.closed is True


@pytest.mark.unit
async def test_sse_generator_replays_last_event_id_and_deduplicates_live_events(fake_redis, monkeypatch):
    import asyncio
    import json
    from types import SimpleNamespace
    from app.api.v1 import sse as sse_mod

    await fake_redis.xadd("jobs:events", {"data": json.dumps({"kind": "created", "id": "old"})}, id="1730000000000-0")
    await fake_redis.xadd("jobs:events", {"data": json.dumps({"kind": "created", "id": "missed"})}, id="1730000000001-0")

    class _HubReader:
        async def xread(self, streams, count=50, block=None):
            await asyncio.sleep(0.01)
            return [
                (
                    "jobs:events",
                    [
                        ("1730000000001-0", {"data": json.dumps({"kind": "created", "id": "missed"})}),
                        ("1730000000002-0", {"data": json.dumps({"kind": "enriched", "id": "live", "skills": ["Go"]})}),
                    ],
                )
            ]

        async def aclose(self, close_connection_pool=True):
            pass

    test_hub = sse_mod._StreamHub("jobs:events", redis_factory=_HubReader)
    monkeypatch.setattr(sse_mod, "_jobs_hub", test_hub)

    disconnects = 0

    class _Req:
        async def is_disconnected(self):
            nonlocal disconnects
            disconnects += 1
            return disconnects > 3

    req = _Req()
    gen = sse_mod.job_event_generator(req, {"go"}, "raw-tok", "1730000000000-0", "u@example.com", "sid-1")
    frames = []
    async for chunk in gen:
        frames.append(chunk)
        if len(frames) >= 2:
            break
    await gen.aclose()

    assert frames[0] == "retry: 3000\n\n"
    # "missed" was kind=created so filtered by skills; "live" (Go) arrived once without replay dup.
    assert "id: 1730000000002-0" in frames[1]
    assert '"id": "live"' in frames[1]
    assert test_hub._reader_task is None


# ── CSRF on state-changing scrape routes ────────────────────────────────

@pytest.mark.integration
@pytest.mark.parametrize(
    ("path", "json_body"),
    [
        ("/api/v1/jobs/scrape/github", None),
        ("/api/v1/news/scrape", {"url": "https://example.com"}),
    ],
)
async def test_scrape_routes_require_csrf(client: AsyncClient, auth_headers, path, json_body):
    res = await client.post(path, json=json_body, cookies=auth_headers["cookies"])  # no X-CSRF-Token
    assert res.status_code == 403


# ── JobCreate.apply_url ─────────────────────────────────────────────────

@pytest.mark.unit
@pytest.mark.parametrize("url", ["javascript:alert(1)", "data:text/html,x", "ftp://x/y", "//evil.com"])
def test_apply_url_rejects_non_http_schemes(url):
    from pydantic import ValidationError

    from app.schemas.job import JobCreate

    with pytest.raises(ValidationError):
        JobCreate(
            external_id="1", source="github", title="SWE Intern", company="Acme", apply_url=url
        )


# ── Settings ────────────────────────────────────────────────────────────

def _settings(**overrides):
    from app.config import Settings

    base = dict(
        DATABASE_URL="postgresql+asyncpg://x/y",
        REDIS_URL="redis://x",
        CELERY_BROKER_URL="redis://x",
        CELERY_RESULT_BACKEND="redis://x",
        SECRET_KEY="k" * 40,
    )
    return Settings(_env_file=None, **{**base, **overrides})


@pytest.mark.unit
def test_settings_reject_wildcard_cors():
    with pytest.raises(ValueError, match="CORS_ORIGINS"):
        _settings(CORS_ORIGINS="http://localhost,*")


@pytest.mark.unit
def test_settings_validate_samesite():
    assert _settings(COOKIE_SAMESITE="Strict").COOKIE_SAMESITE == "strict"
    with pytest.raises(ValueError, match="COOKIE_SAMESITE must be one of"):
        _settings(COOKIE_SAMESITE="sometimes")
    with pytest.raises(ValueError, match="requires COOKIE_SECURE"):
        _settings(COOKIE_SAMESITE="none", COOKIE_SECURE=False)


@pytest.mark.unit
def test_docs_disabled_in_production(monkeypatch):
    from app import main

    monkeypatch.setattr(settings, "APP_ENV", "production")
    prod_app = main.create_app()
    assert prod_app.docs_url is None
    assert prod_app.redoc_url is None
    assert prod_app.openapi_url is None
