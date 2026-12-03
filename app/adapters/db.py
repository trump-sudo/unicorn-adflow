"""SQLAlchemy 2.0 (async) repositories. PostgreSQL in docker compose, SQLite for local runs/tests."""
from __future__ import annotations

from collections import defaultdict
from datetime import date, datetime
from decimal import Decimal
from uuid import UUID

from sqlalchemy import (
    BigInteger,
    Date,
    DateTime,
    Float,
    ForeignKey,
    Integer,
    Numeric,
    String,
    func,
    select,
)
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship, selectinload

from app.application.ports import HourlyTotals
from app.domain.leads import CrmStatus, JunkReason, Lead, LeadStatusChange, normalize_phone
from app.domain.models import (
    CalendarDay,
    Channel,
    DailyReport,
    Incident,
    IncidentStatus,
    IntradayFact,
    MediaPlan,
    Placement,
    RevisionReason,
)

MONEY = Numeric(16, 6)


class Base(DeclarativeBase):
    pass


class PlanRow(Base):
    __tablename__ = "media_plans"
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    name: Mapped[str] = mapped_column(String(200))
    client: Mapped[str] = mapped_column(String(200))
    currency: Mapped[str] = mapped_column(String(3))
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())
    placements: Mapped[list["PlacementRow"]] = relationship(order_by="PlacementRow.created_at")
    calendar: Mapped[list["CalendarRow"]] = relationship(order_by="CalendarRow.day")


class PlacementRow(Base):
    __tablename__ = "placements"
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    plan_id: Mapped[str] = mapped_column(ForeignKey("media_plans.id", ondelete="CASCADE"), index=True)
    channel: Mapped[str] = mapped_column(String(32))
    name: Mapped[str] = mapped_column(String(200))
    budget: Mapped[Decimal] = mapped_column(Numeric(14, 2))
    start_date: Mapped[date] = mapped_column(Date)
    end_date: Mapped[date] = mapped_column(Date)
    external_id: Mapped[str] = mapped_column(String(100), unique=True)
    rebased_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    spend_at_rebase: Mapped[Decimal] = mapped_column(MONEY, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())


class CalendarRow(Base):
    __tablename__ = "calendar_days"
    plan_id: Mapped[str] = mapped_column(ForeignKey("media_plans.id", ondelete="CASCADE"), primary_key=True)
    day: Mapped[date] = mapped_column(Date, primary_key=True)
    multiplier: Mapped[float] = mapped_column(Float)
    label: Mapped[str] = mapped_column(String(100), default="")


class IntradayRow(Base):
    __tablename__ = "intraday_facts"
    key: Mapped[str] = mapped_column(String(160), primary_key=True)
    external_id: Mapped[str] = mapped_column(String(100), index=True)
    channel: Mapped[str] = mapped_column(String(32))
    period_start: Mapped[datetime] = mapped_column(DateTime, index=True)
    minutes: Mapped[int] = mapped_column(Integer)
    spend: Mapped[Decimal] = mapped_column(MONEY)
    impressions: Mapped[int] = mapped_column(BigInteger)
    clicks: Mapped[int] = mapped_column(BigInteger)
    received_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now(), index=True)


class HourlyRow(Base):
    __tablename__ = "hourly_spend"
    external_id: Mapped[str] = mapped_column(String(100), primary_key=True)
    hour_start: Mapped[datetime] = mapped_column(DateTime, primary_key=True)
    spend: Mapped[Decimal] = mapped_column(MONEY)
    impressions: Mapped[int] = mapped_column(BigInteger)
    clicks: Mapped[int] = mapped_column(BigInteger)


class DailyVersionRow(Base):
    __tablename__ = "daily_report_versions"
    external_id: Mapped[str] = mapped_column(String(100), primary_key=True)
    day: Mapped[date] = mapped_column(Date, primary_key=True)
    version: Mapped[int] = mapped_column(Integer, primary_key=True)
    channel: Mapped[str] = mapped_column(String(32))
    spend: Mapped[Decimal] = mapped_column(MONEY)
    impressions: Mapped[int] = mapped_column(BigInteger)
    clicks: Mapped[int] = mapped_column(BigInteger)
    reported_at: Mapped[datetime] = mapped_column(DateTime)
    reason: Mapped[str] = mapped_column(String(40))


