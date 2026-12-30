"""Unit tests for unified REST + SSE access-token and active-user verification."""

from contextlib import asynccontextmanager

import pytest

from app.core.security import create_access_token
from app.core.session_auth import (
    DEFAULT_ROTATION_GRACE_SECONDS,
    SessionAuthError,
    SessionRefreshError,
    deny_token,
    issue_session,
    revoke_session,
    rotate_session,
    verify_access_session,
)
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
        await verify_access_session(None, redis=fake_redis)

    user = _make_user(id=11, email="dave@example.com", token_version=1)
    await set_cached_user_profile(user, redis=fake_redis)

    token, jti, _ = create_access_token(user.email, "fam-4", token_version=1)
    await deny_token(jti, 60, redis=fake_redis)

    with pytest.raises(SessionAuthError):
        await verify_access_session(token, redis=fake_redis)


@pytest.mark.asyncio
async def test_issue_session_mints_tokens_stamps_login_and_warms_cache(
    mock_db_session, fake_redis
):
    user = _make_user(email="eve@example.com", token_version=2)
    mock_db_session.add(user)
    await mock_db_session.commit()
    await mock_db_session.refresh(user)
    assert user.last_login_at is None

    tokens = await issue_session(user, session=mock_db_session, redis=fake_redis)
    assert tokens.access_token
    assert tokens.refresh_token
    assert tokens.csrf_token
    assert user.last_login_at is not None

    verified = await verify_access_session(
        tokens.access_token, redis=fake_redis
    )
    assert verified.user.email == user.email
    assert verified.user.token_version == 2


@pytest.mark.asyncio
async def test_rotate_session_grace_window_replays_up_to_cap_then_revokes_family(
    mock_db_session, fake_redis
):
    assert DEFAULT_ROTATION_GRACE_SECONDS == 30

    user = _make_user(email="frank@example.com", token_version=1)
    mock_db_session.add(user)
    await mock_db_session.commit()
    await mock_db_session.refresh(user)

    initial = await issue_session(user, session=mock_db_session, redis=fake_redis)
    rotated = await rotate_session(
        initial.refresh_token,
        session=mock_db_session,
        redis=fake_redis,
        wait_timeout=0.05,
        wait_interval=0.01,
    )
    assert rotated.refresh_token != initial.refresh_token

    # Concurrent tab retries within the 30s grace window receive the exact same triple (up to 3 reads).
    for _ in range(3):
        replayed = await rotate_session(
            initial.refresh_token,
            session=mock_db_session,
            redis=fake_redis,
            wait_timeout=0.05,
            wait_interval=0.01,
        )
        assert replayed == rotated

    # Exceeding the grace read cap triggers theft detection and revokes the family.
    with pytest.raises(SessionRefreshError):
        await rotate_session(
            initial.refresh_token,
            session=mock_db_session,
            redis=fake_redis,
            wait_timeout=0.01,
            wait_interval=0.005,
        )

    with pytest.raises(SessionAuthError):
        await verify_access_session(rotated.access_token, redis=fake_redis)


@pytest.mark.asyncio
async def test_rotate_session_reuse_outside_grace_window_revokes_family(
    mock_db_session, fake_redis
):
    user = _make_user(email="grace@example.com", token_version=1)
    mock_db_session.add(user)
    await mock_db_session.commit()
    await mock_db_session.refresh(user)

    initial = await issue_session(user, session=mock_db_session, redis=fake_redis)
    rotated = await rotate_session(
        initial.refresh_token,
        session=mock_db_session,
        redis=fake_redis,
        grace_seconds=0,
        wait_timeout=0.0,
    )
    assert rotated.refresh_token != initial.refresh_token

    # Replay with grace window expired (0s) triggers family revocation.
    with pytest.raises(SessionRefreshError):
        await rotate_session(
            initial.refresh_token,
            session=mock_db_session,
            redis=fake_redis,
            grace_seconds=0,
            wait_timeout=0.0,
        )

    with pytest.raises(SessionAuthError):
        await verify_access_session(rotated.access_token, redis=fake_redis)


@pytest.mark.asyncio
async def test_rotate_session_rejects_disabled_user_and_evicts_cache(
    mock_db_session, fake_redis
):
    user = _make_user(email="heidi@example.com", token_version=1)
    mock_db_session.add(user)
    await mock_db_session.commit()
    await mock_db_session.refresh(user)

    initial = await issue_session(user, session=mock_db_session, redis=fake_redis)
    assert await get_cached_user_profile(user.email, redis=fake_redis) is not None

    user.is_active = False
    await mock_db_session.commit()

    with pytest.raises(SessionRefreshError):
        await rotate_session(
            initial.refresh_token,
            session=mock_db_session,
            redis=fake_redis,
        )
    assert await get_cached_user_profile(user.email, redis=fake_redis) is None


@pytest.mark.asyncio
async def test_revoke_session_revokes_tokens_family_grace_and_profile_cache(
    mock_db_session, fake_redis
):
    user = _make_user(email="ivan@example.com", token_version=1)
    mock_db_session.add(user)
    await mock_db_session.commit()
    await mock_db_session.refresh(user)

    initial = await issue_session(user, session=mock_db_session, redis=fake_redis)
    rotated = await rotate_session(
        initial.refresh_token,
        session=mock_db_session,
        redis=fake_redis,
    )

    await revoke_session(
        access_token=rotated.access_token,
        refresh_token=rotated.refresh_token,
        redis=fake_redis,
    )

    assert await get_cached_user_profile(user.email, redis=fake_redis) is None
    with pytest.raises(SessionAuthError):
        await verify_access_session(rotated.access_token, redis=fake_redis)
    with pytest.raises(SessionRefreshError):
        await rotate_session(
            rotated.refresh_token,
            session=mock_db_session,
            redis=fake_redis,
            wait_timeout=0.0,
        )
    with pytest.raises(SessionRefreshError):
        await rotate_session(
            initial.refresh_token,
            session=mock_db_session,
            redis=fake_redis,
            wait_timeout=0.0,
        )
