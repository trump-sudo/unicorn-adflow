"""The demo scenario: one media plan, six campaigns on three platforms.

Public fields (names, budgets, ids, calendar) are what an agency knows and loads into AdFlow.
The `hidden` block is ground truth only the sandbox platforms know: how each campaign really
delivers and what quality of leads each creative brings. AdFlow has to discover it from data.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, timedelta
from decimal import Decimal

from app.domain.models import CalendarDay, Channel

DAYS_ELAPSED = 11      # flight started 11 days before the scenario's "today"
FLIGHT_DAYS = 30


@dataclass(frozen=True)
class CreativeTruth:
    creative_id: str
    name: str
    traffic_share: float   # share of the campaign's clicks
    cvr: float             # click -> lead
    junk_share: float      # share of leads that are junk (bots, fake data)
    qual_rate: float       # share of genuine leads that sales qualifies
    win_rate: float        # share of qualified leads that buy
    deal_value: float      # average order value, EUR


@dataclass(frozen=True)
class CampaignTruth:
    external_id: str
    channel: Channel
    name: str
    budget: Decimal
    speed: float           # delivery vs plan (1.25 = spends 25% faster than planned)
    cpm: float
    ctr: float
    creatives: tuple[CreativeTruth, ...] = field(default_factory=tuple)


CAMPAIGNS: tuple[CampaignTruth, ...] = (
    CampaignTruth("gads-brand-01", Channel.GOOGLE_ADS, "Search - Brand", Decimal("18000"), 1.15, 32.0, 0.065, (
        CreativeTruth("rsa-winter", "RSA: Winter offer", 0.6, 0.085, 0.04, 0.55, 0.30, 640),
        CreativeTruth("rsa-shipping", "RSA: Free shipping", 0.4, 0.075, 0.05, 0.48, 0.28, 610),
    )),
    CampaignTruth("gads-pmax-02", Channel.GOOGLE_ADS, "Performance Max - Jackets", Decimal("24000"), 1.0, 9.0, 0.012, (
        CreativeTruth("pmax-catalog", "Catalog feed", 0.7, 0.032, 0.14, 0.34, 0.22, 520),
        CreativeTruth("pmax-video", "Auto video", 0.3, 0.025, 0.20, 0.26, 0.18, 480),
    )),
    CampaignTruth("meta-prosp-03", Channel.META, "Prospecting - Lookalike 3%", Decimal("15000"), 1.0, 7.5, 0.011, (
        CreativeTruth("meta-carousel", "Carousel: bestsellers", 0.5, 0.050, 0.18, 0.27, 0.20, 450),
        CreativeTruth("meta-reel-quiz", "Reel: style quiz", 0.5, 0.065, 0.30, 0.18, 0.16, 430),
    )),
    CampaignTruth("meta-retarg-04", Channel.META, "Retargeting - Cart Abandoners", Decimal("6000"), 0.7, 12.0, 0.021, (
        CreativeTruth("meta-dpa", "Dynamic product ads", 1.0, 0.090, 0.05, 0.52, 0.36, 560),
    )),
    CampaignTruth("tiktok-spark-05", Channel.TIKTOK, "Spark Ads - Creators", Decimal("12000"), 1.25, 5.0, 0.015, (
        CreativeTruth("tt-ugc-unboxing", "UGC: unboxing", 0.45, 0.070, 0.25, 0.22, 0.16, 380),
        CreativeTruth("tt-giveaway", "Giveaway hook", 0.55, 0.120, 0.70, 0.05, 0.10, 300),
    )),
    CampaignTruth("tiktok-topview-06", Channel.TIKTOK, "TopView - Launch Day", Decimal("9000"), 1.0, 11.0, 0.009, (
        CreativeTruth("tt-topview-hero", "Hero video", 1.0, 0.030, 0.28, 0.16, 0.14, 420),
    )),
)


def flight(today: date) -> tuple[date, date]:
    start = today - timedelta(days=DAYS_ELAPSED)
    return start, start + timedelta(days=FLIGHT_DAYS - 1)


def calendar(today: date) -> list[CalendarDay]:
    start, _ = flight(today)
    return [
        CalendarDay(start + timedelta(days=5), 1.8, "Flash sale"),
        CalendarDay(start + timedelta(days=8), 1.5, "Cyber deals day"),
        CalendarDay(start + timedelta(days=22), 1.35, "Last-order days"),
        CalendarDay(start + timedelta(days=23), 1.35, "Last-order days"),
        CalendarDay(start + timedelta(days=24), 1.2, "Last-order days"),
    ]


PLAN_NAME = "Winter Sale 2026"
PLAN_CLIENT = "Nordic Outdoor Co."