class LeadRow(Base):
    __tablename__ = "leads"
    lead_id: Mapped[str] = mapped_column(String(120), primary_key=True)
    external_id: Mapped[str] = mapped_column(String(100), index=True)
    creative_id: Mapped[str] = mapped_column(String(100))
    channel: Mapped[str] = mapped_column(String(32))
    created_at: Mapped[datetime] = mapped_column(DateTime, index=True)
    phone: Mapped[str] = mapped_column(String(40))
    phone_digits: Mapped[str] = mapped_column(String(20), index=True)
    email: Mapped[str] = mapped_column(String(200))
    ip: Mapped[str] = mapped_column(String(45), index=True)
    form_seconds: Mapped[float] = mapped_column(Float)
    junk_reasons: Mapped[str] = mapped_column(String(200), default="")
    crm_status: Mapped[str] = mapped_column(String(20))
    status_version: Mapped[int] = mapped_column(Integer, default=0)
    value: Mapped[Decimal] = mapped_column(Numeric(14, 2), default=0)
    updated_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    inserted_seq: Mapped[datetime] = mapped_column(DateTime, server_default=func.now(), index=True)


class ParkedStatusRow(Base):
    __tablename__ = "parked_lead_status"
    lead_id: Mapped[str] = mapped_column(String(120), primary_key=True)
    version: Mapped[int] = mapped_column(Integer, primary_key=True)
    status: Mapped[str] = mapped_column(String(20))
    at: Mapped[datetime] = mapped_column(DateTime)
    value: Mapped[Decimal] = mapped_column(Numeric(14, 2))


class IncidentRow(Base):
    __tablename__ = "incidents"
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    placement_id: Mapped[str] = mapped_column(String(36))
    external_id: Mapped[str] = mapped_column(String(100), index=True)
    channel: Mapped[str] = mapped_column(String(32))
    opened_at: Mapped[datetime] = mapped_column(DateTime, index=True)
    window_spend: Mapped[Decimal] = mapped_column(Numeric(14, 2))
    normal_window_spend: Mapped[Decimal] = mapped_column(Numeric(14, 2))
    observed_multiple: Mapped[Decimal] = mapped_column(Numeric(8, 1))
    estimated_savings: Mapped[Decimal] = mapped_column(Numeric(14, 2))
    platform_paused: Mapped[bool] = mapped_column()
    status: Mapped[str] = mapped_column(String(16), index=True)
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    note: Mapped[str] = mapped_column(String(400), default="")


class CursorRow(Base):
    __tablename__ = "sync_cursors"
    name: Mapped[str] = mapped_column(String(60), primary_key=True)
    value: Mapped[datetime] = mapped_column(DateTime)


def make_engine(url: str) -> AsyncEngine:
    engine = create_async_engine(url, pool_pre_ping=True)
    if url.startswith("sqlite"):
        from sqlalchemy import event

        @event.listens_for(engine.sync_engine, "connect")
        def _pragmas(conn, _):  # local/dev only: WAL + relaxed fsync, Postgres is used in compose
            cur = conn.cursor()
            cur.execute("PRAGMA journal_mode=WAL")
            cur.execute("PRAGMA synchronous=NORMAL")
            cur.close()
    return engine


async def create_schema(engine: AsyncEngine) -> None:
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)


def _insert(session: AsyncSession):
    return pg_insert if session.bind.dialect.name == "postgresql" else sqlite_insert


# ---------------------------------------------------------------------------------------------- mappers

def _placement(r: PlacementRow) -> Placement:
    return Placement(id=UUID(r.id), plan_id=UUID(r.plan_id), channel=Channel(r.channel), name=r.name,
                     budget=Decimal(r.budget), start_date=r.start_date, end_date=r.end_date, external_id=r.external_id,
                     rebased_at=r.rebased_at, spend_at_rebase=Decimal(r.spend_at_rebase or 0))


def _plan(r: PlanRow) -> MediaPlan:
    return MediaPlan(id=UUID(r.id), name=r.name, client=r.client, currency=r.currency,
                     placements=[_placement(p) for p in r.placements],
                     calendar=[CalendarDay(c.day, c.multiplier, c.label) for c in r.calendar])


