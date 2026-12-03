import os
from datetime import datetime

import pytest

os.environ.setdefault("ADFLOW_SANDBOX_AUTOSTART", "0")

from app.adapters.gateway import InProcessGateway  # noqa: E402
from app.adapters.memory import (  # noqa: E402
    DirectPublisher,
    InMemoryCursorRepository,
    InMemoryIncidentRepository,
    InMemoryLeadRepository,
    InMemoryPlanRepository,
    InMemorySpendRepository,
)
from app.application.analytics import AnalyticsService  # noqa: E402
from app.application.services import (  # noqa: E402
    CircuitBreaker,
    IncidentService,
    IngestionService,
    RebalanceService,
    SyncService,
)
from app.domain.clock import FixedClock  # noqa: E402
from app.sandbox.engine import PlatformSandbox  # noqa: E402
from app.seed import seed_plan  # noqa: E402

NOW = datetime(2026, 12, 3, 14, 0)


class World:
    """Everything wired with in-memory adapters and the in-process sandbox."""

    def __init__(self, now: datetime = NOW) -> None:
        self.clock = FixedClock(now)
        self.sandbox = PlatformSandbox(self.clock)
        self.plans = InMemoryPlanRepository()
        self.spend = InMemorySpendRepository()
        self.leads = InMemoryLeadRepository()
        self.incidents = InMemoryIncidentRepository()
        self.cursors = InMemoryCursorRepository()
        self.gateway = InProcessGateway(self.sandbox)
        self.analytics = AnalyticsService(self.plans, self.spend, self.leads, self.clock)
        self.breaker = CircuitBreaker(self.plans, self.spend, self.incidents, self.gateway, self.analytics, self.clock)
        self.ingestion = IngestionService(self.plans, self.spend, self.leads, self.breaker)
        self.sync = SyncService(self.gateway, DirectPublisher(self.ingestion), self.cursors, self.plans, self.clock)
        self.incident_service = IncidentService(self.incidents, self.plans, self.gateway, self.clock)
        self.rebalance = RebalanceService(self.plans, self.analytics, self.gateway, self.clock, self.breaker)

    async def start(self):
        await seed_plan(self.plans, self.clock)
        await self.sync.pull()
        return (await self.plans.list_plans())[0]


@pytest.fixture
async def world():
    w = World()
    w.plan = await w.start()
    return w
