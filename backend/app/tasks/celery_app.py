import logging
import ssl
import threading

from celery import Celery
from celery.exceptions import Retry
from celery.schedules import crontab
from celery.signals import (
    before_task_publish,
    setup_logging,
    task_failure,
    task_postrun,
    task_prerun,
    task_retry,
    task_success,
)
from app.config import settings
from app.core.logging_config import (
    configure_logging,
    init_sentry,
    request_id_var,
    sanitize_request_id,
    task_id_var,
    task_name_var,
)
from app.core.metrics import flush_metrics_sync, record_celery_task_event
from app.tasks.dlq import record_dlq_entry_sync
from app.tasks.runtime import DEFAULT_TASK_TIMEOUT, HARD_LIMIT_GRACE

logger = logging.getLogger(__name__)

CELERY_QUEUES = ("default", "scraping", "ai")
BROKER_QUEUE_WARN_DEPTH = 500


def _redis_ssl_options(url: str) -> dict | None:
    """Enforce certificate verification on rediss:// connections unless already specified in URL."""
    if url.startswith("rediss://") and "ssl_cert_reqs=" not in url:
        return {"ssl_cert_reqs": ssl.CERT_REQUIRED}
    return None


# Create Celery app
# The first argument is the name of the current module (for task naming)
celery_app = Celery(
    "job-prep-app",
    broker=settings.CELERY_BROKER_URL,      # Where tasks are sent
    backend=settings.CELERY_RESULT_BACKEND,  # Where results are stored
    include=[
        "app.tasks.job_tasks",
        "app.tasks.news_tasks",
    ],
)

_extra_ssl_conf: dict = {}
if broker_ssl := _redis_ssl_options(settings.CELERY_BROKER_URL):
    _extra_ssl_conf["broker_use_ssl"] = broker_ssl
if backend_ssl := _redis_ssl_options(settings.CELERY_RESULT_BACKEND):
    _extra_ssl_conf["redis_backend_use_ssl"] = backend_ssl

