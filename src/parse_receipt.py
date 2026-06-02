"""Parse a receipt image into structured fields using Claude vision."""
from __future__ import annotations

import base64
import json
import mimetypes
from dataclasses import dataclass, asdict
from pathlib import Path

import anthropic

from . import config
from .retailers import load_retailers, match_merchant

PROMPT = """\
You are extracting data from a photo of a store receipt or order confirmation so it
can be entered into a rebate form. Return ONLY a single JSON object, no prose, no
markdown fences, with exactly these keys:

  "merchant":      string  - the store / retailer name as printed.
  "order_number":  string  - order/transaction/invoice number if present, else "".
  "purchase_date": string  - the purchase date as MM/DD/YYYY.
  "amount":        number  - the SUBTOTAL EXCLUDING TAX (pre-tax merchandise total).
                             If only a single total is shown and no tax line exists,
                             use that total.
  "shipping":      number  - shipping & handling charges only; 0 if none.
  "total":         number  - the grand total actually charged.

Rules:
- Numbers must be plain decimals (e.g. 29.06), no currency symbols or commas.
- Never guess an order number; use "" if you don't clearly see one.
- "amount" must exclude tax and exclude shipping.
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


def parse_image(path: Path) -> ParsedReceipt:
    """Call Claude vision and return structured receipt fields."""
    config.require_env("ANTHROPIC_API_KEY")
    model = config.env("OCR_MODEL", "claude-haiku-4-5")
    media_type, data = _encode_image(path)

    client = anthropic.Anthropic()
    message = client.messages.create(
        model=model,
        max_tokens=1024,
        messages=[
            {
                "role": "user",
                "content": [
                    {
                        "type": "image",
                        "source": {"type": "base64", "media_type": media_type, "data": data},
                    },
                    {"type": "text", "text": PROMPT},
                ],
            }
        ],
    )
    raw = "".join(b.text for b in message.content if b.type == "text")
    obj = _extract_json(raw)
    return ParsedReceipt(
        merchant=str(obj.get("merchant", "")).strip(),
        order_number=str(obj.get("order_number", "")).strip(),
        purchase_date=str(obj.get("purchase_date", "")).strip(),
        amount=round(float(obj.get("amount") or 0), 2),
        shipping=round(float(obj.get("shipping") or 0), 2),
        total=round(float(obj.get("total") or 0), 2),
    )


def rebate_type_for(shipping: float) -> str:
    return "5% Cash Back + Shipping" if shipping > 0 else "5% Cash Back"


if __name__ == "__main__":  # quick manual test: python -m src.parse_receipt <image>
    import sys

    p = Path(sys.argv[1])
    parsed = parse_image(p)
    name, score = match_merchant(parsed.merchant)
    out = asdict(parsed)
    out["merchant_matched"] = name
    out["match_score"] = score
    out["rebate_type"] = rebate_type_for(parsed.shipping)
    print(json.dumps(out, indent=2))
