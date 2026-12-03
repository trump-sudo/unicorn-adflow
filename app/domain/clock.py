"""Time source. Everything that needs "now" asks a Clock, so tests and the demo can control time."""
from __future__ import annotations

import time
from datetime import datetime, timedelta
from typing import Protocol


class Clock(Protocol):
    def now(self) -> datetime: ...


class SystemClock:
    def now(self) -> datetime:
        return datetime.now().replace(microsecond=0)


class FixedClock:
    """Manually moved clock (tests, in-browser demo)."""

    def __init__(self, start: datetime) -> None:
        self._now = start

    def now(self) -> datetime:
        return self._now

    def set(self, value: datetime) -> None:
        self._now = value

    def advance(self, **delta: float) -> datetime:
        self._now += timedelta(**delta)
        return self._now


class ScaledClock:
    """Accelerated simulation time shared by all services: sim = anchor_sim + (real - anchor_real) * scale."""

    def __init__(self, anchor_real: float, anchor_sim: datetime, scale: float) -> None:
        self.anchor_real = anchor_real
        self.anchor_sim = anchor_sim
        self.scale = scale

    def now(self) -> datetime:
        elapsed = (time.time() - self.anchor_real) * self.scale
        return (self.anchor_sim + timedelta(seconds=elapsed)).replace(microsecond=0)
