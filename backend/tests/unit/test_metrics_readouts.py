"""Unit tests verifying metrics readouts respect module storage ownership."""

import pytest

from app.core.metrics import MetricsReadouts, render_prometheus_metrics
from app.scraping.circuit_breaker import CB_PREFIX, OPEN_DOMAINS_SET_KEY, count_open_circuits


@pytest.mark.asyncio
async def test_count_open_circuits_is_read_only_by_default(fake_redis):
    await fake_redis.sadd(OPEN_DOMAINS_SET_KEY, "open.example", "stale.example")
    await fake_redis.set(f"{CB_PREFIX}:open.example:state", "OPEN")
    await fake_redis.set(f"{CB_PREFIX}:stale.example:state", "CLOSED")

    assert await count_open_circuits(fake_redis) == 1
    # Read-only default must not mutate the open_domains set
    assert "stale.example" in await fake_redis.smembers(OPEN_DOMAINS_SET_KEY)

    # Explicit pruning removes stale members
    assert await count_open_circuits(fake_redis, prune_stale=True) == 1
    assert "stale.example" not in await fake_redis.smembers(OPEN_DOMAINS_SET_KEY)


@pytest.mark.asyncio
async def test_render_prometheus_metrics_uses_injected_readout_adapter():
    async def fake_open_breakers(_redis):
        return 3

    async def fake_dlq_depth(_redis):
        return 7

    async def fake_queue_depths():
        return {"default": 1, "scraping": 2, "ai": 5}

    async def fake_job_statuses(_session):
        return {"raw": 10, "queued": 2, "enriched": 40, "failed": 1}

    output = await render_prometheus_metrics(
        readouts=MetricsReadouts(
            open_breakers=fake_open_breakers,
            dlq_depth=fake_dlq_depth,
            queue_depths=fake_queue_depths,
            job_statuses=fake_job_statuses,
        )
    )
    assert "jobprep_scraping_circuit_breaker_open 3" in output
    assert "jobprep_celery_dlq_depth 7" in output
    assert 'jobprep_celery_queue_depth{queue="ai"} 5' in output
    assert 'jobprep_jobs_by_status{status="enriched"} 40' in output
