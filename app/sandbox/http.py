"""HTTP face of the sandbox: platform-shaped endpoints for Google Ads, Meta, TikTok and a CRM.

Run: uvicorn app.sandbox.http:app --port 9000
Time runs `ADFLOW_SIM_SCALE` times faster than real time; other services read /admin/clock
so the whole stack shares one simulated clock.
"""
from __future__ import annotations

import os
import time
from datetime import datetime
from decimal import Decimal

from fastapi import Body, FastAPI, Header, HTTPException, Query

from app.domain.clock import ScaledClock
from app.domain.models import Channel

from . import formats
from .engine import PlatformSandbox

TOKEN = os.environ.get("ADFLOW_PLATFORM_TOKEN", "sandbox-token")
SCALE = float(os.environ.get("ADFLOW_SIM_SCALE", "30"))


def _start_clock() -> ScaledClock:
    real = time.time()
    sim = datetime.now().replace(minute=0, second=0, microsecond=0)
    return ScaledClock(real, sim, SCALE)


def create_sandbox_app(sandbox: PlatformSandbox | None = None) -> FastAPI:
    clock = sandbox.clock if sandbox else _start_clock()
    sb = sandbox or PlatformSandbox(clock)
    app = FastAPI(title="AdFlow platform sandbox", description="Google Ads / Meta / TikTok / CRM simulation")
    app.state.sandbox = sb

    def need(token: str | None) -> None:
        if token != TOKEN:
            raise HTTPException(401, "invalid or missing token")

    def campaign_or_404(ext: str, channel: Channel) -> None:
        c = sb.campaigns.get(ext)
        if c is None or c.channel is not channel:
            raise HTTPException(404, f"campaign {ext} not found on {channel.value}")

    # ---- clock & admin ----------------------------------------------------------------------
    @app.get("/admin/clock")
    def get_clock():
        c = sb.clock
        return {"anchor_real": getattr(c, "anchor_real", time.time()), "anchor_sim": getattr(c, "anchor_sim", c.now()).isoformat(),
                "scale": getattr(c, "scale", 1.0), "now": c.now().isoformat()}

    @app.get("/admin/state")
    def state():
        return {"now": sb.clock.now().isoformat(), "campaigns": sb.state()}

    @app.post("/admin/attack")
    def attack(external_id: str = Body(...), multiplier: float = Body(8.0), minutes: int = Body(60)):
        if external_id not in sb.campaigns:
            raise HTTPException(404, "unknown campaign")
        until = sb.start_attack(external_id, multiplier, minutes)
        return {"external_id": external_id, "multiplier": multiplier, "until": until.isoformat()}

    # ---- Google Ads -------------------------------------------------------------------------
    @app.get("/google/v17/customers/{cid}/reports/intraday")
    def g_intraday(cid: str, since: datetime, until: datetime, developer_token: str | None = Header(None)):
        need(developer_token)
        return formats.render_intraday(Channel.GOOGLE_ADS, sb.intraday(Channel.GOOGLE_ADS, since, until))

    @app.get("/google/v17/customers/{cid}/reports/daily")
    def g_daily(cid: str, updated_since: datetime, until: datetime, developer_token: str | None = Header(None)):
        need(developer_token)
        return formats.render_daily(Channel.GOOGLE_ADS, sb.daily_versions(Channel.GOOGLE_ADS, updated_since, until))

    @app.post("/google/v17/customers/{cid}/campaigns:mutate")
    def g_mutate(cid: str, body: dict = Body(...), developer_token: str | None = Header(None)):
        need(developer_token)
        results = []
        for op in body.get("operations", []):
            u = op["update"]
            campaign_or_404(u["id"], Channel.GOOGLE_ADS)
            (sb.pause if u["status"] == "PAUSED" else sb.enable)(u["id"])
            results.append({"resourceName": f"customers/{cid}/campaigns/{u['id']}"})
        return {"results": results}

    @app.post("/google/v17/customers/{cid}/campaignBudgets:mutate")
    def g_budget(cid: str, body: dict = Body(...), developer_token: str | None = Header(None)):
        need(developer_token)
        for op in body.get("operations", []):
            u = op["update"]
            campaign_or_404(u["campaignId"], Channel.GOOGLE_ADS)
            sb.set_budget(u["campaignId"], Decimal(u["totalAmountMicros"]) / 1_000_000)
        return {"results": [{"ok": True}]}

    # ---- Meta -------------------------------------------------------------------------------
    @app.get("/meta/v19.0/act_{account}/insights/intraday")
    def m_intraday(account: str, since: datetime, until: datetime, access_token: str | None = Query(None)):
        need(access_token)
        return formats.render_intraday(Channel.META, sb.intraday(Channel.META, since, until))

    @app.get("/meta/v19.0/act_{account}/insights/daily")
    def m_daily(account: str, updated_since: datetime, until: datetime, access_token: str | None = Query(None)):
        need(access_token)
        return formats.render_daily(Channel.META, sb.daily_versions(Channel.META, updated_since, until))

    @app.post("/meta/v19.0/{campaign_id}")
    def m_update(campaign_id: str, body: dict = Body(...), access_token: str | None = Query(None)):
        need(access_token)
        campaign_or_404(campaign_id, Channel.META)
        if "status" in body:
            (sb.pause if body["status"] == "PAUSED" else sb.enable)(campaign_id)
        if "lifetime_budget" in body:
            sb.set_budget(campaign_id, Decimal(body["lifetime_budget"]) / 100)
        return {"success": True}

    # ---- TikTok -----------------------------------------------------------------------------
    @app.get("/tiktok/open_api/v1.3/report/intraday/get/")
    def t_intraday(since: datetime, until: datetime, access_token: str | None = Header(None, alias="Access-Token")):
        need(access_token)
        return formats.render_intraday(Channel.TIKTOK, sb.intraday(Channel.TIKTOK, since, until))

    @app.get("/tiktok/open_api/v1.3/report/daily/get/")
    def t_daily(updated_since: datetime, until: datetime, access_token: str | None = Header(None, alias="Access-Token")):
        need(access_token)
        return formats.render_daily(Channel.TIKTOK, sb.daily_versions(Channel.TIKTOK, updated_since, until))

    @app.post("/tiktok/open_api/v1.3/campaign/status/update/")
    def t_status(body: dict = Body(...), access_token: str | None = Header(None, alias="Access-Token")):
        need(access_token)
        for cid in body.get("campaign_ids", []):
            campaign_or_404(cid, Channel.TIKTOK)
            (sb.pause if body.get("operation_status") == "DISABLE" else sb.enable)(cid)
        return {"code": 0, "message": "OK", "data": {"campaign_ids": body.get("campaign_ids", [])}}

    @app.post("/tiktok/open_api/v1.3/campaign/update/")
    def t_update(body: dict = Body(...), access_token: str | None = Header(None, alias="Access-Token")):
        need(access_token)
        campaign_or_404(body["campaign_id"], Channel.TIKTOK)
        sb.set_budget(body["campaign_id"], Decimal(str(body["budget"])))
        return {"code": 0, "message": "OK", "data": {}}

    # ---- CRM ----------------------------------------------------------------------------------
    @app.get("/crm/v1/changes")
    def crm(updated_since: datetime, until: datetime, authorization: str | None = Header(None)):
        need((authorization or "").removeprefix("Bearer "))
        return formats.render_crm(*sb.crm_changes(updated_since, until))

    @app.get("/health")
    def health():
        return {"status": "ok", "now": sb.clock.now().isoformat()}

    return app


app = create_sandbox_app() if os.environ.get("ADFLOW_SANDBOX_AUTOSTART", "1") == "1" else None
