"""Kafka consumer = the stream processor.

Reads ad-spend-intraday, ad-spend-daily and crm-leads in batches (getmany), ingests each batch in
one go (the circuit breaker runs here, on fresh intraday facts), then commits offsets.
At-least-once: a crash before commit replays the batch, and ingestion is idempotent.
"""
from __future__ import annotations

import asyncio
import logging
from collections import Counter

from app.adapters.kafka_bus import TOPICS, decode
from app.config import get_settings
from app.container import build_container
from app.domain.models import DomainError

log = logging.getLogger("adflow.consumer")


async def run() -> None:
    from aiokafka import AIOKafkaConsumer
    from aiokafka.errors import KafkaConnectionError

    settings = get_settings()
    container = build_container(settings)
    await container.init()

    consumer = AIOKafkaConsumer(
        *TOPICS,
        bootstrap_servers=settings.kafka_bootstrap,
        group_id="adflow-ingestion",
        enable_auto_commit=False,
        auto_offset_reset="earliest",
        max_poll_records=2000,
    )
    for attempt in range(60):
        try:
            await consumer.start()
            break
        except KafkaConnectionError:
            log.info("kafka not ready yet (attempt %d)", attempt + 1)
            await asyncio.sleep(2)
    else:
        raise RuntimeError("could not connect to Kafka")

    log.info("consuming %s", ", ".join(TOPICS))
    try:
        while True:
            batches = await consumer.getmany(timeout_ms=1000, max_records=2000)
            if not batches:
                continue
            messages, bad = [], 0
            # topic order matters inside a batch: leads before their status changes is handled by parking
            for records in batches.values():
                for rec in records:
                    try:
                        messages.append(decode(rec.value))
                    except DomainError as exc:
                        bad += 1
                        log.warning("dead-letter %s@%s: %s", rec.topic, rec.offset, exc)
            outcomes = await container.ingestion.handle_many(messages) if messages else []
            await consumer.commit()
            log.info("batch: %s%s", dict(Counter(outcomes)), f", malformed={bad}" if bad else "")
    finally:
        await consumer.stop()
        await container.close()


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    asyncio.run(run())