def _lead(r: LeadRow) -> Lead:
    return Lead(r.lead_id, r.external_id, r.creative_id, Channel(r.channel), r.created_at, r.phone, r.email, r.ip,
                r.form_seconds, tuple(JunkReason(x) for x in r.junk_reasons.split(",") if x),
                CrmStatus(r.crm_status), r.status_version, Decimal(r.value or 0), r.updated_at)


def _incident(r: IncidentRow) -> Incident:
    return Incident(placement_id=UUID(r.placement_id), external_id=r.external_id, channel=Channel(r.channel),
                    opened_at=r.opened_at, window_spend=Decimal(r.window_spend), normal_window_spend=Decimal(r.normal_window_spend),
                    observed_multiple=Decimal(r.observed_multiple), estimated_savings=Decimal(r.estimated_savings),
                    platform_paused=r.platform_paused, status=IncidentStatus(r.status), resolved_at=r.resolved_at,
                    note=r.note, id=UUID(r.id))


# ---------------------------------------------------------------------------------------------- repositories

class SqlPlanRepository:
    def __init__(self, sessions: async_sessionmaker[AsyncSession]) -> None:
        self.sessions = sessions

    def _q(self):
        return select(PlanRow).options(selectinload(PlanRow.placements), selectinload(PlanRow.calendar))

    async def add_plan(self, plan: MediaPlan) -> None:
        async with self.sessions.begin() as s:
            s.add(PlanRow(id=str(plan.id), name=plan.name, client=plan.client, currency=plan.currency))

    async def get_plan(self, plan_id: UUID) -> MediaPlan | None:
        async with self.sessions() as s:
            r = await s.scalar(self._q().where(PlanRow.id == str(plan_id)))
            return _plan(r) if r else None

    async def list_plans(self) -> list[MediaPlan]:
        async with self.sessions() as s:
            return [_plan(r) for r in await s.scalars(self._q().order_by(PlanRow.created_at))]

    async def add_placement(self, p: Placement) -> None:
        async with self.sessions.begin() as s:
            s.add(PlacementRow(id=str(p.id), plan_id=str(p.plan_id), channel=p.channel.value, name=p.name, budget=p.budget,
                               start_date=p.start_date, end_date=p.end_date, external_id=p.external_id,
                               rebased_at=p.rebased_at, spend_at_rebase=p.spend_at_rebase))

    async def update_placement(self, p: Placement) -> None:
        async with self.sessions.begin() as s:
            r = await s.get(PlacementRow, str(p.id))
            r.budget, r.rebased_at, r.spend_at_rebase, r.name = p.budget, p.rebased_at, p.spend_at_rebase, p.name

    async def add_calendar_day(self, plan_id: UUID, day: CalendarDay) -> None:
        async with self.sessions.begin() as s:
            await s.merge(CalendarRow(plan_id=str(plan_id), day=day.day, multiplier=day.multiplier, label=day.label))

    async def find_placement_by_external_id(self, external_id: str) -> Placement | None:
        async with self.sessions() as s:
            r = await s.scalar(select(PlacementRow).where(PlacementRow.external_id == external_id))
            return _placement(r) if r else None

    async def list_placements(self) -> list[Placement]:
        async with self.sessions() as s:
            return [_placement(r) for r in await s.scalars(select(PlacementRow))]


