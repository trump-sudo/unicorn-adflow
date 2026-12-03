"""Seasonal pacing and budget-depletion forecast.

The plan distributes a placement's budget over its flight proportionally to the delivery
profile x calendar multipliers. "Expected spend by now" is the budget share of the hours
already passed. The run rate (actual / planned, last 3 complete days) projects the rest of
the flight; its spread over the last 7 days gives the uncertainty band of the depletion date.

When the budget is changed mid-flight (rebalance), the plan is rebased: spend so far is kept
and the new remaining budget is spread over the remaining weight.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal
from enum import Enum
from statistics import mean, pstdev

from .models import Placement
from .profile import DeliveryProfile

UNDER_THRESHOLD = 0.90
OVER_THRESHOLD = 1.10
DEFAULT_SIGMA = 0.15  # run-rate uncertainty before we have a week of history
HOUR = timedelta(hours=1)
CENT = Decimal("0.01")


class PacingStatus(str, Enum):
    NOT_STARTED = "not_started"
    UNDER = "under"
    ON_TRACK = "on_track"
    OVER = "over"
    OVERSPENT = "overspent"
    COMPLETED = "completed"


def money(value: Decimal | float) -> Decimal:
    return Decimal(str(value)).quantize(CENT, rounding=ROUND_HALF_UP)


class SpendPlan:
    """Planned cumulative spend of a placement, hour by hour."""

    def __init__(self, placement: Placement, profile: DeliveryProfile, calendar: dict[date, float]) -> None:
        self.placement = placement
        self.start = placement.flight_start
        self.end = placement.flight_end
        self._cum: list[float] = [0.0]
        t = self.start
        while t < self.end:
            self._cum.append(self._cum[-1] + profile.weight(t) * calendar.get(t.date(), 1.0))
            t += HOUR
        self.total = self._cum[-1] or 1.0
        rebase = placement.rebased_at
        if rebase and self.start < rebase < self.end:
            self.rebase_at: datetime | None = rebase
            self.rebase_spend = placement.spend_at_rebase
            self.w_rebase = self.weight_until(rebase)
        else:
            self.rebase_at, self.rebase_spend, self.w_rebase = None, Decimal("0"), 0.0
        remaining_w = self.total - self.w_rebase
        self.rate = (placement.budget - self.rebase_spend) / Decimal(str(remaining_w or 1.0))  # money per weight

    def weight_until(self, at: datetime) -> float:
        if at <= self.start:
            return 0.0
        if at >= self.end:
            return self.total
        hours = (at - self.start).total_seconds() / 3600
        whole = int(hours)
        frac = hours - whole
        return self._cum[whole] + (self._cum[whole + 1] - self._cum[whole]) * frac

    def expected_until(self, at: datetime) -> Decimal:
        w = self.weight_until(at)
        if self.rebase_at is None:
            return self.placement.budget * Decimal(str(w / self.total))
        if at <= self.rebase_at:
            return self.rebase_spend * Decimal(str(w / self.w_rebase)) if self.w_rebase else Decimal("0")
        return self.rebase_spend + self.rate * Decimal(str(w - self.w_rebase))

    def planned_spend(self, a: datetime, b: datetime) -> Decimal:
        return self.expected_until(b) - self.expected_until(a)

    def time_at_weight(self, weight: float) -> datetime | None:
        if weight > self.total:
            return None
        lo, hi = 0, len(self._cum) - 1
        while lo < hi:
            mid = (lo + hi) // 2
            if self._cum[mid] >= weight:
                hi = mid
            else:
                lo = mid + 1
        if lo == 0:
            return self.start
        prev, cur = self._cum[lo - 1], self._cum[lo]
        frac = (weight - prev) / (cur - prev) if cur > prev else 0.0
        return (self.start + HOUR * (lo - 1) + timedelta(hours=frac)).replace(microsecond=0)


@dataclass(frozen=True)
class CurvePoint:
    day: date
    planned_cum: Decimal
    actual_cum: Decimal | None
    projected_cum: Decimal | None
    projected_low: Decimal | None
    projected_high: Decimal | None


@dataclass(frozen=True)
class Forecast:
    placement_id: str
    name: str
    channel: str
    budget: Decimal
    actual_spend: Decimal
    expected_spend: Decimal          # seasonal plan
    linear_expected_spend: Decimal   # naive straight line, for comparison
    pacing_ratio: float | None
    linear_pacing_ratio: float | None
    status: PacingStatus
    linear_status: PacingStatus
    run_rate: float
    run_rate_sigma: float
    projected_spend: Decimal
    depletion_at: datetime | None
    depletion_earliest: datetime | None
    depletion_latest: datetime | None
    linear_depletion_at: datetime | None
    days_learned: int
    curve: list[CurvePoint] = field(default_factory=list)


def classify(actual: Decimal, expected: Decimal, placement: Placement, now: datetime) -> tuple[PacingStatus, float | None]:
    ratio = float(actual / expected) if expected > 0 else None
    if actual > placement.budget:
        return PacingStatus.OVERSPENT, ratio
    if now < placement.flight_start:
        return PacingStatus.NOT_STARTED, ratio
    if now >= placement.flight_end:
        return PacingStatus.COMPLETED, ratio
    if ratio is None:
        return PacingStatus.ON_TRACK, None
    if ratio < UNDER_THRESHOLD:
        return PacingStatus.UNDER, ratio
    if ratio > OVER_THRESHOLD:
        return PacingStatus.OVER, ratio
    return PacingStatus.ON_TRACK, ratio


def run_rate_of(plan: SpendPlan, daily_actuals: dict[date, Decimal], today: date, fallback: float | None) -> tuple[float, float]:
    ratios: list[float] = []
    p = plan.placement
    for d in sorted(daily_actuals):
        if d >= today or d < p.start_date or d > p.end_date:
            continue
        day_start = datetime.combine(d, datetime.min.time())
        planned = plan.rate * Decimal(str(plan.weight_until(day_start + timedelta(days=1)) - plan.weight_until(day_start)))
        if planned > 0:
            ratios.append(float(daily_actuals[d] / planned))
    if ratios:
        rr = mean(ratios[-3:])
        sigma = pstdev(ratios[-7:]) if len(ratios) >= 2 else DEFAULT_SIGMA
    else:
        rr = fallback if fallback is not None else 1.0
        sigma = DEFAULT_SIGMA
    return rr, max(sigma, 0.02)


def forecast(
    placement: Placement,
    profile: DeliveryProfile,
    calendar: dict[date, float],
    now: datetime,
    actual_total: Decimal,
    daily_actuals: dict[date, Decimal],
) -> Forecast:
    plan = SpendPlan(placement, profile, calendar)
    budget = placement.budget
    w_now = plan.weight_until(now)
    expected = plan.expected_until(now)

    flight_seconds = (plan.end - plan.start).total_seconds()
    elapsed = min(max((now - plan.start).total_seconds(), 0), flight_seconds)
    linear_expected = budget * Decimal(str(elapsed / flight_seconds))

    status, ratio = classify(actual_total, expected, placement, now)
    linear_status, linear_ratio = classify(actual_total, linear_expected, placement, now)
    run_rate, sigma = run_rate_of(plan, daily_actuals, now.date(), ratio)

    def projected_until(at: datetime, rate: float) -> Decimal:
        return actual_total + plan.rate * Decimal(str(rate * max(plan.weight_until(at) - w_now, 0.0)))

    projected = projected_until(plan.end, run_rate)

    def depletion(rate: float) -> datetime | None:
        if actual_total >= budget:
            return now
        if rate <= 0 or now >= plan.end:
            return None
        needed = float((budget - actual_total) / plan.rate) / rate
        return plan.time_at_weight(w_now + needed)

    linear_depletion = None
    if actual_total >= budget:
        linear_depletion = now
    elif elapsed > 0 and actual_total > 0:
        t = plan.start + timedelta(seconds=float(budget) / (float(actual_total) / elapsed))
        linear_depletion = t.replace(microsecond=0) if t < plan.end else None

    curve: list[CurvePoint] = []
    actual_cum = Decimal("0")
    today = now.date()
    d = placement.start_date
    while d <= placement.end_date:
        day_end = datetime.combine(d + timedelta(days=1), datetime.min.time())
        planned_cum = money(plan.expected_until(day_end))
        if d < today:
            actual_cum += daily_actuals.get(d, Decimal("0"))
            curve.append(CurvePoint(d, planned_cum, money(actual_cum), None, None, None))
        else:
            curve.append(CurvePoint(
                d, planned_cum,
                money(actual_total) if d == today else None,
                money(projected_until(day_end, run_rate)),
                money(projected_until(day_end, max(run_rate - sigma, 0.0))),
                money(projected_until(day_end, run_rate + sigma)),
            ))
        d += timedelta(days=1)

    return Forecast(
        placement_id=str(placement.id),
        name=placement.name,
        channel=placement.channel.value,
        budget=money(budget),
        actual_spend=money(actual_total),
        expected_spend=money(expected),
        linear_expected_spend=money(linear_expected),
        pacing_ratio=round(ratio, 3) if ratio is not None else None,
        linear_pacing_ratio=round(linear_ratio, 3) if linear_ratio is not None else None,
        status=status,
        linear_status=linear_status,
        run_rate=round(run_rate, 3),
        run_rate_sigma=round(sigma, 3),
        projected_spend=money(projected),
        depletion_at=depletion(run_rate),
        depletion_earliest=depletion(run_rate + sigma),
        depletion_latest=depletion(max(run_rate - sigma, 0.0)),
        linear_depletion_at=linear_depletion,
        days_learned=profile.days_learned,
        curve=curve,
    )
