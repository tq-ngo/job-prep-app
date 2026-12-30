"""Unit and integration tests for P2.1 observability (JSON logging, X-Request-ID, Prometheus /metrics)."""
import json
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.ai.gemini_client import (
    GeminiThrottled,
    GeminiTransientError,
    acquire_gemini_slots,
    generate_text,
)
from app.config import Settings, settings
from app.core.logging_config import (
    JsonLogFormatter,
    get_or_create_request_id,
    redact_secrets,
    request_id_var,
    sanitize_request_id,
    task_id_var,
    task_name_var,
)
from app.core.metrics import (
    flush_metrics_async,
    record_circuit_breaker_open,
    sse_stream_closed,
    sse_stream_opened,
)
from app.scraping.circuit_breaker import CircuitBreaker, FAILURE_THRESHOLD
from app.tasks.celery_app import (
    _inject_request_id_header,
    _on_task_postrun,
    _on_task_prerun,
    _on_task_retry,
    _on_task_success,
)
from app.tasks.runtime import run_async


@pytest.mark.unit
def test_json_log_formatter_includes_correlation_and_redacts_secrets():
    formatter = JsonLogFormatter()
    req_tok = request_id_var.set("req-abc-123")
    tid_tok = task_id_var.set("celery-tid-99")
    tname_tok = task_name_var.set("app.tasks.job_tasks.scrape_github")
    try:
        try:
            raise RuntimeError("failed connecting to postgresql://user:supersecret@db:5432/app")
        except RuntimeError:
            import sys

            record = logging.LogRecord(
                name="app.test",
                level=logging.ERROR,
                pathname=__file__,
                lineno=1,
                msg="boom",
                args=(),
                exc_info=sys.exc_info(),
            )
            record.fields = {"status": 500}
            rendered = json.loads(formatter.format(record))
    finally:
        request_id_var.reset(req_tok)
        task_id_var.reset(tid_tok)
        task_name_var.reset(tname_tok)

    assert rendered["level"] == "ERROR"
    assert rendered["message"] == "boom"
    assert rendered["request_id"] == "req-abc-123"
    assert rendered["task_id"] == "celery-tid-99"
    assert rendered["task_name"] == "app.tasks.job_tasks.scrape_github"
    assert rendered["status"] == 500
    assert "supersecret" not in rendered["exception"]
    assert "***:***" in rendered["exception"]


@pytest.mark.unit
def test_request_id_sanitization_and_secret_redaction():
    assert sanitize_request_id("valid_req-123.abc") == "valid_req-123.abc"
    assert sanitize_request_id("bad\ninjection") is None
    assert sanitize_request_id("x" * 65) is None
    generated = get_or_create_request_id("bad header value!")
    assert len(generated) == 32
    assert "secretpass" not in redact_secrets("redis://:secretpass@redis:6379/0 li_at=TOKENVALUE")


@pytest.mark.unit
def test_settings_validates_observability_fields():
    s = Settings(
        _env_file=None,
        DATABASE_URL="postgresql+asyncpg://x/y",
        REDIS_URL="redis://x:6379/0",
        CELERY_BROKER_URL="redis://x:6379/1",
        CELERY_RESULT_BACKEND="redis://x:6379/2",
        SECRET_KEY="k" * 40,
        LOG_FORMAT="JSON",
        LOG_LEVEL="warning",
        SENTRY_DSN="https://key@sentry.example.com/1",
    )
    assert s.LOG_FORMAT == "json"
    assert s.LOG_LEVEL == "WARNING"

    with pytest.raises(ValueError, match="LOG_FORMAT"):
        Settings(
            _env_file=None,
            DATABASE_URL="postgresql+asyncpg://x/y",
            REDIS_URL="redis://x:6379/0",
            CELERY_BROKER_URL="redis://x:6379/1",
            CELERY_RESULT_BACKEND="redis://x:6379/2",
            SECRET_KEY="k" * 40,
            LOG_FORMAT="xml",
        )

    with pytest.raises(ValueError, match="SENTRY_DSN"):
        Settings(
            _env_file=None,
            DATABASE_URL="postgresql+asyncpg://x/y",
            REDIS_URL="redis://x:6379/0",
            CELERY_BROKER_URL="redis://x:6379/1",
            CELERY_RESULT_BACKEND="redis://x:6379/2",
            SECRET_KEY="k" * 40,
            SENTRY_DSN="ftp://bad-dsn",
        )