# Configuration
celery_app.conf.update(
    **_extra_ssl_conf,
    # Task routing: different task types go to different queues
    # This lets you scale scraping workers independently from AI workers
    task_routes={
        "app.tasks.job_tasks.scrape_github": {"queue": "scraping"},
        "app.tasks.job_tasks.scrape_linkedin": {"queue": "scraping"},
        "app.tasks.job_tasks.enrich_job_with_ai": {"queue": "ai"},
        "app.tasks.job_tasks.process_raw_jobs_batch": {"queue": "ai"},
        "app.tasks.job_tasks.requeue_stuck_jobs": {"queue": "ai"},
        "app.tasks.job_tasks.deactivate_stale_jobs": {"queue": "default"},
        "app.tasks.job_tasks.backfill_descriptions": {"queue": "scraping"},
        "app.tasks.news_tasks.crawl_news_site": {"queue": "scraping"},
        "app.tasks.news_tasks.summarize_article": {"queue": "ai"},
        "app.tasks.news_tasks.process_pending_news_summaries": {"queue": "ai"},
        "app.tasks.news_tasks.scrape_google_news": {"queue": "scraping"},
    },
    
    # Serialization: JSON is readable and cross-language compatible
    task_serializer="json",
    result_serializer="json",
    accept_content=["json"],
    
    # Timezone
    timezone="UTC",
    enable_utc=True,
    
    # Task acknowledgment: 'late_ack' means the task is acknowledged
    # AFTER completion, not before. This prevents task loss if the worker
    # crashes mid-execution — the task goes back to the queue.
    task_acks_late=True,
    task_track_started=True,
    worker_prefetch_multiplier=1,  # Only take one task at a time
    worker_max_tasks_per_child=100,
    worker_max_memory_per_child=300_000,  # 300 MB per child process (kB)
    # With acks_late, Redis redelivers any message unacknowledged after the
    # visibility timeout — by default 1h, less than a long crawl plus its
    # retry countdowns, so a healthy run could be delivered a second time.
    # task_reject_on_worker_lost is deliberately NOT enabled: a task killed
    # by its hard time limit counts as "worker lost", and requeueing it
    # would loop a hung crawl forever.
    broker_connection_retry_on_startup=True,
    broker_transport_options={
        "visibility_timeout": 2 * 60 * 60,
        "health_check_interval": 30,
    },

    # Hard backstop for every task. Each body is also bounded in-loop by
    # tasks/runtime.run_async (DEFAULT_TASK_TIMEOUT unless the task sets its
    # own), which cancels cleanly so locks are released; this kills the
    # process only if that somehow didn't happen. Long tasks (scrapes,
    # backfill) set a larger time_limit on their decorators. No soft limit:
    # see runtime.py for why it can't work under async_to_sync.
    task_time_limit=DEFAULT_TASK_TIMEOUT + HARD_LIMIT_GRACE,

    # Do not store results for internal/periodic tasks by default; user-polled
    # crawl tasks (scrape_github, scrape_linkedin, crawl_news_site) opt in with
    # ignore_result=False so they don't bloat redis-broker memory.
    task_ignore_result=True,
    result_expires=1800,

    beat_schedule={
        "scrape-github-hourly": {
            "task": "app.tasks.job_tasks.scrape_github",
            "schedule": 60 * 60,
        },
        # LinkedIn runs at 06:00 UTC daily
        "scrape-linkedin-daily": {
            "task": "app.tasks.job_tasks.scrape_linkedin",
            "schedule": crontab(hour=6, minute=0),
            "args": ("https://www.linkedin.com/jobs/search/?keywords=software+engineer+intern",),
        },
        "enrich-raw-jobs-every-minute": {
            "task": "app.tasks.job_tasks.process_raw_jobs_batch",
            "schedule": 60,
            "kwargs": {"batch_size": 10},
        },
        # Counterpart to the raw->queued claim in process_raw_jobs_batch:
        # returns rows stranded by a worker that died mid-enrichment.
        # 60 min: comfortably longer than a job can legitimately wait now
        # that the batch caps the queue. At 30 min it requeued jobs that were
        # still waiting their turn, and they were enriched twice.
        "requeue-stuck-jobs": {
            "task": "app.tasks.job_tasks.requeue_stuck_jobs",
            "schedule": 10 * 60,
            "kwargs": {"stale_after_minutes": 60},
        },
        # Retire LinkedIn postings the daily crawl hasn't seen in 21 days.
        # Runs at 07:30 UTC (90m after the 06:00 crawl) so it never overlaps
        # a 55-minute crawl + retry.
        "deactivate-stale-linkedin-daily": {
            "task": "app.tasks.job_tasks.deactivate_stale_jobs",
            "schedule": crontab(hour=7, minute=30),
            "kwargs": {"source": "linkedin", "max_age_days": 21},
        },
        # Walks the description backlog (rows never attempted). It was routed
        # but never scheduled, so it only ran if someone triggered it by hand.
        "backfill-descriptions-hourly": {
            "task": "app.tasks.job_tasks.backfill_descriptions",
            "schedule": 60 * 60,
            "kwargs": {"batch_size": 50},
        },
        # Google Daily Top News: fetch today's top stories and prune older days at 07:00 UTC
        "scrape-google-news-daily": {
            "task": "app.tasks.news_tasks.scrape_google_news",
            "schedule": crontab(hour=7, minute=0),
        },
        # Reap stuck news summaries and recover any un-summarized today articles.
        "process-pending-news-every-minute": {
            "task": "app.tasks.news_tasks.process_pending_news_summaries",
            "schedule": 60,
            "kwargs": {"batch_size": 5},
        },
    },
)


