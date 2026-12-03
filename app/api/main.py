"""FastAPI application: REST API + the dashboard (served from /web)."""
from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import date
from decimal import Decimal
from pathlib import Path
from uuid import UUID

from fastapi import Body, Depends, FastAPI, HTTPException, Query, Request, status
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field, model_validator

from app.application.analytics import NotFound
from app.application.views import lead_json, plan_json, to_json
from app.config import Settings, get_settings
from app.container import Container, build_container
from app.domain.models import CalendarDay, Channel, DomainError
from app.seed import seed_plan

log = logging.getLogger("adflow.api")
WEB_DIR = Path(__file__).resolve().parents[2] / "web"


class PlanIn(BaseModel):
    name: str = Field(min_length=1, max_length=200)
    client: str = Field(min_length=1, max_length=200)
    currency: str = Field(default="EUR", min_length=3, max_length=3)


class PlacementIn(BaseModel):
    channel: Channel
    name: str = Field(min_length=1, max_length=200)
    budget: Decimal = Field(gt=0, max_digits=14, decimal_places=2)
    start_date: date
    end_date: date
    external_id: str = Field(min_length=1, max_length=100, pattern=r"^[A-Za-z0-9_.:-]+$")

    @model_validator(mode="after")
    def check_dates(self) -> "PlacementIn":
        if self.end_date < self.start_date:
            raise ValueError("end_date must not be before start_date")
        return self


class CalendarIn(BaseModel):
    day: date
    multiplier: float = Field(ge=0, le=10)
    label: str = Field(default="", max_length=100)


class AttackIn(BaseModel):
    external_id: str
    multiplier: float = Field(default=8.0, ge=1, le=50)
    minutes: int = Field(default=60, ge=5, le=600)


