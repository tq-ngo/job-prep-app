"""Fail-open JSON cache-aside helper backed by an injected Redis client."""

from __future__ import annotations

import json
import logging
from typing import Any, Awaitable, Callable, Optional, TypeVar

from redis.exceptions import RedisError

logger = logging.getLogger(__name__)

T = TypeVar("T")


async def get_or_load_json(
    redis: Optional[Any],
    key: str,
    *,
    ttl: int | Callable[[T], int],
    loader: Callable[[], Awaitable[T]],
    label: Optional[str] = None,
) -> T:
    """Return a JSON-serialized cached value or populate it via ``loader``."""
    cache_label = label or f"Cache ({key})"
    if redis is not None:
        raw = None
        try:
            raw = await redis.get(key)
        except RedisError as exc:
            logger.warning("%s read failed; falling back to loader: %s", cache_label, exc)
        if raw is not None:
            try:
                return json.loads(raw)
            except (json.JSONDecodeError, TypeError, ValueError) as exc:
                logger.warning(
                    "%s payload invalid JSON; falling back to loader: %s",
                    cache_label,
                    exc,
                )

    value = await loader()

    if redis is not None:
        resolved_ttl = ttl(value) if callable(ttl) else ttl
        if resolved_ttl > 0:
            try:
                await redis.setex(key, resolved_ttl, json.dumps(value))
            except RedisError as exc:
                logger.warning("%s write failed: %s", cache_label, exc)

    return value
