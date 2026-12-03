"""Core domain entities. Pure Python, no framework imports."""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from enum import Enum
from uuid import UUID, uuid4

BUCKET_MINUTES = 5  # granularity of intraday spend facts


class Channel(str, Enum):
    GOOGLE_ADS = "google_ads"
    META = "meta"
    TIKTOK = "tiktok"


class DomainError(ValueError):
    """Raised when a business rule is violated."""


@dataclass
class Placement:
    plan_id: UUID
    channel: Channel
    name: str
    budget: Decimal
    start_date: date
    end_date: date
    external_id: str
    id: UUID = field(default_factory=uuid4)
    # set when the budget is changed mid-flight: spend so far is kept, the rest is re-planned
    rebased_at: datetime | None = None
    spend_at_rebase: Decimal = Decimal("0")

    def __post_init__(self) -> None:
        if self.budget <= 0:
            raise DomainError("budget must be positive")
        if self.end_date < self.start_date:
            raise DomainError("end_date must not be before start_date")

    @property
    def flight_start(self) -> datetime:
        return datetime.combine(self.start_date, time.min)

    @property
    def flight_end(self) -> datetime:
        """Exclusive end of the flight (midnight after end_date)."""
        return datetime.combine(self.end_date + timedelta(days=1), time.min)

    def is_live(self, at: datetime) -> bool:
        return self.flight_start <= at < self.flight_end


@dataclass(frozen=True)
class CalendarDay:
    """A known demand shift (Black Friday, holidays): delivery is expected to be `multiplier` x normal."""

    day: date
    multiplier: float
    label: str = ""

    def __post_init__(self) -> None:
        if not 0 <= self.multiplier <= 10:
            raise DomainError("calendar multiplier must be between 0 and 10")


@dataclass
class MediaPlan:
    name: str
    client: str
    currency: str = "EUR"
    id: UUID = field(default_factory=uuid4)
    placements: list[Placement] = field(default_factory=list)
    calendar: list[CalendarDay] = field(default_factory=list)

    @property
    def total_budget(self) -> Decimal:
        return sum((p.budget for p in self.placements), Decimal("0"))

    def calendar_map(self) -> dict[date, float]:
        return {c.day: c.multiplier for c in self.calendar}


@dataclass(frozen=True)
class IntradayFact:
    """Provisional spend for one 5-minute bucket, as reported by the platform in near real time."""

    external_id: str
    channel: Channel
    period_start: datetime
    spend: Decimal
    impressions: int = 0
    clicks: int = 0
    minutes: int = BUCKET_MINUTES

    def __post_init__(self) -> None:
        if self.spend < 0 or self.impressions < 0 or self.clicks < 0:
            raise DomainError("spend and counters must not be negative")

    @property
    def key(self) -> str:
        return f"{self.channel.value}:{self.external_id}:{self.period_start.isoformat()}"

    @property
    def period_end(self) -> datetime:
        return self.period_start + timedelta(minutes=self.minutes)


class RevisionReason(str, Enum):
    INITIAL = "initial"
    INVALID_CLICKS = "invalid_clicks"
    ATTRIBUTION_UPDATE = "attribution_update"
    BILLING_ADJUSTMENT = "billing_adjustment"


@dataclass(frozen=True)
class DailyReport:
    """Authoritative spend for one day. Platforms revise it; a higher version replaces a lower one."""

    external_id: str
    channel: Channel
    day: date
    version: int
    spend: Decimal
    reported_at: datetime
    impressions: int = 0
    clicks: int = 0
    reason: RevisionReason = RevisionReason.INITIAL

    def __post_init__(self) -> None:
        if self.version < 1:
            raise DomainError("version starts at 1")
        if self.spend < 0:
            raise DomainError("spend must not be negative")

    @property
    def key(self) -> str:
        return f"{self.channel.value}:{self.external_id}:{self.day.isoformat()}"


class IncidentStatus(str, Enum):
    OPEN = "open"
    RESOLVED = "resolved"


@dataclass
class Incident:
    """A tripped spend circuit breaker: the placement was paused on the platform."""

    placement_id: UUID
    external_id: str
    channel: Channel
    opened_at: datetime
    window_spend: Decimal
    normal_window_spend: Decimal
    observed_multiple: Decimal
    estimated_savings: Decimal
    platform_paused: bool
    status: IncidentStatus = IncidentStatus.OPEN
    resolved_at: datetime | None = None
    note: str = ""
    id: UUID = field(default_factory=uuid4)