def create_app(settings: Settings | None = None, container: Container | None = None) -> FastAPI:
    settings = settings or get_settings()

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        c = container or build_container(settings)
        await c.init()
        if settings.seed_demo_data and await seed_plan(c.plans, c.clock):
            log.info("demo plan seeded")
        app.state.container = c
        ticker = None
        if settings.event_bus == "memory" and settings.platform == "inprocess" and settings.pull_interval_seconds > 0:
            ticker = asyncio.create_task(_memory_ticker(c, settings.pull_interval_seconds))
        yield
        if ticker:
            ticker.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await ticker
        await c.close()

    app = FastAPI(
        title="AdFlow",
        version="2.0.0",
        description=(
            "Ad spend control for media plans: spend circuit breaker on the Kafka stream, seasonal "
            "pacing forecast, restatement reconciliation, and budget reallocation by qualified-lead cost."
        ),
        lifespan=lifespan,
    )

    def c(request: Request) -> Container:
        return request.app.state.container

    @app.exception_handler(DomainError)
    async def domain_error(_: Request, exc: DomainError):
        return JSONResponse(status_code=422, content={"detail": str(exc)})

    @app.exception_handler(NotFound)
    async def not_found(_: Request, exc: NotFound):
        return JSONResponse(status_code=404, content={"detail": str(exc)})

    @app.get("/health")
    async def health(ctr: Container = Depends(c)):
        return {"status": "ok", "event_bus": settings.event_bus, "now": ctr.clock.now().isoformat()}

    @app.get("/api/clock")
    async def clock(ctr: Container = Depends(c)):
        return {"now": ctr.clock.now().isoformat(), "scale": getattr(ctr.clock, "scale", 1.0)}

    # ---- plans --------------------------------------------------------------------------------
    @app.post("/api/plans", status_code=status.HTTP_201_CREATED)
    async def create_plan(body: PlanIn, ctr: Container = Depends(c)):
        return plan_json(await ctr.plan_service.create_plan(body.name, body.client, body.currency))

    @app.get("/api/plans")
    async def list_plans(ctr: Container = Depends(c)):
        return [plan_json(p) for p in await ctr.plans.list_plans()]

    @app.get("/api/plans/{plan_id}")
    async def get_plan(plan_id: UUID, ctr: Container = Depends(c)):
        plan = await ctr.plans.get_plan(plan_id)
        if plan is None:
            raise HTTPException(404, "plan not found")
        return plan_json(plan)

    @app.post("/api/plans/{plan_id}/placements", status_code=status.HTTP_201_CREATED)
    async def add_placement(plan_id: UUID, body: PlacementIn, ctr: Container = Depends(c)):
        return to_json(await ctr.plan_service.add_placement(plan_id, **body.model_dump()))

    @app.put("/api/plans/{plan_id}/calendar")
    async def set_calendar(plan_id: UUID, body: CalendarIn, ctr: Container = Depends(c)):
        await ctr.plan_service.set_calendar_day(plan_id, CalendarDay(body.day, body.multiplier, body.label))
        return plan_json(await ctr.plans.get_plan(plan_id))

    # ---- reports ------------------------------------------------------------------------------
    @app.get("/api/plans/{plan_id}/pacing")
    async def pacing(plan_id: UUID, ctr: Container = Depends(c)):
        """Seasonal pacing per placement, linear comparison, depletion forecast with range, daily curve."""
        return to_json(await ctr.analytics.pacing(plan_id))

    @app.get("/api/plans/{plan_id}/reconciliation")
    async def reconciliation(plan_id: UUID, days: int = Query(10, ge=1, le=60), ctr: Container = Depends(c)):
        """Provisional vs reported spend per day and placement, versions, late revisions."""
        return to_json(await ctr.analytics.reconciliation(plan_id, days))

    @app.get("/api/plans/{plan_id}/funnel")
    async def funnel(plan_id: UUID, window_days: int = Query(7, ge=1, le=30), ctr: Container = Depends(c)):
        """Lead funnel by placement and creative + budget recommendation by qualified-lead cost."""
        return to_json(await ctr.analytics.funnel(plan_id, window_days))

    @app.post("/api/plans/{plan_id}/rebalance")
    async def rebalance(plan_id: UUID, ctr: Container = Depends(c)):
        """Apply the recommendation: new budgets in AdFlow and on the platforms."""
        return to_json(await ctr.rebalance.apply(plan_id))

    # ---- incidents ----------------------------------------------------------------------------
    @app.get("/api/incidents")
    async def incidents(ctr: Container = Depends(c)):
        return to_json(await ctr.incidents.list())

    @app.post("/api/incidents/{incident_id}/resolve")
    async def resolve(incident_id: UUID, note: str = Body("", embed=True), ctr: Container = Depends(c)):
        """Re-enable the placement on the platform and close the incident."""
        return to_json(await ctr.incident_service.resolve(incident_id, note))

    # ---- feeds --------------------------------------------------------------------------------
    @app.get("/api/events/recent")
    async def recent_spend(limit: int = Query(20, ge=1, le=200), ctr: Container = Depends(c)):
        return to_json(await ctr.spend.recent_intraday(limit))

    @app.get("/api/leads/recent")
    async def recent_leads(limit: int = Query(20, ge=1, le=200), ctr: Container = Depends(c)):
        return [lead_json(lead) for lead in await ctr.leads.recent(limit)]

    @app.post("/api/sync", status_code=status.HTTP_202_ACCEPTED)
    async def sync(ctr: Container = Depends(c)):
        """Pull platforms + CRM now (Celery task with Kafka, inline in memory mode)."""
        if settings.event_bus == "kafka":
            from app.workers.celery_app import pull_platforms

            return {"status": "queued", "task_id": pull_platforms.delay().id}
        return {"status": "done", "counts": await ctr.sync.pull()}

    # ---- sandbox controls (demo only) ---------------------------------------------------------
    @app.post("/api/sandbox/attack")
    async def attack(body: AttackIn, ctr: Container = Depends(c)):
        """Inject bot traffic on a campaign in the platform sandbox (to watch the breaker trip)."""
        if ctr.sandbox is not None:
            until = ctr.sandbox.start_attack(body.external_id, body.multiplier, body.minutes)
            return {"external_id": body.external_id, "until": until.isoformat()}
        import httpx

        async with httpx.AsyncClient(base_url=settings.sandbox_url) as client:
            r = await client.post("/admin/attack", json=body.model_dump())
            r.raise_for_status()
            return r.json()

    @app.get("/api/sandbox/state")
    async def sandbox_state(ctr: Container = Depends(c)):
        if ctr.sandbox is not None:
            return {"now": ctr.clock.now().isoformat(), "campaigns": ctr.sandbox.state()}
        import httpx

        async with httpx.AsyncClient(base_url=settings.sandbox_url) as client:
            return (await client.get("/admin/state")).json()

    if WEB_DIR.exists():
        app.mount("/static", StaticFiles(directory=WEB_DIR), name="static")

        @app.get("/", include_in_schema=False)
        async def index():
            return FileResponse(WEB_DIR / "index.html")

    return app


async def _memory_ticker(container: Container, interval: float) -> None:
    while True:
        await asyncio.sleep(interval)
        try:
            await container.sync.pull()
        except Exception:
            log.exception("pull cycle failed")


app = create_app()
