"""Celery: beat schedules the platform/CRM pull (and the optional daily autopilot rebalance)."""
from __future__ import annotations

import asyncio

from celery import Celery

from app.config import get_settings

settings = get_settings()

celery = Celery("adflow", broker=settings.redis_url, backend=settings.redis_url)
schedule = {
    "pull-platforms": {"task": "adflow.pull_platforms", "schedule": settings.pull_interval_seconds},
}
if settings.autopilot:
    # every ~sim day (sim_scale seconds per real second)
    schedule["autopilot-rebalance"] = {"task": "adflow.rebalance_all", "schedule": 86400 / settings.sim_scale}
celery.conf.update(
    task_acks_late=True,
    task_reject_on_worker_lost=True,
    worker_prefetch_multiplier=1,
    beat_schedule=schedule,
    task_time_limit=300,
)


async def _with_container(fn):
    from app.container import build_container

    c = build_container(get_settings())
    try:
        await c.init()
        return await fn(c)
    finally:
        await c.close()


@celery.task(name="adflow.pull_platforms", autoretry_for=(Exception,), retry_backoff=True, max_retries=5)
def pull_platforms() -> dict:
    """Incremental pull of all platforms + CRM; publishes to Kafka, cursors move after flush.

    A Redis lock keeps beat ticks from overlapping while a long backfill runs."""
    import redis

    lock = redis.Redis.from_url(settings.redis_url).lock("adflow:pull", timeout=300, blocking=False)
    if not lock.acquire():
        return {"skipped": "previous pull still running"}
    try:
        return asyncio.run(_with_container(lambda c: c.sync.pull()))
    finally:
        lock.release()


@celery.task(name="adflow.rebalance_all")
def rebalance_all() -> list:
    async def run(c):
        return [str((await c.rebalance.apply(p.id))["changes"]) for p in await c.plans.list_plans()]

    return asyncio.run(_with_container(run))
