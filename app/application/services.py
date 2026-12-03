"""Write side use cases: plans, ingestion (with the circuit breaker), sync, incidents, rebalancing."""
from __future__ import annotations

import logging
from dataclasses import replace
from datetime import date, datetime, timedelta
from decimal import Decimal
from uuid import UUID

from app.domain.breaker import BreakerConfig, evaluate, is_too_late
from app.domain.clock import Clock
from app.domain.leads import (
    DUPLICATE_DAYS,
    IP_BURST_MINUTES,
    Lead,
    LeadStatusChange,
    ScreeningContext,
    apply_status,
    normalize_phone,
    screen,
)
from app.domain.models import (
    BUCKET_MINUTES,
    CalendarDay,
    Channel,
    DailyReport,
    DomainError,
    Incident,
    IncidentStatus,
    IntradayFact,
    MediaPlan,
    Placement,
)

from .analytics import AnalyticsService, NotFound
from .ports import (
    CursorRepository,
    EventPublisher,
    IncidentRepository,
    LeadRepository,
    Message,
    PlanRepository,
    PlatformGateway,
    SpendRepository,
)

log = logging.getLogger(__name__)


class PlanService:
    def __init__(self, plans: PlanRepository) -> None:
        self.plans = plans

    async def create_plan(self, name: str, client: str, currency: str = "EUR") -> MediaPlan:
        plan = MediaPlan(name=name, client=client, currency=currency.upper())
        await self.plans.add_plan(plan)
        return plan

    async def add_placement(self, plan_id: UUID, channel: Channel, name: str, budget: Decimal,
                            start_date: date, end_date: date, external_id: str) -> Placement:
        if await self.plans.get_plan(plan_id) is None:
            raise NotFound(f"plan {plan_id} not found")
        if await self.plans.find_placement_by_external_id(external_id):
            raise DomainError(f"external_id {external_id!r} is already used")
        p = Placement(plan_id=plan_id, channel=channel, name=name, budget=budget,
                      start_date=start_date, end_date=end_date, external_id=external_id)
        await self.plans.add_placement(p)
        return p

    async def set_calendar_day(self, plan_id: UUID, day: CalendarDay) -> None:
        if await self.plans.get_plan(plan_id) is None:
            raise NotFound(f"plan {plan_id} not found")
        await self.plans.add_calendar_day(plan_id, day)


class CircuitBreaker:
    """Runs inside the stream consumer on every fresh intraday fact."""

    def __init__(self, plans: PlanRepository, spend: SpendRepository, incidents: IncidentRepository,
                 gateway: PlatformGateway, analytics: AnalyticsService, clock: Clock,
                 config: BreakerConfig | None = None) -> None:
        self.plans = plans
        self.spend = spend
        self.incidents = incidents
        self.gateway = gateway
        self.analytics = analytics
        self.clock = clock
        self.config = config or BreakerConfig()
        self._norm_cache: dict[tuple[str, datetime], tuple[Decimal, float, Decimal]] = {}

    def invalidate(self) -> None:
        self._norm_cache.clear()

    async def observe(self, placement: Placement, fact: IntradayFact) -> Incident | None:
        now = self.clock.now()
        cfg = self.config
        if is_too_late(fact.period_end, now, cfg) or fact.spend == 0:
            return None
        if await self.incidents.open_for(placement.external_id):
            return None  # already tripped; a human resolves it
        until = fact.period_end
        since = until - timedelta(minutes=cfg.window_minutes)
        window = await self.spend.window_spend(placement.external_id, since, until)
        if window < cfg.min_window_spend:
            return None
        plan = await self.plans.get_plan(placement.plan_id)
        key = (placement.external_id, until)
        if key not in self._norm_cache:
            self._norm_cache[key] = await self.analytics.planned_window(placement, plan, since, until)
            if len(self._norm_cache) > 2000:
                self._norm_cache.clear()
        planned, run_rate, remaining = self._norm_cache[key]
        decision = evaluate(window, planned, run_rate, remaining, cfg)
        if not decision.trip:
            return None
        paused = True
        try:
            await self.gateway.pause(placement.channel, placement.external_id)
        except Exception:  # still record the incident: a human must act now
            log.exception("could not pause %s on the platform", placement.external_id)
            paused = False
        incident = Incident(
            placement_id=placement.id,
            external_id=placement.external_id,
            channel=placement.channel,
            opened_at=now,
            window_spend=decision.window_spend,
            normal_window_spend=decision.normal_window_spend,
            observed_multiple=decision.observed_multiple,
            estimated_savings=decision.estimated_savings,
            platform_paused=paused,
            note=decision.reason,
        )
        await self.incidents.add(incident)
        log.warning("circuit breaker tripped for %s: %s", placement.external_id, decision.reason)
        return incident


