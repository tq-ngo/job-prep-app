import pytest

from app.scraping.circuit_breaker import (
    CircuitBreaker,
    CircuitState,
    FAILURE_THRESHOLD,
    OPEN_DURATION_SECONDS,
    count_open_circuits,
)


@pytest.mark.unit
async def test_circuit_breaker_transitions_with_injected_redis_and_clock(fake_redis):
    now = [1_000.0]
    cb = CircuitBreaker(redis=fake_redis, clock=lambda: now[0])
    domain = "test-target.com"

    # Initially CLOSED
    assert await cb.allow_request(domain) is True
    status = await cb.get_status(domain)
    assert status.state == CircuitState.CLOSED
    assert status.failure_count == 0
    assert await count_open_circuits(fake_redis) == 0

    # Record failures up to threshold - 1
    for _ in range(FAILURE_THRESHOLD - 1):
        await cb.record_failure(domain)
        assert await cb.allow_request(domain) is True

    # Next failure hits threshold -> transitions to OPEN
    await cb.record_failure(domain)
    status = await cb.get_status(domain)
    assert status.state == CircuitState.OPEN
    assert await cb.allow_request(domain) is False
    assert await count_open_circuits(fake_redis) == 1

    # Advance clock past OPEN_DURATION_SECONDS
    now[0] += OPEN_DURATION_SECONDS + 10

    # Calling allow_request detects elapsed timeout and transitions to HALF_OPEN
    assert await cb.allow_request(domain) is True
    status = await cb.get_status(domain)
    assert status.state == CircuitState.HALF_OPEN
    assert await count_open_circuits(fake_redis) == 0

    # Record success -> transitions back to CLOSED
    await cb.record_success(domain)
    status = await cb.get_status(domain)
    assert status.state == CircuitState.CLOSED
    assert status.failure_count == 0
    assert await cb.allow_request(domain) is True


@pytest.mark.unit
async def test_half_open_admits_single_probe_and_reopens_on_failure(fake_redis):
    now = [2_000.0]
    cb = CircuitBreaker(redis=fake_redis, clock=lambda: now[0])
    domain = "flaky-ats.com"

    for _ in range(FAILURE_THRESHOLD):
        await cb.record_failure(domain)

    now[0] += OPEN_DURATION_SECONDS + 10

    # The first caller after the cool-down gets the probe; every other
    # worker is refused until the probe reports back.
    assert await cb.allow_request(domain) is True
    assert await cb.allow_request(domain) is False
    assert await cb.allow_request(domain) is False

    # A failed probe re-opens the circuit and frees the slot for the next cool-down.
    await cb.record_failure(domain)
    assert (await cb.get_status(domain)).state == CircuitState.OPEN
    assert await cb.allow_request(domain) is False

    # After another cool-down window, a new probe is admitted.
    now[0] += OPEN_DURATION_SECONDS + 10
    assert await cb.allow_request(domain) is True
    assert (await cb.get_status(domain)).state == CircuitState.HALF_OPEN
