import asyncio
import contextvars
from contextlib import asynccontextmanager as _asynccontextmanager
from pathlib import Path
import weakref

from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine, async_sessionmaker, AsyncSession
from sqlalchemy.pool import NullPool
from app.config import settings


def _engine_kwargs(pool_size: int, max_overflow: int, use_null_pool: bool = False) -> dict:
    kwargs: dict = {
        "echo": False,
    }
    if use_null_pool:
        kwargs["poolclass"] = NullPool
    else:
        kwargs.update(
            {
                "pool_size": pool_size,
                "max_overflow": max_overflow,
                "pool_pre_ping": True,
                "pool_recycle": 1800,
            }
        )
    if settings.DATABASE_URL.startswith("postgresql+asyncpg"):
        connect_args: dict = {
            "command_timeout": 30,
            "server_settings": {
                "statement_timeout": "30000",
                "idle_in_transaction_session_timeout": "60000",
            },
        }
        if settings.use_pgbouncer:
            connect_args["statement_cache_size"] = 0
        kwargs["connect_args"] = connect_args
    return kwargs


# Creates a connection pool to PostgreSQL (sized per API worker so multi-worker
# uvicorn does not exceed Postgres max_connections).
engine = create_async_engine(
    settings.DATABASE_URL,
    **_engine_kwargs(pool_size=settings.DB_POOL_SIZE, max_overflow=settings.DB_MAX_OVERFLOW),
)

AsyncSessionLocal = async_sessionmaker(
    engine,
    class_=AsyncSession,
    expire_on_commit=False,
)


# ── Celery-safe per-event-loop worker engine cache ───────────────────────
_task_loop_scoped: contextvars.ContextVar[bool] = contextvars.ContextVar(
    "_task_loop_scoped", default=False
)
_worker_engines: "weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, tuple[AsyncEngine, async_sessionmaker[AsyncSession]]]" = (
    weakref.WeakKeyDictionary()
)


def _build_worker_engine() -> tuple[AsyncEngine, async_sessionmaker[AsyncSession]]:
    worker_engine = create_async_engine(
        settings.DATABASE_URL,
        **_engine_kwargs(
            pool_size=2,
            max_overflow=2,
            use_null_pool=settings.use_pgbouncer,
        ),
    )
    factory = async_sessionmaker(
        worker_engine,
        class_=AsyncSession,
        expire_on_commit=False,
    )
    return worker_engine, factory


def create_worker_session() -> async_sessionmaker[AsyncSession]:
    """
    Returns a NEW async_sessionmaker bound to a NEW engine.
    Callers should prefer `create_worker_session_ctx()` inside `run_async()`.
    """
    _, factory = _build_worker_engine()
    return factory


@_asynccontextmanager
async def worker_engine_scope():
    """
    Bind a single worker AsyncEngine to the current task's event loop and
    dispose it deterministically when the task finishes.
    """
    token = _task_loop_scoped.set(True)
    try:
        yield
    finally:
        try:
            await dispose_worker_engine_for_loop()
        finally:
            _task_loop_scoped.reset(token)


async def dispose_worker_engine_for_loop() -> None:
    """Dispose and evict the worker AsyncEngine bound to the running loop."""
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    entry = _worker_engines.pop(loop, None)
    if entry is not None:
        worker_engine, _ = entry
        await worker_engine.dispose()


@_asynccontextmanager
async def create_worker_session_ctx():
    """
    Context manager that yields a worker AsyncSession.

    When running inside `run_async()` / `worker_engine_scope()`, reuses ONE
    `AsyncEngine` per task event loop instead of creating and disposing an
    engine on every DB hop. Direct callers outside a scope retain strict
    immediate engine disposal on exit so no pool leaks across test loops.
    """
    if _task_loop_scoped.get():
        loop = asyncio.get_running_loop()
        entry = _worker_engines.get(loop)
        if entry is None:
            entry = _build_worker_engine()
            _worker_engines[loop] = entry
        _, SessionLocal = entry
        async with SessionLocal() as session:
            yield session
        return

    worker_engine, SessionLocal = _build_worker_engine()
    try:
        async with SessionLocal() as session:
            yield session
    finally:
        await worker_engine.dispose()


async def get_session() -> AsyncSession:
    """
    FastAPI dependency: yields a database session and ensures cleanup.
    Skips unnecessary COMMIT round-trips when no ORM objects were modified.
    """
    async with AsyncSessionLocal() as session:
        try:
            yield session
            if session.new or session.dirty or session.deleted:
                await session.commit()
        except Exception:
            await session.rollback()
            raise


async def assert_schema_current() -> None:
    """Verify the database is migrated to the latest Alembic revision."""
    from alembic.config import Config
    from alembic.script import ScriptDirectory
    from sqlalchemy import text

    alembic_cfg = Config(str(Path(__file__).resolve().parents[2] / "alembic.ini"))
    expected_heads = set(ScriptDirectory.from_config(alembic_cfg).get_heads())

    async with engine.connect() as conn:
        result = await conn.execute(
            text(
                "SELECT version_num FROM alembic_version"
                " WHERE EXISTS (SELECT 1 FROM information_schema.tables"
                " WHERE table_name = 'alembic_version')"
            )
        )
        applied = {row[0] for row in result}

    if applied != expected_heads:
        raise RuntimeError(
            f"Database schema is out of date: applied={applied or '{}'} "
            f"expected={expected_heads}. Run `alembic upgrade head`."
        )
