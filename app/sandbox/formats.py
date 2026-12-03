"""Native payload shapes of each platform and the normalizers that turn them into domain objects.

The sandbox HTTP API serves the `render_*` output; AdFlow's gateway only ever sees JSON and
runs the `parse_*` functions. Each platform has its own quirks, as the real ones do:
Google reports money in micros, Meta as decimal strings, TikTok in cents; versions and
timestamps are named differently everywhere.
"""
from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
from typing import Any

from app.domain.leads import CrmStatus, Lead, LeadStatusChange
from app.domain.models import Channel, DailyReport, DomainError, IntradayFact, RevisionReason

from .engine import SimBucket, SimDailyVersion, SimLead, SimLeadEvent

# ---------------------------------------------------------------------------- render (sandbox side)


def render_intraday(channel: Channel, rows: list[tuple[Any, SimBucket]]) -> dict:
    if channel is Channel.GOOGLE_ADS:
        return {"results": [{
            "campaign": {"id": c.external_id, "name": c.name},
            "segments": {"date": b.start.date().isoformat(), "hour": b.start.hour, "minuteBucket": b.start.minute},
            "metrics": {"costMicros": str(int(round(b.spend * 1_000_000))), "impressions": str(b.impressions), "clicks": str(b.clicks)},
        } for c, b in rows]}
    if channel is Channel.META:
        return {"data": [{
            "campaign_id": c.external_id,
            "date_start": b.start.date().isoformat(),
            "time_bucket": b.start.strftime("%H:%M"),
            "spend": f"{b.spend:.2f}",
            "impressions": str(b.impressions),
            "clicks": str(b.clicks),
        } for c, b in rows], "paging": {}}
    return {"code": 0, "message": "OK", "data": {"list": [{
        "dimensions": {"campaign_id": c.external_id, "stat_time_5min": b.start.strftime("%Y-%m-%d %H:%M:%S")},
        "metrics": {"spend_cents": int(round(b.spend * 100)), "impressions": b.impressions, "clicks": b.clicks},
    } for c, b in rows]}}


def render_daily(channel: Channel, versions: list[SimDailyVersion]) -> dict:
    if channel is Channel.GOOGLE_ADS:
        return {"results": [{
            "campaign": {"id": v.external_id},
            "segments": {"date": v.day.isoformat()},
            "metrics": {"costMicros": str(int(round(v.spend * 1_000_000))), "impressions": str(v.impressions), "clicks": str(v.clicks)},
            "revision": v.version,
            "revisionTime": v.reported_at.isoformat(),
            "revisionReason": v.reason.upper(),
        } for v in versions]}
    if channel is Channel.META:
        return {"data": [{
            "campaign_id": v.external_id,
            "date_start": v.day.isoformat(),
            "spend": f"{v.spend:.2f}",
            "impressions": str(v.impressions),
            "clicks": str(v.clicks),
            "data_version": v.version,
            "updated_time": v.reported_at.strftime("%Y-%m-%dT%H:%M:%S+0000"),
            "adjustment_reason": v.reason,
        } for v in versions], "paging": {}}
    return {"code": 0, "message": "OK", "data": {"list": [{
        "dimensions": {"campaign_id": v.external_id, "stat_time_day": f"{v.day.isoformat()} 00:00:00"},
        "metrics": {"spend_cents": int(round(v.spend * 100)), "impressions": v.impressions, "clicks": v.clicks},
        "version": v.version,
        "modify_time": v.reported_at.strftime("%Y-%m-%d %H:%M:%S"),
        "reason": v.reason,
    } for v in versions]}}


def render_crm(created: list[SimLead], changes: list[tuple[SimLead, SimLeadEvent]]) -> dict:
    return {
        "leads": [{
            "id": lead.lead_id,
            "campaign_id": lead.external_id,
            "channel": lead.channel.value,
            "creative_id": lead.creative_id,
            "created_at": lead.created_at.isoformat(),
            "phone": lead.phone,
            "email": lead.email,
            "ip": lead.ip,
            "form_fill_seconds": lead.form_seconds,
        } for lead in created],
        "status_changes": [{
            "lead_id": lead.lead_id,
            "status": ev.status,
            "version": ev.version,
            "changed_at": ev.at.isoformat(),
            "deal_value": ev.value,
        } for lead, ev in changes],
    }


# ---------------------------------------------------------------------------- parse (AdFlow side)


def _tiktok_rows(payload: dict) -> list[dict]:
    if payload.get("code") != 0:
        raise DomainError(f"tiktok api error {payload.get('code')}: {payload.get('message')}")
    return payload["data"]["list"]


