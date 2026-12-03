"""Restatements: provisional intraday spend vs the platform's versioned daily reports.

Platforms keep revising a day's spend for up to ~3 days (invalid-click refunds, attribution
updates). The ledger uses the latest daily report version when there is one and the
provisional intraday sum otherwise. A day becomes final once the restatement window closes;
a revision after that is flagged, because by then invoices may already be issued.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal
from enum import Enum

from .forecast import money
from .models import DailyReport

RESTATEMENT_WINDOW = timedelta(hours=72)


class DayStatus(str, Enum):
    PROVISIONAL = "provisional"   # only intraday data so far
    SETTLED = "settled"           # daily report received, may still be revised
    FINAL = "final"               # restatement window closed


@dataclass(frozen=True)
class ReconciliationRow:
    external_id: str
    day: date
    provisional_spend: Decimal
    reported_spend: Decimal | None
    ledger_spend: Decimal
    delta: Decimal | None
    delta_pct: float | None
    versions: int
    last_reason: str | None
    status: DayStatus
    late_revision: bool


def should_replace(current: DailyReport | None, incoming: DailyReport) -> bool:
    """Out-of-order safe upsert rule: only a strictly newer version replaces the stored one."""
    return current is None or incoming.version > current.version


def day_status(day: date, has_report: bool, now: datetime) -> DayStatus:
    day_end = datetime.combine(day + timedelta(days=1), datetime.min.time())
    if not has_report:
        return DayStatus.PROVISIONAL
    return DayStatus.FINAL if now >= day_end + RESTATEMENT_WINDOW else DayStatus.SETTLED


def is_late_revision(report: DailyReport) -> bool:
    day_end = datetime.combine(report.day + timedelta(days=1), datetime.min.time())
    return report.version > 1 and report.reported_at > day_end + RESTATEMENT_WINDOW


def reconcile_day(
    external_id: str,
    day: date,
    provisional: Decimal,
    versions: list[DailyReport],
    now: datetime,
) -> ReconciliationRow:
    versions = sorted(versions, key=lambda r: r.version)
    latest = versions[-1] if versions else None
    reported = latest.spend if latest else None
    delta = (reported - provisional) if reported is not None else None
    delta_pct = float(delta / provisional * 100) if delta is not None and provisional > 0 else None
    return ReconciliationRow(
        external_id=external_id,
        day=day,
        provisional_spend=money(provisional),
        reported_spend=money(reported) if reported is not None else None,
        ledger_spend=money(reported if reported is not None else provisional),
        delta=money(delta) if delta is not None else None,
        delta_pct=round(delta_pct, 2) if delta_pct is not None else None,
        versions=len(versions),
        last_reason=latest.reason.value if latest else None,
        status=day_status(day, latest is not None, now),
        late_revision=any(is_late_revision(v) for v in versions),
    )


def ledger_spend(provisional_by_day: dict[date, Decimal], reported_by_day: dict[date, Decimal]) -> dict[date, Decimal]:
    """Per-day spend the business should trust: report if present, else provisional."""
    days = set(provisional_by_day) | set(reported_by_day)
    return {d: reported_by_day.get(d, provisional_by_day.get(d, Decimal("0"))) for d in days}
