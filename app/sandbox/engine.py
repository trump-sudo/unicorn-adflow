"""Ad platform + CRM sandbox: a deterministic simulation of how campaigns deliver.

It stands in for Google Ads / Meta / TikTok and the client's CRM, which can't be called
without real accounts. It's a behavioural model, not a stub:

* delivery follows an hour-of-week profile, promo days and per-campaign speed, with noise
* pausing, enabling and budget changes through the API change future delivery
* a bot attack multiplies spend and floods the funnel with junk leads
* every completed day gets a daily report that is revised later (refunds for invalid
  clicks, attribution updates); now and then a revision lands after the 72 h window
* leads carry realistic attributes; sales qualifies or rejects them with a delay, some buy days later

Everything is a pure function of (seed, campaign, day) plus the pause/attack/budget history,
so a period reported once is always reported the same way.
"""
from __future__ import annotations

import math
import random
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from decimal import Decimal

from app.domain.clock import Clock
from app.domain.models import BUCKET_MINUTES, Channel
from app.domain.profile import PRIOR, DeliveryProfile

from .scenario import CAMPAIGNS, FLIGHT_DAYS, CampaignTruth, calendar, flight

BUCKET = timedelta(minutes=BUCKET_MINUTES)
BUCKETS_PER_DAY = 24 * 60 // BUCKET_MINUTES
DAY = timedelta(days=1)


@dataclass(frozen=True)
class SimLeadEvent:
    status: str            # qualified | disqualified | won
    at: datetime
    version: int
    value: float = 0.0


@dataclass(frozen=True)
class SimLead:
    lead_id: str
    external_id: str
    channel: Channel
    creative_id: str
    created_at: datetime
    phone: str
    email: str
    ip: str
    form_seconds: float
    events: tuple[SimLeadEvent, ...]


@dataclass
class SimBucket:
    start: datetime
    spend: float
    impressions: int
    clicks: int
    attack_spend: float = 0.0
    leads: list[SimLead] = field(default_factory=list)


@dataclass(frozen=True)
class SimDailyVersion:
    external_id: str
    channel: Channel
    day: date
    version: int
    spend: float
    impressions: int
    clicks: int
    reported_at: datetime
    reason: str


def _poisson(rng: random.Random, lam: float) -> int:
    if lam <= 0:
        return 0
    if lam > 30:
        return max(0, int(rng.gauss(lam, math.sqrt(lam)) + 0.5))
    limit, k, p = math.exp(-lam), 0, 1.0
    while True:
        p *= rng.random()
        if p <= limit:
            return k
        k += 1


_FIRST = ["anna", "lukas", "mia", "jonas", "emma", "noah", "lea", "felix", "sofia", "ben", "nina", "paul"]
_DOMAINS = ["gmail.com", "outlook.com", "web.de", "gmx.de", "yahoo.com", "icloud.com"]
_DISPOSABLE = ["mailinator.com", "yopmail.com", "tempmail.dev", "10minutemail.com"]


