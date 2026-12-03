"""Plain-JSON rendering shared by the HTTP API and the in-browser demo."""
from __future__ import annotations

import dataclasses
from datetime import date, datetime
from decimal import Decimal
from enum import Enum
from uuid import UUID


def to_json(obj):
    if isinstance(obj, Decimal):
        return str(obj)
    if isinstance(obj, (datetime, date)):
        return obj.isoformat()
    if isinstance(obj, (UUID,)):
        return str(obj)
    if isinstance(obj, Enum):
        return obj.value
    if dataclasses.is_dataclass(obj) and not isinstance(obj, type):
        return {f.name: to_json(getattr(obj, f.name)) for f in dataclasses.fields(obj)}
    if isinstance(obj, dict):
        return {str(k): to_json(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple, set)):
        return [to_json(v) for v in obj]
    if isinstance(obj, float):
        return round(obj, 6)
    return obj


def plan_json(plan) -> dict:
    return {
        "id": str(plan.id), "name": plan.name, "client": plan.client, "currency": plan.currency,
        "total_budget": str(plan.total_budget),
        "placements": [to_json(p) for p in plan.placements],
        "calendar": [to_json(c) for c in plan.calendar],
    }


def lead_json(lead) -> dict:
    d = to_json(lead)
    d["passed_screening"] = lead.passed_screening
    return d