class SqlSpendRepository:
    def __init__(self, sessions: async_sessionmaker[AsyncSession]) -> None:
        self.sessions = sessions

    async def add_intraday(self, fact: IntradayFact) -> bool:
        try:
            async with self.sessions.begin() as s:
                s.add(IntradayRow(key=fact.key, external_id=fact.external_id, channel=fact.channel.value,
                                  period_start=fact.period_start, minutes=fact.minutes, spend=fact.spend,
                                  impressions=fact.impressions, clicks=fact.clicks))
                await s.flush()  # PK conflict surfaces here -> nothing is rolled up twice
                ins = _insert(s)(HourlyRow).values(
                    external_id=fact.external_id, hour_start=fact.period_start.replace(minute=0, second=0),
                    spend=fact.spend, impressions=fact.impressions, clicks=fact.clicks)
                await s.execute(ins.on_conflict_do_update(
                    index_elements=[HourlyRow.external_id, HourlyRow.hour_start],
                    set_={"spend": HourlyRow.spend + ins.excluded.spend,
                          "impressions": HourlyRow.impressions + ins.excluded.impressions,
                          "clicks": HourlyRow.clicks + ins.excluded.clicks}))
        except IntegrityError:
            return False
        return True

    async def add_intraday_many(self, facts: list[IntradayFact]) -> set[str]:
        """One transaction: insert unseen buckets, roll them up hourly with an upsert per hour."""
        if not facts:
            return set()
        unique = {f.key: f for f in facts}
        async with self.sessions.begin() as s:
            existing: set[str] = set()
            keys = list(unique)
            for i in range(0, len(keys), 500):
                existing |= set(await s.scalars(select(IntradayRow.key).where(IntradayRow.key.in_(keys[i:i + 500]))))
            new = [f for k, f in unique.items() if k not in existing]
            if not new:
                return set()
            s.add_all([IntradayRow(key=f.key, external_id=f.external_id, channel=f.channel.value, period_start=f.period_start,
                                   minutes=f.minutes, spend=f.spend, impressions=f.impressions, clicks=f.clicks) for f in new])
            await s.flush()
            hourly: dict[tuple[str, datetime], list] = {}
            for f in new:
                h = hourly.setdefault((f.external_id, f.period_start.replace(minute=0, second=0)), [Decimal("0"), 0, 0])
                h[0] += f.spend
                h[1] += f.impressions
                h[2] += f.clicks
            ins = _insert(s)(HourlyRow)
            stmt = ins.on_conflict_do_update(
                index_elements=[HourlyRow.external_id, HourlyRow.hour_start],
                set_={"spend": HourlyRow.spend + ins.excluded.spend,
                      "impressions": HourlyRow.impressions + ins.excluded.impressions,
                      "clicks": HourlyRow.clicks + ins.excluded.clicks})
            rows = [{"external_id": e, "hour_start": h, "spend": v[0], "impressions": v[1], "clicks": v[2]}
                    for (e, h), v in hourly.items()]
            for i in range(0, len(rows), 500):
                await s.execute(stmt, rows[i:i + 500])
            return {f.key for f in new}

    async def window_spend(self, external_id: str, since: datetime, until: datetime) -> Decimal:
        async with self.sessions() as s:
            v = await s.scalar(select(func.coalesce(func.sum(IntradayRow.spend), 0)).where(
                IntradayRow.external_id == external_id, IntradayRow.period_start >= since, IntradayRow.period_start < until))
            return Decimal(str(v))

    async def hourly(self, external_id: str) -> dict[datetime, HourlyTotals]:
        async with self.sessions() as s:
            rows = await s.scalars(select(HourlyRow).where(HourlyRow.external_id == external_id))
            return {r.hour_start: HourlyTotals(Decimal(r.spend), int(r.impressions), int(r.clicks)) for r in rows}

    async def upsert_daily(self, report: DailyReport) -> bool:
        try:
            return await self._upsert_daily(report)
        except IntegrityError:  # the same version raced in from another consumer
            return False

    async def _upsert_daily(self, report: DailyReport) -> bool:
        async with self.sessions.begin() as s:
            current = await s.scalar(select(func.max(DailyVersionRow.version)).where(
                DailyVersionRow.external_id == report.external_id, DailyVersionRow.day == report.day))
            exists = await s.get(DailyVersionRow, (report.external_id, report.day, report.version))
            if exists:
                return False
            s.add(DailyVersionRow(external_id=report.external_id, day=report.day, version=report.version,
                                  channel=report.channel.value, spend=report.spend, impressions=report.impressions,
                                  clicks=report.clicks, reported_at=report.reported_at, reason=report.reason.value))
            return current is None or report.version > current

    async def daily_versions(self, external_id: str) -> dict[date, list[DailyReport]]:
        async with self.sessions() as s:
            rows = await s.scalars(select(DailyVersionRow).where(DailyVersionRow.external_id == external_id))
            out: dict[date, list[DailyReport]] = defaultdict(list)
            for r in rows:
                out[r.day].append(DailyReport(r.external_id, Channel(r.channel), r.day, r.version, Decimal(r.spend),
                                              r.reported_at, int(r.impressions), int(r.clicks), RevisionReason(r.reason)))
            return dict(out)

    async def recent_intraday(self, limit: int) -> list[IntradayFact]:
        async with self.sessions() as s:
            rows = await s.scalars(select(IntradayRow).where(IntradayRow.spend > 0)
                                   .order_by(IntradayRow.period_start.desc()).limit(limit))
            return [IntradayFact(r.external_id, Channel(r.channel), r.period_start, Decimal(r.spend),
                                 int(r.impressions), int(r.clicks), r.minutes) for r in rows]


