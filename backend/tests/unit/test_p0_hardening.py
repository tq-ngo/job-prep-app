"""Unit tests for P0 production-hardening changes (concurrency, broker isolation, Nginx config)."""
import pytest

from app.config import Settings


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
