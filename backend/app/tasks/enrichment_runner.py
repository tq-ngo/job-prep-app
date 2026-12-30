"""
Shared 3-phase AI enrichment runner and batch claim-and-dispatch orchestrator
used by both job enrichment (`job_tasks.py`) and news summarization (`news_tasks.py`).

Read and write DB sessions are deliberately separated around external Gemini
HTTP I/O so Postgres connections are never held `idle in transaction`.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import datetime
import logging
import random
from typing import Any, AsyncContextManager, Awaitable, Callable, Generic, Iterable, Literal, Optional, TypeVar
import uuid

from sqlalchemy.ext.asyncio import AsyncSession

from app.ai.gemini_client import (
    GeminiConfigError,
    GeminiThrottled,
    GeminiTransientError,
    GeminiTruncatedError,
    acquire_gemini_slots,
    set_daily_quota_cooldown,
)
from app.core.datetime_utils import as_utc
from app.core.enrichment_claim import EnrichmentClaimStore

logger = logging.getLogger(__name__)

M = TypeVar("M")
SnapshotT = TypeVar("SnapshotT")
SessionFactory = Callable[[], AsyncContextManager[AsyncSession]]
RedisFactory = Callable[[], AsyncContextManager[Any]]


@dataclass
class EnrichmentResult:
    """Outcome of Phase 2 AI work to be persisted in Phase 3."""

    values: dict[str, Any]
    final_status: str = "enriched"
    meta: Any = None


@dataclass
class BatchDispatchResult:
    """Summary of a claim-and-dispatch batch sweep."""

    reaped: int
    queued_before: int
    capacity: int
    claimed: int
    enqueued: int

    @property
    def queue_full(self) -> bool:
        return self.capacity - self.queued_before <= 0


class EnrichmentContext(Generic[M]):
    """Scoped helpers exposed to Phase 2 AI work without holding an open DB session."""

    def __init__(
        self,
        *,
        store: EnrichmentClaimStore[M],
        row_id: uuid.UUID,
        claimed_at: Optional[datetime],
        session_factory: SessionFactory,
        redis: Any,
        acquire_slots_fn: Callable[..., Awaitable[None]] = acquire_gemini_slots,
    ) -> None:
        self._store = store
        self.row_id = row_id
        self.claimed_at = claimed_at
        self._session_factory = session_factory
        self.redis = redis
        self._acquire_slots_fn = acquire_slots_fn

    async def checkpoint(self, values: dict[str, Any]) -> bool:
        """Conditionally persist intermediate progress while keeping the claim active."""
        async with self._session_factory() as session:
            return await self._store.checkpoint(session, self.row_id, self.claimed_at, values)

    async def acquire_slots(
        self,
        slots: int = 1,
        *,
        priority: Literal["search", "background"] = "background",
    ) -> None:
        await self._acquire_slots_fn(self.redis, slots, priority=priority)


async def claim_and_dispatch_batch(
    *,
    store: EnrichmentClaimStore[M],
    session_factory: SessionFactory,
    dispatch_fn: Callable[[uuid.UUID, str], Awaitable[Any]],
    limit: int,
    capacity: int,
    extra_queued_filters: Iterable[Any] = (),
    extra_raw_filters: Iterable[Any] = (),
    order_by: Any = None,
    reap_stale_after_minutes: Optional[int] = None,
    item_label: str = "row",
) -> BatchDispatchResult:
    """
    Optionally reap stale claims, claim up to available capacity, dispatch each
    claimed row, and roll back any individual claim whose broker dispatch fails.
    """
    reaped = 0
    async with session_factory() as session:
        if reap_stale_after_minutes is not None:
            reaped = await store.reap_stale(
                session, stale_after_minutes=reap_stale_after_minutes
            )
        queued_before, claimed = await store.claim_batch(
            session,
            limit=limit,
            capacity=capacity,
            extra_queued_filters=extra_queued_filters,
            extra_raw_filters=extra_raw_filters,
            order_by=order_by,
        )

    if capacity - queued_before <= 0 or not claimed:
        return BatchDispatchResult(
            reaped=reaped,
            queued_before=queued_before,
            capacity=capacity,
            claimed=len(claimed),
            enqueued=0,
        )

    enqueued = 0
    for row_id, claim_ts in claimed:
        try:
            await dispatch_fn(row_id, as_utc(claim_ts).isoformat())
            enqueued += 1
        except Exception as exc:
            logger.warning("Failed to enqueue %s %s for enrichment: %s", item_label, row_id, exc)
            async with session_factory() as session:
                await store.release(session, row_id, claim_ts, status="raw")

    return BatchDispatchResult(
        reaped=reaped,
        queued_before=queued_before,
        capacity=capacity,
        claimed=len(claimed),
        enqueued=enqueued,
    )


async def run_ai_enrichment(
    *,
    store: EnrichmentClaimStore[M],
    row_id: uuid.UUID,
    claim: Optional[str],
    task: Any,
    session_factory: SessionFactory,
    redis_factory: RedisFactory,
    snapshot_fn: Callable[[M], SnapshotT],
    work_fn: Callable[[SnapshotT, EnrichmentContext[M]], Awaitable[EnrichmentResult]],
    missing_result: str = "missing",
    auto_claim_raw: bool = False,
    config_error_release_status: str = "raw",
    acquire_slots_fn: Optional[Callable[..., Awaitable[None]]] = None,
    fallback_fn: Optional[Callable[[SnapshotT], EnrichmentResult]] = None,
    on_throttled: Optional[
        Callable[[SnapshotT, Optional[datetime], GeminiThrottled], Awaitable[Optional[str]]]
    ] = None,
    on_completed: Optional[Callable[[M, EnrichmentResult, Any], Awaitable[None]]] = None,
    on_failed: Optional[Callable[[M, Any], Awaitable[None]]] = None,
    item_label: str = "row",
) -> str:
    """
    Execute the shared 3-phase AI enrichment lifecycle:
      1. Short read session to verify (or auto-claim) ownership and snapshot data.
      2. External AI work with no open DB transaction, quota/error taxonomy,
         and `CancelledError` claim release.
      3. Short conditional write session to complete the claim and notify listeners.
    """
    claimed_at = store.parse_claim(claim)

    async def _release(status: str) -> Optional[M]:
        async with session_factory() as session:
            return await store.release(session, row_id, claimed_at, status=status)

    # Phase 1: short read session.
    async with session_factory() as session:
        row = await session.get(store.model, row_id)
        if row is None:
            return missing_result
        if (
            auto_claim_raw
            and claimed_at is None
            and getattr(row, store.status_attr) == "raw"
            and (not store.require_unenriched or getattr(row, store.enriched_at_attr) is None)
        ):
            claimed = await store.claim_one(session, row_id, from_statuses=("raw",))
            if claimed is None:
                return "skipped"
            row, claimed_at = claimed
        elif not store.holds(row, claimed_at):
            return "skipped"
        snapshot = snapshot_fn(row)

    # Phase 2: external AI I/O with no open Postgres transaction.
    async with redis_factory() as redis:
        ctx = EnrichmentContext(
            store=store,
            row_id=row_id,
            claimed_at=claimed_at,
            session_factory=session_factory,
            redis=redis,
            acquire_slots_fn=acquire_slots_fn or acquire_gemini_slots,
        )
        try:
            try:
                result = await work_fn(snapshot, ctx)
            except GeminiThrottled as exc:
                if exc.is_daily_quota and fallback_fn is not None:
                    result = fallback_fn(snapshot)
                elif on_throttled is not None:
                    custom = await on_throttled(snapshot, claimed_at, exc)
                    if custom is not None:
                        return custom
                    if fallback_fn is not None:
                        result = fallback_fn(snapshot)
                    else:
                        await _release("raw")
                        logger.info("%s %s deferred: %s", item_label, row_id, exc)
                        return "throttled"
                else:
                    await _release("raw")
                    logger.info("%s %s deferred: %s", item_label, row_id, exc)
                    return "throttled"
            except GeminiTransientError as exc:
                if exc.is_daily_quota:
                    await set_daily_quota_cooldown(
                        redis, exc.retry_after or 900, scope="background"
                    )
                    if fallback_fn is not None:
                        result = fallback_fn(snapshot)
                    else:
                        await _release("raw")
                        logger.warning(
                            "Daily Gemini quota exhausted; cooling down and deferring %s %s",
                            item_label,
                            row_id,
                        )
                        return "throttled"
                elif task.request.retries < task.max_retries:
                    countdown = (exc.retry_after or 30) + random.randint(2, 10)
                    raise task.retry(exc=exc, countdown=countdown)
                elif fallback_fn is not None:
                    logger.warning(
                        "%s %s fell back after exhausting retries", item_label, row_id
                    )
                    result = fallback_fn(snapshot)
                else:
                    await _release("raw")
                    raise
            except GeminiConfigError as exc:
                logger.error(
                    "AI enrichment config error for %s %s: %s", item_label, row_id, exc
                )
                released = await _release(config_error_release_status)
                if (
                    config_error_release_status == "failed"
                    and released is not None
                    and on_failed is not None
                ):
                    await on_failed(released, redis)
                raise
            except GeminiTruncatedError as exc:
                logger.error(
                    "AI enrichment truncated for %s %s: %s", item_label, row_id, exc
                )
                released = await _release("failed")
                if released is not None and on_failed is not None:
                    await on_failed(released, redis)
                raise
            except Exception as exc:
                logger.error("AI enrichment failed for %s %s: %s", item_label, row_id, exc)
                if task.request.retries < task.max_retries:
                    raise task.retry(exc=exc, countdown=30)
                released = await _release("failed")
                logger.warning("%s %s marked as failed after max retries", item_label, row_id)
                if released is not None and on_failed is not None:
                    await on_failed(released, redis)
                raise

            # Phase 3: short conditional write session.
            async with session_factory() as session:
                updated = await store.complete(
                    session,
                    row_id,
                    claimed_at,
                    result.values,
                    final_status=result.final_status,
                )

            if updated is None:
                logger.info(
                    "%s %s was re-claimed while enriching — result discarded",
                    item_label,
                    row_id,
                )
                return "superseded"

            if on_completed is not None:
                await on_completed(updated, result, redis)
            return result.final_status

        except asyncio.CancelledError:
            try:
                await _release("raw")
            except Exception:
                pass
            raise