@pytest.mark.unit
def test_celery_signals_propagate_request_id_into_async_task():
    headers: dict = {}
    tok = request_id_var.set("trace-req-777")
    try:
        _inject_request_id_header(headers=headers)
    finally:
        request_id_var.reset(tok)

    assert headers["x_request_id"] == "trace-req-777"

    fake_task = SimpleNamespace(
        name="app.tasks.job_tasks.scrape_github",
        request=SimpleNamespace(headers=headers),
    )
    _on_task_prerun(task_id="tid-42", task=fake_task)
    try:
        async def _inside():
            return request_id_var.get(), task_id_var.get(), task_name_var.get()

        observed = run_async(_inside)
        assert observed == (
            "trace-req-777",
            "tid-42",
            "app.tasks.job_tasks.scrape_github",
        )
        _on_task_success(sender=fake_task)
        _on_task_retry(sender=fake_task)
    finally:
        with patch("app.tasks.celery_app.flush_metrics_sync"):
            _on_task_postrun()

    assert request_id_var.get() is None
    assert task_id_var.get() is None
    assert task_name_var.get() is None


@pytest.mark.integration
async def test_request_id_header_and_prometheus_metrics_endpoint(
    client, fake_redis, monkeypatch
):
    # Incoming X-Request-ID is echoed back cleanly; invalid values are replaced.
    res = await client.get("/health", headers={"X-Request-ID": "edge-req-0001"})
    assert res.status_code == 200
    assert res.headers["x-request-id"] == "edge-req-0001"

    bad_res = await client.get("/readyz", headers={"X-Request-ID": "bad header value!"})
    assert bad_res.status_code == 200
    assert bad_res.headers["x-request-id"] != "bad header value!"
    assert len(bad_res.headers["x-request-id"]) == 32

    # Trigger Gemini 429 & throttle metrics through public seams.
    failing_client = MagicMock()
    failing_client.aio.models.generate_content = AsyncMock(
        side_effect=Exception("429 ResourceExhausted: rate limit hit")
    )
    with pytest.raises(GeminiTransientError):
        await generate_text("ping", client=failing_client)
    await fake_redis.set("gemini:slots:999999999", "0")
    monkeypatch.setattr(settings, "GEMINI_REQUESTS_PER_MINUTE", 4)
    monkeypatch.setattr(settings, "GEMINI_SEARCH_RESERVED_RPM", 1)
    # Spend background budget (3/4) then verify next background call increments throttle metric.
    await acquire_gemini_slots(fake_redis, 3, priority="background")
    with pytest.raises(GeminiThrottled):
        await acquire_gemini_slots(fake_redis, 1, priority="background")

    # Trigger circuit-breaker open + active SSE stream gauge.
    cb = CircuitBreaker(redis=fake_redis)
    for _ in range(FAILURE_THRESHOLD):
        await cb.record_failure("slow-site.example")
    record_circuit_breaker_open()

    sse_stream_opened("jobs")
    await flush_metrics_async(fake_redis, include_sse=True)

    monkeypatch.setattr(
        "app.core.task_ops.get_broker_queue_depths_async",
        lambda: _async_const({"default": 1, "scraping": 4, "ai": 2}),
    )

    try:
        metrics_res = await client.get("/metrics")
    finally:
        sse_stream_closed("jobs")

    assert metrics_res.status_code == 200
    assert metrics_res.headers["content-type"].startswith("text/plain; version=0.0.4")
    body = metrics_res.text
    assert 'jobprep_http_requests_total{method="GET",path="/health",status="200"}' in body
    assert 'jobprep_http_request_duration_seconds_bucket{method="GET",path="/health",le="+Inf"}' in body
    assert 'jobprep_sse_active_streams{stream="jobs"} 1' in body
    assert 'jobprep_celery_queue_depth{queue="scraping"} 4' in body
    assert 'jobprep_gemini_rate_limits_total{kind="429"} 1' in body
    assert 'jobprep_gemini_throttles_total{priority="background",reason="rpm_budget"} 1' in body
    assert "jobprep_scraping_circuit_breaker_opens_total 2" in body
    assert "jobprep_scraping_circuit_breaker_open 1" in body
    assert 'jobprep_jobs_by_status{status="raw"}' in body


@pytest.mark.integration
async def test_metrics_endpoint_enforces_optional_bearer_token_and_toggle(client, monkeypatch):
    monkeypatch.setattr(settings, "METRICS_TOKEN", "prom-secret-token")
    unauth = await client.get("/metrics")
    assert unauth.status_code == 401

    wrong = await client.get("/metrics", headers={"Authorization": "Bearer wrong"})
    assert wrong.status_code == 403

    ok = await client.get("/metrics", headers={"Authorization": "Bearer prom-secret-token"})
    assert ok.status_code == 200

    monkeypatch.setattr(settings, "METRICS_ENABLED", False)
    disabled = await client.get("/metrics", headers={"Authorization": "Bearer prom-secret-token"})
    assert disabled.status_code == 404


async def _async_const(value):
    return value
