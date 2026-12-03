"""In-browser demo backend (runs under Pyodide/WebAssembly).

Same domain, use cases, sandbox and parsers as the server; only the adapters differ: in-memory
repositories, a manually advanced clock and the in-process gateway. The dashboard calls these
functions instead of HTTP endpoints and gets the same JSON.
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta
from uuid import UUID

from app.adapters.gateway import InProcessGateway
from app.adapters.memory import (
    DirectPublisher,
    InMemoryCursorRepository,
    InMemoryIncidentRepository,
    InMemoryLeadRepository,
    InMemoryPlanRepository,
    InMemorySpendRepository,
)
from app.application.analytics import AnalyticsService
from app.application.services import CircuitBreaker, IncidentService, IngestionService, RebalanceService, SyncService
from app.application.views import lead_json, plan_json, to_json
from app.domain.clock import FixedClock
from app.domain.models import BUCKET_MINUTES
from app.sandbox.engine import PlatformSandbox
from app.seed import seed_plan


class Demo:
    def __init__(self, start: datetime) -> None:
        self.clock = FixedClock(start)
        self.sandbox = PlatformSandbox(self.clock)
        self.plans = InMemoryPlanRepository()
        self.spend = InMemorySpendRepository()
        self.leads = InMemoryLeadRepository()
        self.incidents = InMemoryIncidentRepository()
        gateway = InProcessGateway(self.sandbox)
        self.analytics = AnalyticsService(self.plans, self.spend, self.leads, self.clock)
        self.breaker = CircuitBreaker(self.plans, self.spend, self.incidents, gateway, self.analytics, self.clock)
        ingestion = IngestionService(self.plans, self.spend, self.leads, self.breaker)
        self.sync = SyncService(gateway, DirectPublisher(ingestion), InMemoryCursorRepository(), self.plans, self.clock)
        self.incident_service = IncidentService(self.incidents, self.plans, gateway, self.clock)
        self.rebalance = RebalanceService(self.plans, self.analytics, gateway, self.clock, self.breaker)

    async def plan_id(self) -> UUID:
        return (await self.plans.list_plans())[0].id


_demo: Demo | None = None


def _j(obj) -> str:
    return json.dumps(to_json(obj))


async def init(start_iso: str) -> str:
    global _demo
    start = datetime.fromisoformat(start_iso)
    start = start.replace(second=0, microsecond=0) - timedelta(minutes=start.minute % BUCKET_MINUTES)
    _demo = Demo(start)
    await seed_plan(_demo.plans, _demo.clock)
    counts = await _demo.sync.pull()
    return _j({"now": _demo.clock.now(), "backfill": counts})


async def tick(sim_minutes: int) -> str:
    """Advance simulated time in 5-minute steps, pulling platforms after each step."""
    total = {"intraday": 0, "daily": 0, "leads": 0, "statuses": 0}
    steps = max(int(sim_minutes) // BUCKET_MINUTES, 1)
    for _ in range(steps):
        _demo.clock.advance(minutes=BUCKET_MINUTES)
        for k, v in (await _demo.sync.pull()).items():
            total[k] += v
    return _j({"now": _demo.clock.now(), "counts": total})


async def plans() -> str:
    return json.dumps([plan_json(p) for p in await _demo.plans.list_plans()])


async def pacing() -> str:
    return _j(await _demo.analytics.pacing(await _demo.plan_id()))


async def funnel() -> str:
    return _j(await _demo.analytics.funnel(await _demo.plan_id()))


async def reconciliation() -> str:
    return _j(await _demo.analytics.reconciliation(await _demo.plan_id()))


async def incidents() -> str:
    return _j(await _demo.incidents.list())


async def resolve(incident_id: str) -> str:
    return _j(await _demo.incident_service.resolve(UUID(incident_id), "resolved in demo"))


async def rebalance() -> str:
    return _j(await _demo.rebalance.apply(await _demo.plan_id()))


async def attack(external_id: str) -> str:
    until = _demo.sandbox.start_attack(external_id, 8.0, 60)
    return _j({"external_id": external_id, "until": until})


async def recent_spend() -> str:
    return _j(await _demo.spend.recent_intraday(20))


async def recent_leads() -> str:
    return json.dumps([lead_json(lead) for lead in await _demo.leads.recent(20)])


async def sandbox_state() -> str:
    return _j({"now": _demo.clock.now(), "campaigns": _demo.sandbox.state()})
