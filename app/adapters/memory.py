"""In-memory adapters: unit tests, single-process mode and the in-browser (Pyodide) demo."""
from __future__ import annotations

from collections import defaultdict
from dataclasses import replace
from datetime import date, datetime, timedelta
from decimal import Decimal
from uuid import UUID

from app.application.ports import HourlyTotals, Message
from app.domain.leads import Lead, LeadStatusChange, normalize_phone
from app.domain.models import CalendarDay, DailyReport, Incident, IncidentStatus, IntradayFact, MediaPlan, Placement
from app.domain.reconciliation import should_replace


class InMemoryPlanRepository:
    def __init__(self) -> None:
        self._plans: dict[UUID, MediaPlan] = {}

    async def add_plan(self, plan: MediaPlan) -> None:
        self._plans[plan.id] = plan

    async def get_plan(self, plan_id: UUID) -> MediaPlan | None:
        return self._plans.get(plan_id)

    async def list_plans(self) -> list[MediaPlan]:
        return list(self._plans.values())

    async def add_placement(self, placement: Placement) -> None:
        self._plans[placement.plan_id].placements.append(placement)

    async def update_placement(self, placement: Placement) -> None:
        plan = self._plans[placement.plan_id]
        plan.placements = [placement if p.id == placement.id else p for p in plan.placements]

    async def add_calendar_day(self, plan_id: UUID, day: CalendarDay) -> None:
        plan = self._plans[plan_id]
        plan.calendar = [c for c in plan.calendar if c.day != day.day] + [day]

    async def find_placement_by_external_id(self, external_id: str) -> Placement | None:
        for plan in self._plans.values():
            for p in plan.placements:
                if p.external_id == external_id:
                    return p
        return None

    async def list_placements(self) -> list[Placement]:
        return [p for plan in self._plans.values() for p in plan.placements]


class InMemorySpendRepository:
    def __init__(self) -> None:
        self._facts: dict[str, IntradayFact] = {}
        self._by_ext: dict[str, list[IntradayFact]] = defaultdict(list)
        self._hourly: dict[str, dict[datetime, HourlyTotals]] = defaultdict(dict)
        self._daily_current: dict[str, DailyReport] = {}
        self._daily_versions: dict[str, dict[date, list[DailyReport]]] = defaultdict(lambda: defaultdict(list))
        self._recent: list[IntradayFact] = []

    async def add_intraday(self, fact: IntradayFact) -> bool:
        if fact.key in self._facts:
            return False
        self._facts[fact.key] = fact
        self._by_ext[fact.external_id].append(fact)
        hour = fact.period_start.replace(minute=0, second=0)
        t = self._hourly[fact.external_id].setdefault(hour, HourlyTotals())
        t.spend += fact.spend
        t.impressions += fact.impressions
        t.clicks += fact.clicks
        self._recent.append(fact)
        if len(self._recent) > 500:
            del self._recent[:250]
        return True

    async def add_intraday_many(self, facts: list[IntradayFact]) -> set[str]:
        return {f.key for f in facts if await self.add_intraday(f)}

    async def window_spend(self, external_id: str, since: datetime, until: datetime) -> Decimal:
        total = Decimal("0")
        for f in reversed(self._by_ext.get(external_id, [])):
            if f.period_start < since - timedelta(hours=2):  # facts arrive roughly in order
                break
            if since <= f.period_start < until:
                total += f.spend
        return total

    async def hourly(self, external_id: str) -> dict[datetime, HourlyTotals]:
        return dict(self._hourly.get(external_id, {}))

    async def upsert_daily(self, report: DailyReport) -> bool:
        versions = self._daily_versions[report.external_id][report.day]
        if any(v.version == report.version for v in versions):
            return False
        versions.append(report)
        current = self._daily_current.get(report.key)
        if should_replace(current, report):
            self._daily_current[report.key] = report
            return True
        return False

    async def daily_versions(self, external_id: str) -> dict[date, list[DailyReport]]:
        return {d: list(v) for d, v in self._daily_versions.get(external_id, {}).items()}

    async def recent_intraday(self, limit: int) -> list[IntradayFact]:
        return [f for f in reversed(self._recent) if f.spend > 0][:limit]


