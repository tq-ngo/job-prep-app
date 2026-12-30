"""
Unified auth session lifecycle: issuance, access verification, refresh rotation,
30-second grace-window replay, theft-detection family revocation, and logout.

Owns all Redis-backed token revocation and rotation state as well as user
profile cache synchronization. HTTP cookie transport lives in `auth_cookies.py`.
"""

from __future__ import annotations

import asyncio
import json
import logging
import secrets
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Callable, Dict, Optional

from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import select

from app.config import settings
from app.core import redis as redis_module
from app.core.datetime_utils import utc_now
from app.core.security import (
    TOKEN_TYPE_ACCESS,
    TOKEN_TYPE_REFRESH,
    TokenError,
    create_access_token,
    create_refresh_token,
    decode_token,
    new_token_family,
)
from app.core.user_cache import (
    check_revocation_and_get_profile,
    invalidate_user_profile,
    set_cached_user_profile,
    to_user_model,
)
from app.models.users import User

logger = logging.getLogger(__name__)

_DENYLIST_PREFIX = "jwt:denied:"
_FAMILY_REVOKED_PREFIX = "jwt:family:revoked:"
# Marks a refresh jti as spent; lives for the token's remaining lifetime.
_ROTATION_CLAIM_PREFIX = "jwt:rotating:"
# The triple minted by that rotation, kept for concurrent tab retries.
_ROTATION_RESULT_PREFIX = "jwt:rotated:"
_ROTATION_READS_PREFIX = "jwt:rotated:reads:"

# Unified multi-tab refresh race grace window (both cached tuple and reads key).
DEFAULT_ROTATION_GRACE_SECONDS = 30
MAX_GRACE_READS = 3


class SessionAuthError(Exception):
    """Raised when an access token or its underlying user session is invalid."""

    def __init__(self, reason: str, detail: Optional[str] = None) -> None:
        super().__init__(reason)
        self.reason = reason
        self.detail = detail or reason


class SessionRefreshError(SessionAuthError):
    """Raised when a refresh token cannot be exchanged and the caller must sign in again."""


@dataclass(frozen=True)
class VerifiedSession:
    payload: dict[str, Any]
    user: User


@dataclass(frozen=True)
class SessionTokens:
    access_token: str
    refresh_token: str
    csrf_token: str


@dataclass(frozen=True)
class SessionConfig:
    """Configurable session lifecycle parameters (injectable via FastAPI Depends)."""

    rotation_grace_seconds: int = DEFAULT_ROTATION_GRACE_SECONDS
    rotation_wait_timeout: float = 3.0
    rotation_wait_interval: float = 0.1


def get_session_config() -> SessionConfig:
    """FastAPI dependency returning default session lifecycle parameters."""
    return SessionConfig()


async def _resolve_redis(redis: Optional[Any]) -> Any:
    return redis if redis is not None else await redis_module.get_redis_pool()


# ── Token revocation & family checks ─────────────────────────────────────

def revocation_keys(payload: Dict[str, Any]) -> list[str]:
    """Return the Redis denylist/family-revocation keys for a decoded JWT."""
    keys: list[str] = []
    if payload.get("jti"):
        keys.append(f"{_DENYLIST_PREFIX}{payload['jti']}")
    if payload.get("fam"):
        keys.append(f"{_FAMILY_REVOKED_PREFIX}{payload['fam']}")
    return keys


async def deny_token(
    jti: str, ttl_seconds: int, *, redis: Optional[Any] = None
) -> None:
    """Revoke a token by jti until it would have expired anyway."""
    if not jti or ttl_seconds <= 0:
        return
    client = await _resolve_redis(redis)
    await client.setex(f"{_DENYLIST_PREFIX}{jti}", ttl_seconds, "1")


async def revoke_family(
    family: str, ttl_seconds: int, *, redis: Optional[Any] = None
) -> None:
    """Revoke every token descended from one sign-in."""
    if not family or ttl_seconds <= 0:
        return
    client = await _resolve_redis(redis)
    await client.setex(f"{_FAMILY_REVOKED_PREFIX}{family}", ttl_seconds, "1")


async def is_payload_revoked(
    payload: Dict[str, Any], *, redis: Optional[Any] = None
) -> bool:
    """True if this token's jti, or its whole family, has been revoked."""
    keys = revocation_keys(payload)
    if not keys:
        return False
    client = await _resolve_redis(redis)
    return bool(await client.exists(*keys))


# ── Internal rotation state helpers ──────────────────────────────────────

async def _claim_rotation(jti: str, ttl_seconds: int, client: Any) -> bool:
    """Atomically mark a refresh jti as spent. True for the first caller only."""
    return bool(
        await client.set(
            f"{_ROTATION_CLAIM_PREFIX}{jti}",
            "1",
            nx=True,
            ex=max(ttl_seconds, 1),
        )
    )


