import re
from urllib.parse import urlparse

from pydantic_settings import BaseSettings, SettingsConfigDict
from pydantic import Field, model_validator


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        case_sensitive=True,
        env_file_encoding="utf-8",
        extra="ignore",
    )

    DATABASE_URL: str = Field(
        ...,  # "..." means required — no default
        description="PostgreSQL connection URL (asyncpg dialect)",
    )
    DB_POOL_SIZE: int = Field(default=5, ge=1, le=50)
    DB_MAX_OVERFLOW: int = Field(default=10, ge=0, le=100)
    DB_PGBOUNCER_ENABLED: bool = Field(
        default=False,
        description="Enable transaction-mode PgBouncer compatibility (disables asyncpg prepared-statement cache and worker pool caching)",
    )
    REDIS_URL: str = Field(...)
    # Dedicated evictable cache Redis (allkeys-lru). Falls back to REDIS_URL
    # in local dev/tests when unset so single-Redis setups keep working.
    REDIS_CACHE_URL: str = Field(default="")
    CELERY_BROKER_URL: str = Field(...)
    CELERY_RESULT_BACKEND: str = Field(...)

    GEMINI_API_KEY: str = Field(default="")
    GEMINI_MODEL: str = Field(default="gemini-3.8-flash")
    EMBEDDING_MODEL: str = Field(default="gemini-embedding-001")
    EMBEDDING_DIMENSIONS: int = Field(default=768, ge=1)
    # Celery rate limit for enrich_job_with_ai. Each job costs TWO Gemini
    # calls (skill extraction + embedding).
    #
    # IMPORTANT — the binding constraint is the DAILY quota, not the per-minute
    # one. Observed on the free tier for gemini-3.8-flash:
    #     GenerateRequestsPerMinutePerProjectPerModel-FreeTier = 5 / min
    #     GenerateRequestsPerDayPerProjectPerModel-FreeTier    = 20 / DAY
    # 20 requests/day is ~10 enriched jobs/day against a crawl of ~125-375
    # jobs/day, so AI enrichment CANNOT keep up on the free tier regardless of
    # this setting. A paid plan is required for the feature to function; until
    # then the board still works, jobs just carry no skills/embeddings.
    GEMINI_RATE_LIMIT: str = Field(default="2/m")
    # Project-wide budget of Gemini API calls per minute, shared by every
    # caller in every process (job enrichment, news summaries, query
    # embeddings) through a Redis counter. GEMINI_RATE_LIMIT above is a
    # Celery rate limit, which applies per worker and per task type, so two
    # workers or two task types each got the full allowance. Default sits
    # under the free tier's 5/min. 0 disables the shared budget.
    GEMINI_REQUESTS_PER_MINUTE: int = Field(default=4, ge=0)
    # Calls/min reserved exclusively for live user semantic search queries so
    # background enrichment/news batches cannot starve search (default 1 of 4 = 25%).
    GEMINI_SEARCH_RESERVED_RPM: int = Field(default=1, ge=0)

    # Service role scopes secret & HTTP validation:
    # - "api" (default): requires SECRET_KEY and HTTP cookie/CORS invariants.
    # - "worker" / "migrate": runs Celery or Alembic without auth/OAuth secrets.
    SERVICE_ROLE: str = Field(default="api")
    SECRET_KEY: str = Field(default="")

    APP_ENV: str = Field(default="development")
    CORS_ORIGINS: str = Field(default="http://localhost")

    # Single source of truth for JWT settings. core/security.py previously
    # declared its own local ALGORITHM / ACCESS_TOKEN_EXPIRE_MINUTES and used
    # those instead, so changing these values here had no effect.
    ALGORITHM: str = "HS256"
    # Asymmetric Ed25519 keys (EdDSA): backend signs with JWT_PRIVATE_KEY,
    # frontend edge proxy verifies solely with JWT_PUBLIC_KEY. Required off dev.
    JWT_PRIVATE_KEY: str = Field(default="")
    JWT_PUBLIC_KEY: str = Field(default="")
    # Was 7 days for a single non-revocable token. Short-lived access tokens
    # bound the damage from a leaked one; the refresh token carries longevity.
    ACCESS_TOKEN_EXPIRE_MINUTES: int = 15
    REFRESH_TOKEN_EXPIRE_DAYS: int = 30
    USER_PROFILE_CACHE_TTL_SECONDS: int = Field(default=120, ge=0)

    # ── Cookies ──────────────────────────────────────────────────────────
    # Tokens move from localStorage (readable by any XSS) into HttpOnly
    # cookies. Secure defaults to off only so plain-HTTP localhost dev works;
    # it MUST be true in production.
    COOKIE_SECURE: bool = False
    COOKIE_SAMESITE: str = "lax"
    COOKIE_DOMAIN: str = ""

    # ── Google OAuth 2.0 ─────────────────────────────────────────────────
    # Empty by default so the app still boots without Google credentials;
    # the /auth/google/* routes return 503 until these are set.
    GOOGLE_CLIENT_ID: str = Field(default="")
    GOOGLE_CLIENT_SECRET: str = Field(default="")
    GOOGLE_REDIRECT_URI: str = Field(
        default="http://localhost/api/v1/auth/google/callback"
    )
    # Public origin of the app (nginx). The browser, the API and the OAuth
    # callback all share it, so cookies set by the callback are visible to the
    # Next.js edge proxy.
    FRONTEND_URL: str = Field(default="http://localhost")

    # ── LinkedIn Scraping, Proxy Rotation & Alerting ─────────────────────
    LINKEDIN_LI_AT: str = Field(default="")
    LINKEDIN_COOKIES: str = Field(default="")
    LINKEDIN_PROXY_URLS: str = Field(default="")
    LINKEDIN_ZERO_JOB_ALERT_THRESHOLD: int = Field(default=3, ge=1, le=100)
    LINKEDIN_ALERT_WEBHOOK_URL: str = Field(default="")

    # ── Observability (Logging, Prometheus Metrics, Error Reporting) ──────
    LOG_FORMAT: str = Field(default="json")
    LOG_LEVEL: str = Field(default="INFO")
    METRICS_ENABLED: bool = Field(default=True)
    METRICS_TOKEN: str = Field(default="")
    SENTRY_DSN: str = Field(default="")
    SENTRY_TRACES_SAMPLE_RATE: float = Field(default=0.1, ge=0.0, le=1.0)

    @staticmethod
    def _normalize_pem(raw: str) -> str:
        val = (raw or "").strip()
        if (val.startswith('"') and val.endswith('"')) or (val.startswith("'") and val.endswith("'")):
            val = val[1:-1].strip()
        return val.replace("\\n", "\n").strip()

    @model_validator(mode="after")
    def _require_secure_cookies_off_localhost(self) -> "Settings":
        self.APP_ENV = (self.APP_ENV or "development").strip().lower()
        self.SERVICE_ROLE = (self.SERVICE_ROLE or "api").strip().lower()
        self.JWT_PRIVATE_KEY = self._normalize_pem(self.JWT_PRIVATE_KEY)
        self.JWT_PUBLIC_KEY = self._normalize_pem(self.JWT_PUBLIC_KEY)
        if self.SERVICE_ROLE not in ("api", "worker", "migrate"):
            raise ValueError("SERVICE_ROLE must be one of: api, worker, migrate")

        non_dev = self.APP_ENV != "development"
        is_api = self.SERVICE_ROLE == "api"

        if is_api:
            if not self.SECRET_KEY.strip():
                raise ValueError("SECRET_KEY is required when SERVICE_ROLE=api")

            # A Secure=false session cookie on an HTTPS site is sent over any
            # plain-HTTP request to the same host (e.g. a downgrade), so refuse to
            # boot rather than run that way silently.
            if not self.COOKIE_SECURE and (
                non_dev or self.FRONTEND_URL.startswith("https://")
            ):
                raise ValueError(
                    "COOKIE_SECURE must be true when APP_ENV is non-development or "
                    "FRONTEND_URL is https://"
                )
            # HS256 keys shorter than the hash output are brute-forceable
            # (RFC 7518 §3.2), and the same key now also signs-checks at the edge.
            if non_dev and (
                len(self.SECRET_KEY) < 32
                or "change_me" in self.SECRET_KEY.lower()
                or len(set(self.SECRET_KEY)) < 8
            ):
                raise ValueError(
                    "SECRET_KEY must be a high-entropy secret of at least 32 characters off development"
                )

            if non_dev and not self.JWT_PRIVATE_KEY:
                raise ValueError(
                    "JWT_PRIVATE_KEY (Ed25519 PKCS#8 PEM) is required off development so the edge proxy holds only JWT_PUBLIC_KEY"
                )

            if self.JWT_PRIVATE_KEY or self.JWT_PUBLIC_KEY:
                from cryptography.hazmat.primitives.asymmetric.ed25519 import (
                    Ed25519PrivateKey,
                    Ed25519PublicKey,
                )
                from cryptography.hazmat.primitives.serialization import (
                    Encoding,
                    PublicFormat,
                    load_pem_private_key,
                    load_pem_public_key,
                )

                priv_pub_pem: str | None = None
                if self.JWT_PRIVATE_KEY:
                    try:
                        priv = load_pem_private_key(self.JWT_PRIVATE_KEY.encode("utf-8"), password=None)
                    except Exception as exc:
                        raise ValueError(f"JWT_PRIVATE_KEY is not a valid PEM private key: {exc}") from exc
                    if not isinstance(priv, Ed25519PrivateKey):
                        raise ValueError("JWT_PRIVATE_KEY must be an Ed25519 private key")
                    priv_pub_pem = priv.public_key().public_bytes(
                        Encoding.PEM, PublicFormat.SubjectPublicKeyInfo
                    ).decode("utf-8").strip()
                    if not self.JWT_PUBLIC_KEY:
                        self.JWT_PUBLIC_KEY = priv_pub_pem

                if self.JWT_PUBLIC_KEY:
                    try:
                        pub = load_pem_public_key(self.JWT_PUBLIC_KEY.encode("utf-8"))
                    except Exception as exc:
                        raise ValueError(f"JWT_PUBLIC_KEY is not a valid PEM public key: {exc}") from exc
                    if not isinstance(pub, Ed25519PublicKey):
                        raise ValueError("JWT_PUBLIC_KEY must be an Ed25519 public key")
                    if priv_pub_pem is not None:
                        loaded_pub_pem = pub.public_bytes(
                            Encoding.PEM, PublicFormat.SubjectPublicKeyInfo
                        ).decode("utf-8").strip()
                        if loaded_pub_pem != priv_pub_pem:
                            raise ValueError("JWT_PUBLIC_KEY does not match JWT_PRIVATE_KEY")

            # Credentialed CORS with a wildcard makes Starlette echo back any
            # Origin, so every site on the internet could make cookie-carrying
            # requests and read the responses.
            if "*" in self.cors_origins:
                raise ValueError(
                    "CORS_ORIGINS must list explicit origins; '*' is not allowed "
                    "because credentials (cookies) are enabled"
                )

            self.COOKIE_SAMESITE = self.COOKIE_SAMESITE.lower()
            if self.COOKIE_SAMESITE not in ("lax", "strict", "none"):
                raise ValueError("COOKIE_SAMESITE must be one of: lax, strict, none")
            if self.COOKIE_SAMESITE == "none" and not self.COOKIE_SECURE:
                # Browsers reject SameSite=None cookies without Secure outright.
                raise ValueError("COOKIE_SAMESITE=none requires COOKIE_SECURE=true")

        for proxy_url in self.linkedin_proxy_pool:
            parsed_proxy = urlparse(proxy_url)
            if (
                parsed_proxy.scheme.lower() not in ("http", "https", "socks5", "socks5h")
                or not parsed_proxy.hostname
            ):
                raise ValueError(
                    "LINKEDIN_PROXY_URLS entries must be http, https, socks5, or socks5h URLs with a hostname"
                )
        webhook_url = self.LINKEDIN_ALERT_WEBHOOK_URL.strip()
        if webhook_url:
            parsed_webhook = urlparse(webhook_url)
            if parsed_webhook.scheme.lower() not in ("http", "https") or not parsed_webhook.hostname:
                raise ValueError("LINKEDIN_ALERT_WEBHOOK_URL must be an http or https URL")
        self.LOG_FORMAT = (self.LOG_FORMAT or "json").strip().lower()
        if self.LOG_FORMAT not in ("json", "text"):
            raise ValueError("LOG_FORMAT must be one of: json, text")
        self.LOG_LEVEL = (self.LOG_LEVEL or "INFO").strip().upper()
        if self.LOG_LEVEL not in ("DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"):
            raise ValueError("LOG_LEVEL must be one of: DEBUG, INFO, WARNING, ERROR, CRITICAL")
        sentry_dsn = self.SENTRY_DSN.strip()
        if sentry_dsn:
            parsed_dsn = urlparse(sentry_dsn)
            if parsed_dsn.scheme.lower() not in ("http", "https") or not parsed_dsn.hostname:
                raise ValueError("SENTRY_DSN must be an http or https URL")
        self.SENTRY_DSN = sentry_dsn
        return self

    @property
    def use_pgbouncer(self) -> bool:
        return (
            self.DB_PGBOUNCER_ENABLED
            or ":6432/" in self.DATABASE_URL
            or "@pgbouncer:" in self.DATABASE_URL
        )

    @property
    def effective_redis_cache_url(self) -> str:
        return self.REDIS_CACHE_URL.strip() or self.REDIS_URL

    @property
    def cors_origins(self) -> list[str]:
        return [o.strip() for o in self.CORS_ORIGINS.split(",") if o.strip()]

    @property
    def is_production(self) -> bool:
        return (self.APP_ENV or "").strip().lower() == "production"

    @property
    def google_oauth_configured(self) -> bool:
        return bool(self.GOOGLE_CLIENT_ID and self.GOOGLE_CLIENT_SECRET)

    @property
    def linkedin_proxy_pool(self) -> list[str]:
        return [p.strip() for p in re.split(r"[\s,]+", self.LINKEDIN_PROXY_URLS) if p.strip()]

    @property
    def linkedin_cookie_pool(self) -> list[str]:
        seen: set[str] = set()
        pool: list[str] = []
        for raw in re.split(r"[\s,]+", f"{self.LINKEDIN_COOKIES} {self.LINKEDIN_LI_AT}"):
            cookie = raw.strip()
            if cookie and cookie not in seen:
                seen.add(cookie)
                pool.append(cookie)
        return pool


settings = Settings()