def parse_intraday(channel: Channel, payload: dict) -> list[IntradayFact]:
    facts = []
    try:
        if channel is Channel.GOOGLE_ADS:
            for r in payload["results"]:
                s, m = r["segments"], r["metrics"]
                start = datetime.fromisoformat(s["date"]).replace(hour=int(s["hour"]), minute=int(s["minuteBucket"]))
                facts.append(IntradayFact(r["campaign"]["id"], channel, start,
                                          (Decimal(m["costMicros"]) / 1_000_000).quantize(Decimal("0.000001")),
                                          int(m["impressions"]), int(m["clicks"])))
        elif channel is Channel.META:
            for r in payload["data"]:
                hh, mm = r["time_bucket"].split(":")
                start = datetime.fromisoformat(r["date_start"]).replace(hour=int(hh), minute=int(mm))
                facts.append(IntradayFact(r["campaign_id"], channel, start, Decimal(r["spend"]),
                                          int(r["impressions"]), int(r["clicks"])))
        else:
            for r in _tiktok_rows(payload):
                d, m = r["dimensions"], r["metrics"]
                start = datetime.strptime(d["stat_time_5min"], "%Y-%m-%d %H:%M:%S")
                facts.append(IntradayFact(d["campaign_id"], channel, start, Decimal(m["spend_cents"]) / 100,
                                          int(m["impressions"]), int(m["clicks"])))
    except (KeyError, ValueError, TypeError) as exc:
        raise DomainError(f"unexpected {channel.value} intraday payload: {exc}") from exc
    return facts


def _reason(value: str) -> RevisionReason:
    try:
        return RevisionReason(value.lower())
    except ValueError:
        return RevisionReason.BILLING_ADJUSTMENT


def parse_daily(channel: Channel, payload: dict) -> list[DailyReport]:
    out = []
    try:
        if channel is Channel.GOOGLE_ADS:
            for r in payload["results"]:
                m = r["metrics"]
                out.append(DailyReport(r["campaign"]["id"], channel, date.fromisoformat(r["segments"]["date"]),
                                       int(r["revision"]), (Decimal(m["costMicros"]) / 1_000_000).quantize(Decimal("0.000001")),
                                       datetime.fromisoformat(r["revisionTime"]), int(m["impressions"]), int(m["clicks"]),
                                       _reason(r["revisionReason"])))
        elif channel is Channel.META:
            for r in payload["data"]:
                out.append(DailyReport(r["campaign_id"], channel, date.fromisoformat(r["date_start"]),
                                       int(r["data_version"]), Decimal(r["spend"]),
                                       datetime.strptime(r["updated_time"], "%Y-%m-%dT%H:%M:%S+0000"),
                                       int(r["impressions"]), int(r["clicks"]), _reason(r["adjustment_reason"])))
        else:
            for r in _tiktok_rows(payload):
                d, m = r["dimensions"], r["metrics"]
                out.append(DailyReport(d["campaign_id"], channel, datetime.strptime(d["stat_time_day"], "%Y-%m-%d %H:%M:%S").date(),
                                       int(r["version"]), Decimal(m["spend_cents"]) / 100,
                                       datetime.strptime(r["modify_time"], "%Y-%m-%d %H:%M:%S"),
                                       int(m["impressions"]), int(m["clicks"]), _reason(r["reason"])))
    except (KeyError, ValueError, TypeError) as exc:
        raise DomainError(f"unexpected {channel.value} daily payload: {exc}") from exc
    return out


def parse_crm(payload: dict) -> tuple[list[Lead], list[LeadStatusChange]]:
    try:
        leads = [Lead(
            lead_id=r["id"], external_id=r["campaign_id"], creative_id=r["creative_id"], channel=Channel(r["channel"]),
            created_at=datetime.fromisoformat(r["created_at"]), phone=r["phone"], email=r["email"], ip=r["ip"],
            form_seconds=float(r["form_fill_seconds"]),
        ) for r in payload["leads"]]
        changes = [LeadStatusChange(
            lead_id=r["lead_id"], status=CrmStatus(r["status"]), version=int(r["version"]),
            at=datetime.fromisoformat(r["changed_at"]), value=Decimal(str(r.get("deal_value") or 0)),
        ) for r in payload["status_changes"]]
    except (KeyError, ValueError, TypeError) as exc:
        raise DomainError(f"unexpected CRM payload: {exc}") from exc
    return leads, changes
