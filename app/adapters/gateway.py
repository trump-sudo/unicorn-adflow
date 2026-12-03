"""Platform gateways. HTTP in production-like mode, in-process for tests and the browser demo.

Both go through the same native JSON payloads and the same parsers, so the in-process path
exercises exactly the code that talks to the HTTP API.
"""
from __future__ import annotations

import asyncio
from datetime import datetime
from decimal import Decimal

from app.domain.leads import Lead, LeadStatusChange
from app.domain.models import Channel, DailyReport, DomainError, IntradayFact
from app.sandbox import formats


class InProcessGateway:
    def __init__(self, sandbox) -> None:  # sandbox: app.sandbox.engine.PlatformSandbox
        self.sandbox = sandbox

    async def fetch_intraday(self, channel: Channel, since: datetime, until: datetime) -> list[IntradayFact]:
        return formats.parse_intraday(channel, formats.render_intraday(channel, self.sandbox.intraday(channel, since, until)))

    async def fetch_daily(self, channel: Channel, updated_since: datetime, until: datetime) -> list[DailyReport]:
        return formats.parse_daily(channel, formats.render_daily(channel, self.sandbox.daily_versions(channel, updated_since, until)))

    async def fetch_crm(self, updated_since: datetime, until: datetime) -> tuple[list[Lead], list[LeadStatusChange]]:
        return formats.parse_crm(formats.render_crm(*self.sandbox.crm_changes(updated_since, until)))

    async def pause(self, channel: Channel, external_id: str) -> None:
        self.sandbox.pause(external_id)

    async def enable(self, channel: Channel, external_id: str) -> None:
        self.sandbox.enable(external_id)

    async def set_budget(self, channel: Channel, external_id: str, lifetime_budget: Decimal) -> None:
        self.sandbox.set_budget(external_id, lifetime_budget)


class PlatformApiError(RuntimeError):
    pass


class HttpGateway:
    """Talks to the platforms' HTTP APIs (the sandbox service in docker compose)."""

    RETRIES = 3

    def __init__(self, base_url: str, token: str, timeout: float = 10.0, client=None) -> None:
        import httpx

        self._client = client or httpx.AsyncClient(base_url=base_url.rstrip("/"), timeout=timeout)
        self.token = token

    async def close(self) -> None:
        await self._client.aclose()

    async def _call(self, method: str, url: str, **kwargs) -> dict:
        import httpx

        last: Exception | None = None
        for attempt in range(self.RETRIES):
            try:
                r = await self._client.request(method, url, **kwargs)
                if r.status_code >= 500:
                    raise PlatformApiError(f"{method} {url} -> {r.status_code}")
                if r.status_code >= 400:
                    raise DomainError(f"{method} {url} -> {r.status_code}: {r.text[:200]}")
                return r.json()
            except (httpx.TransportError, PlatformApiError) as exc:
                last = exc
                await asyncio.sleep(0.2 * 2 ** attempt)
        raise PlatformApiError(str(last))

    def _headers(self, channel: Channel) -> dict:
        if channel is Channel.GOOGLE_ADS:
            return {"developer-token": self.token, "login-customer-id": "1234567890"}
        if channel is Channel.TIKTOK:
            return {"Access-Token": self.token}
        return {}

    def _params(self, channel: Channel, **params) -> dict:
        if channel is Channel.META:
            params["access_token"] = self.token
        return params

    _INTRADAY = {
        Channel.GOOGLE_ADS: "/google/v17/customers/1234567890/reports/intraday",
        Channel.META: "/meta/v19.0/act_42/insights/intraday",
        Channel.TIKTOK: "/tiktok/open_api/v1.3/report/intraday/get/",
    }
    _DAILY = {
        Channel.GOOGLE_ADS: "/google/v17/customers/1234567890/reports/daily",
        Channel.META: "/meta/v19.0/act_42/insights/daily",
        Channel.TIKTOK: "/tiktok/open_api/v1.3/report/daily/get/",
    }

    async def fetch_intraday(self, channel: Channel, since: datetime, until: datetime) -> list[IntradayFact]:
        payload = await self._call("GET", self._INTRADAY[channel], headers=self._headers(channel),
                                   params=self._params(channel, since=since.isoformat(), until=until.isoformat()))
        return formats.parse_intraday(channel, payload)

    async def fetch_daily(self, channel: Channel, updated_since: datetime, until: datetime) -> list[DailyReport]:
        payload = await self._call("GET", self._DAILY[channel], headers=self._headers(channel),
                                   params=self._params(channel, updated_since=updated_since.isoformat(), until=until.isoformat()))
        return formats.parse_daily(channel, payload)

    async def fetch_crm(self, updated_since: datetime, until: datetime) -> tuple[list[Lead], list[LeadStatusChange]]:
        payload = await self._call("GET", "/crm/v1/changes", headers={"Authorization": f"Bearer {self.token}"},
                                   params={"updated_since": updated_since.isoformat(), "until": until.isoformat()})
        return formats.parse_crm(payload)

    async def _set_status(self, channel: Channel, external_id: str, active: bool) -> None:
        if channel is Channel.GOOGLE_ADS:
            await self._call("POST", "/google/v17/customers/1234567890/campaigns:mutate", headers=self._headers(channel),
                             json={"operations": [{"update": {"id": external_id, "status": "ENABLED" if active else "PAUSED"},
                                                   "updateMask": "status"}]})
        elif channel is Channel.META:
            await self._call("POST", f"/meta/v19.0/{external_id}", params=self._params(channel),
                             json={"status": "ACTIVE" if active else "PAUSED"})
        else:
            await self._call("POST", "/tiktok/open_api/v1.3/campaign/status/update/", headers=self._headers(channel),
                             json={"campaign_ids": [external_id], "operation_status": "ENABLE" if active else "DISABLE"})

    async def pause(self, channel: Channel, external_id: str) -> None:
        await self._set_status(channel, external_id, False)

    async def enable(self, channel: Channel, external_id: str) -> None:
        await self._set_status(channel, external_id, True)

    async def set_budget(self, channel: Channel, external_id: str, lifetime_budget: Decimal) -> None:
        if channel is Channel.GOOGLE_ADS:
            await self._call("POST", "/google/v17/customers/1234567890/campaignBudgets:mutate", headers=self._headers(channel),
                             json={"operations": [{"update": {"campaignId": external_id,
                                                              "totalAmountMicros": str(int(lifetime_budget * 1_000_000))}}]})
        elif channel is Channel.META:
            await self._call("POST", f"/meta/v19.0/{external_id}", params=self._params(channel),
                             json={"lifetime_budget": str(int(lifetime_budget * 100))})  # Meta: minor units
        else:
            await self._call("POST", "/tiktok/open_api/v1.3/campaign/update/", headers=self._headers(channel),
                             json={"campaign_id": external_id, "budget": float(lifetime_budget), "budget_mode": "BUDGET_MODE_TOTAL"})
