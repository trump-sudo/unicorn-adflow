"""Read side: ledger, pacing + forecast, reconciliation, funnel and budget recommendations."""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal
from uuid import UUID

from app.domain.allocation import AllocationPlan, PlacementStats, creative_advice, recommend
from app.domain.clock import Clock
from app.domain.forecast import Forecast, SpendPlan, forecast, money, run_rate_of
from app.domain.leads import FunnelRow, Lead
from app.domain.models import MediaPlan, Placement
from app.domain.profile import DeliveryProfile, learn_profile
from app.domain.reconciliation import ReconciliationRow, reconcile_day

from .ports import LeadRepository, PlanRepository, SpendRepository


class NotFound(LookupError):
    pass


@dataclass(frozen=True)
class PlacementLedger:
    daily: dict[date, Decimal]          # trusted spend per day (report if present, else provisional)
    provisional: dict[date, Decimal]
    total: Decimal
    impressions: int
    clicks: int
    hourly: dict[datetime, float]


class Ledger:
    def __init__(self, spend: SpendRepository) -> None:
        self.spend = spend

    async def for_placement(self, p: Placement) -> PlacementLedger:
        hourly = await self.spend.hourly(p.external_id)
        provisional: dict[date, Decimal] = defaultdict(lambda: Decimal("0"))
        imp = clk = 0
        for hour, t in hourly.items():
            provisional[hour.date()] += t.spend
            imp += t.impressions
            clk += t.clicks
        versions = await self.spend.daily_versions(p.external_id)
        reported = {d: max(v, key=lambda r: r.version).spend for d, v in versions.items() if v}
        days = set(provisional) | set(reported)
        daily = {d: reported.get(d, provisional.get(d, Decimal("0"))) for d in days}
        return PlacementLedger(
            daily=daily,
            provisional=dict(provisional),
            total=sum(daily.values(), Decimal("0")),
            impressions=imp,
            clicks=clk,
            hourly={h: float(t.spend) for h, t in hourly.items()},
        )


