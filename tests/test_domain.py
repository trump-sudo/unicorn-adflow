"""Pure domain rules: forecast, breaker, reconciliation, lead screening, allocation."""
from datetime import date, datetime, timedelta
from decimal import Decimal
from uuid import uuid4

import pytest

from app.domain.allocation import MAX_STEP, PlacementStats, creative_advice, recommend
from app.domain.breaker import BreakerConfig, evaluate, is_too_late
from app.domain.forecast import PacingStatus, SpendPlan, forecast, money
from app.domain.leads import (
    CrmStatus,
    FunnelRow,
    JunkReason,
    Lead,
    LeadStatusChange,
    ScreeningContext,
    apply_status,
    screen,
)
from app.domain.models import CalendarDay, Channel, DailyReport, DomainError, Placement, RevisionReason
from app.domain.profile import PRIOR, DeliveryProfile, learn_profile
from app.domain.reconciliation import DayStatus, reconcile_day, should_replace

FLAT = DeliveryProfile(tuple([1.0] * 24), tuple([1.0] * 7))


def placement(budget="3000", start=date(2026, 12, 1), end=date(2026, 12, 30), **kw) -> Placement:
    return Placement(plan_id=uuid4(), channel=Channel.META, name="P", budget=Decimal(budget),
                     start_date=start, end_date=end, external_id="ext-1", **kw)


# ---------------------------------------------------------------------------------------- forecast

def test_flat_profile_plan_equals_straight_line():
    p = placement()
    plan = SpendPlan(p, FLAT, {})
    assert money(plan.expected_until(datetime(2026, 12, 11))) == Decimal("1000.00")  # 10 of 30 days


def test_seasonal_plan_expects_little_at_night():
    plan = SpendPlan(placement(), PRIOR, {})
    night = plan.planned_spend(datetime(2026, 12, 5, 3), datetime(2026, 12, 5, 4))
    evening = plan.planned_spend(datetime(2026, 12, 5, 20), datetime(2026, 12, 5, 21))
    assert evening > night * 10


def test_calendar_day_gets_more_budget():
    plan = SpendPlan(placement(), FLAT, {date(2026, 12, 10): 2.0})
    d10 = plan.planned_spend(datetime(2026, 12, 10), datetime(2026, 12, 11))
    d11 = plan.planned_spend(datetime(2026, 12, 11), datetime(2026, 12, 12))
    assert float(d10) == pytest.approx(float(d11) * 2, rel=1e-9)


def test_forecast_statuses_and_depletion():
    p = placement()
    now = datetime(2026, 12, 11)
    daily = {date(2026, 12, d): Decimal("150") for d in range(1, 11)}  # 1.5x plan every day
    f = forecast(p, FLAT, {}, now, Decimal("1500"), daily)
    assert f.status is PacingStatus.OVER
    assert f.run_rate == pytest.approx(1.5)
    # 1500 left at 150/day -> 10 more days
    assert f.depletion_at.date() == date(2026, 12, 21)
    assert f.depletion_earliest <= f.depletion_at <= f.depletion_latest
    assert f.curve[0].actual_cum == Decimal("150.00") and f.curve[-1].projected_cum is not None


def test_underpacing_never_runs_out():
    f = forecast(placement(), FLAT, {}, datetime(2026, 12, 11), Decimal("500"),
                 {date(2026, 12, d): Decimal("50") for d in range(1, 11)})
    assert f.status is PacingStatus.UNDER and f.depletion_at is None
    assert f.projected_spend < Decimal("3000")


def test_rebase_keeps_spend_and_replans_rest():
    p = placement(rebased_at=datetime(2026, 12, 11), spend_at_rebase=Decimal("1500"))
    plan = SpendPlan(p, FLAT, {})
    assert money(plan.expected_until(datetime(2026, 12, 11))) == Decimal("1500.00")
    assert money(plan.expected_until(datetime(2026, 12, 31))) == Decimal("3000.00")


