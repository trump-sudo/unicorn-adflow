"""Lead quality: junk screening on intake and the full-funnel view (lead -> qualified -> customer).

Cheap leads are often junk. Budget decisions must be made on leads that passed screening and
were qualified by sales (CRM), not on raw lead counts.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field, replace
from datetime import datetime
from decimal import Decimal
from enum import Enum

from .forecast import money
from .models import Channel, DomainError

DISPOSABLE_DOMAINS = frozenset({
    "mailinator.com", "10minutemail.com", "guerrillamail.com", "tempmail.dev", "yopmail.com",
    "trashmail.com", "sharklasers.com", "getnada.com",
})
MIN_FORM_SECONDS = 4.0
IP_BURST_LIMIT = 5          # leads from one IP within IP_BURST_MINUTES
IP_BURST_MINUTES = 10
DUPLICATE_DAYS = 30


class CrmStatus(str, Enum):
    NEW = "new"
    QUALIFIED = "qualified"
    DISQUALIFIED = "disqualified"
    WON = "won"


_STATUS_ORDER = {CrmStatus.NEW: 0, CrmStatus.QUALIFIED: 1, CrmStatus.DISQUALIFIED: 1, CrmStatus.WON: 2}


class JunkReason(str, Enum):
    INVALID_PHONE = "invalid_phone"
    BOT_SPEED = "bot_speed"
    DISPOSABLE_EMAIL = "disposable_email"
    DUPLICATE_PHONE = "duplicate_phone"
    IP_BURST = "ip_burst"


@dataclass(frozen=True)
class Lead:
    lead_id: str
    external_id: str          # placement (campaign) the lead came from
    creative_id: str
    channel: Channel
    created_at: datetime
    phone: str
    email: str
    ip: str
    form_seconds: float
    junk_reasons: tuple[JunkReason, ...] = ()
    crm_status: CrmStatus = CrmStatus.NEW
    status_version: int = 0
    value: Decimal = Decimal("0")
    updated_at: datetime | None = None

    @property
    def passed_screening(self) -> bool:
        return not self.junk_reasons

    @property
    def is_qualified(self) -> bool:
        return self.crm_status in (CrmStatus.QUALIFIED, CrmStatus.WON)


@dataclass(frozen=True)
class LeadStatusChange:
    """CRM feedback: sales (or the AI caller) qualified, disqualified or closed a lead."""

    lead_id: str
    status: CrmStatus
    version: int
    at: datetime
    value: Decimal = Decimal("0")

    def __post_init__(self) -> None:
        if self.version < 1:
            raise DomainError("status version starts at 1")
        if self.value < 0:
            raise DomainError("deal value must not be negative")


def normalize_phone(phone: str) -> str:
    return re.sub(r"\D", "", phone)


@dataclass(frozen=True)
class ScreeningContext:
    duplicate_phone: bool = False
    leads_from_ip_recently: int = 0


def screen(lead: Lead, ctx: ScreeningContext) -> tuple[JunkReason, ...]:
    reasons: list[JunkReason] = []
    digits = normalize_phone(lead.phone)
    if not 10 <= len(digits) <= 15 or len(set(digits[-7:])) <= 2:
        reasons.append(JunkReason.INVALID_PHONE)
    if lead.form_seconds < MIN_FORM_SECONDS:
        reasons.append(JunkReason.BOT_SPEED)
    domain = lead.email.rsplit("@", 1)[-1].lower() if "@" in lead.email else ""
    if not domain or domain in DISPOSABLE_DOMAINS:
        reasons.append(JunkReason.DISPOSABLE_EMAIL)
    if ctx.duplicate_phone:
        reasons.append(JunkReason.DUPLICATE_PHONE)
    if ctx.leads_from_ip_recently >= IP_BURST_LIMIT:
        reasons.append(JunkReason.IP_BURST)
    return tuple(reasons)


def apply_status(lead: Lead, change: LeadStatusChange) -> Lead | None:
    """Return the updated lead, or None if the change is stale/duplicate (out-of-order safe)."""
    if change.version <= lead.status_version:
        return None
    if _STATUS_ORDER[change.status] < _STATUS_ORDER[lead.crm_status]:
        return None
    return replace(
        lead,
        crm_status=change.status,
        status_version=change.version,
        value=change.value if change.status is CrmStatus.WON else lead.value,
        updated_at=change.at,
    )


@dataclass
class FunnelRow:
    key: str
    label: str
    channel: str
    leads: int = 0
    passed: int = 0
    qualified: int = 0
    won: int = 0
    revenue: Decimal = Decimal("0")
    filtered_but_qualified: int = 0   # screening false positives: we threw away a good lead
    spend: Decimal | None = None
    junk_by_reason: dict[str, int] = field(default_factory=dict)

    def add(self, lead: Lead) -> None:
        self.leads += 1
        if lead.passed_screening:
            self.passed += 1
            if lead.is_qualified:
                self.qualified += 1
            if lead.crm_status is CrmStatus.WON:
                self.won += 1
                self.revenue += lead.value
        else:
            for r in lead.junk_reasons:
                self.junk_by_reason[r.value] = self.junk_by_reason.get(r.value, 0) + 1
            if lead.is_qualified:
                self.filtered_but_qualified += 1

    def as_dict(self) -> dict:
        def rate(a: int, b: int) -> float | None:
            return round(a / b * 100, 1) if b else None

        def cost(n: int) -> str | None:
            return str(money(self.spend / n)) if self.spend is not None and n else None

        return {
            "key": self.key,
            "label": self.label,
            "channel": self.channel,
            "leads": self.leads,
            "passed": self.passed,
            "qualified": self.qualified,
            "won": self.won,
            "pass_rate": rate(self.passed, self.leads),
            "qualification_rate": rate(self.qualified, self.passed),
            "win_rate": rate(self.won, self.qualified),
            "revenue": str(money(self.revenue)),
            "spend": str(money(self.spend)) if self.spend is not None else None,
            "cost_per_lead": cost(self.leads),
            "cost_per_qualified": cost(self.qualified),
            "cost_per_customer": cost(self.won),
            "roas": round(float(self.revenue / self.spend), 2) if self.spend else None,
            "filtered_but_qualified": self.filtered_but_qualified,
            "junk_by_reason": self.junk_by_reason,
        }