class AnalyticsService:
    def __init__(self, plans: PlanRepository, spend: SpendRepository, leads: LeadRepository, clock: Clock) -> None:
        self.plans = plans
        self.spend = spend
        self.leads = leads
        self.clock = clock
        self.ledger = Ledger(spend)

    async def _plan(self, plan_id: UUID) -> MediaPlan:
        plan = await self.plans.get_plan(plan_id)
        if plan is None:
            raise NotFound(f"plan {plan_id} not found")
        return plan

    async def profile_for(self, p: Placement, plan: MediaPlan, ledger: PlacementLedger | None = None) -> DeliveryProfile:
        ledger = ledger or await self.ledger.for_placement(p)
        today = self.clock.now().date()
        return learn_profile({h: s for h, s in ledger.hourly.items() if h.date() < today}, plan.calendar_map())

    # ---- pacing & forecast ------------------------------------------------------------------
    async def pacing(self, plan_id: UUID) -> dict:
        plan = await self._plan(plan_id)
        now = self.clock.now()
        rows: list[tuple[Forecast, PlacementLedger]] = []
        for p in plan.placements:
            led = await self.ledger.for_placement(p)
            profile = await self.profile_for(p, plan, led)
            rows.append((forecast(p, profile, plan.calendar_map(), now, led.total, led.daily), led))
        alerts = [f for f, _ in rows if f.status.value in ("under", "over", "overspent")]
        linear_false_alarms = [f.name for f, _ in rows if f.linear_status.value in ("under", "over") and f.status.value == "on_track"]
        total_budget = sum((f.budget for f, _ in rows), Decimal("0"))
        return {
            "plan_id": str(plan.id),
            "name": plan.name,
            "client": plan.client,
            "currency": plan.currency,
            "now": now,
            "total_budget": money(total_budget),
            "total_spend": money(sum((f.actual_spend for f, _ in rows), Decimal("0"))),
            "total_expected": money(sum((f.expected_spend for f, _ in rows), Decimal("0"))),
            "total_projected": money(sum((f.projected_spend for f, _ in rows), Decimal("0"))),
            "calendar": [{"day": c.day, "multiplier": c.multiplier, "label": c.label} for c in sorted(plan.calendar, key=lambda c: c.day)],
            "alerts": [f.name for f in alerts],
            "linear_false_alarms": linear_false_alarms,
            "placements": [{
                **f.__dict__,
                "status": f.status.value,
                "linear_status": f.linear_status.value,
                "external_id": p.external_id,
                "impressions": led.impressions,
                "clicks": led.clicks,
                "ctr": round(led.clicks / led.impressions * 100, 2) if led.impressions else None,
                "cpm": money(led.total / led.impressions * 1000) if led.impressions else None,
                "curve": [c.__dict__ for c in f.curve],
            } for (f, led), p in zip(rows, plan.placements)],
        }

    async def planned_window(self, p: Placement, plan: MediaPlan, since: datetime, until: datetime) -> tuple[Decimal, float, Decimal]:
        """Planned spend in a window, the placement's run rate and remaining budget (breaker inputs)."""
        led = await self.ledger.for_placement(p)
        profile = await self.profile_for(p, plan, led)
        sp = SpendPlan(p, profile, plan.calendar_map())
        expected_now = sp.expected_until(until)
        fallback = float(led.total / expected_now) if expected_now > 0 else None
        rr, _ = run_rate_of(sp, led.daily, until.date(), fallback)
        return sp.planned_spend(since, until), rr, p.budget - led.total

    # ---- reconciliation ---------------------------------------------------------------------
    async def reconciliation(self, plan_id: UUID, days: int = 10) -> dict:
        plan = await self._plan(plan_id)
        now = self.clock.now()
        rows: list[ReconciliationRow] = []
        for p in plan.placements:
            led = await self.ledger.for_placement(p)
            versions = await self.spend.daily_versions(p.external_id)
            for d in sorted(set(led.provisional) | set(versions)):
                if d >= now.date() or d < now.date() - timedelta(days=days):
                    continue
                rows.append(reconcile_day(p.external_id, d, led.provisional.get(d, Decimal("0")), versions.get(d, []), now))
        names = {p.external_id: p.name for p in plan.placements}
        refunds = sum((r.delta for r in rows if r.delta is not None), Decimal("0"))
        return {
            "now": now,
            "summary": {
                "days": len({r.day for r in rows}),
                "provisional_total": money(sum((r.provisional_spend for r in rows), Decimal("0"))),
                "ledger_total": money(sum((r.ledger_spend for r in rows), Decimal("0"))),
                "restated_delta": money(refunds),
                "unsettled_rows": sum(1 for r in rows if r.status.value != "final"),
                "late_revisions": sum(1 for r in rows if r.late_revision),
            },
            "rows": [{**r.__dict__, "status": r.status.value, "name": names.get(r.external_id, r.external_id)}
                     for r in sorted(rows, key=lambda r: (r.day, r.external_id), reverse=True)],
        }

    # ---- funnel & allocation ----------------------------------------------------------------
    async def _window_spend(self, led: PlacementLedger, since: datetime) -> Decimal:
        total = Decimal("0")
        for hour, s in led.hourly.items():
            if hour >= since:
                total += Decimal(str(s))
        return total

    async def funnel(self, plan_id: UUID, window_days: int = 7) -> dict:
        plan = await self._plan(plan_id)
        now = self.clock.now()
        since = now - timedelta(days=window_days)
        # Leads need time to be qualified: judge leads at least 2 hours old.
        mature_until = now - timedelta(hours=2)
        placement_rows: list[FunnelRow] = []
        creative_rows: dict[str, list[FunnelRow]] = {}
        stats: list[PlacementStats] = []
        totals = FunnelRow("total", "All placements", "all", spend=Decimal("0"))
        for p in plan.placements:
            led = await self.ledger.for_placement(p)
            spend = await self._window_spend(led, since)
            leads = [lead for lead in await self.leads.list_for([p.external_id], since) if lead.created_at <= mature_until]
            row = FunnelRow(p.external_id, p.name, p.channel.value, spend=spend)
            by_creative: dict[str, FunnelRow] = {}
            for lead in leads:
                row.add(lead)
                totals.add(lead)
                by_creative.setdefault(lead.creative_id, FunnelRow(lead.creative_id, lead.creative_id, p.channel.value)).add(lead)
            totals.spend += spend
            placement_rows.append(row)
            advice = {a.creative_id: a for a in creative_advice(
                [(c.key, c.passed, c.qualified) for c in by_creative.values()], seed=p.external_id)} if by_creative else {}
            creative_rows[p.external_id] = []
            for c in by_creative.values():
                d = c.as_dict()
                a = advice.get(c.key)
                d.update({"p_best_in_placement": a.p_best_in_placement if a else None, "advice": a.advice if a else "learning"})
                creative_rows[p.external_id].append(d)
            remaining_days = max((p.flight_end - now).total_seconds() / 86400, 0)
            profile = await self.profile_for(p, plan, led)
            fc = forecast(p, profile, plan.calendar_map(), now, led.total, led.daily)
            stats.append(PlacementStats(str(p.id), p.name, p.channel.value, spend, row.qualified,
                                        p.budget - led.total, max(int(round(remaining_days)), 1 if remaining_days > 0 else 0),
                                        can_absorb=fc.run_rate >= 0.9))
        plan_rec = recommend(stats, seed=f"{plan.id}:{now:%Y%m%d%H}")
        return {
            "now": now,
            "window_days": window_days,
            "total": totals.as_dict(),
            "placements": [r.as_dict() for r in placement_rows],
            "creatives": creative_rows,
            "allocation": self._allocation_json(plan_rec),
        }

    @staticmethod
    def _allocation_json(plan: AllocationPlan) -> dict:
        return {"actionable": plan.actionable, "note": plan.note, "rows": [r.__dict__ for r in plan.rows]}

    async def recent_leads(self, limit: int = 30) -> list[Lead]:
        return await self.leads.recent(limit)
