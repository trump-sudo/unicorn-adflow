"""Platform sandbox behaviour and the native payload round trips for each platform."""
from datetime import datetime, timedelta
from decimal import Decimal

import pytest

from app.adapters.kafka_bus import decode, encode, handle_raw
from app.domain.clock import FixedClock
from app.domain.leads import CrmStatus, LeadStatusChange
from app.domain.models import Channel, DomainError
from app.sandbox import formats
from app.sandbox.engine import PlatformSandbox

NOW = datetime(2026, 12, 3, 14, 0)


@pytest.fixture
def sb():
    return PlatformSandbox(FixedClock(NOW))


def test_history_is_deterministic(sb):
    other = PlatformSandbox(FixedClock(NOW))
    a = sb.spend_between("gads-brand-01", sb.flight_start, NOW)
    assert a == other.spend_between("gads-brand-01", sb.flight_start, NOW) and a > 0


def test_pause_stops_future_spend_only(sb):
    before = sb.spend_between("meta-prosp-03", sb.flight_start, NOW)
    sb.pause("meta-prosp-03")
    sb.clock.advance(hours=2)
    assert sb.spend_between("meta-prosp-03", NOW, sb.clock.now()) == 0
    assert sb.spend_between("meta-prosp-03", sb.flight_start, NOW) == before
    sb.enable("meta-prosp-03")
    sb.clock.advance(hours=1)
    assert sb.spend_between("meta-prosp-03", sb.clock.now() - timedelta(hours=1), sb.clock.now()) > 0


def test_attack_multiplies_spend_and_floods_junk(sb):
    sb.clock.advance(hours=1)
    normal = sb.spend_between("tiktok-spark-05", NOW, sb.clock.now())
    sb.start_attack("tiktok-spark-05", 8, 60)
    t0 = sb.clock.now()
    sb.clock.advance(hours=1)
    attacked = sb.spend_between("tiktok-spark-05", t0, sb.clock.now())
    assert attacked > normal * 4


def test_budget_change_changes_delivery(sb):
    sb.set_budget("gads-pmax-02", Decimal("40000"))
    state = {c["external_id"]: c for c in sb.state()}
    assert state["gads-pmax-02"]["daily_budget"] > 800


def test_daily_reports_are_revised(sb):
    sb.clock.advance(days=5)
    versions = sb.daily_versions(Channel.GOOGLE_ADS, sb.flight_start, sb.clock.now())
    assert {v.version for v in versions} >= {1, 2}
    by_day = {}
    for v in versions:
        by_day.setdefault((v.external_id, v.day), []).append(v)
    revised = [sorted(vs, key=lambda v: v.version) for vs in by_day.values() if len(vs) > 1]
    assert revised and all(vs[1].spend <= vs[0].spend for vs in revised if vs[1].reason == "invalid_clicks")


@pytest.mark.parametrize("channel", list(Channel))
def test_intraday_round_trip(sb, channel):
    rows = sb.intraday(channel, NOW - timedelta(hours=1), NOW)
    facts = formats.parse_intraday(channel, formats.render_intraday(channel, rows))
    assert len(facts) == len(rows) > 0
    total_sim = sum(b.spend for _, b in rows)
    assert float(sum(f.spend for f in facts)) == pytest.approx(total_sim, abs=0.01 * len(rows))
    assert all(f.channel is channel and f.period_start.minute % 5 == 0 for f in facts)


@pytest.mark.parametrize("channel", list(Channel))
def test_daily_round_trip(sb, channel):
    versions = sb.daily_versions(channel, sb.flight_start, NOW)
    reports = formats.parse_daily(channel, formats.render_daily(channel, versions))
    assert [r.version for r in reports] == [v.version for v in versions]


def test_crm_round_trip(sb):
    created, changes = sb.crm_changes(NOW - timedelta(days=1), NOW)
    leads, statuses = formats.parse_crm(formats.render_crm(created, changes))
    assert len(leads) == len(created) > 0 and len(statuses) == len(changes) > 0


def test_tiktok_error_code_is_an_error():
    with pytest.raises(DomainError):
        formats.parse_intraday(Channel.TIKTOK, {"code": 40100, "message": "access token expired"})


def test_kafka_codec_round_trip(sb):
    created, changes = sb.crm_changes(NOW - timedelta(hours=6), NOW)
    fact = formats.parse_intraday(Channel.META, formats.render_intraday(Channel.META, sb.intraday(Channel.META, NOW - timedelta(minutes=10), NOW)))[0]
    report = formats.parse_daily(Channel.META, formats.render_daily(Channel.META, sb.daily_versions(Channel.META, sb.flight_start, NOW)))[0]
    lead = formats.parse_crm(formats.render_crm(created[:1], []))[0][0]
    status = LeadStatusChange("x", CrmStatus.WON, 2, NOW, Decimal("12.50"))
    for message in (fact, report, lead, status):
        topic, key, value = encode(message)
        assert decode(value) == message and key


async def test_malformed_kafka_record_goes_to_dead_letter():
    class Never:
        async def handle(self, m):
            raise AssertionError("must not be called")

    assert await handle_raw(b"{not json", Never()) == "malformed"
    assert await handle_raw(b'{"type": "intraday"}', Never()) == "malformed"
