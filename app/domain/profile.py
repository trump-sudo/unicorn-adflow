"""Delivery profile: how spend is naturally distributed over the hours of a week.

Ad delivery is not flat: little happens at 4 am, evenings peak, weekends differ. A flat
(linear) plan raises false "underpacing" alarms every morning and misses real problems.
The profile is learned from the placement's own history and blended with a prior while
history is short (shrinkage), using medians so one anomalous day (a bot attack) doesn't
bend the curve.
"""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime
from statistics import median

# Typical shape of paid social/search delivery, relative units (normalized below).
_PRIOR_HOURLY = [
    0.25, 0.15, 0.10, 0.08, 0.08, 0.12, 0.30, 0.60, 0.90, 1.10, 1.20, 1.25,
    1.30, 1.25, 1.20, 1.20, 1.25, 1.35, 1.50, 1.65, 1.70, 1.55, 1.10, 0.60,
]
_PRIOR_WEEKDAY = [0.95, 0.95, 0.97, 1.00, 1.03, 1.08, 1.02]  # Mon..Sun

HOURLY_PRIOR_STRENGTH = 3.0   # behaves like 3 days of history
WEEKDAY_PRIOR_STRENGTH = 2.0  # behaves like 2 observations of each weekday


def _normalized(values: list[float]) -> list[float]:
    mean = sum(values) / len(values)
    return [v / mean for v in values] if mean > 0 else [1.0] * len(values)


@dataclass(frozen=True)
class DeliveryProfile:
    hourly: tuple[float, ...]   # 24 values, mean 1
    weekday: tuple[float, ...]  # 7 values (Mon..Sun), mean 1
    days_learned: int = 0

    def weight(self, at: datetime) -> float:
        """Relative delivery intensity of the hour containing `at`."""
        return self.hourly[at.hour] * self.weekday[at.weekday()]

    def as_dict(self) -> dict:
        return {
            "hourly": [round(h, 3) for h in self.hourly],
            "weekday": [round(w, 3) for w in self.weekday],
            "days_learned": self.days_learned,
        }


PRIOR = DeliveryProfile(tuple(_normalized(_PRIOR_HOURLY)), tuple(_normalized(_PRIOR_WEEKDAY)))


def learn_profile(
    hourly_spend: dict[datetime, float],
    calendar: dict[date, float] | None = None,
    prior: DeliveryProfile = PRIOR,
) -> DeliveryProfile:
    """Learn a profile from {hour_start: spend}. Only complete days (24 hours with data) count."""
    calendar = calendar or {}
    by_day: dict[date, dict[int, float]] = defaultdict(dict)
    for hour_start, spend in hourly_spend.items():
        by_day[hour_start.date()][hour_start.hour] = float(spend)

    complete = {d: hours for d, hours in by_day.items() if len(hours) == 24 and sum(hours.values()) > 0}
    if not complete:
        return prior

    # Hour shape: median share of each hour across days.
    shares: list[list[float]] = [[] for _ in range(24)]
    totals: dict[date, float] = {}
    for d, hours in complete.items():
        total = sum(hours.values())
        totals[d] = total / calendar.get(d, 1.0) if calendar.get(d, 1.0) > 0 else total
        mean = total / 24
        for h in range(24):
            shares[h].append(hours[h] / mean)
    n = len(complete)
    learned_hourly = [median(s) for s in shares]
    hourly = [
        (n * learned + HOURLY_PRIOR_STRENGTH * p) / (n + HOURLY_PRIOR_STRENGTH)
        for learned, p in zip(learned_hourly, prior.hourly)
    ]

    # Weekday factor: calendar-adjusted daily total relative to the typical day.
    typical = median(totals.values())
    per_weekday: dict[int, list[float]] = defaultdict(list)
    for d, total in totals.items():
        per_weekday[d.weekday()].append(total / typical if typical > 0 else 1.0)
    weekday = []
    for wd in range(7):
        obs = per_weekday.get(wd, [])
        if obs:
            k = len(obs)
            weekday.append((k * median(obs) + WEEKDAY_PRIOR_STRENGTH * prior.weekday[wd]) / (k + WEEKDAY_PRIOR_STRENGTH))
        else:
            weekday.append(prior.weekday[wd])

    return DeliveryProfile(tuple(_normalized(hourly)), tuple(_normalized(weekday)), days_learned=n)
