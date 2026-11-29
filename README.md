# JobPrep

A full-stack platform that helps software engineers find internships. It crawls SWE internship postings from curated GitHub repositories and LinkedIn, extracts and sanitizes each posting's full description, links duplicates across sources, enriches listings with Google Gemini (skills, pay, embeddings) and pushes new roles to the browser live. A tech-news radar summarizes industry articles alongside the board.

## Features

- **Job board**: search and filter (category, source, remote) with a list beside the selected job's details, or one at a time on phones. Filters, page and selected job live in the URL.
- **Live updates**: new postings arrive over Server-Sent Events.
- **AI enrichment**: Gemini extracts skills, compensation and seniority; pgvector powers semantic search.
- **News radar**: daily LinkedIn headlines plus any article URL you paste, summarized by Gemini.
- **Accounts**: email/password or Google sign-in, with HttpOnly cookie sessions and tracked skills for alerts.

## Architecture

```text
browser ──► nginx :80/:443 ──┬──► Next.js frontend (SSR, route guard)
                             └──► FastAPI /api (multi-worker uvicorn)
                                    ├──► PostgreSQL 16 (pgvector, pg_trgm)
                                    ├──► Redis 7 (auth/SSE/locks + LRU cache)
                                    └──► Redis 7 broker (Celery queues/results)
                        Celery worker + beat ──► GitHub / LinkedIn / news sites, Gemini
```

| Part     | Stack                                                                                     |
| :------- | :---------------------------------------------------------------------------------------- |
| Frontend | Next.js 16 (App Router), React 19, TypeScript, Tailwind CSS v4, TanStack Query            |
| API      | FastAPI, Python 3.11, SQLModel / SQLAlchemy 2 (asyncpg), Alembic                          |
| Workers  | Celery 5 + Beat on Redis; `curl_cffi` scraping, `nh3` sanitization, `google-genai`        |
| Data     | PostgreSQL 16 with pgvector (HNSW) and pg_trgm; Redis 7                                   |
| Edge     | nginx: single origin, rate limits, security headers, unbuffered SSE                       |

## Quick start (Docker)

Requires Docker with Compose v2.

```bash
cp .env.example .env
```

Edit `.env` and replace every `CHANGE_ME` value. The Redis password must also appear in every `redis://:<password>@…` URL (`REDIS_URL`, `REDIS_CACHE_URL`, `CELERY_BROKER_URL`, `CELERY_RESULT_BACKEND`), and the Postgres password in `DATABASE_URL`. Generate `SECRET_KEY` with:

```bash
python3 -c "import secrets; print(secrets.token_urlsafe(48))"
```

Then start the stack:

```bash
docker compose up --build -d
```

| URL                           | What                                                                 |
| :---------------------------- | :------------------------------------------------------------------- |
| http://localhost              | The app (through nginx)                                              |
| http://127.0.0.1:8000/docs    | API docs (dev only; disabled when `APP_ENV=production`)              |
| http://127.0.0.1:5555         | Flower, the Celery dashboard (dev only; `FLOWER_BASIC_AUTH` login)   |

Migrations run automatically when the backend starts, and the one-shot `bootstrap` job (`python -m app.tasks.bootstrap`) seeds initial crawls when the database is empty. Thereafter Celery Beat runs the crawlers on schedule (GitHub hourly, LinkedIn daily, Google News daily).

### Observability, DLQ & Rolling Deploys

- **Structured logs & correlation:** Nginx, FastAPI, and Celery emit structured JSON logs (`LOG_FORMAT=json`) and propagate `X-Request-ID` end-to-end (Nginx `$req_id` → FastAPI ASGI middleware → Celery message headers).
- **Prometheus metrics:** Internal endpoint `http://backend:8000/metrics` exports request latency histograms, active SSE stream counts, Celery queue depths, Gemini 429/throttle counters, circuit-breaker opens, DLQ depth, and job status counts (blocked externally on Nginx with `404`; optionally guarded by `METRICS_TOKEN`).
- **Dead-letter & failed jobs (admin only):** Terminal Celery task failures persist in Redis (`celery:dlq`) beyond `result_expires`, surfaced via `GET/POST/DELETE /api/v1/tasks/dlq`. Jobs with `scrape_status='failed'` are listed and retried via `GET /api/v1/jobs/failed` and `POST /api/v1/jobs/failed/retry`.
- **Rolling deploys & expand/contract migrations:** Probe `GET /readyz` (deep Postgres + Redis + non-draining check) on load balancers; Nginx uses dynamic DNS resolution (`resolver` + runtime upstream variables) so replaced backend/frontend containers are picked up within 10s. Always author Alembic schema changes in expand/contract phases (add nullable columns/indexes first, deploy new code, then drop deprecated columns in a follow-up migration).

