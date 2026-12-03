"""Spend circuit breaker: stop a placement that suddenly burns money far faster than normal.

Evaluated on every intraday fact (event time, not processing time). The "normal" spend for
the window comes from the seasonal plan (so 8 pm isn't compared with 4 am) and is scaled by
the placement's recent run rate (a campaign that always runs 30% hot isn't an incident).
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal

from .forecast import money


@dataclass(frozen=True)
class BreakerConfig:
    window_minutes: int = 15
    trip_multiple: Decimal = Decimal("5")       # window spend >= 5 x normal
    min_window_spend: Decimal = Decimal("15")   # ignore noise on tiny spends
    max_lateness_minutes: int = 30              # older facts are history, not an emergency
    detection_horizon_minutes: int = 240        # how long a human would take to notice (savings estimate)


@dataclass(frozen=True)
class BreakerDecision:
    trip: bool
    window_spend: Decimal
    normal_window_spend: Decimal
    observed_multiple: Decimal
    estimated_savings: Decimal
    reason: str


def is_too_late(period_end: datetime, now: datetime, cfg: BreakerConfig) -> bool:
    return period_end < now - timedelta(minutes=cfg.max_lateness_minutes)


def evaluate(
    window_spend: Decimal,
    planned_window_spend: Decimal,
    run_rate: float,
    remaining_budget: Decimal,
    cfg: BreakerConfig,
) -> BreakerDecision:
    normal = planned_window_spend * Decimal(str(max(run_rate, 1.0)))
    multiple = (window_spend / normal) if normal > 0 else Decimal("0")
    trip = window_spend >= cfg.min_window_spend and normal > 0 and multiple >= cfg.trip_multiple
    savings = Decimal("0")
    if trip:
        excess_per_minute = (window_spend - normal) / Decimal(cfg.window_minutes)
        savings = min(excess_per_minute * cfg.detection_horizon_minutes, max(remaining_budget, Decimal("0")))
    if trip:
        reason = f"spend {multiple:.1f}x normal in {cfg.window_minutes} min"
    elif window_spend < cfg.min_window_spend:
        reason = "below minimum window spend"
    else:
        reason = f"{multiple:.1f}x normal"
    return BreakerDecision(
        trip=trip,
        window_spend=money(window_spend),
        normal_window_spend=money(normal),
        observed_multiple=multiple.quantize(Decimal("0.1")) if normal > 0 else Decimal("0"),
        estimated_savings=money(savings),
        reason=reason,
    )
