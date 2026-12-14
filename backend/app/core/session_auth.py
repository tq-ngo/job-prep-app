"""
Unified access-token and active-user session verification shared by REST and SSE.

Owns the complete 4-step verification sequence:
1. Decode & validate access JWT (`TOKEN_TYPE_ACCESS`)
2. Pipelined Redis revocation + cached user profile lookup
3. `is_active` and `token_version` enforcement
4. Short-lived DB fallback (via injected session or async context manager factory)
   with cache invalidation on failure or write-through on success.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable, ContextManager, Optional

from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import select

from app.core.security import TOKEN_TYPE_ACCESS, TokenError, decode_token
from app.core.user_cache import (
    check_revocation_and_get_profile,
    invalidate_user_profile,
    set_cached_user_profile,
    to_user_model,
)
from app.models.users import User


class SessionAuthError(Exception):
    """Raised when an access token or its underlying user session is invalid."""

    def __init__(self, reason: str, detail: Optional[str] = None) -> None:
        super().__init__(reason)
        self.reason = reason
        self.detail = detail or reason


@dataclass(frozen=True)
class VerifiedSession:
    payload: dict[str, Any]
    user: User


async def _load_and_verify_user(
    session: AsyncSession,
    email: str,
    token_ver: Optional[int],
) -> User:
    user = (
        await session.execute(select(User).where(User.email == email))
    ).scalar_one_or_none()
    if user is None or not user.is_active:
        await invalidate_user_profile(email)
        raise SessionAuthError("user disabled", "Account unavailable")
    if token_ver is not None and user.token_version != token_ver:
        await invalidate_user_profile(email)
        raise SessionAuthError("token version mismatch", "Token revoked")
    await set_cached_user_profile(user)
    return user


async def verify_access_session(
    raw_token: Optional[str],
    *,
    session: Optional[AsyncSession] = None,
    session_factory: Optional[Callable[[], Any]] = None,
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

    is_revoked, cached_profile = await check_revocation_and_get_profile(payload)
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
        user = await _load_and_verify_user(session, email, token_ver)
        return VerifiedSession(payload=payload, user=user)

    if session_factory is None:
        raise SessionAuthError("no session provider", "Account unavailable")

    async with session_factory() as db_session:
        user = await _load_and_verify_user(db_session, email, token_ver)
        return VerifiedSession(payload=payload, user=user)