def check_broker_queue_depths(
    redis_client=None,
    warn_threshold: int = BROKER_QUEUE_WARN_DEPTH,
) -> dict[str, int]:
    """Return queue depths on the Celery broker and log a warning on backlog."""
    import redis as sync_redis

    owns_client = redis_client is None
    client = redis_client or sync_redis.Redis.from_url(
        settings.CELERY_BROKER_URL,
        decode_responses=True,
        socket_connect_timeout=1.0,
        socket_timeout=1.0,
    )
    try:
        with client.pipeline(transaction=False) as pipe:
            for queue_name in CELERY_QUEUES:
                pipe.llen(queue_name)
            lengths = pipe.execute()
        depths = dict(zip(CELERY_QUEUES, (int(n) for n in lengths)))
        for queue_name, depth in depths.items():
            if depth >= warn_threshold:
                logger.warning(
                    "Celery broker queue '%s' backlog is high (%d >= %d)",
                    queue_name,
                    depth,
                    warn_threshold,
                )
        return depths
    except Exception as exc:
        logger.debug("Broker queue depth check skipped: %s", exc)
        return {}
    finally:
        if owns_client:
            try:
                client.close()
            except Exception:
                pass


_ctx_tokens_local = threading.local()


@setup_logging.connect
def _setup_celery_logging(**kwargs):
    configure_logging()
    init_sentry()


@before_task_publish.connect
def _inject_request_id_header(headers=None, **kwargs):
    """Propagate active X-Request-ID from API/parent task into Celery message headers."""
    if headers is None:
        return
    req_id = request_id_var.get()
    if req_id and "x_request_id" not in headers:
        headers["x_request_id"] = req_id


@task_prerun.connect
def _on_task_prerun(task_id=None, task=None, **kwargs):
    stack = getattr(_ctx_tokens_local, "stack", None)
    if stack is None:
        stack = []
        _ctx_tokens_local.stack = stack

    req = getattr(task, "request", None) if task else None
    raw_req_id = None
    if req is not None:
        req_headers = getattr(req, "headers", None)
        if isinstance(req_headers, dict):
            raw_req_id = req_headers.get("x_request_id")
        if not raw_req_id:
            raw_req_id = getattr(req, "x_request_id", None)

    clean_req_id = sanitize_request_id(raw_req_id)
    t_name = getattr(task, "name", None) or "unknown"
    stack.append(
        (
            request_id_var.set(clean_req_id),
            task_id_var.set(task_id),
            task_name_var.set(t_name),
        )
    )
    record_celery_task_event(t_name, "started")


@task_success.connect
def _on_task_success(sender=None, **kwargs):
    t_name = getattr(sender, "name", None) or "unknown"
    record_celery_task_event(t_name, "succeeded")


@task_retry.connect
def _on_task_retry(sender=None, **kwargs):
    t_name = getattr(sender, "name", None) or "unknown"
    record_celery_task_event(t_name, "retried")


@task_failure.connect
def _on_task_failure(sender=None, task_id=None, exception=None, args=None, kwargs=None, **extra):
    if isinstance(exception, Retry):
        return
    t_name = getattr(sender, "name", None) or "unknown"
    record_celery_task_event(t_name, "failed")
    queue = None
    if sender is not None:
        queue = getattr(sender, "queue", None)
        if not queue:
            req = getattr(sender, "request", None)
            delivery = getattr(req, "delivery_info", None) if req else None
            if isinstance(delivery, dict):
                queue = delivery.get("routing_key")
    record_dlq_entry_sync(
        task_id=task_id,
        task_name=t_name,
        queue=queue,
        args=args,
        kwargs=kwargs,
        exception=exception,
    )


@task_postrun.connect
def _on_task_postrun(**kwargs):
    try:
        flush_metrics_sync()
    finally:
        stack = getattr(_ctx_tokens_local, "stack", None)
        if stack:
            req_tok, tid_tok, tname_tok = stack.pop()
            request_id_var.reset(req_tok)
            task_id_var.reset(tid_tok)
            task_name_var.reset(tname_tok)
