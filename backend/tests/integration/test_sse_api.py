"""Integration & adapter tests for the thin SSE HTTP routes (app.api.v1.sse)."""

import asyncio
import inspect

import pytest
from httpx import AsyncClient

from app.core.events import (
    JOBS_STREAM,
    MAX_STREAMS_PER_USER,
    StreamHub,
    acquire_stream_slot,
    encode_event_envelope,
    publish_job_event,
)


@pytest.mark.unit
def test_sse_routes_use_injected_redis_and_lazy_session_factory():
    from app.api.v1.sse import (
        get_sse_session_factory,
        stream_job_alerts,
        stream_news_events,
    )

    for endpoint in (stream_job_alerts, stream_news_events):
        sig = inspect.signature(endpoint)
        assert "session" not in sig.parameters
        assert "state_redis" in sig.parameters
        assert "session_factory" in sig.parameters

    factory = get_sse_session_factory()
    assert callable(factory)


@pytest.mark.integration
async def test_sse_refuses_disabled_user_via_di_session_factory(
    client: AsyncClient, auth_headers, test_user, mock_db_session
):
    test_user.is_active = False
    mock_db_session.add(test_user)
    await mock_db_session.commit()

    res = await client.get("/api/v1/stream/jobs/alerts", cookies=auth_headers["cookies"])
    assert res.status_code == 401


@pytest.mark.integration
async def test_sse_returns_429_when_user_stream_cap_reached(
    client: AsyncClient, auth_headers, test_user, fake_redis
):
    for i in range(MAX_STREAMS_PER_USER):
        assert await acquire_stream_slot(fake_redis, test_user.email, f"existing-{i}") is True

    res = await client.get("/api/v1/stream/news", cookies=auth_headers["cookies"])
    assert res.status_code == 429


@pytest.mark.unit
async def test_job_event_generator_replays_deduplicates_filters_and_releases_slot(fake_redis):
    from app.api.v1.sse import job_event_generator

    first_id = await publish_job_event(fake_redis, {"kind": "created", "id": "old"})
    missed_id = await publish_job_event(fake_redis, {"kind": "created", "id": "missed"})
    live_id = f"{int(missed_id.split('-')[0]) + 1}-0"

    class _HubReader:
        async def xread(self, streams, count=50, block=None):
            await asyncio.sleep(0.01)
            return [
                (
                    JOBS_STREAM,
                    [
                        (missed_id, encode_event_envelope({"kind": "created", "id": "missed"})),
                        (live_id, encode_event_envelope({"kind": "enriched", "id": "live", "skills": ["Go"]})),
                    ],
                )
            ]

        async def aclose(self, close_connection_pool=True):
            pass

    hub = StreamHub(JOBS_STREAM, redis_factory=_HubReader)
    assert await acquire_stream_slot(fake_redis, "u@example.com", "sid-1") is True

    disconnects = 0

    class _Req:
        async def is_disconnected(self):
            nonlocal disconnects
            disconnects += 1
            return disconnects > 3

    gen = job_event_generator(
        _Req(),
        {"go"},
        "raw-tok",
        first_id,
        "u@example.com",
        "sid-1",
        state_redis=fake_redis,
        hub=hub,
    )
    frames = []
    async for chunk in gen:
        frames.append(chunk)
        if len(frames) >= 2:
            break
    await gen.aclose()

    assert frames[0] == "retry: 3000\n\n"
    assert f"id: {live_id}" in frames[1]
    assert '"id": "live"' in frames[1]
    assert hub.is_running is False
    # Slot was released on close, so all MAX_STREAMS_PER_USER slots are available again.
    for i in range(MAX_STREAMS_PER_USER):
        assert await acquire_stream_slot(fake_redis, "u@example.com", f"after-{i}") is True