class IngestionService:
    """Consumes every message type from the bus, in batches. Idempotent and out-of-order safe."""

    def __init__(self, plans: PlanRepository, spend: SpendRepository, leads: LeadRepository,
                 breaker: CircuitBreaker | None) -> None:
        self.plans = plans
        self.spend = spend
        self.leads = leads
        self.breaker = breaker

    async def handle(self, message: Message) -> str:
        return (await self.handle_many([message]))[0]

    async def handle_many(self, messages: list[Message]) -> list[str]:
        """Process a batch; returns one outcome per message (same order)."""
        outcomes: list[str] = [""] * len(messages)
        placements = {p.external_id: p for p in await self.plans.list_placements()}
        groups: dict[type, list[int]] = {}
        for i, m in enumerate(messages):
            if not isinstance(m, (IntradayFact, DailyReport, Lead, LeadStatusChange)):
                raise DomainError(f"unknown message type {type(m).__name__}")
            if not isinstance(m, LeadStatusChange):
                p = placements.get(m.external_id)
                if p is None:
                    outcomes[i] = "unknown_placement"
                    continue
                if p.channel is not m.channel:
                    outcomes[i] = "channel_mismatch"
                    continue
            groups.setdefault(type(m), []).append(i)

        # 1. intraday facts: one transaction, then the breaker on the fresh ones
        idx = groups.get(IntradayFact, [])
        if idx:
            facts = [messages[i] for i in idx]
            new_keys = await self.spend.add_intraday_many(facts)
            for i, f in zip(idx, facts):
                outcomes[i] = "ingested" if f.key in new_keys else "duplicate"
            if self.breaker:
                for i, f in zip(idx, facts):
                    if f.key in new_keys and await self.breaker.observe(placements[f.external_id], f):
                        outcomes[i] = "ingested+tripped"

        # 2. daily report versions (few per day)
        for i in groups.get(DailyReport, []):
            outcomes[i] = "applied" if await self.spend.upsert_daily(messages[i]) else "stale"

        # 3. leads: screen against history + earlier leads in this batch
        idx = groups.get(Lead, [])
        if idx:
            await self._ingest_leads(messages, idx, outcomes)

        # 4. CRM status changes
        idx = groups.get(LeadStatusChange, [])
        if idx:
            await self._ingest_statuses(messages, idx, outcomes)
        return outcomes

    async def _ingest_leads(self, messages, idx, outcomes) -> None:
        leads = sorted(((i, messages[i]) for i in idx), key=lambda x: x[1].created_at)
        existing = await self.leads.get_many([lead.lead_id for _, lead in leads])
        first = leads[0][1].created_at
        phones_hist, ips_hist = await self.leads.history(
            {normalize_phone(lead.phone) for _, lead in leads}, {lead.ip for _, lead in leads},
            first - timedelta(days=DUPLICATE_DAYS))
        parked = await self.leads.take_parked_many([lead.lead_id for _, lead in leads])
        to_add: list[Lead] = []
        seen: set[str] = set()
        for i, lead in leads:
            if lead.lead_id in existing or lead.lead_id in seen:
                outcomes[i] = "duplicate"
                continue
            seen.add(lead.lead_id)
            digits = normalize_phone(lead.phone)
            phone_times = phones_hist.setdefault(digits, [])
            ip_times = ips_hist.setdefault(lead.ip, [])
            ctx = ScreeningContext(
                duplicate_phone=any(lead.created_at - timedelta(days=DUPLICATE_DAYS) <= t < lead.created_at for t in phone_times),
                leads_from_ip_recently=sum(1 for t in ip_times
                                           if lead.created_at - timedelta(minutes=IP_BURST_MINUTES) <= t < lead.created_at),
            )
            screened = replace(lead, junk_reasons=screen(lead, ctx))
            for change in sorted(parked.get(lead.lead_id, []), key=lambda c: c.version):
                screened = apply_status(screened, change) or screened
            phone_times.append(lead.created_at)
            ip_times.append(lead.created_at)
            to_add.append(screened)
            outcomes[i] = "screened_out" if screened.junk_reasons else "accepted"
        if to_add:
            await self.leads.add_many(to_add)

    async def _ingest_statuses(self, messages, idx, outcomes) -> None:
        changes = sorted(((i, messages[i]) for i in idx), key=lambda x: (x[1].at, x[1].version))
        current = await self.leads.get_many(list({c.lead_id for _, c in changes}))
        dirty: dict[str, Lead] = {}
        for i, change in changes:
            lead = dirty.get(change.lead_id) or current.get(change.lead_id)
            if lead is None:
                await self.leads.park_change(change)
                outcomes[i] = "parked"
                continue
            updated = apply_status(lead, change)
            if updated is None:
                outcomes[i] = "stale"
                continue
            dirty[change.lead_id] = updated
            outcomes[i] = "applied"
        if dirty:
            await self.leads.update_many(list(dirty.values()))


