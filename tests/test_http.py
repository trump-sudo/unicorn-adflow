"""HTTP integration: the AdFlow API on a real SQL database, and the HTTP gateway against the sandbox API."""
from datetime import timedelta

import httpx
import pytest

from app.adapters.gateway import HttpGateway
from app.api.main import create_app
from app.config import Settings
from app.container import build_container
from app.domain.clock import FixedClock
from app.domain.models import Channel, DomainError
from app.sandbox.engine import PlatformSandbox
from app.sandbox.http import create_sandbox_app

from .conftest import NOW


@pytest.fixture
async def api(tmp_path):
    clock = FixedClock(NOW)
    settings = Settings(database_url=f"sqlite+aiosqlite:///{tmp_path}/t.db", event_bus="memory", pull_interval_seconds=0)
    container = build_container(settings, clock=clock)
    app = create_app(settings, container)
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
            c.clock, c.container = clock, container
            yield c


async def test_end_to_end_over_http(api):
    assert (await api.post("/api/sync")).json()["counts"]["intraday"] > 15000
    plan = (await api.get("/api/plans")).json()[0]
    pid = plan["id"]

    pacing = (await api.get(f"/api/plans/{pid}/pacing")).json()
    assert len(pacing["placements"]) == 6 and pacing["placements"][0]["curve"]

    funnel = (await api.get(f"/api/plans/{pid}/funnel")).json()
    assert funnel["total"]["qualified"] > 100 and funnel["allocation"]["actionable"]

    recon = (await api.get(f"/api/plans/{pid}/reconciliation")).json()
    assert recon["rows"] and "restated_delta" in recon["summary"]

    assert (await api.post("/api/sandbox/attack", json={"external_id": "tiktok-spark-05"})).status_code == 200
    for _ in range(4):
        api.clock.advance(minutes=5)
        await api.post("/api/sync")
    incidents = (await api.get("/api/incidents")).json()
    assert incidents and incidents[0]["external_id"] == "tiktok-spark-05" and incidents[0]["status"] == "open"
    state = {c["external_id"]: c for c in (await api.get("/api/sandbox/state")).json()["campaigns"]}
    assert state["tiktok-spark-05"]["paused"]
    assert (await api.post(f"/api/incidents/{incidents[0]['id']}/resolve", json={"note": "ok"})).json()["status"] == "resolved"

    res = (await api.post(f"/api/plans/{pid}/rebalance")).json()
    assert res["applied"] and res["changes"]
    leads = (await api.get("/api/leads/recent?limit=5")).json()
    assert len(leads) == 5 and "passed_screening" in leads[0]


async def test_validation_and_errors(api):
    assert (await api.post("/api/plans", json={"name": "", "client": "x"})).status_code == 422
    pid = (await api.post("/api/plans", json={"name": "Q1", "client": "ACME"})).json()["id"]
    bad = {"channel": "meta", "name": "x", "budget": "10", "start_date": "2026-12-10", "end_date": "2026-12-01", "external_id": "z"}
    assert (await api.post(f"/api/plans/{pid}/placements", json=bad)).status_code == 422
    dup = {**bad, "end_date": "2026-12-20", "external_id": "gads-brand-01"}
    assert (await api.post(f"/api/plans/{pid}/placements", json=dup)).status_code == 422
    assert (await api.get("/api/plans/00000000-0000-0000-0000-000000000000/pacing")).status_code == 404
    cal = await api.put(f"/api/plans/{pid}/calendar", json={"day": "2026-12-24", "multiplier": 0.5, "label": "Eve"})
    assert cal.json()["calendar"][0]["multiplier"] == 0.5
    assert (await api.get("/")).status_code == 200


# ---------------------------------------------------------------------------------------- HTTP gateway <-> sandbox API

@pytest.fixture
async def gateway():
    sb = PlatformSandbox(FixedClock(NOW))
    app = create_sandbox_app(sb)
    client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://sandbox")
    gw = HttpGateway("http://sandbox", "sandbox-token", client=client)
    gw.sandbox = sb
    yield gw
    await client.aclose()


@pytest.mark.parametrize("channel", list(Channel))
async def test_http_gateway_reads_each_platform(gateway, channel):
    facts = await gateway.fetch_intraday(channel, NOW - timedelta(hours=1), NOW)
    reports = await gateway.fetch_daily(channel, gateway.sandbox.flight_start, NOW)
    assert facts and reports and all(f.channel is channel for f in facts)


@pytest.mark.parametrize("channel,ext", [(Channel.GOOGLE_ADS, "gads-brand-01"), (Channel.META, "meta-prosp-03"),
                                         (Channel.TIKTOK, "tiktok-spark-05")])
async def test_http_gateway_controls_campaigns(gateway, channel, ext):
    await gateway.pause(channel, ext)
    assert gateway.sandbox.is_paused(ext)
    await gateway.enable(channel, ext)
    assert not gateway.sandbox.is_paused(ext)
    from decimal import Decimal

    await gateway.set_budget(channel, ext, Decimal("20000"))
    assert gateway.sandbox._lifetime_budget[ext] == Decimal("20000")


async def test_http_gateway_crm_and_auth(gateway):
    leads, statuses = await gateway.fetch_crm(NOW - timedelta(hours=3), NOW)
    assert leads and statuses
    gateway.token = "wrong"
    with pytest.raises(DomainError):
        await gateway.fetch_intraday(Channel.META, NOW - timedelta(hours=1), NOW)
