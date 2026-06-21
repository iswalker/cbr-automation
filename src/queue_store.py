"""Read/append/update the rebate work queue (data/queue.csv)."""
from __future__ import annotations

import csv
import re
from datetime import datetime
from pathlib import Path

from . import config

FIELDS = [
    "id",
    "source",
    "email_id",
    "image_path",
    "merchant_raw",
    "merchant_matched",
    "match_score",
    "order_number",
    "purchase_date",
    "amount",
    "shipping",
    "rebate_type",
    "status",
    "message",
    "parsed_at",
    "submitted_at",
]

# Statuses: pending | needs_review | submitted | error


def now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def make_id(merchant: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", (merchant or "receipt").lower()).strip("-") or "receipt"
    return f"{datetime.now():%Y%m%d-%H%M%S}-{slug}"


def _read_all() -> list[dict]:
    if not config.QUEUE_CSV.exists():
        return []
    with open(config.QUEUE_CSV, newline="", encoding="utf-8") as f:
        return list(csv.DictReader(f))


def _write_all(rows: list[dict]) -> None:
    config.QUEUE_CSV.parent.mkdir(parents=True, exist_ok=True)
    with open(config.QUEUE_CSV, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=FIELDS)
        writer.writeheader()
        for row in rows:
            writer.writerow({k: row.get(k, "") for k in FIELDS})


def append_row(row: dict) -> None:
    rows = _read_all()
    rows.append(row)
    _write_all(rows)


def read_rows(statuses: set[str] | None = None) -> list[dict]:
    rows = _read_all()
    if statuses is None:
        return rows
    return [r for r in rows if r.get("status") in statuses]


def already_queued(image_path: Path) -> bool:
    target = str(image_path)
    return any(r.get("image_path") == target for r in _read_all())


def email_already_queued(message_id: str) -> bool:
    """Return True if any queue row (any status) already has this Message-ID."""
    if not message_id:
        return False
    return any(r.get("email_id") == message_id for r in _read_all())


def update_status(row_id: str, status: str, message: str = "", submitted: bool = False) -> None:
    rows = _read_all()
    for r in rows:
        if r.get("id") == row_id:
            r["status"] = status
            r["message"] = message
            if submitted:
                r["submitted_at"] = now()
            break
    _write_all(rows)
