import fakeredis.aioredis
from fastapi import Depends, FastAPI
from httpx import ASGITransport, AsyncClient


async def test_fastapi_redis_dependencies_can_be_overridden_independently():
    from app.core.redis import get_cache_redis, get_state_redis

    state_fake = fakeredis.aioredis.FakeRedis(decode_responses=True)
    cache_fake = fakeredis.aioredis.FakeRedis(decode_responses=True)
    await state_fake.set("who", "state")
    await cache_fake.set("who", "cache")

    test_app = FastAPI()

    @test_app.get("/probe")
    async def probe(
        state_redis=Depends(get_state_redis),
        cache_redis=Depends(get_cache_redis),
    ):
        return {
            "state": await state_redis.get("who"),
            "cache": await cache_redis.get("who"),
        }

    test_app.dependency_overrides[get_state_redis] = lambda: state_fake
    test_app.dependency_overrides[get_cache_redis] = lambda: cache_fake

    try:
        async with AsyncClient(
            transport=ASGITransport(app=test_app), base_url="http://test"
        ) as ac:
            resp = await ac.get("/probe")
        assert resp.status_code == 200
        assert resp.json() == {"state": "state", "cache": "cache"}
    finally:
        await state_fake.aclose()
        await cache_fake.aclose()


async def test_get_or_load_json_populates_on_miss_and_returns_cached_on_hit(fake_redis):
    from app.core.cache import get_or_load_json

    calls = 0

    async def loader():
        nonlocal calls
        calls += 1
        return {"active_jobs": 42, "companies": 7}

    first = await get_or_load_json(fake_redis, "public:stats", ttl=60, loader=loader)
    second = await get_or_load_json(fake_redis, "public:stats", ttl=60, loader=loader)

    assert first == {"active_jobs": 42, "companies": 7}
    assert second == {"active_jobs": 42, "companies": 7}
    assert calls == 1
    ttl_remaining = await fake_redis.ttl("public:stats")
    assert 0 < ttl_remaining <= 60


async def test_get_or_load_json_caches_falsy_values_and_supports_callable_ttl(fake_redis):
    from app.core.cache import get_or_load_json

    empty_calls = 0

    async def load_empty():
        nonlocal empty_calls
        empty_calls += 1
        return []

    first = await get_or_load_json(
        fake_redis,
        "popular_skills_cache",
        ttl=lambda items: 300 if items else 30,
        loader=load_empty,
    )
    second = await get_or_load_json(
        fake_redis,
        "popular_skills_cache",
        ttl=lambda items: 300 if items else 30,
        loader=load_empty,
    )

    assert first == []
    assert second == []
    assert empty_calls == 1
    assert 0 < await fake_redis.ttl("popular_skills_cache") <= 30

    zero_calls = 0

    async def load_zero():
        nonlocal zero_calls
        zero_calls += 1
        return 0

    assert await get_or_load_json(fake_redis, "jobs:count", ttl=30, loader=load_zero) == 0
    assert await get_or_load_json(fake_redis, "jobs:count", ttl=30, loader=load_zero) == 0
    assert zero_calls == 1


async def test_get_or_load_json_fails_open_on_redis_read_and_write_errors(caplog):
    import logging
    from redis.exceptions import RedisError
    from app.core.cache import get_or_load_json

    class FailingRedis:
        async def get(self, key: str):
            raise RedisError("connection lost on read")

        async def setex(self, key: str, ttl: int, value: str):
            raise RedisError("connection lost on write")

    async def loader():
        return {"ok": True}

    with caplog.at_level(logging.WARNING, logger="app.core.cache"):
        result = await get_or_load_json(
            FailingRedis(),
            "public:stats",
            ttl=60,
            loader=loader,
            label="Stats cache",
        )

    assert result == {"ok": True}
    messages = [rec.getMessage() for rec in caplog.records]
    assert any("Stats cache" in m and "read" in m for m in messages)
    assert any("Stats cache" in m and "write" in m for m in messages)


async def test_get_or_load_json_skips_redis_when_client_is_none():
    from app.core.cache import get_or_load_json

    async def loader():
        return ["python", "go"]

    assert await get_or_load_json(None, "popular_skills_cache", ttl=300, loader=loader) == [
        "python",
        "go",
    ]


async def test_get_or_load_json_recovers_from_malformed_json(fake_redis, caplog):
    import logging
    from app.core.cache import get_or_load_json

    await fake_redis.set("public:stats", "{not-valid-json")

    calls = 0

    async def loader():
        nonlocal calls
        calls += 1
        return {"active_jobs": 10}

    with caplog.at_level(logging.WARNING, logger="app.core.cache"):
        first = await get_or_load_json(
            fake_redis, "public:stats", ttl=60, loader=loader, label="Stats cache"
        )

    assert first == {"active_jobs": 10}
    assert calls == 1
    assert any("Stats cache" in rec.getMessage() for rec in caplog.records)

    # Corrupt entry was overwritten with fresh valid JSON
    second = await get_or_load_json(fake_redis, "public:stats", ttl=60, loader=loader)
    assert second == {"active_jobs": 10}
    assert calls == 1