def test_overspent_overrides_everything():
    f = forecast(placement(), FLAT, {}, datetime(2027, 1, 5), Decimal("3100"), {})
    assert f.status is PacingStatus.OVERSPENT


def test_profile_learning_is_robust_to_one_attack_day():
    hourly = {}
    for d in range(1, 8):
        for h in range(24):
            hourly[datetime(2026, 12, d, h)] = 10.0 * PRIOR.hourly[h]
    hourly[datetime(2026, 12, 4, 3)] = 500.0  # bot spike at 3 am on one day
    learned = learn_profile(hourly)
    assert learned.days_learned == 7
    assert learned.hourly[3] == pytest.approx(PRIOR.hourly[3], rel=0.05)


def test_validation():
    with pytest.raises(DomainError):
        placement(budget="0")
    with pytest.raises(DomainError):
        CalendarDay(date(2026, 12, 1), 11)


# ---------------------------------------------------------------------------------------- breaker

def test_breaker_trips_at_multiple_and_caps_savings():
    cfg = BreakerConfig()
    d = evaluate(Decimal("60"), Decimal("10"), 1.0, Decimal("100000"), cfg)
    assert d.trip and d.observed_multiple == Decimal("6.0")
    # excess 50 per 15 min -> 3.33/min * 240 min
    assert d.estimated_savings == Decimal("800.00")
    capped = evaluate(Decimal("60"), Decimal("10"), 1.0, Decimal("120"), cfg)
    assert capped.estimated_savings == Decimal("120.00")


def test_breaker_respects_run_rate_and_minimum():
    cfg = BreakerConfig()
    assert not evaluate(Decimal("60"), Decimal("10"), 1.4, Decimal("1000"), cfg).trip  # 60 / 14 < 5
    assert not evaluate(Decimal("10"), Decimal("1"), 1.0, Decimal("1000"), cfg).trip   # below min spend


def test_late_facts_are_history():
    now = datetime(2026, 12, 3, 12)
    assert is_too_late(now - timedelta(hours=1), now, BreakerConfig())
    assert not is_too_late(now - timedelta(minutes=10), now, BreakerConfig())


# ---------------------------------------------------------------------------------------- reconciliation

def report(version, spend, day=date(2026, 12, 1), hours_after=3):
    return DailyReport("ext-1", Channel.META, day, version, Decimal(spend),
                       datetime.combine(day + timedelta(days=1), datetime.min.time()) + timedelta(hours=hours_after),
                       reason=RevisionReason.INVALID_CLICKS if version > 1 else RevisionReason.INITIAL)


def test_newer_version_wins_out_of_order():
    assert should_replace(None, report(1, "100"))
    assert should_replace(report(1, "100"), report(2, "95"))
    assert not should_replace(report(2, "95"), report(1, "100"))


def test_reconcile_day_status_and_late_revision():
    now = datetime(2026, 12, 3, 12)
    row = reconcile_day("ext-1", date(2026, 12, 1), Decimal("100"), [report(1, "99"), report(2, "94", hours_after=30)], now)
    assert row.ledger_spend == Decimal("94.00") and row.delta == Decimal("-6.00") and row.versions == 2
    assert row.status is DayStatus.SETTLED and not row.late_revision
    later = datetime(2026, 12, 8)
    row = reconcile_day("ext-1", date(2026, 12, 1), Decimal("100"), [report(1, "99"), report(3, "97", hours_after=90)], later)
    assert row.status is DayStatus.FINAL and row.late_revision
    assert reconcile_day("ext-1", date(2026, 12, 2), Decimal("50"), [], now).status is DayStatus.PROVISIONAL


# ---------------------------------------------------------------------------------------- leads

def lead(**kw) -> Lead:
    base = dict(lead_id="l1", external_id="ext-1", creative_id="c1", channel=Channel.META,
                created_at=datetime(2026, 12, 1, 10), phone="+49 151 2345678", email="anna@gmail.com",
                ip="85.1.2.3", form_seconds=20.0)
    base.update(kw)
    return Lead(**base)


