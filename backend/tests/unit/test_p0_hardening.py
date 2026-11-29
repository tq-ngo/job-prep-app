"""Unit tests for P0 production-hardening changes (concurrency, broker isolation, Nginx config)."""
import logging
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from app.config import Settings
from app.tasks.celery_app import (
    BROKER_QUEUE_WARN_DEPTH,
    CELERY_QUEUES,
    celery_app,
    check_broker_queue_depths,
)


def _base_settings(**overrides) -> Settings:
    defaults = dict(
        _env_file=None,
        DATABASE_URL="postgresql+asyncpg://x/y",
        REDIS_URL="redis://x:6379/0",
        CELERY_BROKER_URL="redis://redis-broker:6379/0",
        CELERY_RESULT_BACKEND="redis://redis-broker:6379/1",
        SECRET_KEY="k" * 40,
    )
    defaults.update(overrides)
    return Settings(**defaults)


@pytest.mark.unit
def test_db_pool_defaults_bounded_for_multi_worker_uvicorn():
    s = _base_settings()
    assert s.DB_POOL_SIZE == 5
    assert s.DB_MAX_OVERFLOW == 10

    custom = _base_settings(DB_POOL_SIZE=8, DB_MAX_OVERFLOW=4)
    assert custom.DB_POOL_SIZE == 8
    assert custom.DB_MAX_OVERFLOW == 4


@pytest.mark.unit
def test_celery_ignores_unpolled_task_results_and_keeps_polled_results():
    from app.tasks import job_tasks, news_tasks  # noqa: F401

    assert celery_app.conf.task_ignore_result is True
    assert celery_app.conf.result_expires == 1800
    assert celery_app.conf.broker_connection_retry_on_startup is True

    polled_tasks = [
        "app.tasks.job_tasks.scrape_github",
        "app.tasks.job_tasks.scrape_linkedin",
        "app.tasks.news_tasks.crawl_news_site",
    ]
    for name in polled_tasks:
        assert celery_app.tasks[name].ignore_result is False

    background_tasks = [
        "app.tasks.job_tasks.enrich_job_with_ai",
        "app.tasks.job_tasks.process_raw_jobs_batch",
        "app.tasks.job_tasks.requeue_stuck_jobs",
        "app.tasks.job_tasks.deactivate_stale_jobs",
        "app.tasks.job_tasks.backfill_descriptions",
        "app.tasks.news_tasks.scrape_google_news",
        "app.tasks.news_tasks.summarize_article",
    ]
    for name in background_tasks:
        assert celery_app.tasks[name].ignore_result is True


@pytest.mark.unit
def test_check_broker_queue_depths_logs_warning_above_threshold(caplog):
    pipe = MagicMock()
    pipe.__enter__ = MagicMock(return_value=pipe)
    pipe.__exit__ = MagicMock(return_value=False)
    pipe.execute.return_value = [2, BROKER_QUEUE_WARN_DEPTH + 12, 0]

    fake_client = MagicMock()
    fake_client.pipeline.return_value = pipe

    with caplog.at_level(logging.WARNING, logger="app.tasks.celery_app"):
        depths = check_broker_queue_depths(redis_client=fake_client)

    assert depths == dict(zip(CELERY_QUEUES, [2, BROKER_QUEUE_WARN_DEPTH + 12, 0]))
    assert any("scraping" in rec.message and "backlog is high" in rec.message for rec in caplog.records)


@pytest.mark.unit
def test_check_broker_queue_depths_degrades_gracefully_on_error():
    fake_client = MagicMock()
    fake_client.pipeline.side_effect = ConnectionError("broker unavailable")

    assert check_broker_queue_depths(redis_client=fake_client) == {}


@pytest.mark.unit
def test_nginx_entrypoint_and_templates_exist():
    repo_root = Path(__file__).resolve().parents[3]
    entrypoint = repo_root / "infra/nginx/docker-entrypoint.d/25-tls-and-realip.sh"
    tls_tmpl = repo_root / "infra/nginx/tls.conf.template"
    app_conf = repo_root / "infra/nginx/snippets/app.conf"

    assert entrypoint.is_file()
    assert tls_tmpl.is_file()
    assert "$forwarded_proto" in app_conf.read_text()
    assert "location = /readyz" in app_conf.read_text()