AI features stay off until `GEMINI_API_KEY` is set. Google sign-in stays off until `GOOGLE_CLIENT_ID` and `GOOGLE_CLIENT_SECRET` are set; register the redirect URI `http://localhost/api/v1/auth/google/callback`.

### Dev vs. production compose

`docker-compose.override.yml` is applied automatically and adds the development conveniences: loopback ports for Postgres, Redis, the API and the frontend, a live-reloading backend, and Flower. For the production shape (only nginx exposed, no bind mounts, no Flower):

```bash
docker compose -f docker-compose.yml up --build -d
```

For production also set `APP_ENV=production`, `COOKIE_SECURE=true`, generate an Ed25519 JWT keypair via `./scripts/gen-jwt-keys.sh` (`JWT_PRIVATE_KEY` for backend; only `JWT_PUBLIC_KEY` is passed to Next.js), your domain in `SERVER_NAME`, `CORS_ORIGINS`, `SITE_URL`, and `FRONTEND_URL`, and mount TLS certificates at `infra/nginx/certs/{fullchain.pem,privkey.pem}` (production compose uses `NGINX_TLS_ENABLED=auto` to enable TLS 1.2/1.3 + HSTS whenever certs are present; set `NGINX_TLS_ENABLED=true` to require TLS fail-closed, or run `./infra/nginx/gen-dev-cert.sh` for local HTTPS testing). If terminating TLS at an upstream ALB/CDN instead, set `NGINX_TLS_ENABLED=false` and configure `TRUSTED_PROXY_CIDRS` so `nginx` rate limits on real client IPs.

For multi-node HA with external managed Postgres (with PITR) and managed HA Redis:

```bash
docker compose -f docker-compose.yml -f docker-compose.ha.yml up --build -d
```

For single-node Postgres backups and verified restores, see `./infra/postgres/backup.sh` and `./infra/postgres/restore.sh`.

## Local development without Docker for the apps

Start only the data services from compose (`docker compose up -d postgres redis redis-cache redis-broker`), then:

```bash
# API
cd backend
pip install -r requirements-dev.txt
alembic upgrade head
uvicorn app.main:app --reload --port 8000

# Workers (separate terminals)
celery -A app.tasks.celery_app worker --loglevel=info -Q default,scraping,ai
celery -A app.tasks.celery_app beat --loglevel=info --schedule /tmp/celerybeat-schedule

# Frontend: proxies /api to INTERNAL_API_URL (default http://localhost:8000)
cd frontend
npm ci
npm run dev
```

The backend reads a `.env` from its working directory (`backend/`), not the repository root. Copy the root `.env` to `backend/.env` and point `DATABASE_URL` and the Redis URLs at `127.0.0.1` (`redis` on `6379`, `redis-broker` on `6380`, `redis-cache` on `6381`) instead of the compose service names (`postgres`, `redis`, `redis-broker`, `redis-cache`).

## Testing

```bash
# Backend: unit, integration and pipeline tests (SQLite + fakeredis, no services needed)
cd backend && pytest -m "not pg"

# Backend: tests against a real, migrated PostgreSQL with pgvector
PG_TEST_URL=postgresql+asyncpg://user:pass@localhost:5432/jobprep_test pytest -m pg
alembic check   # models and migrations agree

# Frontend
cd frontend
npm run lint && npx tsc --noEmit && npm test
npm run check:contrast   # WCAG contrast audit of the colour tokens
npm run test:e2e         # Playwright smoke test suite
npm run build
```

GitHub Actions runs unit tests, static security analysis (`pip-audit`, `bandit`, `npm audit`), WCAG contrast checks, and Docker image validation on every pull request (`.github/workflows/ci.yml`, `docker.yml`), plus end-to-end smoke testing (`.github/workflows/e2e.yml`).

## Configuration

Every variable is listed with comments in [`.env.example`](.env.example). The ones you'll usually touch:

| Variable                                          | Purpose                                                                   |
| :------------------------------------------------ | :------------------------------------------------------------------------ |
| `SECRET_KEY`                                      | Signs session tokens (32+ characters; also used by the frontend's guard)  |
| `POSTGRES_PASSWORD`, `REDIS_PASSWORD`             | Data-service credentials (also embedded in the connection URLs)           |
| `GEMINI_API_KEY`                                  | Enables AI enrichment, summaries and semantic search                      |
| `GEMINI_REQUESTS_PER_MINUTE`                      | Shared Gemini call budget; keep it under your API quota                   |
| `GOOGLE_CLIENT_ID`, `GOOGLE_CLIENT_SECRET`        | Enables "Continue with Google"                                            |
| `APP_ENV`, `COOKIE_SECURE`, `SERVER_NAME`, `FRONTEND_URL` | Production settings (see above)                                   |

## Project layout

```text
backend/    FastAPI app (app/), Alembic migrations, Celery tasks, tests
frontend/   Next.js app (src/app), UI components (src/components), hooks, tests
infra/      nginx config and templates, Postgres init script
.github/    CI workflows
```
