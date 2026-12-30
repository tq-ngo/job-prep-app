"""HTTP conditional caching (ETag/304) and Redis-backed Idempotency-Key helpers."""
from __future__ import annotations

import hashlib
import json
import logging
from dataclasses import dataclass
from typing import Any, Optional

from fastapi import HTTPException, Response
from fastapi.encoders import jsonable_encoder
from redis.asyncio import Redis
from redis.exceptions import RedisError

from app.core import redis as core_redis

logger = logging.getLogger(__name__)

_MAX_IDEMPOTENCY_KEY_LEN = 128
_IN_FLIGHT_TTL_SECONDS = 30
_DONE_TTL_SECONDS = 600


def build_weak_etag(payload: Any) -> str:
    """Compute a deterministic weak ETag (`W/"..."`) from a JSON-serializable payload."""
    encoded = json.dumps(
        jsonable_encoder(payload),
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
    ).encode("utf-8")
    digest = hashlib.sha256(encoded).hexdigest()[:24]
    return f'W/"{digest}"'


def _strip_weak_prefix(tag: str) -> str:
    stripped = tag.strip()
    if stripped[:2].lower() == "w/":
        return stripped[2:].strip()
    return stripped


def etag_matches(if_none_match: Optional[str], current_etag: str) -> bool:
    """Evaluate RFC 9110 weak ETag comparison against an `If-None-Match` header."""
    if not if_none_match:
        return False
    target = _strip_weak_prefix(current_etag)
    for raw_candidate in if_none_match.split(","):
        candidate = raw_candidate.strip()
        if not candidate:
            continue
        if candidate == "*" or _strip_weak_prefix(candidate) == target:
            return True
    return False


def not_modified_response(*, etag: str, cache_control: str) -> Response:
    """Build a `304 Not Modified` response preserving validator and cache headers."""
    return Response(
        status_code=304,
        headers={
            "ETag": etag,
            "Cache-Control": cache_control,
        },
    )


def normalize_idempotency_key(raw: Optional[str]) -> Optional[str]:
    """Validate and normalize an optional `Idempotency-Key` header value."""
    if raw is None:
        return None
    key = raw.strip()
    if not key:
        return None
    if len(key) > _MAX_IDEMPOTENCY_KEY_LEN or any(
        ord(ch) < 32 or ord(ch) == 127 for ch in key
    ):
        raise HTTPException(
            status_code=422,
            detail=f"Idempotency-Key must be 1-{_MAX_IDEMPOTENCY_KEY_LEN} printable characters",
        )
    return key


@dataclass(frozen=True)
class IdempotentReplay:
    """Cached response returned when a matching `Idempotency-Key` replays."""

    body: dict[str, Any]
    location: Optional[str] = None


class IdempotencyGuard:
    """Coordinate `Idempotency-Key` deduplication per `(scope, user_id, key)`."""

    def __init__(
        self,
        *,
        scope: str,
        user_id: int,
        idempotency_key: Optional[str],
        fingerprint_payload: Any,
        redis: Optional[Redis] = None,
    ) -> None:
        self.key = normalize_idempotency_key(idempotency_key)
        self.scope = scope
        self.user_id = user_id
        self.fingerprint = hashlib.sha256(
            json.dumps(
                jsonable_encoder(fingerprint_payload),
                sort_keys=True,
                separators=(",", ":"),
                ensure_ascii=True,
            ).encode("utf-8")
        ).hexdigest()
        self._redis: Optional[Redis] = redis
        self._redis_key: Optional[str] = None
        self._claimed = False

    async def begin(self) -> Optional[IdempotentReplay]:
        """Claim an idempotency slot or return a previously recorded replay."""
        if self.key is None:
            return None

        key_hash = hashlib.sha256(self.key.encode("utf-8")).hexdigest()
        self._redis_key = f"idem:{self.scope}:{self.user_id}:{key_hash}"
        pending_payload = json.dumps(
            {"state": "pending", "fingerprint": self.fingerprint},
            separators=(",", ":"),
        )

        try:
            if self._redis is None:
                self._redis = await core_redis.get_redis_pool()
            for _ in range(2):
                acquired = await self._redis.set(
                    self._redis_key,
                    pending_payload,
                    nx=True,
                    ex=_IN_FLIGHT_TTL_SECONDS,
                )
                if acquired:
                    self._claimed = True
                    return None

                raw = await self._redis.get(self._redis_key)
                if raw is None:
                    continue

                if isinstance(raw, bytes):
                    raw = raw.decode("utf-8")
                record = json.loads(raw)
                if record.get("fingerprint") != self.fingerprint:
                    raise HTTPException(
                        status_code=409,
                        detail="Idempotency-Key was already used with different request parameters",
                    )
                if record.get("state") == "pending":
                    raise HTTPException(
                        status_code=409,
                        detail="A request with this Idempotency-Key is already in progress",
                    )
                body = record.get("body")
                if isinstance(body, dict):
                    return IdempotentReplay(
                        body=body,
                        location=record.get("location"),
                    )
                return None
        except RedisError as exc:
            logger.warning("Idempotency lookup skipped due to Redis error: %s", exc)
            self._claimed = False
        except (ValueError, TypeError) as exc:
            logger.warning("Corrupted idempotency record ignored: %s", exc)
            self._claimed = False

        return None

    async def complete(self, *, body: dict[str, Any], location: str) -> None:
        """Persist the successful `202` payload and `Location` header for replays."""
        if not self._claimed or self._redis is None or self._redis_key is None:
            return
        payload = json.dumps(
            {
                "state": "done",
                "fingerprint": self.fingerprint,
                "body": jsonable_encoder(body),
                "location": location,
            },
            separators=(",", ":"),
        )
        try:
            await self._redis.set(self._redis_key, payload, ex=_DONE_TTL_SECONDS)
        except RedisError as exc:
            logger.warning("Failed to persist idempotency response: %s", exc)
        finally:
            self._claimed = False

    async def release(self) -> None:
        """Release an in-flight claim when enqueueing fails before completion."""
        if not self._claimed or self._redis is None or self._redis_key is None:
            return
        try:
            await self._redis.delete(self._redis_key)
        except RedisError as exc:
            logger.warning("Failed to release in-flight idempotency claim: %s", exc)
        finally:
            self._claimed = False
