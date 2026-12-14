"""
Consolidated claim-based AI enrichment state machine for Jobs and NewsArticles.

Owns the single-row and batch claim lifecycle (`raw`/`failed` -> `queued` ->
`enriched`/`fallback`/`failed`/`raw`), claim-token verification, conditional
updates (`WHERE queued_at = :claim`), stale-claim reaping, and rollback on
broker dispatch failure.
"""

from __future__ import annotations

from datetime import datetime, timedelta
import re
from typing import Any, Awaitable, Callable, Generic, Iterable, Optional, Sequence, Type, TypeVar
import uuid

from sqlalchemy import func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.datetime_utils import as_utc, utc_now
from app.models.job import Job
from app.models.news import NewsArticle

M = TypeVar("M")
T = TypeVar("T")


def tasks_per_minute(rate: str) -> float:
    """Parse a Celery rate limit ("2/m", "30/h", "1/s", or bare "5" = per second)."""
    match = re.fullmatch(r"\s*(\d+(?:\.\d+)?)\s*(?:/\s*([smh]))?\s*", rate or "")
    if not match:
        return 1.0
    count = float(match.group(1))
    per = {"s": 1 / 60, "m": 1, "h": 60}[match.group(2) or "s"]
    return count / per


class EnrichmentClaimStore(Generic[M]):
    """Deep state-machine module for claim-based AI enrichment rows."""

    def __init__(
        self,
        *,
        model: Type[M],
        status_attr: str,
        queued_at_attr: str = "queued_at",
        enriched_at_attr: str = "enriched_at",
        require_unenriched: bool = False,
        statuses: tuple[str, ...] = ("raw", "queued", "enriched", "failed"),
    ) -> None:
        self.model = model
        self.status_attr = status_attr
        self.queued_at_attr = queued_at_attr
        self.enriched_at_attr = enriched_at_attr
        self.require_unenriched = require_unenriched
        self.statuses = statuses

    @property
    def _id_col(self):
        return getattr(self.model, "id")

    @property
    def _status_col(self):
        return getattr(self.model, self.status_attr)

    @property
    def _queued_at_col(self):
        return getattr(self.model, self.queued_at_attr)

    @property
    def _enriched_at_col(self):
        return getattr(self.model, self.enriched_at_attr)

    def parse_claim(self, claim: Optional[str]) -> Optional[datetime]:
        return as_utc(datetime.fromisoformat(claim)) if claim else None

    def _where_claimed(self, stmt, row_id: uuid.UUID, claimed_at: Optional[datetime]):
        stmt = stmt.where(self._id_col == row_id, self._status_col == "queued")
        if claimed_at is not None:
            stmt = stmt.where(self._queued_at_col == as_utc(claimed_at))
        return stmt

    def holds(self, row: M, claimed_at: Optional[datetime]) -> bool:
        """Return True iff `row` is still actively claimed by `claimed_at`."""
        if self.require_unenriched and getattr(row, self.enriched_at_attr) is not None:
            return False
        if getattr(row, self.status_attr) != "queued":
            return False
        if claimed_at is None:
            return True
        return as_utc(getattr(row, self.queued_at_attr)) == as_utc(claimed_at)

    async def claim_one(
        self,
        session: AsyncSession,
        row_id: uuid.UUID,
        *,
        from_statuses: Sequence[str] = ("raw", "failed"),
    ) -> Optional[tuple[M, datetime]]:
        """Atomically claim a single row (`from_statuses` -> `'queued'`) and commit."""
        claim_ts = utc_now()
        stmt = (
            update(self.model)
            .where(self._id_col == row_id, self._status_col.in_(tuple(from_statuses)))
        )
        if self.require_unenriched:
            stmt = stmt.where(self._enriched_at_col.is_(None))
        stmt = stmt.values(**{self.status_attr: "queued", self.queued_at_attr: claim_ts}).returning(self.model)
        claimed = (await session.execute(stmt)).scalar_one_or_none()
        await session.commit()
        if claimed is None:
            return None
        return claimed, claim_ts

    async def claim_batch(
        self,
        session: AsyncSession,
        *,
        limit: int,
        capacity: int,
        extra_queued_filters: Iterable[Any] = (),
        extra_raw_filters: Iterable[Any] = (),
        order_by: Any = None,
    ) -> tuple[int, list[tuple[uuid.UUID, datetime]]]:
        """Claim up to `min(limit, capacity - queued)` raw rows with SKIP LOCKED."""
        queued_stmt = (
            select(func.count())
            .select_from(self.model)
            .where(self._status_col == "queued", *extra_queued_filters)
        )
        queued = (await session.execute(queued_stmt)).scalar_one()
        slots = min(limit, capacity - queued)
        if slots <= 0:
            return queued, []

        select_stmt = select(self._id_col).where(self._status_col == "raw", *extra_raw_filters)
        if self.require_unenriched:
            select_stmt = select_stmt.where(self._enriched_at_col.is_(None))
        if order_by is not None:
            if isinstance(order_by, (tuple, list)):
                select_stmt = select_stmt.order_by(*order_by)
            else:
                select_stmt = select_stmt.order_by(order_by)
        select_stmt = select_stmt.limit(slots).with_for_update(skip_locked=True)

        candidate_ids = (await session.execute(select_stmt)).scalars().all()
        if not candidate_ids:
            return queued, []

        claim_ts = utc_now()
        claimed_ids = (
            await session.execute(
                update(self.model)
                .where(self._id_col.in_(candidate_ids))
                .values(**{self.status_attr: "queued", self.queued_at_attr: claim_ts})
                .returning(self._id_col)
            )
        ).scalars().all()
        await session.commit()
        return queued, [(rid, claim_ts) for rid in claimed_ids]

    async def checkpoint(
        self,
        session: AsyncSession,
        row_id: uuid.UUID,
        claimed_at: Optional[datetime],
        values: dict[str, Any],
    ) -> bool:
        """Conditionally update a still-claimed row without releasing the claim."""
        res = await session.execute(
            self._where_claimed(update(self.model), row_id, claimed_at)
            .values(**values)
            .returning(self._id_col)
        )
        updated = res.scalar_one_or_none() is not None
        await session.commit()
        return updated

    async def complete(
        self,
        session: AsyncSession,
        row_id: uuid.UUID,
        claimed_at: Optional[datetime],
        values: dict[str, Any],
        *,
        final_status: str = "enriched",
    ) -> Optional[M]:
        """Conditionally mark a claimed row complete and return the updated row."""
        payload = {
            **values,
            self.status_attr: final_status,
            self.enriched_at_attr: utc_now(),
            self.queued_at_attr: None,
        }
        updated = (
            await session.execute(
                self._where_claimed(update(self.model), row_id, claimed_at)
                .values(**payload)
                .returning(self.model)
            )
        ).scalar_one_or_none()
        await session.commit()
        return updated

    async def release(
        self,
        session: AsyncSession,
        row_id: uuid.UUID,
        claimed_at: Optional[datetime],
        *,
        status: str = "raw",
    ) -> Optional[M]:
        """Transition a still-claimed row to `status` ('raw' or 'failed') and clear `queued_at`."""
        updated = (
            await session.execute(
                self._where_claimed(update(self.model), row_id, claimed_at)
                .values(**{self.status_attr: status, self.queued_at_attr: None})
                .returning(self.model)
            )
        ).scalar_one_or_none()
        await session.commit()
        return updated

    async def claim_and_dispatch(
        self,
        session: AsyncSession,
        row_id: uuid.UUID,
        dispatch_fn: Callable[[uuid.UUID, str], Awaitable[T]],
        *,
        from_statuses: Sequence[str] = ("raw", "failed"),
    ) -> Optional[tuple[M, T]]:
        """Atomically claim a row, dispatch it, and release back to 'raw' if dispatch fails."""
        claimed = await self.claim_one(session, row_id, from_statuses=from_statuses)
        if claimed is None:
            return None
        row, claim_ts = claimed
        claim_iso = as_utc(claim_ts).isoformat()
        try:
            result = await dispatch_fn(row_id, claim_iso)
        except Exception:
            await self.release(session, row_id, claim_ts, status="raw")
            raise
        return row, result

    async def reap_stale(
        self,
        session: AsyncSession,
        *,
        stale_after_minutes: int,
    ) -> int:
        """Move stuck `queued` rows older than `stale_after_minutes` (or missing `queued_at`) back to `raw`."""
        cutoff = utc_now() - timedelta(minutes=stale_after_minutes)
        stmt = (
            update(self.model)
            .where(self._status_col == "queued")
            .where(or_(self._queued_at_col.is_(None), self._queued_at_col < cutoff))
        )
        if self.require_unenriched:
            stmt = stmt.where(self._enriched_at_col.is_(None))
        rows = (
            await session.execute(
                stmt.values(**{self.status_attr: "raw", self.queued_at_attr: None})
                .returning(self._id_col)
            )
        ).fetchall()
        await session.commit()
        return len(rows)

    async def requeue_failed(
        self,
        session: AsyncSession,
        *,
        row_ids: Optional[Sequence[uuid.UUID]] = None,
        limit: int = 50,
        extra_filters: Iterable[Any] = (),
        order_by: Any = None,
    ) -> list[uuid.UUID]:
        """Move `failed` rows back to `raw` (`queued_at=None`) and return updated IDs."""
        filters = [self._status_col == "failed", *extra_filters]
        if row_ids:
            filters.append(self._id_col.in_(row_ids))
        select_stmt = select(self._id_col).where(*filters)
        if order_by is not None:
            if isinstance(order_by, (tuple, list)):
                select_stmt = select_stmt.order_by(*order_by)
            else:
                select_stmt = select_stmt.order_by(order_by)
        candidate_ids = (await session.execute(select_stmt.limit(limit))).scalars().all()
        if not candidate_ids:
            return []
        updated_ids = (
            await session.execute(
                update(self.model)
                .where(self._id_col.in_(candidate_ids), self._status_col == "failed")
                .values(**{self.status_attr: "raw", self.queued_at_attr: None})
                .returning(self._id_col)
            )
        ).scalars().all()
        await session.commit()
        return list(updated_ids)

    async def count_by_status(self, session: AsyncSession) -> dict[str, int]:
        """Return `{status: count}` across all known statuses for this model."""
        rows = (
            await session.execute(
                select(self._status_col, func.count(self._id_col)).group_by(self._status_col)
            )
        ).all()
        counts = {status: 0 for status in self.statuses}
        for status, count in rows:
            if status in counts:
                counts[status] = int(count)
        return counts


JOB_CLAIMS: EnrichmentClaimStore[Job] = EnrichmentClaimStore(
    model=Job,
    status_attr="scrape_status",
    require_unenriched=False,
    statuses=("raw", "queued", "enriched", "failed"),
)

NEWS_CLAIMS: EnrichmentClaimStore[NewsArticle] = EnrichmentClaimStore(
    model=NewsArticle,
    status_attr="summary_status",
    require_unenriched=True,
    statuses=("raw", "queued", "enriched", "fallback", "failed"),
)