async def _store_rotation_result(
    jti: str, tokens: SessionTokens, grace_seconds: int, client: Any
) -> None:
    if grace_seconds <= 0:
        return
    await client.setex(
        f"{_ROTATION_RESULT_PREFIX}{jti}",
        grace_seconds,
        json.dumps([tokens.access_token, tokens.refresh_token, tokens.csrf_token]),
    )


async def _delete_rotation_result(jti: str, client: Any) -> None:
    if not jti:
        return
    await client.delete(
        f"{_ROTATION_RESULT_PREFIX}{jti}",
        f"{_ROTATION_READS_PREFIX}{jti}",
    )


async def _await_rotation_result(
    jti: str,
    client: Any,
    *,
    grace_seconds: int,
    timeout: float,
    interval: float,
) -> Optional[SessionTokens]:
    """
    Fetch the triple minted for an already-claimed jti, bounded to at most
    `MAX_GRACE_READS` concurrent tab reads inside the grace window.
    """
    key = f"{_ROTATION_RESULT_PREFIX}{jti}"
    reads_key = f"{_ROTATION_READS_PREFIX}{jti}"
    deadline = asyncio.get_running_loop().time() + max(timeout, 0.0)
    while True:
        raw = await client.get(key)
        if raw is not None:
            reads = await client.incr(reads_key)
            await client.expire(reads_key, max(grace_seconds, 1))
            if int(reads) > MAX_GRACE_READS:
                await client.delete(key)
                return None
            access, refresh, csrf = json.loads(raw)
            return SessionTokens(
                access_token=access,
                refresh_token=refresh,
                csrf_token=csrf,
            )
        if asyncio.get_running_loop().time() >= deadline:
            return None
        await asyncio.sleep(interval)


def _mint(email: str, family: str, token_version: int = 1) -> SessionTokens:
    """Mint an (access, refresh, csrf) triple within one token family."""
    access, _, _ = create_access_token(email, family, token_version=token_version)
    refresh, _, _ = create_refresh_token(email, family, token_version=token_version)
    return SessionTokens(
        access_token=access,
        refresh_token=refresh,
        csrf_token=secrets.token_urlsafe(32),
    )


# ── Access verification ──────────────────────────────────────────────────

async def _load_and_verify_user(
    session: AsyncSession,
    email: str,
    token_ver: Optional[int],
    *,
    cache_redis: Optional[Any] = None,
) -> User:
    user = (
        await session.execute(select(User).where(User.email == email))
    ).scalar_one_or_none()
    if user is None or not user.is_active:
        await invalidate_user_profile(email, redis=cache_redis)
        raise SessionAuthError("user disabled", "Account unavailable")
    if token_ver is not None and user.token_version != token_ver:
        await invalidate_user_profile(email, redis=cache_redis)
        raise SessionAuthError("token version mismatch", "Token revoked")
    await set_cached_user_profile(user, redis=cache_redis)
    return user


async def verify_access_session(
    raw_token: Optional[str],
    *,
    session: Optional[AsyncSession] = None,
    session_factory: Optional[Callable[[], Any]] = None,
    redis: Optional[Any] = None,
    cache_redis: Optional[Any] = None,
) -> VerifiedSession:
    """
    Verify an access JWT against Redis revocation, cached profile, and DB fallback.

    Pass either `session` (for REST endpoints that already hold a request-scoped
    DB session) or `session_factory` (for SSE, so a DB connection is opened only
    on cache miss and closed immediately before streaming).
    """
    if not raw_token:
        raise SessionAuthError("missing token", "Authentication required")

    try:
        payload = decode_token(raw_token, TOKEN_TYPE_ACCESS)
    except TokenError:
        raise SessionAuthError("invalid token", "Invalid or expired token")

    effective_cache_redis = cache_redis if cache_redis is not None else redis
    is_revoked, cached_profile = await check_revocation_and_get_profile(
        payload, redis=redis, cache_redis=cache_redis
    )
    if is_revoked:
        raise SessionAuthError("revoked", "Token revoked")

    token_ver = payload.get("ver")

    if cached_profile is not None:
        if not cached_profile.is_active:
            raise SessionAuthError("user disabled", "Account unavailable")
        if token_ver is not None and cached_profile.token_version != token_ver:
            raise SessionAuthError("token version mismatch", "Token revoked")
        return VerifiedSession(payload=payload, user=to_user_model(cached_profile))

    email = payload["sub"]
    if session is not None:
        user = await _load_and_verify_user(
            session, email, token_ver, cache_redis=effective_cache_redis
        )
        return VerifiedSession(payload=payload, user=user)

    if session_factory is None:
        raise SessionAuthError("no session provider", "Account unavailable")

    async with session_factory() as db_session:
        user = await _load_and_verify_user(
            db_session, email, token_ver, cache_redis=effective_cache_redis
        )
        return VerifiedSession(payload=payload, user=user)