class SqlLeadRepository:
    def __init__(self, sessions: async_sessionmaker[AsyncSession]) -> None:
        self.sessions = sessions

    async def get(self, lead_id: str) -> Lead | None:
        async with self.sessions() as s:
            r = await s.get(LeadRow, lead_id)
            return _lead(r) if r else None

    def _row(self, lead: Lead) -> dict:
        return dict(lead_id=lead.lead_id, external_id=lead.external_id, creative_id=lead.creative_id,
                    channel=lead.channel.value, created_at=lead.created_at, phone=lead.phone,
                    phone_digits=normalize_phone(lead.phone)[-20:], email=lead.email, ip=lead.ip,
                    form_seconds=lead.form_seconds, junk_reasons=",".join(r.value for r in lead.junk_reasons),
                    crm_status=lead.crm_status.value, status_version=lead.status_version, value=lead.value,
                    updated_at=lead.updated_at)

    async def add(self, lead: Lead) -> bool:
        try:
            async with self.sessions.begin() as s:
                s.add(LeadRow(**self._row(lead)))
        except IntegrityError:
            return False
        return True

    async def add_many(self, leads: list[Lead]) -> None:
        async with self.sessions.begin() as s:
            s.add_all([LeadRow(**self._row(lead)) for lead in leads])

    async def update(self, lead: Lead) -> None:
        await self.update_many([lead])

    async def get_many(self, lead_ids: list[str]) -> dict[str, Lead]:
        out: dict[str, Lead] = {}
        async with self.sessions() as s:
            for i in range(0, len(lead_ids), 500):
                for r in await s.scalars(select(LeadRow).where(LeadRow.lead_id.in_(lead_ids[i:i + 500]))):
                    out[r.lead_id] = _lead(r)
        return out

    async def update_many(self, leads: list[Lead]) -> None:
        by_id = {lead.lead_id: lead for lead in leads}
        async with self.sessions.begin() as s:
            ids = list(by_id)
            for i in range(0, len(ids), 500):
                for r in await s.scalars(select(LeadRow).where(LeadRow.lead_id.in_(ids[i:i + 500]))):
                    lead = by_id[r.lead_id]
                    r.crm_status, r.status_version, r.value, r.updated_at = (
                        lead.crm_status.value, lead.status_version, lead.value, lead.updated_at)

    async def history(self, phones: set[str], ips: set[str], since: datetime):
        by_phone: dict[str, list[datetime]] = defaultdict(list)
        by_ip: dict[str, list[datetime]] = defaultdict(list)
        async with self.sessions() as s:
            ph = [p[-20:] for p in phones]
            for i in range(0, len(ph), 500):
                for d, t in await s.execute(select(LeadRow.phone_digits, LeadRow.created_at).where(
                        LeadRow.phone_digits.in_(ph[i:i + 500]), LeadRow.created_at >= since)):
                    by_phone[d].append(t)
            ipl = list(ips)
            for i in range(0, len(ipl), 500):
                for ip, t in await s.execute(select(LeadRow.ip, LeadRow.created_at).where(
                        LeadRow.ip.in_(ipl[i:i + 500]), LeadRow.created_at >= since)):
                    by_ip[ip].append(t)
        return dict(by_phone), dict(by_ip)

    async def phone_seen(self, phone_digits: str, since: datetime, until: datetime) -> bool:
        async with self.sessions() as s:
            n = await s.scalar(select(func.count()).select_from(LeadRow).where(
                LeadRow.phone_digits == phone_digits[-20:], LeadRow.created_at >= since, LeadRow.created_at < until))
            return bool(n)

    async def count_from_ip(self, ip: str, since: datetime, until: datetime) -> int:
        async with self.sessions() as s:
            return int(await s.scalar(select(func.count()).select_from(LeadRow).where(
                LeadRow.ip == ip, LeadRow.created_at >= since, LeadRow.created_at < until)) or 0)

    async def list_for(self, external_ids: list[str], since: datetime | None = None) -> list[Lead]:
        async with self.sessions() as s:
            q = select(LeadRow).where(LeadRow.external_id.in_(external_ids))
            if since is not None:
                q = q.where(LeadRow.created_at >= since)
            return [_lead(r) for r in await s.scalars(q)]

    async def park_change(self, change: LeadStatusChange) -> None:
        async with self.sessions.begin() as s:
            await s.merge(ParkedStatusRow(lead_id=change.lead_id, version=change.version, status=change.status.value,
                                          at=change.at, value=change.value))

    async def take_parked_many(self, lead_ids: list[str]) -> dict[str, list[LeadStatusChange]]:
        out: dict[str, list[LeadStatusChange]] = defaultdict(list)
        async with self.sessions.begin() as s:
            for i in range(0, len(lead_ids), 500):
                rows = list(await s.scalars(select(ParkedStatusRow).where(ParkedStatusRow.lead_id.in_(lead_ids[i:i + 500]))))
                for r in rows:
                    out[r.lead_id].append(LeadStatusChange(r.lead_id, CrmStatus(r.status), r.version, r.at, Decimal(r.value)))
                    await s.delete(r)
        return dict(out)

    async def recent(self, limit: int) -> list[Lead]:
        async with self.sessions() as s:
            rows = await s.scalars(select(LeadRow).order_by(LeadRow.created_at.desc()).limit(limit))
            return [_lead(r) for r in rows]


