"""Load the scenario's media plan into AdFlow (only what an agency would know: names, budgets, ids, calendar)."""
from __future__ import annotations

from app.application.ports import PlanRepository
from app.application.services import PlanService
from app.domain.clock import Clock
from app.sandbox import scenario


async def seed_plan(plans: PlanRepository, clock: Clock) -> bool:
    if await plans.list_plans():
        return False
    today = clock.now().date()
    start, end = scenario.flight(today)
    svc = PlanService(plans)
    plan = await svc.create_plan(scenario.PLAN_NAME, scenario.PLAN_CLIENT, "EUR")
    for c in scenario.CAMPAIGNS:
        await svc.add_placement(plan.id, c.channel, c.name, c.budget, start, end, c.external_id)
    for day in scenario.calendar(today):
        await svc.set_calendar_day(plan.id, day)
    return True
