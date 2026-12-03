"""Kafka: topics, JSON codec, producer and the consumer loop helpers.

Topics and keys:
  ad-spend-intraday  key = campaign id  (per-campaign ordering for the circuit breaker window)
  ad-spend-daily     key = campaign id
  crm-leads          key = lead id      (a lead and its status changes stay in order)
"""
from __future__ import annotations

import asyncio
import json
import logging
from datetime import date, datetime
from decimal import Decimal

from app.application.ports import Message
from app.domain.leads import CrmStatus, JunkReason, Lead, LeadStatusChange
from app.domain.models import Channel, DailyReport, DomainError, IntradayFact, RevisionReason

log = logging.getLogger(__name__)

TOPIC_INTRADAY = "ad-spend-intraday"
TOPIC_DAILY = "ad-spend-daily"
TOPIC_CRM = "crm-leads"
TOPICS = (TOPIC_INTRADAY, TOPIC_DAILY, TOPIC_CRM)


def encode(message: Message) -> tuple[str, bytes, bytes]:
    """-> (topic, key, value)"""
    if isinstance(message, IntradayFact):
        body = {"type": "intraday", "external_id": message.external_id, "channel": message.channel.value,
                "period_start": message.period_start.isoformat(), "minutes": message.minutes,
                "spend": str(message.spend), "impressions": message.impressions, "clicks": message.clicks}
        return TOPIC_INTRADAY, message.external_id.encode(), json.dumps(body).encode()
    if isinstance(message, DailyReport):
        body = {"type": "daily", "external_id": message.external_id, "channel": message.channel.value,
                "day": message.day.isoformat(), "version": message.version, "spend": str(message.spend),
                "reported_at": message.reported_at.isoformat(), "impressions": message.impressions,
                "clicks": message.clicks, "reason": message.reason.value}
        return TOPIC_DAILY, message.external_id.encode(), json.dumps(body).encode()
    if isinstance(message, Lead):
        body = {"type": "lead", "lead_id": message.lead_id, "external_id": message.external_id,
                "creative_id": message.creative_id, "channel": message.channel.value,
                "created_at": message.created_at.isoformat(), "phone": message.phone, "email": message.email,
                "ip": message.ip, "form_seconds": message.form_seconds}
        return TOPIC_CRM, message.lead_id.encode(), json.dumps(body).encode()
    if isinstance(message, LeadStatusChange):
        body = {"type": "lead_status", "lead_id": message.lead_id, "status": message.status.value,
                "version": message.version, "at": message.at.isoformat(), "value": str(message.value)}
        return TOPIC_CRM, message.lead_id.encode(), json.dumps(body).encode()
    raise DomainError(f"cannot encode {type(message).__name__}")


def decode(raw: bytes) -> Message:
    try:
        d = json.loads(raw)
        kind = d["type"]
        if kind == "intraday":
            return IntradayFact(d["external_id"], Channel(d["channel"]), datetime.fromisoformat(d["period_start"]),
                                Decimal(d["spend"]), int(d["impressions"]), int(d["clicks"]), int(d["minutes"]))
        if kind == "daily":
            return DailyReport(d["external_id"], Channel(d["channel"]), date.fromisoformat(d["day"]), int(d["version"]),
                               Decimal(d["spend"]), datetime.fromisoformat(d["reported_at"]), int(d["impressions"]),
                               int(d["clicks"]), RevisionReason(d["reason"]))
        if kind == "lead":
            return Lead(d["lead_id"], d["external_id"], d["creative_id"], Channel(d["channel"]),
                        datetime.fromisoformat(d["created_at"]), d["phone"], d["email"], d["ip"], float(d["form_seconds"]))
        if kind == "lead_status":
            return LeadStatusChange(d["lead_id"], CrmStatus(d["status"]), int(d["version"]),
                                    datetime.fromisoformat(d["at"]), Decimal(d["value"]))
        raise DomainError(f"unknown message type {kind!r}")
    except (KeyError, ValueError, TypeError, ArithmeticError) as exc:
        raise DomainError(f"malformed message: {exc}") from exc


async def handle_raw(raw: bytes, ingestion) -> str:
    """Decode + ingest one record. Malformed records go to the dead-letter log, never crash the loop."""
    try:
        message = decode(raw)
    except DomainError as exc:
        log.warning("dead-letter: %s", exc)
        return "malformed"
    return await ingestion.handle(message)


class KafkaPublisher:
    def __init__(self, bootstrap: str) -> None:
        self.bootstrap = bootstrap
        self._producer = None
        self._lock = asyncio.Lock()

    async def _get(self):
        async with self._lock:
            if self._producer is None:
                from aiokafka import AIOKafkaProducer

                producer = AIOKafkaProducer(bootstrap_servers=self.bootstrap, acks="all", linger_ms=20)
                await producer.start()
                self._producer = producer
        return self._producer

    async def publish(self, message: Message) -> None:
        topic, key, value = encode(message)
        producer = await self._get()
        await producer.send(topic, value, key=key)  # batched; flushed in flush()/close()

    async def flush(self) -> None:
        if self._producer is not None:
            await self._producer.flush()

    async def close(self) -> None:
        if self._producer is not None:
            await self._producer.stop()
            self._producer = None


_ = JunkReason