class InMemoryLeadRepository:
    def __init__(self) -> None:
        self._leads: dict[str, Lead] = {}
        self._by_phone: dict[str, list[datetime]] = defaultdict(list)
        self._by_ip: dict[str, list[datetime]] = defaultdict(list)
        self._parked: dict[str, list[LeadStatusChange]] = defaultdict(list)
        self._order: list[str] = []

    async def get(self, lead_id: str) -> Lead | None:
        return self._leads.get(lead_id)

    async def add(self, lead: Lead) -> bool:
        if lead.lead_id in self._leads:
            return False
        self._leads[lead.lead_id] = lead
        self._by_phone[normalize_phone(lead.phone)].append(lead.created_at)
        self._by_ip[lead.ip].append(lead.created_at)
        self._order.append(lead.lead_id)
        return True

    async def add_many(self, leads: list[Lead]) -> None:
        for lead in leads:
            await self.add(lead)

    async def update(self, lead: Lead) -> None:
        self._leads[lead.lead_id] = lead

    async def get_many(self, lead_ids: list[str]) -> dict[str, Lead]:
        return {i: self._leads[i] for i in lead_ids if i in self._leads}

    async def update_many(self, leads: list[Lead]) -> None:
        for lead in leads:
            self._leads[lead.lead_id] = lead

    async def history(self, phones, ips, since):
        return ({p: [t for t in self._by_phone.get(p, []) if t >= since] for p in phones},
                {i: [t for t in self._by_ip.get(i, []) if t >= since] for i in ips})

    async def phone_seen(self, phone_digits: str, since: datetime, until: datetime) -> bool:
        return any(since <= t < until for t in self._by_phone.get(phone_digits, []))

    async def count_from_ip(self, ip: str, since: datetime, until: datetime) -> int:
        return sum(1 for t in self._by_ip.get(ip, []) if since <= t < until)

    async def list_for(self, external_ids: list[str], since: datetime | None = None) -> list[Lead]:
        wanted = set(external_ids)
        return [lead for lead in self._leads.values()
                if lead.external_id in wanted and (since is None or lead.created_at >= since)]

    async def park_change(self, change: LeadStatusChange) -> None:
        self._parked[change.lead_id].append(change)

    async def take_parked_many(self, lead_ids: list[str]) -> dict[str, list[LeadStatusChange]]:
        return {i: self._parked.pop(i) for i in lead_ids if i in self._parked}

    async def recent(self, limit: int) -> list[Lead]:
        return [self._leads[i] for i in reversed(self._order[-limit:])]


class InMemoryIncidentRepository:
    def __init__(self) -> None:
        self._items: dict[UUID, Incident] = {}

    async def add(self, incident: Incident) -> None:
        self._items[incident.id] = incident

    async def get(self, incident_id: UUID) -> Incident | None:
        return self._items.get(incident_id)

    async def update(self, incident: Incident) -> None:
        self._items[incident.id] = replace(incident)

    async def open_for(self, external_id: str) -> Incident | None:
        return next((i for i in self._items.values()
                     if i.external_id == external_id and i.status is IncidentStatus.OPEN), None)

    async def list(self, limit: int = 50) -> list[Incident]:
        return sorted(self._items.values(), key=lambda i: i.opened_at, reverse=True)[:limit]


class InMemoryCursorRepository:
    def __init__(self) -> None:
        self._values: dict[str, datetime] = {}

    async def get(self, name: str) -> datetime | None:
        return self._values.get(name)

    async def set(self, name: str, value: datetime) -> None:
        self._values[name] = value


class DirectPublisher:
    """No broker: buffer messages and hand them to the ingestion service as a batch on flush()."""

    def __init__(self, ingestion) -> None:
        self.ingestion = ingestion
        self._buffer: list[Message] = []

    async def publish(self, message: Message) -> None:
        self._buffer.append(message)
        if len(self._buffer) >= 2000:
            await self.flush()

    async def flush(self) -> None:
        batch, self._buffer = self._buffer, []
        if batch:
            await self.ingestion.handle_many(batch)


class RecordingPublisher:
    def __init__(self) -> None:
        self.messages: list[Message] = []

    async def publish(self, message: Message) -> None:
        self.messages.append(message)


_ = Decimal
