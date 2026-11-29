import pytest
from datetime import datetime, timedelta, timezone
import jwt

from app.core.security import (
    get_password_hash,
    verify_password,
    get_password_hash_async,
    verify_password_async,
    create_access_token,
    create_refresh_token,
    decode_token,
    new_token_family,
    TOKEN_TYPE_ACCESS,
    TOKEN_TYPE_REFRESH,
    TokenError,
    MAX_PASSWORD_BYTES,
    ALGORITHM,
    _ISSUER,
    _AUDIENCE,
)
from app.config import settings


@pytest.mark.unit
def test_bcrypt_password_hashing():
    password = "CorrectHorseBatteryStaple!"
    hashed = get_password_hash(password)
    assert hashed != password
    assert verify_password(password, hashed) is True
    assert verify_password("WrongPassword!", hashed) is False
    assert verify_password("", hashed) is False
    assert verify_password(password, None) is False


@pytest.mark.unit
def test_bcrypt_72_byte_boundary():
    # Passwords up to 72 bytes hash and verify properly
    valid_pwd = "A" * MAX_PASSWORD_BYTES
    hashed = get_password_hash(valid_pwd)
    assert verify_password(valid_pwd, hashed) is True

    # Passwords exceeding 72 bytes fail verification to prevent silent truncation bypass
    long_pwd = valid_pwd + "EXTRA_BYTES_BEYOND_72"
    assert verify_password(long_pwd, hashed) is False

    # Hashing passwords exceeding 72 bytes raises ValueError rather than silently truncating
    with pytest.raises(ValueError, match=f"at most {MAX_PASSWORD_BYTES} bytes"):
        get_password_hash(long_pwd)


@pytest.mark.unit
async def test_async_password_hashing():
    password = "AsyncPassword123!"
    hashed = await get_password_hash_async(password)
    assert await verify_password_async(password, hashed) is True
    assert await verify_password_async("Incorrect", hashed) is False


@pytest.mark.unit
def test_jwt_access_and_refresh_tokens():
    family_id = new_token_family()
    user_id = "user-uuid-1234"

    access_tok, jti, expire = create_access_token(user_id, family=family_id)
    assert isinstance(access_tok, str)
    assert jti is not None
    assert expire > datetime.now(timezone.utc)

    # Decode access token
    decoded = decode_token(access_tok, expected_type=TOKEN_TYPE_ACCESS)
    assert decoded["sub"] == user_id
    assert decoded["fam"] == family_id
    assert decoded["typ"] == TOKEN_TYPE_ACCESS
    assert decoded["iss"] == _ISSUER
    assert decoded["aud"] == _AUDIENCE

    # Fails if decoded with expected type 'refresh'
    with pytest.raises(TokenError, match="Expected a refresh token"):
        decode_token(access_tok, expected_type=TOKEN_TYPE_REFRESH)

    # Refresh token issuance and decode
    refresh_tok, r_jti, r_expire = create_refresh_token(user_id, family=family_id)
    decoded_refresh = decode_token(refresh_tok, expected_type=TOKEN_TYPE_REFRESH)
    assert decoded_refresh["sub"] == user_id
    assert decoded_refresh["typ"] == TOKEN_TYPE_REFRESH


@pytest.mark.unit
def test_jwt_expired_token():
    user_id = "user-expired-123"
    now = datetime.now(timezone.utc)
    # Mint token with expired time and required claims
    payload = {
        "sub": user_id,
        "typ": TOKEN_TYPE_ACCESS,
        "jti": "test-jti-123",
        "fam": "test-fam-123",
        "iat": now - timedelta(minutes=20),
        "nbf": now - timedelta(minutes=20),
        "exp": now - timedelta(minutes=5),
        "iss": _ISSUER,
        "aud": _AUDIENCE,
    }
    expired_token = jwt.encode(payload, settings.SECRET_KEY, algorithm=ALGORITHM)

    with pytest.raises(TokenError, match="Signature has expired"):
        decode_token(expired_token, expected_type=TOKEN_TYPE_ACCESS)


@pytest.mark.unit
def test_jwt_tampered_signature():
    family_id = new_token_family()
    token, _, _ = create_access_token("user-legit", family=family_id)
    # Tamper with the secret key signature
    tampered = token[:-4] + "abcd"

    with pytest.raises(TokenError, match="Invalid token"):
        decode_token(tampered, expected_type=TOKEN_TYPE_ACCESS)


@pytest.mark.unit
def test_jwt_eddsa_asymmetric_signing_and_alg_confusion_rejection(monkeypatch):
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    from cryptography.hazmat.primitives.serialization import (
        Encoding,
        NoEncryption,
        PrivateFormat,
        PublicFormat,
    )
    from app.config import Settings

    priv = Ed25519PrivateKey.generate()
    priv_pem = priv.private_bytes(
        Encoding.PEM, PrivateFormat.PKCS8, NoEncryption()
    ).decode("utf-8")
    pub_pem = priv.public_key().public_bytes(
        Encoding.PEM, PublicFormat.SubjectPublicKeyInfo
    ).decode("utf-8")

    monkeypatch.setattr(settings, "JWT_PRIVATE_KEY", priv_pem)
    monkeypatch.setattr(settings, "JWT_PUBLIC_KEY", pub_pem)

    fam = new_token_family()
    tok, _, _ = create_access_token("ed@example.com", family=fam)
    assert jwt.get_unverified_header(tok)["alg"] == "EdDSA"

    # Simulate a verifier process that holds ONLY JWT_PUBLIC_KEY (no private key / HS256 secret).
    monkeypatch.setattr(settings, "JWT_PRIVATE_KEY", "")
    decoded = decode_token(tok, expected_type=TOKEN_TYPE_ACCESS)
    assert decoded["sub"] == "ed@example.com"

    # Key-confusion attempt: manually sign HS256 using the public PEM as HMAC secret -> must reject.
    import base64
    import hashlib
    import hmac
    import json

    def _b64u(raw: bytes) -> str:
        return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")

    forged_header = _b64u(json.dumps({"alg": "HS256", "typ": "JWT"}).encode())
    forged_payload = _b64u(json.dumps(decoded).encode())
    signing_input = f"{forged_header}.{forged_payload}".encode("ascii")
    forged_sig = _b64u(hmac.new(pub_pem.encode("utf-8"), signing_input, hashlib.sha256).digest())
    forged_hs256 = f"{forged_header}.{forged_payload}.{forged_sig}"
    with pytest.raises(TokenError, match="Invalid token"):
        decode_token(forged_hs256, expected_type=TOKEN_TYPE_ACCESS)

    # Also verify HS256 tokens signed with SECRET_KEY cannot verify when EdDSA public key is active.
    hs_secret_tok = jwt.encode(decoded, settings.SECRET_KEY, algorithm="HS256")
    with pytest.raises(TokenError, match="Invalid token"):
        decode_token(hs_secret_tok, expected_type=TOKEN_TYPE_ACCESS)

    # Off-dev Settings must reject missing JWT_PRIVATE_KEY.
    with pytest.raises(ValueError, match="JWT_PRIVATE_KEY"):
        Settings(
            _env_file=None,
            APP_ENV="production",
            COOKIE_SECURE=True,
            DATABASE_URL="postgresql+asyncpg://x/y",
            REDIS_URL="redis://x",
            CELERY_BROKER_URL="redis://x",
            CELERY_RESULT_BACKEND="redis://x",
            SECRET_KEY="s3cur3-r4nd0m-k3y-w1th-plenty-of-entropy-12345",
        )