class SyncService:
    """Pulls platforms and the CRM incrementally (cursors) and publishes to the bus."""

    OVERLAP = timedelta(minutes=15)  # re-read a little: clock skew between services; duplicates are dropped downstream

    def __init__(self, gateway: PlatformGateway, publisher: EventPublisher, cursors: CursorRepository,
                 plans: PlanRepository, clock: Clock) -> None:
        self.gateway = gateway
        self.publisher = publisher
        self.cursors = cursors
        self.plans = plans
        self.clock = clock

    async def _flush(self) -> None:
        """Make sure the broker has the batch before the cursor moves (at-least-once)."""
        flush = getattr(self.publisher, "flush", None)
        if flush:
            await flush()

    async def _start(self) -> datetime | None:
        placements = await self.plans.list_placements()
        return min((p.flight_start for p in placements), default=None)

    async def pull(self) -> dict[str, int]:
        start = await self._start()
        if start is None:
            return {}
        now = self.clock.now()
        counts: dict[str, int] = {"intraday": 0, "daily": 0, "leads": 0, "statuses": 0}
        channels = sorted({p.channel for p in await self.plans.list_placements()}, key=lambda c: c.value)
        for ch in channels:
            cur = await self.cursors.get(f"intraday:{ch.value}") or start
            until = now.replace(second=0) - timedelta(minutes=now.minute % BUCKET_MINUTES)
            facts = await self.gateway.fetch_intraday(ch, cur, until)
            for f in sorted(facts, key=lambda f: f.period_start):
                await self.publisher.publish(f)
            await self._flush()
            if facts:
                await self.cursors.set(f"intraday:{ch.value}", max(f.period_end for f in facts))
            counts["intraday"] += len(facts)

            cur = await self.cursors.get(f"daily:{ch.value}") or start
            reports = await self.gateway.fetch_daily(ch, cur - self.OVERLAP, now)
            for r in sorted(reports, key=lambda r: (r.reported_at, r.version)):
                await self.publisher.publish(r)
            await self._flush()
            await self.cursors.set(f"daily:{ch.value}", now)
            counts["daily"] += len(reports)

        cur = await self.cursors.get("crm") or start
        leads, changes = await self.gateway.fetch_crm(cur - self.OVERLAP, now)
        for lead in leads:
            await self.publisher.publish(lead)
        for change in changes:
            await self.publisher.publish(change)
        await self._flush()
        await self.cursors.set("crm", now)
        counts["leads"], counts["statuses"] = len(leads), len(changes)
        return counts


class IncidentService:
    def __init__(self, incidents: IncidentRepository, plans: PlanRepository, gateway: PlatformGateway, clock: Clock) -> None:
        self.incidents = incidents
        self.plans = plans
        self.gateway = gateway
        self.clock = clock

    async def resolve(self, incident_id: UUID, note: str = "") -> Incident:
        incident = await self.incidents.get(incident_id)
        if incident is None:
            raise NotFound(f"incident {incident_id} not found")
        if incident.status is IncidentStatus.RESOLVED:
            return incident
        await self.gateway.enable(incident.channel, incident.external_id)
        incident = replace(incident, status=IncidentStatus.RESOLVED, resolved_at=self.clock.now(),
                           note=(incident.note + (f" | {note}" if note else "")))
        await self.incidents.update(incident)
        return incident


class RebalanceService:
    """Applies the budget recommendation: AdFlow placements and the platforms' budgets."""

    def __init__(self, plans: PlanRepository, analytics: AnalyticsService, gateway: PlatformGateway,
                 clock: Clock, breaker: CircuitBreaker | None = None) -> None:
        self.plans = plans
        self.analytics = analytics
        self.gateway = gateway
        self.clock = clock
        self.breaker = breaker

    async def apply(self, plan_id: UUID) -> dict:
        report = await self.analytics.funnel(plan_id)
        alloc = report["allocation"]
        if not alloc["actionable"]:
            return {"applied": False, "note": alloc["note"], "changes": []}
        plan = await self.plans.get_plan(plan_id)
        by_id = {str(p.id): p for p in plan.placements}
        now = self.clock.now()
        changes = []
        for row in alloc["rows"]:
            p = by_id[row["placement_id"]]
            if abs(row["change_pct"]) < 1:
                continue
            led = await self.analytics.ledger.for_placement(p)
            new_budget = (led.total + row["recommended_remaining"]).quantize(Decimal("0.01"))
            await self.gateway.set_budget(p.channel, p.external_id, new_budget)
            updated = replace(p, budget=new_budget, rebased_at=now, spend_at_rebase=led.total)
            await self.plans.update_placement(updated)
            changes.append({"external_id": p.external_id, "name": p.name, "old_budget": p.budget,
                            "new_budget": new_budget, "change_pct": row["change_pct"]})
        if self.breaker:
            self.breaker.invalidate()
        return {"applied": bool(changes), "note": alloc["note"], "changes": changes}
