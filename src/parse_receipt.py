"""Parse a receipt (image or email text) into structured fields using Claude."""
from __future__ import annotations

import base64
import json
import mimetypes
from dataclasses import dataclass, asdict
from pathlib import Path

import anthropic

from . import config
from .retailers import match_merchant

PROMPT = """\
You are extracting data from a store receipt, an online order confirmation, or an
order-detail screenshot so it can be entered into a rebate form. Return ONLY a single
JSON object, no prose, no markdown fences, with exactly these keys:

  "merchant":      string - the store / retailer name.
  "order_number":  string - order/transaction/invoice number if present, else "".
  "purchase_date": string - the purchase/order date as MM/DD/YYYY.
  "amount":        number - OUT-OF-POCKET merchandise cost actually paid (see rule).
  "shipping":      number - shipping & handling charges only; 0 if none.
  "total":         number - the grand total actually charged to the card.

How to compute "amount":
  Start from the grand total ACTUALLY CHARGED (after any discounts, coupons, gift
  cards, or rewards points are applied), then SUBTRACT shipping & handling and
  SUBTRACT tax:  amount = (grand total charged) - shipping - tax.
  Examples:
    - Amazon: subtotal 16.35, shipping 2.99, tax 0, rewards -16.11, grand total 3.23
        -> amount = 3.23 - 2.99 - 0 = 0.24
    - Trader Joe's: single total 29.06, no shipping, no tax -> amount = 29.06

Rules:
- Numbers must be plain decimals (e.g. 29.06), no currency symbols or commas.
- Never guess an order number; use "" if none is clearly shown.
- amount and shipping must never be negative; floor at 0.
"""


@dataclass
class ParsedReceipt:
    merchant: str
    order_number: str
    purchase_date: str
    amount: float
    shipping: float
    total: float


def _encode_image(path: Path) -> tuple[str, str]:
    media_type = mimetypes.guess_type(str(path))[0] or "image/jpeg"
    data = base64.standard_b64encode(path.read_bytes()).decode("ascii")
    return media_type, data


def _extract_json(text: str) -> dict:
    text = text.strip()
    if text.startswith("```"):
        text = text.split("```", 2)[1]
        if text.startswith("json"):
            text = text[4:]
    start, end = text.find("{"), text.rfind("}")
    if start == -1 or end == -1:
        raise ValueError(f"No JSON object in model response: {text!r}")
    return json.loads(text[start : end + 1])


def _call_model(content: list[dict]) -> ParsedReceipt:
    config.require_env("ANTHROPIC_API_KEY")
    model = config.env("OCR_MODEL", "claude-haiku-4-5")
    client = anthropic.Anthropic()
    message = client.messages.create(
        model=model,
        max_tokens=1024,
        messages=[{"role": "user", "content": content}],
    )
    raw = "".join(b.text for b in message.content if b.type == "text")
    obj = _extract_json(raw)
    return ParsedReceipt(
        merchant=str(obj.get("merchant", "")).strip(),
        order_number=str(obj.get("order_number", "")).strip(),
        purchase_date=str(obj.get("purchase_date", "")).strip(),
        amount=max(0.0, round(float(obj.get("amount") or 0), 2)),
        shipping=max(0.0, round(float(obj.get("shipping") or 0), 2)),
        total=max(0.0, round(float(obj.get("total") or 0), 2)),
    )


def parse_image(path: Path) -> ParsedReceipt:
    """Parse a receipt photo or order screenshot via Claude vision."""
    media_type, data = _encode_image(path)
    return _call_model(
        [
            {"type": "image", "source": {"type": "base64", "media_type": media_type, "data": data}},
            {"type": "text", "text": PROMPT},
        ]
    )


def parse_text(body: str) -> ParsedReceipt:
    """Parse a receipt contained in an email body (plain text or stripped HTML)."""
    return _call_model(
        [
            {"type": "text", "text": "RECEIPT / ORDER EMAIL CONTENT:\n\n" + body},
            {"type": "text", "text": PROMPT},
        ]
    )


def rebate_type_for(shipping: float) -> str:
    return "5% Cash Back + Shipping" if shipping > 0 else "5% Cash Back"


if __name__ == "__main__":  # quick manual test: python -m src.parse_receipt <image>
    import sys

    parsed = parse_image(Path(sys.argv[1]))
    name, score = match_merchant(parsed.merchant)
    out = asdict(parsed)
    out["merchant_matched"] = name
    out["match_score"] = score
    out["rebate_type"] = rebate_type_for(parsed.shipping)
    print(json.dumps(out, indent=2))
