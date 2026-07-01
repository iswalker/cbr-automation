"""Shared step: turn a parsed receipt + its proof file into a queue row."""
from __future__ import annotations

from pathlib import Path

from . import config, queue_store
from .parse_receipt import ParsedReceipt, rebate_type_for
from .retailers import match_merchant


def enqueue(proof_path: Path, parsed: ParsedReceipt, source: str, email_id: str = "", force_shipping: bool = False) -> dict:
    """Match the merchant, build a queue row, append it, and return it.

    `proof_path` is the artifact uploaded to the rebate form (image or PDF).
    `source` records where it came from, e.g. "folder" or "email:<subject>".
    `email_id` is the source email's Message-ID (blank for folder ingestion); it lets
    `submit` archive the right message once the rebate is successfully filed.
    """
    threshold = float(config.env("MATCH_THRESHOLD", "80"))
    matched, score = match_merchant(parsed.merchant)
    status = "pending" if score >= threshold else "needs_review"
    row = {
        "id": queue_store.make_id(matched or parsed.merchant),
        "source": source,
        "email_id": email_id,
        "image_path": str(proof_path),
        "merchant_raw": parsed.merchant,
        "merchant_matched": matched or "",
        "match_score": f"{score:.0f}",
        "order_number": parsed.order_number,
        "purchase_date": parsed.purchase_date,
        "amount": f"{parsed.amount:.2f}",
        "shipping": f"{parsed.shipping:.2f}",
        "rebate_type": "5% Cash Back + Shipping" if force_shipping or parsed.shipping > 0 else "5% Cash Back",
        "status": status,
        "message": "" if status == "pending" else f"low match score {score:.0f}",
        "parsed_at": queue_store.now(),
        "submitted_at": "",
    }
    queue_store.append_row(row)
    return row