async def test_idempotency_guard_uses_injected_redis_without_global_lookup(monkeypatch):
    from app.core.http_hygiene import IdempotencyGuard

    async def _boom():
        raise AssertionError("global get_redis_pool should not be called when redis is injected")

    monkeypatch.setattr("app.core.redis.get_redis_pool", _boom)

    injected = fakeredis.aioredis.FakeRedis(decode_responses=True)
    try:
        guard = IdempotencyGuard(
            scope="scrape",
            user_id=7,
            idempotency_key="req-123",
            fingerprint_payload={"source": "github"},
            redis=injected,
        )
        assert await guard.begin() is None
        await guard.complete(body={"task_id": "abc"}, location="/api/v1/tasks/abc")

        replay_guard = IdempotencyGuard(
            scope="scrape",
            user_id=7,
            idempotency_key="req-123",
            fingerprint_payload={"source": "github"},
            redis=injected,
        )
        replay = await replay_guard.begin()
        assert replay is not None
        assert replay.location == "/api/v1/tasks/abc"
        assert replay.body == {"task_id": "abc"}
    finally:
        await injected.aclose()


async def test_render_prometheus_metrics_uses_injected_redis(monkeypatch):
    from app.core.metrics import MetricsReadouts, render_prometheus_metrics

    async def _boom():
        raise AssertionError("global get_redis_pool should not be called when redis is injected")

    monkeypatch.setattr("app.core.redis.get_redis_pool", _boom)

    async def _zero(*_args, **_kwargs):
        return 0

    async def _empty(*_args, **_kwargs):
        return {}

    injected = fakeredis.aioredis.FakeRedis(decode_responses=True)
    try:
        body = await render_prometheus_metrics(
            readouts=MetricsReadouts(
                open_breakers=_zero,
                dlq_depth=_zero,
                queue_depths=_empty,
                job_statuses=_empty,
            ),
            redis=injected,
        )
        assert "jobprep_http_requests_total" in body or "jobprep_sse_active_connections" in body
    finally:
        await injected.aclose()


async def test_http_routes_use_injected_redis_dependencies_without_global_lookup(
    client, admin_auth_headers, monkeypatch
):
    """HTTP routes must obtain state/cache Redis via FastAPI Depends, never global pools."""
    from unittest.mock import MagicMock, patch

    async def _boom():
        raise AssertionError("global Redis pool must not be called during HTTP requests")

    monkeypatch.setattr("app.core.redis.get_redis_pool", _boom)
    monkeypatch.setattr("app.core.redis.get_cache_redis", _boom)

    # /readyz and /metrics
    readyz = await client.get("/readyz")
    assert readyz.status_code == 200

    with patch("app.core.task_ops.get_broker_queue_depths_async", return_value={}):
        metrics = await client.get("/metrics")
    assert metrics.status_code == 200

    # /api/v1/tasks/*
    dlq_list = await client.get("/api/v1/tasks/dlq", cookies=admin_auth_headers["cookies"])
    assert dlq_list.status_code == 200

    missing_del = await client.delete(
        "/api/v1/tasks/dlq/nonexistent-id",
        cookies=admin_auth_headers["cookies"],
        headers=admin_auth_headers["headers"],
    )
    assert missing_del.status_code == 404

    task_status = await client.get(
        "/api/v1/tasks/unknown-task-id",
        cookies=admin_auth_headers["cookies"],
    )
    assert task_status.status_code == 404

    # /api/v1/jobs/scrape/{source} with Idempotency-Key
    fake_task = MagicMock(id="task-github-1")
    with patch("app.api.v1.jobs.scrape_github.delay", return_value=fake_task):
        scrape_res = await client.post(
            "/api/v1/jobs/scrape/github",
            cookies=admin_auth_headers["cookies"],
            headers={**admin_auth_headers["headers"], "Idempotency-Key": "idem-job-1"},
        )
    assert scrape_res.status_code == 202

    # /api/v1/news/scrape with Idempotency-Key
    fake_news_task = MagicMock(id="task-news-1")
    with (
        patch("app.api.v1.news.validate_crawl_url", return_value="https://example.com/news"),
        patch("app.api.v1.news.crawl_news_site.delay", return_value=fake_news_task),
    ):
        news_res = await client.post(
            "/api/v1/news/scrape",
            json={"url": "https://example.com/news"},
            cookies=admin_auth_headers["cookies"],
            headers={**admin_auth_headers["headers"], "Idempotency-Key": "idem-news-1"},
        )
    assert news_res.status_code == 202





