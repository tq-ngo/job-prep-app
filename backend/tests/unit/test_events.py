"""Unit tests for the deep event-streaming module (app.core.events)."""

import asyncio
import json

import pytest


@pytest.mark.unit
async def test_envelope_roundtrip_and_replay_since(fake_redis):
    from app.core.events import (
        JOBS_STREAM,
        decode_event_envelope,
        encode_event_envelope,
        publish_job_event,
        replay_stream_events,
        sanitize_last_event_id,
    )

    payload = {"kind": "created", "id": "job-1", "title": "SWE"}
    encoded = encode_event_envelope(payload)
    assert decode_event_envelope(encoded) == payload

    with pytest.raises(ValueError):
        decode_event_envelope({"data": "{not-json"})
    with pytest.raises(ValueError):
        decode_event_envelope({})

    assert sanitize_last_event_id("1730000000000-0") == "1730000000000-0"
    assert sanitize_last_event_id("garbage") is None
    assert sanitize_last_event_id("$") is None
    assert sanitize_last_event_id("1-2-3") is None
    assert sanitize_last_event_id("") is None
    assert sanitize_last_event_id(None) is None

    first_id = await publish_job_event(fake_redis, {"kind": "created", "id": "j1"})
    # Insert a malformed entry between valid events to verify replay skips it safely.
    await fake_redis.xadd(JOBS_STREAM, {"data": "{bad-json"})
    second_id = await publish_job_event(fake_redis, {"kind": "enriched", "id": "j2"})

    replayed = await replay_stream_events(fake_redis, JOBS_STREAM, first_id)
    assert replayed == [(second_id, {"kind": "enriched", "id": "j2"})]


@pytest.mark.unit
async def test_stream_slot_accounting_enforces_cap_and_release(fake_redis):
    from app.core.events import (
        MAX_STREAMS_PER_USER,
        acquire_stream_slot,
        release_stream_slot,
    )

    for i in range(MAX_STREAMS_PER_USER):
        assert await acquire_stream_slot(fake_redis, "u@example.com", f"s{i}") is True

    # Over cap is rejected and does not affect another user.
    assert await acquire_stream_slot(fake_redis, "u@example.com", "extra") is False
    assert await acquire_stream_slot(fake_redis, "other@example.com", "s0") is True

    # Releasing a slot lets the user open a new stream.
    await release_stream_slot(fake_redis, "u@example.com", "s0")
    assert await acquire_stream_slot(fake_redis, "u@example.com", "replacement") is True
    assert await acquire_stream_slot(fake_redis, "u@example.com", "still-over") is False


@pytest.mark.unit
async def test_stream_slot_stale_pruning_and_heartbeat_refresh(fake_redis):
    from app.core.events import (
        MAX_STREAMS_PER_USER,
        STREAM_STALE_SECONDS,
        acquire_stream_slot,
        refresh_stream_slot,
    )

    t0 = 10_000.0
    for i in range(MAX_STREAMS_PER_USER):
        assert await acquire_stream_slot(fake_redis, "u@example.com", f"s{i}", now=t0) is True

    # Refresh only s0 partway through the window so s1..sN go stale while s0 stays alive.
    t_mid = t0 + STREAM_STALE_SECONDS - 10
    await refresh_stream_slot(fake_redis, "u@example.com", "s0", now=t_mid)

    t_after = t0 + STREAM_STALE_SECONDS + 1
    # s1..sN expired, leaving only s0 -> MAX_STREAMS_PER_USER - 1 slots are now free.
    for i in range(MAX_STREAMS_PER_USER - 1):
        assert await acquire_stream_slot(fake_redis, "u@example.com", f"fresh{i}", now=t_after) is True
    # s0 is still counted, so one more exceeds the cap.
    assert await acquire_stream_slot(fake_redis, "u@example.com", "too-many", now=t_after) is False


@pytest.mark.unit
async def test_stream_hub_fans_out_with_single_reader_and_cleans_up():
    from app.core.events import StreamHub, encode_event_envelope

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
                            ("1730000000001-0", encode_event_envelope({"kind": "created", "id": "j1"})),
                            ("1730000000002-0", {"data": "{malformed"}),
                            ("1730000000003-0", encode_event_envelope({"kind": "enriched", "id": "j1", "skills": ["Python"]})),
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

    hub = StreamHub("jobs:events", redis_factory=_factory)
    q1 = await hub.subscribe()
    q2 = await hub.subscribe()

    assert hub.is_running is True
    assert await asyncio.wait_for(q1.get(), timeout=1.0) == ("1730000000001-0", {"kind": "created", "id": "j1"})
    assert await asyncio.wait_for(q2.get(), timeout=1.0) == ("1730000000001-0", {"kind": "created", "id": "j1"})
    assert await asyncio.wait_for(q1.get(), timeout=1.0) == (
        "1730000000003-0",
        {"kind": "enriched", "id": "j1", "skills": ["Python"]},
    )
    assert await asyncio.wait_for(q2.get(), timeout=1.0) == (
        "1730000000003-0",
        {"kind": "enriched", "id": "j1", "skills": ["Python"]},
    )
    assert created_clients == 1

    await hub.unsubscribe(q1)
    assert hub.is_running is True
    await hub.unsubscribe(q2)
    assert hub.is_running is False
    assert fake_reader.closed is True


@pytest.mark.unit
async def test_stream_hub_signals_overflow_for_slow_subscriber():
    from app.core.events import QUEUE_OVERFLOW, StreamHub, encode_event_envelope

    class _BurstStreamRedis:
        def __init__(self):
            self.calls = 0

        async def xread(self, streams, count=50, block=None):
            self.calls += 1
            if self.calls == 1:
                await asyncio.sleep(0.01)
                return [
                    (
                        "jobs:events",
                        [
                            ("1730000000001-0", encode_event_envelope({"id": "1"})),
                            ("1730000000002-0", encode_event_envelope({"id": "2"})),
                        ],
                    )
                ]
            await asyncio.sleep(5)
            return []

        async def aclose(self, close_connection_pool=True):
            pass

    hub = StreamHub("jobs:events", redis_factory=_BurstStreamRedis, max_subscriber_queue=1)
    slow_q = await hub.subscribe()
    try:
        # Let the burst land before reading so the size-1 queue overflows.
        await asyncio.sleep(0.05)
        item = await asyncio.wait_for(slow_q.get(), timeout=1.0)
        assert item is QUEUE_OVERFLOW
    finally:
        await hub.close()
        assert hub.is_running is False