class PlatformSandbox:
    def __init__(self, clock: Clock, today: date | None = None, campaigns: tuple[CampaignTruth, ...] = CAMPAIGNS,
                 profile: DeliveryProfile = PRIOR, seed: str = "adflow-sandbox-v2") -> None:
        self.clock = clock
        self.today = today or clock.now().date()
        self.start_date, self.end_date = flight(self.today)
        self.flight_start = datetime.combine(self.start_date, time.min)
        self.flight_end = datetime.combine(self.end_date + DAY, time.min)
        self.calendar = {c.day: c.multiplier for c in calendar(self.today)}
        self.campaigns = {c.external_id: c for c in campaigns}
        self.profile = profile
        self.seed = seed
        initial_daily = {c.external_id: float(c.budget) / FLIGHT_DAYS for c in campaigns}
        self._initial_daily = initial_daily
        self._budget_segments: dict[str, list[tuple[datetime, float]]] = {
            ext: [(self.flight_start, daily)] for ext, daily in initial_daily.items()
        }
        self._lifetime_budget: dict[str, Decimal] = {c.external_id: c.budget for c in campaigns}
        self._pauses: dict[str, list[list[datetime | None]]] = {ext: [] for ext in self.campaigns}
        self._attacks: dict[str, list[tuple[datetime, datetime, float]]] = {ext: [] for ext in self.campaigns}
        self._day_cache: dict[tuple[str, date], list[SimBucket]] = {}

    # ---- control plane (what the platform APIs let an advertiser do) -------------------------
    def campaign(self, external_id: str) -> CampaignTruth:
        try:
            return self.campaigns[external_id]
        except KeyError:
            raise KeyError(f"unknown campaign {external_id}") from None

    def is_paused(self, external_id: str, at: datetime | None = None) -> bool:
        at = at or self.clock.now()
        return any(s <= at and (e is None or at < e) for s, e in self._pauses[external_id])

    def pause(self, external_id: str) -> bool:
        self.campaign(external_id)
        if self.is_paused(external_id):
            return False
        self._pauses[external_id].append([self.clock.now(), None])
        return True

    def enable(self, external_id: str) -> bool:
        self.campaign(external_id)
        if not self.is_paused(external_id):
            return False
        self._pauses[external_id][-1][1] = self.clock.now()
        return True

    def set_budget(self, external_id: str, lifetime_budget: Decimal) -> float:
        """Change the lifetime budget; delivery from now on spreads the rest over the remaining days."""
        self.campaign(external_id)
        now = self.clock.now()
        spent = self.spend_between(external_id, self.flight_start, now)
        remaining_days = max((self.flight_end - now).total_seconds() / 86400, 1 / 24)
        daily = max(float(lifetime_budget) - spent, 0.0) / remaining_days
        self._budget_segments[external_id].append((now, daily))
        self._lifetime_budget[external_id] = lifetime_budget
        return daily

    def start_attack(self, external_id: str, multiplier: float = 8.0, minutes: int = 60) -> datetime:
        """Inject invalid (bot) traffic: spend x multiplier for the next `minutes`."""
        self.campaign(external_id)
        now = self.clock.now()
        end = now + timedelta(minutes=minutes)
        self._attacks[external_id].append((now, end, multiplier))
        return end

    def state(self) -> list[dict]:
        now = self.clock.now()
        out = []
        for ext, c in self.campaigns.items():
            attack = next(((s, e, m) for s, e, m in self._attacks[ext] if s <= now < e), None)
            out.append({
                "external_id": ext,
                "channel": c.channel.value,
                "name": c.name,
                "paused": self.is_paused(ext, now),
                "lifetime_budget": str(self._lifetime_budget[ext]),
                "daily_budget": round(self._daily_budget(ext, now), 2),
                "attack_until": attack[1].isoformat() if attack else None,
            })
        return out

    # ---- delivery model -----------------------------------------------------------------------
    def _daily_budget(self, ext: str, at: datetime) -> float:
        daily = self._budget_segments[ext][0][1]
        for since, value in self._budget_segments[ext]:
            if since <= at:
                daily = value
        return daily

    def _attack_multiplier(self, ext: str, at: datetime) -> float:
        mult = 1.0
        for s, e, m in self._attacks[ext]:
            if s <= at < e:
                mult = max(mult, m)
        return mult

    def _simulate_day(self, ext: str, day: date, until: datetime | None) -> list[SimBucket]:
        """Buckets of `day` that ended by `until` (whole day if None). Completed days are cached."""
        day_start = datetime.combine(day, time.min)
        complete = until is None or until >= day_start + DAY
        if complete and (ext, day) in self._day_cache:
            return self._day_cache[(ext, day)]
        c = self.campaigns[ext]
        rng = random.Random(f"{self.seed}|{ext}|{day.isoformat()}")
        cal = self.calendar.get(day, 1.0)
        buckets: list[SimBucket] = []
        phone_pool = [f"+49 15{rng.randrange(10)} {rng.randrange(10**7, 10**8)}" for _ in range(12)]
        for i in range(BUCKETS_PER_DAY):
            start = day_start + BUCKET * i
            if not complete and start + BUCKET > until:
                break
            # randomness is always drawn in the same order, so history is stable
            noise = rng.uniform(0.82, 1.18)
            lead_rng = random.Random(rng.random())
            if start < self.flight_start or start >= self.flight_end or self.is_paused(ext, start):
                buckets.append(SimBucket(start, 0.0, 0, 0))
                continue
            daily = self._daily_budget(ext, start)
            hourly = daily / 24 * self.profile.weight(start) * cal * c.speed
            base = hourly / (60 / BUCKET_MINUTES) * noise
            mult = self._attack_multiplier(ext, start)
            attack = base * (mult - 1)
            spend = base + attack
            # diminishing returns: scaling a campaign up pushes it into pricier auctions
            saturation = max(daily / self._initial_daily[ext], 1.0) ** 0.6
            imp_base = base / (c.cpm * saturation) * 1000
            imp_attack = attack / (c.cpm * 0.6) * 1000
            clicks_base = imp_base * c.ctr
            clicks_attack = imp_attack * c.ctr * 3
            bucket = SimBucket(start, spend, int(imp_base + imp_attack), int(clicks_base + clicks_attack), attack)
            bucket.leads = self._leads(c, start, clicks_base, clicks_attack, lead_rng, phone_pool)
            buckets.append(bucket)
        if complete:
            self._day_cache[(ext, day)] = buckets
        return buckets

    def _leads(self, c: CampaignTruth, start: datetime, clicks: float, bot_clicks: float,
               rng: random.Random, phone_pool: list[str]) -> list[SimLead]:
        leads: list[SimLead] = []
        n = 0
        for cr in c.creatives:
            genuine_n = _poisson(rng, clicks * cr.traffic_share * cr.cvr)
            bot_n = _poisson(rng, bot_clicks * cr.traffic_share * cr.cvr * 0.6)
            for k in range(genuine_n + bot_n):
                is_bot = k >= genuine_n or rng.random() < cr.junk_share
                created = start + timedelta(seconds=rng.uniform(0, BUCKET_MINUTES * 60))
                lead_id = f"{c.external_id}-{start:%Y%m%d%H%M}-{n}"
                n += 1
                leads.append(self._make_lead(c, cr, lead_id, created.replace(microsecond=0), is_bot, rng, phone_pool))
        return leads

    def _make_lead(self, c, cr, lead_id, created, is_bot, rng, phone_pool) -> SimLead:
        name = rng.choice(_FIRST)
        phone = f"+49 1{rng.randrange(50, 80)} {rng.randrange(10**6, 10**7)}{rng.randrange(10)}"
        email = f"{name}.{rng.randrange(100, 9999)}@{rng.choice(_DOMAINS)}"
        ip = f"{rng.randrange(80, 200)}.{rng.randrange(256)}.{rng.randrange(256)}.{rng.randrange(1, 255)}"
        form_seconds = round(rng.lognormvariate(math.log(22), 0.5), 1)
        if is_bot:
            pattern = rng.choices(
                ["speed", "disposable", "invalid_phone", "duplicate", "ip_burst", "stealth"],
                weights=[25, 15, 12, 13, 15, 20],
            )[0]
            if pattern == "speed":
                form_seconds = round(rng.uniform(0.6, 2.8), 1)
            elif pattern == "disposable":
                email = f"{name}{rng.randrange(10, 99)}@{rng.choice(_DISPOSABLE)}"
            elif pattern == "invalid_phone":
                phone = rng.choice(["+49 000 0000000", "12345", "+1 555 1111111"])
            elif pattern == "duplicate":
                phone = rng.choice(phone_pool[:3])
            elif pattern == "ip_burst":
                ip = f"203.0.113.{rng.randrange(1, 3)}"
        events: list[SimLeadEvent] = []
        decided = created + timedelta(minutes=rng.uniform(5, 120))
        if is_bot:
            events.append(SimLeadEvent("disqualified", decided.replace(microsecond=0), 1))
        elif rng.random() < cr.qual_rate:
            events.append(SimLeadEvent("qualified", decided.replace(microsecond=0), 1))
            if rng.random() < cr.win_rate:
                won = decided + timedelta(days=rng.uniform(1, 8))
                events.append(SimLeadEvent("won", won.replace(microsecond=0), 2, round(cr.deal_value * rng.uniform(0.6, 1.6), 2)))
        else:
            events.append(SimLeadEvent("disqualified", decided.replace(microsecond=0), 1))
        return SimLead(lead_id, c.external_id, c.channel, cr.creative_id, created, phone, email, ip, form_seconds, tuple(events))

    def _buckets(self, ext: str, since: datetime, until: datetime) -> list[SimBucket]:
        until = min(until, self.clock.now(), self.flight_end)
        since = max(since, self.flight_start)
        out: list[SimBucket] = []
        d = since.date()
        while datetime.combine(d, time.min) < until:
            for b in self._simulate_day(ext, d, until):
                if since <= b.start and b.start + BUCKET <= until:
                    out.append(b)
            d += DAY
        return out

    def spend_between(self, ext: str, since: datetime, until: datetime) -> float:
        return sum(b.spend for b in self._buckets(ext, since, until))

    # ---- reporting plane (what AdFlow pulls) ------------------------------------------------
    def intraday(self, channel: Channel, since: datetime, until: datetime) -> list[tuple[CampaignTruth, SimBucket]]:
        rows = []
        for c in self.campaigns.values():
            if c.channel is channel:
                rows.extend((c, b) for b in self._buckets(c.external_id, since, until))
        return rows

    def daily_versions(self, channel: Channel, updated_since: datetime, until: datetime) -> list[SimDailyVersion]:
        until = min(until, self.clock.now())
        out: list[SimDailyVersion] = []
        for c in self.campaigns.values():
            if c.channel is not channel:
                continue
            d = self.start_date
            while d <= self.end_date and datetime.combine(d + DAY, time.min) + timedelta(hours=2) <= until + timedelta(hours=1):
                for v in self._versions_for_day(c, d):
                    if updated_since < v.reported_at <= until:
                        out.append(v)
                d += DAY
        return out

    def _versions_for_day(self, c: CampaignTruth, d: date) -> list[SimDailyVersion]:
        day_end = datetime.combine(d + DAY, time.min)
        if day_end > self.clock.now():
            return []
        buckets = self._simulate_day(c.external_id, d, None)
        spend = sum(b.spend for b in buckets)
        imp = sum(b.impressions for b in buckets)
        clk = sum(b.clicks for b in buckets)
        attack = sum(b.attack_spend for b in buckets)
        rng = random.Random(f"{self.seed}|report|{c.external_id}|{d.isoformat()}")
        versions = []
        v1 = spend * (1 - rng.uniform(0.004, 0.025))
        t1 = day_end + timedelta(hours=2, minutes=rng.uniform(0, 60))
        versions.append(SimDailyVersion(c.external_id, c.channel, d, 1, round(v1, 4), imp, clk, t1.replace(microsecond=0), "initial"))
        if attack > 0 or rng.random() < 0.45:
            refund = v1 * rng.uniform(0.01, 0.06) + attack * rng.uniform(0.6, 0.85)
            reason = "invalid_clicks" if attack > 0 or rng.random() < 0.7 else "attribution_update"
            t2 = day_end + timedelta(hours=rng.uniform(18, 60))
            v2 = max(v1 - refund, 0)
            versions.append(SimDailyVersion(c.external_id, c.channel, d, 2, round(v2, 4), imp, clk, t2.replace(microsecond=0), reason))
            if rng.random() < 0.10:
                t3 = day_end + timedelta(hours=rng.uniform(76, 110))
                v3 = v2 * (1 + rng.uniform(-0.02, 0.01))
                versions.append(SimDailyVersion(c.external_id, c.channel, d, 3, round(v3, 4), imp, clk, t3.replace(microsecond=0), "billing_adjustment"))
        return versions

    def crm_changes(self, updated_since: datetime, until: datetime) -> tuple[list[SimLead], list[tuple[SimLead, SimLeadEvent]]]:
        """Leads created and status changes that happened in (updated_since, until]."""
        until = min(until, self.clock.now())
        created: list[SimLead] = []
        changes: list[tuple[SimLead, SimLeadEvent]] = []
        lookback = updated_since - timedelta(days=9)
        for c in self.campaigns.values():
            for b in self._buckets(c.external_id, lookback, until):
                for lead in b.leads:
                    if updated_since < lead.created_at <= until:
                        created.append(lead)
                    for ev in lead.events:
                        if updated_since < ev.at <= until and lead.created_at <= until:
                            changes.append((lead, ev))
        created.sort(key=lambda lead: lead.created_at)
        changes.sort(key=lambda x: x[1].at)
        return created, changes