class SqlIncidentRepository:
    def __init__(self, sessions: async_sessionmaker[AsyncSession]) -> None:
        self.sessions = sessions

    def _fill(self, r: IncidentRow, i: Incident) -> None:
        r.placement_id, r.external_id, r.channel = str(i.placement_id), i.external_id, i.channel.value
        r.opened_at, r.window_spend, r.normal_window_spend = i.opened_at, i.window_spend, i.normal_window_spend
        r.observed_multiple, r.estimated_savings, r.platform_paused = i.observed_multiple, i.estimated_savings, i.platform_paused
        r.status, r.resolved_at, r.note = i.status.value, i.resolved_at, i.note[:400]

    async def add(self, incident: Incident) -> None:
        async with self.sessions.begin() as s:
            r = IncidentRow(id=str(incident.id))
            self._fill(r, incident)
            s.add(r)

    async def get(self, incident_id: UUID) -> Incident | None:
        async with self.sessions() as s:
            r = await s.get(IncidentRow, str(incident_id))
            return _incident(r) if r else None

    async def update(self, incident: Incident) -> None:
        async with self.sessions.begin() as s:
            r = await s.get(IncidentRow, str(incident.id))
            self._fill(r, incident)

    async def open_for(self, external_id: str) -> Incident | None:
        async with self.sessions() as s:
            r = await s.scalar(select(IncidentRow).where(IncidentRow.external_id == external_id,
                                                         IncidentRow.status == IncidentStatus.OPEN.value))
            return _incident(r) if r else None

    async def list(self, limit: int = 50) -> list[Incident]:
        async with self.sessions() as s:
            rows = await s.scalars(select(IncidentRow).order_by(IncidentRow.opened_at.desc()).limit(limit))
            return [_incident(r) for r in rows]


class SqlCursorRepository:
    def __init__(self, sessions: async_sessionmaker[AsyncSession]) -> None:
        self.sessions = sessions

    async def get(self, name: str) -> datetime | None:
        async with self.sessions() as s:
            r = await s.get(CursorRow, name)
            return r.value if r else None

    async def set(self, name: str, value: datetime) -> None:
        async with self.sessions.begin() as s:
            await s.merge(CursorRow(name=name, value=value))
