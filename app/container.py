"""Composition root: wires adapters into use cases.

event_bus=memory, platform=inprocess : one process (SQLite, sandbox inside, no broker)
event_bus=memory, platform=http      : sandbox as an HTTP service, no broker (Celery still works)
event_bus=kafka                      : docker compose: Postgres, Kafka, HTTP gateway, the sandbox's clock
"""
from __future__ import annotations

import time
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker

from app.adapters.db import (
    SqlCursorRepository,
    SqlIncidentRepository,
    SqlLeadRepository,
    SqlPlanRepository,
    SqlSpendRepository,
    create_schema,
    make_engine,
)
from app.adapters.gateway import HttpGateway, InProcessGateway
from app.adapters.kafka_bus import KafkaPublisher
from app.adapters.memory import DirectPublisher
from app.application.analytics import AnalyticsService
from app.application.services import (
    CircuitBreaker,
    IncidentService,
    IngestionService,
    PlanService,
    RebalanceService,
    SyncService,
)
from app.config import Settings
from app.domain.clock import Clock, ScaledClock
from app.sandbox.engine import PlatformSandbox


@dataclass
class Container:
    settings: Settings
    engine: AsyncEngine
    clock: Clock
    plans: SqlPlanRepository
    spend: SqlSpendRepository
    leads: SqlLeadRepository
    incidents: SqlIncidentRepository
    cursors: SqlCursorRepository
    gateway: InProcessGateway | HttpGateway
    publisher: KafkaPublisher | DirectPublisher
    plan_service: PlanService
    analytics: AnalyticsService
    breaker: CircuitBreaker
    ingestion: IngestionService
    sync: SyncService
    incident_service: IncidentService
    rebalance: RebalanceService
    sandbox: PlatformSandbox | None = None

    async def init(self) -> None:
        await create_schema(self.engine)

    async def close(self) -> None:
        if isinstance(self.publisher, KafkaPublisher):
            await self.publisher.close()
        if isinstance(self.gateway, HttpGateway):
            await self.gateway.close()
        await self.engine.dispose()


def remote_clock(sandbox_url: str) -> ScaledClock:
    """All services share the sandbox's simulated clock."""
    import httpx

    for _ in range(60):
        try:
            d = httpx.get(f"{sandbox_url.rstrip('/')}/admin/clock", timeout=3).json()
            return ScaledClock(d["anchor_real"], datetime.fromisoformat(d["anchor_sim"]), d["scale"])
        except httpx.HTTPError:
            time.sleep(1)
    raise RuntimeError(f"sandbox clock not reachable at {sandbox_url}")


def build_container(settings: Settings, clock: Clock | None = None, sandbox: PlatformSandbox | None = None) -> Container:
    engine = make_engine(settings.database_url)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    plans, spend = SqlPlanRepository(sessions), SqlSpendRepository(sessions)
    leads, incidents, cursors = SqlLeadRepository(sessions), SqlIncidentRepository(sessions), SqlCursorRepository(sessions)

    if settings.platform == "http" or settings.event_bus == "kafka":
        clock = clock or remote_clock(settings.sandbox_url)
        gateway: InProcessGateway | HttpGateway = HttpGateway(settings.sandbox_url, settings.platform_token)
    else:
        if clock is None:
            now = datetime.now().replace(minute=0, second=0, microsecond=0)
            clock = ScaledClock(time.time(), now, settings.sim_scale)
        sandbox = sandbox or PlatformSandbox(clock)
        gateway = InProcessGateway(sandbox)

    analytics = AnalyticsService(plans, spend, leads, clock)
    breaker = CircuitBreaker(plans, spend, incidents, gateway, analytics, clock)
    ingestion = IngestionService(plans, spend, leads, breaker)
    publisher: KafkaPublisher | DirectPublisher = (
        KafkaPublisher(settings.kafka_bootstrap) if settings.event_bus == "kafka" else DirectPublisher(ingestion))
    return Container(
        settings=settings, engine=engine, clock=clock, plans=plans, spend=spend, leads=leads, incidents=incidents,
        cursors=cursors, gateway=gateway, publisher=publisher, plan_service=PlanService(plans), analytics=analytics,
        breaker=breaker, ingestion=ingestion, sync=SyncService(gateway, publisher, cursors, plans, clock),
        incident_service=IncidentService(incidents, plans, gateway, clock),
        rebalance=RebalanceService(plans, analytics, gateway, clock, breaker), sandbox=sandbox,
    )
