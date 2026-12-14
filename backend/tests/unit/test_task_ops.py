"""Unit tests for the unified Task Operations module (registry, ownership, DLQ replay, status)."""

from types import SimpleNamespace
import json
import uuid

import pytest

from app.core.task_ops import (
    CELERY_QUEUES,
    RETRYABLE_TASKS,
    TASK_ROUTES,
    TaskOpsError,
    aggregate_task_status,
    owns_all,
    record_task_owner,
    replay_dlq_entry,
)
from app.models.job import Job
from app.tasks.dlq import DLQ_LIST_KEY


def test_task_registry_is_single_source_of_truth():
    assert RETRYABLE_TASKS == frozenset(TASK_ROUTES.keys())
    for route in TASK_ROUTES.values():
        assert route["queue"] in CELERY_QUEUES


@pytest.mark.asyncio
async def test_record_and_verify_task_ownership(fake_redis):
    await record_task_owner(["t-1", "t-2"], user_id=42, redis=fake_redis)
    assert await owns_all(["t-1", "t-2"], user_id=42, redis=fake_redis) is True
    assert await owns_all(["t-1", "t-2"], user_id=99, redis=fake_redis) is False
    assert await owns_all(["t-1", "t-missing"], user_id=42, redis=fake_redis) is False
    assert await owns_all([], user_id=42, redis=fake_redis) is False


@pytest.mark.asyncio
async def test_replay_dlq_entry_rolls_back_claim_on_broker_failure(mock_db_session, fake_redis):
    job = Job(
        external_id=f"ext-{uuid.uuid4().hex[:8]}",
        source="github",
        title="SWE Intern",
        company="Acme",
        location="Remote",
        apply_url="https://example.com/apply",
        scrape_status="failed",
    )
    mock_db_session.add(job)
    await mock_db_session.commit()

    entry = {
        "entry_id": "dlq-1",
        "task_name": "app.tasks.job_tasks.enrich_job_with_ai",
        "args": [str(job.id)],
        "kwargs": {},
    }
    await fake_redis.lpush(DLQ_LIST_KEY, json.dumps(entry))

    def broken_send(*_args, **_kwargs):
        raise RuntimeError("broker unreachable")

    with pytest.raises(RuntimeError, match="broker unreachable"):
        await replay_dlq_entry(
            "dlq-1",
            session=mock_db_session,
            user_id=7,
            redis=fake_redis,
            send_task_fn=broken_send,
        )

    refreshed = await mock_db_session.get(Job, job.id)
    assert refreshed is not None
    assert refreshed.scrape_status == "raw"
    assert refreshed.queued_at is None
    # DLQ entry must still be present since dispatch failed
    assert await fake_redis.llen(DLQ_LIST_KEY) == 1


@pytest.mark.asyncio
async def test_replay_dlq_entry_dispatches_records_owner_and_removes_entry(mock_db_session, fake_redis):
    entry = {
        "entry_id": "dlq-2",
        "task_name": "app.tasks.job_tasks.scrape_github",
        "args": [],
        "kwargs": {},
    }
    await fake_redis.lpush(DLQ_LIST_KEY, json.dumps(entry))

    sent = []

    def fake_send(name, *, args=None, kwargs=None):
        sent.append((name, args, kwargs))
        return SimpleNamespace(id="replayed-123")

    res = await replay_dlq_entry(
        "dlq-2",
        session=mock_db_session,
        user_id=7,
        redis=fake_redis,
        send_task_fn=fake_send,
    )
    assert res["task_id"] == "replayed-123"
    assert res["status_url"] == "/api/v1/tasks/replayed-123"
    assert sent == [("app.tasks.job_tasks.scrape_github", [], {})]
    assert await owns_all(["replayed-123"], user_id=7, redis=fake_redis) is True
    assert await fake_redis.llen(DLQ_LIST_KEY) == 0


@pytest.mark.asyncio
async def test_replay_dlq_entry_rejects_unallowlisted_task(mock_db_session, fake_redis):
    entry = {"entry_id": "dlq-bad", "task_name": "app.tasks.evil", "args": [], "kwargs": {}}
    await fake_redis.lpush(DLQ_LIST_KEY, json.dumps(entry))
    with pytest.raises(TaskOpsError) as exc_info:
        await replay_dlq_entry(
            "dlq-bad",
            session=mock_db_session,
            user_id=7,
            redis=fake_redis,
            send_task_fn=lambda *a, **k: SimpleNamespace(id="x"),
        )
    assert exc_info.value.status_code == 422


def test_aggregate_task_status_handles_single_and_partial_failure():
    fake_results = {
        "ok": SimpleNamespace(state="SUCCESS", result={"count": 3}, info=None),
        "bad": SimpleNamespace(state="FAILURE", result=RuntimeError("boom"), info=None),
    }
    single = aggregate_task_status("ok", ["ok"], result_lookup=fake_results.__getitem__)
    assert single["status"] == "SUCCESS"
    assert single["result"] == {"count": 3}

    batch = aggregate_task_status("ok,bad", ["ok", "bad"], result_lookup=fake_results.__getitem__)
    assert batch["status"] == "PARTIAL_FAILURE"
    assert batch["result"]["completed"] == 1
    assert batch["result"]["failed"] == 1