@pytest.mark.parametrize("kw,ctx,reason", [
    ({"phone": "12345"}, ScreeningContext(), JunkReason.INVALID_PHONE),
    ({"phone": "+49 000 0000000"}, ScreeningContext(), JunkReason.INVALID_PHONE),
    ({"form_seconds": 1.2}, ScreeningContext(), JunkReason.BOT_SPEED),
    ({"email": "x@mailinator.com"}, ScreeningContext(), JunkReason.DISPOSABLE_EMAIL),
    ({}, ScreeningContext(duplicate_phone=True), JunkReason.DUPLICATE_PHONE),
    ({}, ScreeningContext(leads_from_ip_recently=5), JunkReason.IP_BURST),
])
def test_screening_rules(kw, ctx, reason):
    assert reason in screen(lead(**kw), ctx)


def test_clean_lead_passes():
    assert screen(lead(), ScreeningContext()) == ()


def test_status_changes_are_versioned_and_monotonic():
    l0 = lead()
    l1 = apply_status(l0, LeadStatusChange("l1", CrmStatus.QUALIFIED, 1, datetime(2026, 12, 1, 11)))
    l2 = apply_status(l1, LeadStatusChange("l1", CrmStatus.WON, 2, datetime(2026, 12, 4), Decimal("500")))
    assert l2.crm_status is CrmStatus.WON and l2.value == Decimal("500")
    assert apply_status(l2, LeadStatusChange("l1", CrmStatus.QUALIFIED, 1, datetime(2026, 12, 1, 11))) is None
    assert apply_status(l2, LeadStatusChange("l1", CrmStatus.NEW, 3, datetime(2026, 12, 5))) is None


def test_funnel_row_counts_quality_not_volume():
    row = FunnelRow("p", "P", "meta", spend=Decimal("100"))
    row.add(lead(crm_status=CrmStatus.WON, value=Decimal("300")))
    row.add(lead(lead_id="l2", crm_status=CrmStatus.DISQUALIFIED))
    row.add(lead(lead_id="l3", junk_reasons=(JunkReason.BOT_SPEED,), crm_status=CrmStatus.QUALIFIED))
    d = row.as_dict()
    assert (d["leads"], d["passed"], d["qualified"], d["won"]) == (3, 2, 1, 1)
    assert d["cost_per_qualified"] == "100.00" and d["roas"] == 3.0
    assert d["filtered_but_qualified"] == 1 and d["junk_by_reason"] == {"bot_speed": 1}


# ---------------------------------------------------------------------------------------- allocation

def stats(name, spend, qualified, remaining, can_absorb=True):
    return PlacementStats(name, name, "meta", Decimal(spend), qualified, Decimal(remaining), 10, can_absorb)


def test_money_moves_from_worst_to_best_and_total_is_preserved():
    plan = recommend([stats("good", "1000", 100, "5000"), stats("ok", "1000", 40, "5000"), stats("bad", "1000", 5, "5000")])
    rows = {r.name: r for r in plan.rows}
    assert plan.actionable
    assert rows["good"].change_pct > 0 and rows["bad"].change_pct < 0
    assert sum(r.recommended_remaining for r in plan.rows) == Decimal("15000.00")
    assert all(abs(r.change_pct) <= MAX_STEP * 100 + 0.01 for r in plan.rows)


def test_underdelivering_placement_gets_no_increase():
    plan = recommend([stats("good", "1000", 100, "5000", can_absorb=False), stats("bad", "1000", 5, "5000")])
    assert all(r.change_pct == 0 for r in plan.rows)


def test_learning_mode_changes_nothing():
    plan = recommend([stats("a", "100", 3, "5000"), stats("b", "100", 1, "5000")])
    assert not plan.actionable and all(r.change_pct == 0 for r in plan.rows)


def test_creative_advice():
    advice = {a.creative_id: a.advice for a in creative_advice([("ugc", 400, 80), ("giveaway", 500, 10), ("new", 5, 1)])}
    assert advice == {"ugc": "boost", "giveaway": "pause", "new": "learning"}