# ── Session lifecycle: issue, rotate, revoke ─────────────────────────────

async def issue_session(
    user: User,
    *,
    session: AsyncSession,
    redis: Optional[Any] = None,
    cache_redis: Optional[Any] = None,
) -> SessionTokens:
    """Start a new token family for a fresh sign-in, stamp last_login_at, warm cache."""
    tokens = _mint(
        user.email,
        new_token_family(),
        token_version=int(getattr(user, "token_version", 1) or 1),
    )
    user.last_login_at = utc_now()
    session.add(user)
    await session.commit()

    effective_cache_redis = cache_redis if cache_redis is not None else redis
    await set_cached_user_profile(user, redis=effective_cache_redis)
    return tokens


async def rotate_session(
    raw_refresh: Optional[str],
    *,
    session: AsyncSession,
    redis: Optional[Any] = None,
    cache_redis: Optional[Any] = None,
    grace_seconds: int = DEFAULT_ROTATION_GRACE_SECONDS,
    wait_timeout: float = 3.0,
    wait_interval: float = 0.1,
) -> SessionTokens:
    """
    Exchange a refresh token for a new (access, refresh, csrf) triple.

    Concurrent callers presenting the same spent refresh token within
    `grace_seconds` (default 30s) receive the already-minted triple up to
    `MAX_GRACE_READS` times. Reuse outside the grace window or beyond the read
    cap revokes the entire token family.
    """
    if not raw_refresh:
        raise SessionRefreshError("No refresh token")
    try:
        payload = decode_token(raw_refresh, TOKEN_TYPE_REFRESH)
    except TokenError:
        raise SessionRefreshError("Invalid refresh token")

    state_client = await _resolve_redis(redis)
    effective_cache_redis = cache_redis if cache_redis is not None else redis

    if await is_payload_revoked(payload, redis=state_client):
        raise SessionRefreshError("Refresh token revoked")

    jti = payload["jti"]
    family = payload.get("fam") or jti
    remaining = int(payload["exp"] - datetime.now(timezone.utc).timestamp())

    if not await _claim_rotation(jti, remaining, state_client):
        cached = await _await_rotation_result(
            jti,
            state_client,
            grace_seconds=grace_seconds,
            timeout=wait_timeout,
            interval=wait_interval,
        )
        if cached is not None:
            return cached
        logger.warning("Refresh token reuse outside grace window; revoking family")
        await revoke_family(
            family,
            settings.REFRESH_TOKEN_EXPIRE_DAYS * 24 * 3600,
            redis=state_client,
        )
        await deny_token(jti, remaining, redis=state_client)
        raise SessionRefreshError("Refresh token already used")

    result = await session.execute(select(User).where(User.email == payload["sub"]))
    user = result.scalar_one_or_none()
    if user is None or not user.is_active:
        await invalidate_user_profile(payload["sub"], redis=effective_cache_redis)
        raise SessionRefreshError("User not found or disabled")

    token_ver = payload.get("ver")
    if token_ver is not None and user.token_version != token_ver:
        await invalidate_user_profile(payload["sub"], redis=effective_cache_redis)
        raise SessionRefreshError("Session invalidated")

    await set_cached_user_profile(user, redis=effective_cache_redis)
    tokens = _mint(user.email, family, token_version=int(user.token_version or 1))
    await _store_rotation_result(jti, tokens, grace_seconds, state_client)
    return tokens


async def revoke_session(
    *,
    access_token: Optional[str] = None,
    bearer_token: Optional[str] = None,
    refresh_token: Optional[str] = None,
    redis: Optional[Any] = None,
    cache_redis: Optional[Any] = None,
) -> None:
    """Revoke any presented access/bearer/refresh tokens, their families, and cached profiles."""
    state_client = await _resolve_redis(redis)
    effective_cache_redis = cache_redis if cache_redis is not None else redis
    now = datetime.now(timezone.utc).timestamp()
    subjects: set[str] = set()

    candidates = (
        (access_token, TOKEN_TYPE_ACCESS),
        (bearer_token, TOKEN_TYPE_ACCESS),
        (refresh_token, TOKEN_TYPE_REFRESH),
    )
    for raw, kind in candidates:
        if not raw:
            continue
        try:
            payload = decode_token(raw, kind)
        except TokenError:
            continue
        ttl = int(payload["exp"] - now)
        await deny_token(payload["jti"], ttl, redis=state_client)
        if kind == TOKEN_TYPE_REFRESH:
            await _delete_rotation_result(payload["jti"], state_client)
        if payload.get("fam"):
            await revoke_family(
                payload["fam"],
                settings.REFRESH_TOKEN_EXPIRE_DAYS * 24 * 3600,
                redis=state_client,
            )
        subjects.add(payload["sub"])

    for sub in subjects:
        await invalidate_user_profile(sub, redis=effective_cache_redis)
