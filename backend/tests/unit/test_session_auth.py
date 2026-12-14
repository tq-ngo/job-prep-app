"""Unit tests for unified REST + SSE access-token and active-user verification."""

from contextlib import asynccontextmanager

import pytest

from app.core.security import create_access_token
from app.core.session_auth import SessionAuthError, verify_access_session
from app.core.user_cache import get_cached_user_profile, set_cached_user_profile
from app.models.users import User


def _make_user(**overrides) -> User:
    defaults = dict(
        email="alice@example.com",
        hashed_password="x",
        is_active=True,
        token_version=2,
    )
    defaults.update(overrides)
    return User(**defaults)


@pytest.mark.asyncio
async def test_verify_access_session_uses_cache_without_opening_db():
    user = _make_user(id=10)
    await set_cached_user_profile(user)
    token, _, _ = create_access_token(user.email, "fam-1", token_version=2)

    factory_called = False

    @asynccontextmanager
    async def never_called_factory():
        nonlocal factory_called
        factory_called = True
        yield None  # pragma: no cover

    verified = await verify_access_session(token, session_factory=never_called_factory)
    assert verified.user.email == user.email
    assert verified.payload["sub"] == user.email
    assert factory_called is False


@pytest.mark.asyncio
async def test_verify_access_session_db_fallback_populates_cache(mock_db_session):
    user = _make_user(email="bob@example.com", token_version=3)
    mock_db_session.add(user)
    await mock_db_session.commit()
    await mock_db_session.refresh(user)

    token, _, _ = create_access_token(user.email, "fam-2", token_version=3)
    verified = await verify_access_session(token, session=mock_db_session)
    assert verified.user.id == user.id
    assert (await get_cached_user_profile(user.email)) is not None


@pytest.mark.asyncio
async def test_verify_access_session_rejects_version_mismatch_and_inactive(mock_db_session):
    user = _make_user(email="carol@example.com", token_version=5)
    mock_db_session.add(user)
    await mock_db_session.commit()

    stale_token, _, _ = create_access_token(user.email, "fam-3", token_version=4)
    with pytest.raises(SessionAuthError):
        await verify_access_session(stale_token, session=mock_db_session)

    user.is_active = False
    await mock_db_session.commit()
    valid_ver_token, _, _ = create_access_token(user.email, "fam-3", token_version=5)
    with pytest.raises(SessionAuthError):
        await verify_access_session(valid_ver_token, session=mock_db_session)


@pytest.mark.asyncio
async def test_verify_access_session_rejects_missing_or_revoked_token(fake_redis):
    with pytest.raises(SessionAuthError):
        await verify_access_session(None)

    user = _make_user(id=11, email="dave@example.com", token_version=1)
    await set_cached_user_profile(user)
    from app.core.auth_cookies import deny_token

    token, jti, _ = create_access_token(user.email, "fam-4", token_version=1)
    await deny_token(jti, 60)

    with pytest.raises(SessionAuthError):
        await verify_access_session(token)
