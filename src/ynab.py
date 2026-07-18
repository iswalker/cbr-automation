"""Post receipt transactions to YNAB, matching existing payees and accounts."""
from __future__ import annotations

import base64
import json
import mimetypes
import re
import urllib.error
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

import anthropic
from rapidfuzz import fuzz, process

from . import config

YNAB_BASE = "https://api.ynab.com/v1"

# Lower threshold for accounts because hints like "PayPal credit" must match
# names like "Overflow Online Retail | PayPal".
_ACCOUNT_THRESHOLD = 45
_PAYEE_THRESHOLD = 70
_CREDIT_TYPES = {"creditCard", "lineOfCredit"}
_CASH_TYPES = {"checking", "savings", "cash", "payPal", "merchantAccount", "investmentAccount", "otherAsset"}

_LINE_ITEM_RULES = """\
  "tax":           number  - sales tax as a plain decimal (0 if none).
  "shipping":      number  - shipping and handling charges as a plain decimal (0 if none).
  "coupon":        number  - order-level promo-code discount as a positive decimal (0 if none).
                             E.g. "Coupon Code (SUMMER20): -$67.39" -> 67.39.
                             Only for explicit discount/promo codes applied to the order total.
                             Do NOT use for per-item sale markdowns (baked into item amounts below)
                             or for loyalty/rewards credits (use "rewards" below).
  "coupon_memo":   string  - short label for the coupon (e.g. "Coupon SUMMER20", "Promo Discount").
                             Empty string if coupon is 0.
  "rewards":       number  - loyalty-points / store-rewards / gift-card credits applied to the
                             order as a positive decimal (0 if none).
                             E.g. "LE Rewards Applied: -$6.00" -> 6.00.
  "rewards_memo":  string  - short label (e.g. "LE Rewards", "Rewards Points"). "" if rewards is 0.
  "line_items":    array   - one object per DISTINCT product (do NOT include shipping here):
                             {"name": "short product name", "quantity": 1, "amount": 45.00}
                             name: core product name only — strip ALL of the following:
                               * SKU codes, item numbers, and barcodes
                               * Quantities, unit counts, and size descriptors (e.g. "120ct", "500mg")
                               * Form-factor words: Capsules, Powder, Tablets, Softgels, Liquid,
                                 Drops, Spray, Cream, Oil, Gummies, Chews, Lozenges, Syrup,
                                 Extract, Tincture, Gel, Patch, Suppository, Sachet
                               * Manufacturer/brand suffixes and footnotes
                             E.g. "ViRadChem Binder 120 Capsules by CellCore" -> "ViRadChem Binder"
                                  "D-Ribose Powder 500g" -> "D-Ribose"
                                  "TUDCA Capsules" -> "TUDCA"
                                  "MicroMag Capsules" -> "MicroMag"
                             quantity: integer count of this item (merge duplicate lines).
                             amount: the actual discounted price paid for this item x quantity.
                                     Use the inline sale price shown on the receipt (e.g. $21.00,
                                     NOT the crossed-out retail price $22.50). Per-item sale
                                     markdowns are baked in here — do NOT add a coupon for them.
                             line_item amounts must sum to (total + coupon + rewards - tax - shipping).
                             If individual prices are not visible, split that subtotal evenly.\
"""

_COSTCO_RAW_PROMPT = """\
Extract all line items from this Costco receipt as a JSON array.
Return ONLY the array — no extra text.

Include every meaningful line in receipt order as one of these objects:
- Regular item:  {"t": "item", "name": "short product name", "amount": <positive float>}
- Discount line: {"t": "disc", "amount": <positive float>}
  (a line showing a negative adjustment, e.g. "3.00-" or "/1843108  3.00-")
- Quantity line: {"t": "qty", "n": <integer>}
  (a line like "2 @ 13.99" showing the quantity for the NEXT item below it)
- Tax:           {"t": "tax", "amount": <float>}
- Grand total:   {"t": "total", "amount": <float>}
- Date:          {"t": "date", "value": "MM/DD/YYYY"}

Rules for name: short descriptive label; expand KS -> Kirkland Signature.
Skip item numbers, barcodes, store address, payment method lines.
Do NOT apply discounts or quantities yourself — list each line type separately.
"""


def _apply_costco_rules(raw_lines: list[dict]) -> tuple[list[dict], float, float, str]:
    """Apply Costco receipt rules in Python.
    - Discount lines (t='disc') reduce the amount of the item above them.
    - Quantity lines (t='qty') set the quantity on the item below them.
    Returns (items, total, tax, date_str).
    """
    items: list[dict] = []
    pending_qty: int | None = None
    total = 0.0
    tax = 0.0
    date_str = ""
    for line in raw_lines:
        t = line.get("t")
        if t == "item":
            items.append({
                "name": _clean_item_name(str(line.get("name", "")).strip()),
                "quantity": pending_qty or 1,
                "amount": round(float(line.get("amount", 0)), 2),
            })
            pending_qty = None
        elif t == "disc":
            if items:
                items[-1]["amount"] = round(items[-1]["amount"] - float(line.get("amount", 0)), 2)
        elif t == "qty":
            pending_qty = int(line.get("n", 1))
        elif t == "total":
            total = round(float(line.get("amount", 0)), 2)
        elif t == "tax":
            tax = round(float(line.get("amount", 0)), 2)
        elif t == "date":
            date_str = str(line.get("value", ""))
    return items, total, tax, date_str


def parse_costco_receipt(path: Path) -> "YnabReceipt":
    """Parse a Costco receipt image using Costco-specific discount/quantity rules."""
    media_type = mimetypes.guess_type(str(path))[0] or "image/jpeg"
    img_data = base64.standard_b64encode(path.read_bytes()).decode("ascii")
    model = config.env("OCR_MODEL", "claude-haiku-4-5")
    client = anthropic.Anthropic()
    msg = client.messages.create(
        model=model,
        max_tokens=2048,
        messages=[{"role": "user", "content": [
            {"type": "image", "source": {"type": "base64", "media_type": media_type, "data": img_data}},
            {"type": "text", "text": _COSTCO_RAW_PROMPT},
        ]}],
    )
    raw = "".join(b.text for b in msg.content if b.type == "text").strip()
    if raw.startswith("```"):
        raw = raw.split("```", 2)[1]
        if raw.startswith("json"):
            raw = raw[4:]
    start, end = raw.find("["), raw.rfind("]")
    if start == -1 or end == -1:
        raise ValueError(f"No JSON array in Costco parse response: {raw!r}")
    raw_lines = json.loads(raw[start:end + 1])
    items, total, tax, date_str = _apply_costco_rules(raw_lines)
    return YnabReceipt(
        merchant="Costco",
        purchase_date=date_str,
        total=total,
        line_items=items,
        tax=tax,
    )


YNAB_PROMPT = f"""\
You are extracting data from a receipt or order confirmation email for entry into a
budgeting app. Return ONLY a single JSON object with exactly these keys:

  "merchant":      string  - the store / brand name.
  "purchase_date": string  - date of purchase as MM/DD/YYYY. Read the date carefully —
                             use the month printed on the receipt, not today's month.
  "total":         number  - grand total actually charged (plain decimal like 125.34;
                             no $ or commas; includes shipping).
{_LINE_ITEM_RULES}

Rules:
- total is the grand total charged (after all discounts and rewards, including shipping).
- Numbers must be plain decimals. No currency symbols or commas.
- line_item amounts sum to (total + coupon + rewards - tax - shipping). Adjust the last item if needed.
"""

YNAB_MULTI_PROMPT = f"""\
You are extracting data from an image that may contain one or more physical receipts.
Return ONLY a JSON array — one object per receipt — each with exactly these keys:

  "merchant":      string  - the store / brand name.
  "purchase_date": string  - date of purchase as MM/DD/YYYY. Read the date carefully —
                             use the month printed on the receipt, not today's month.
  "total":         number  - grand total charged (plain decimal; no $ or commas; includes shipping).
{_LINE_ITEM_RULES}

Rules:
- If only one receipt is visible, still return a one-element array.
- total is the grand total charged (after all discounts and rewards, including shipping).
- Numbers must be plain decimals. No currency symbols or commas.
- line_item amounts sum to (total + coupon + rewards - tax - shipping). Adjust the last item if needed.
"""


@dataclass
class YnabReceipt:
    merchant: str
    purchase_date: str  # MM/DD/YYYY
    total: float
    line_items: list[dict]  # [{"name": str, "quantity": int, "amount": float}, ...]
    tax: float = 0.0
    shipping: float = 0.0
    coupon: float = 0.0
    coupon_memo: str = "Discount"
    rewards: float = 0.0
    rewards_memo: str = "Rewards"


_UUID_RE = __import__("re").compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", __import__("re").IGNORECASE
)

# Suffixes to strip from item names (case-insensitive, stripped before storing).
_NAME_STRIP_SUFFIXES = [
    " by CellCore Biosciences",
    " by Allergy Research Group",
    " 4 oz",
]

def _clean_item_name(name: str) -> str:
    for suffix in _NAME_STRIP_SUFFIXES:
        if name.lower().endswith(suffix.lower()):
            name = name[: -len(suffix)].rstrip()
    return name


def _budget_id() -> str:
    """Resolve YNAB_BUDGET_ID to a UUID.

    Accepts a literal UUID, "last-used", or a budget name (resolved via GET /budgets).
    """
    raw = config.env("YNAB_BUDGET_ID", "last-used") or "last-used"
    if raw == "last-used" or _UUID_RE.match(raw):
        return raw
    # Treat the value as a budget name and resolve it.
    api_key = config.require_env("YNAB_API_KEY")
    req = urllib.request.Request(
        YNAB_BASE + "/budgets",
        headers={"Authorization": f"Bearer {api_key}"},
    )
    try:
        with urllib.request.urlopen(req) as resp:
            budgets = json.loads(resp.read())["data"]["budgets"]
    except urllib.error.HTTPError as exc:
        raise RuntimeError(f"YNAB GET /budgets → {exc.code}: {exc.read().decode()}") from exc
    for b in budgets:
        if b["name"].strip().lower() == raw.strip().lower():
            return b["id"]
    available = ", ".join(b["name"] for b in budgets)
    raise RuntimeError(f"No YNAB budget named {raw!r}. Available: {available}")


def _api(method: str, path: str, body: dict | None = None) -> dict:
    api_key = config.require_env("YNAB_API_KEY")
    req = urllib.request.Request(
        YNAB_BASE + path,
        data=json.dumps(body).encode() if body else None,
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
        },
        method=method,
    )
    try:
        with urllib.request.urlopen(req) as resp:
            return json.loads(resp.read())
    except urllib.error.HTTPError as exc:
        raise RuntimeError(
            f"YNAB {method} {path} → {exc.code}: {exc.read().decode()}"
        ) from exc


def _active_accounts() -> list[dict]:
    return [
        a
        for a in _api("GET", f"/budgets/{_budget_id()}/accounts")["data"]["accounts"]
        if not a.get("deleted") and not a.get("closed")
    ]


def _active_payees() -> list[dict]:
    return [
        p
        for p in _api("GET", f"/budgets/{_budget_id()}/payees")["data"]["payees"]
        if not p.get("deleted")
    ]


def _fuzzy_pick(query: str, items: list[dict], threshold: int) -> dict | None:
    if not items:
        return None
    names = [x["name"] for x in items]

    # Prioritize accounts whose name contains the first word of the routing hint.
    first_word = query.split()[0] if query.strip() else ""
    if first_word:
        pattern = re.compile(r'\b' + re.escape(first_word) + r'\b', re.IGNORECASE)
        focused = [x for x in items if pattern.search(x["name"])]
        if focused:
            hit = process.extractOne(query, [x["name"] for x in focused], scorer=fuzz.WRatio)
            if hit and hit[1] >= threshold:
                return focused[[x["name"] for x in focused].index(hit[0])]
        # first_word present but not in any item in this tier (or none scored well):
        # skip this tier entirely so the caller can try the next tier.
        return None

    # first_word is empty — fall back to full-list fuzzy match.
    hit = process.extractOne(query, names, scorer=fuzz.WRatio)
    if hit and hit[1] >= threshold:
        return items[names.index(hit[0])]
    return None


def _parse_ynab_content(content: list[dict]) -> YnabReceipt:
    model = config.env("OCR_MODEL", "claude-haiku-4-5")
    client = anthropic.Anthropic()
    msg = client.messages.create(
        model=model,
        max_tokens=1024,
        messages=[{"role": "user", "content": content}],
    )
    raw = "".join(b.text for b in msg.content if b.type == "text").strip()
    if raw.startswith("```"):
        raw = raw.split("```", 2)[1]
        if raw.startswith("json"):
            raw = raw[4:]
    start, end = raw.find("{"), raw.rfind("}")
    if start == -1 or end == -1:
        raise ValueError(f"No JSON in model response: {raw!r}")
    obj = json.loads(raw[start : end + 1])
    raw_items = obj.get("line_items") or []
    line_items = []
    for x in raw_items:
        if isinstance(x, dict):
            line_items.append({
                "name": _clean_item_name(str(x.get("name", "")).strip()),
                "quantity": max(1, int(x.get("quantity") or 1)),
                "amount": max(0.0, round(float(x.get("amount") or 0), 2)),
            })
        elif x:
            line_items.append({"name": str(x).strip(), "quantity": 1, "amount": 0.0})
    return YnabReceipt(
        merchant=str(obj.get("merchant", "")).strip(),
        purchase_date=str(obj.get("purchase_date", "")).strip(),
        total=max(0.0, round(float(obj.get("total") or 0), 2)),
        line_items=line_items,
        tax=max(0.0, round(float(obj.get("tax") or 0), 2)),
        shipping=max(0.0, round(float(obj.get("shipping") or 0), 2)),
        coupon=max(0.0, round(float(obj.get("coupon") or 0), 2)),
        coupon_memo=config.env("YNAB_DISCOUNT_MEMO") or str(obj.get("coupon_memo") or "Discount").strip() or "Discount",
        rewards=max(0.0, round(float(obj.get("rewards") or 0), 2)),
        rewards_memo=config.env("YNAB_REWARDS_MEMO") or str(obj.get("rewards_memo") or "Rewards").strip() or "Rewards",
    )


def parse_body(body: str) -> YnabReceipt:
    """Parse receipt from email HTML or plain text body."""
    return _parse_ynab_content([
        {"type": "text", "text": "RECEIPT / ORDER EMAIL CONTENT:\n\n" + body},
        {"type": "text", "text": YNAB_PROMPT},
    ])


def parse_image(path: Path) -> YnabReceipt:
    """Parse receipt from an image file."""
    media_type = mimetypes.guess_type(str(path))[0] or "image/jpeg"
    data = base64.standard_b64encode(path.read_bytes()).decode("ascii")
    return _parse_ynab_content([
        {"type": "image", "source": {"type": "base64", "media_type": media_type, "data": data}},
        {"type": "text", "text": YNAB_PROMPT},
    ])


def parse_image_multi(path: Path) -> list[YnabReceipt]:
    """Parse one image that may contain multiple receipts. Returns one YnabReceipt per receipt."""
    media_type = mimetypes.guess_type(str(path))[0] or "image/jpeg"
    img_data = base64.standard_b64encode(path.read_bytes()).decode("ascii")
    model = config.env("OCR_MODEL", "claude-haiku-4-5")
    client = anthropic.Anthropic()
    msg = client.messages.create(
        model=model,
        max_tokens=2048,
        messages=[{"role": "user", "content": [
            {"type": "image", "source": {"type": "base64", "media_type": media_type, "data": img_data}},
            {"type": "text", "text": YNAB_MULTI_PROMPT},
        ]}],
    )
    raw = "".join(b.text for b in msg.content if b.type == "text").strip()
    if raw.startswith("```"):
        raw = raw.split("```", 2)[1]
        if raw.startswith("json"):
            raw = raw[4:]
    start, end = raw.find("["), raw.rfind("]")
    if start == -1 or end == -1:
        raise ValueError(f"No JSON array in model response: {raw!r}")
    objs = json.loads(raw[start:end + 1])
    receipts = []
    for obj in objs:
        raw_items = obj.get("line_items") or []
        line_items = []
        for x in raw_items:
            if isinstance(x, dict):
                line_items.append({
                    "name": _clean_item_name(str(x.get("name", "")).strip()),
                    "quantity": max(1, int(x.get("quantity") or 1)),
                    "amount": max(0.0, round(float(x.get("amount") or 0), 2)),
                })
            elif x:
                line_items.append({"name": str(x).strip(), "quantity": 1, "amount": 0.0})
        receipts.append(YnabReceipt(
            merchant=str(obj.get("merchant", "")).strip(),
            purchase_date=str(obj.get("purchase_date", "")).strip(),
            total=max(0.0, round(float(obj.get("total") or 0), 2)),
            line_items=line_items,
            tax=max(0.0, round(float(obj.get("tax") or 0), 2)),
            shipping=max(0.0, round(float(obj.get("shipping") or 0), 2)),
            coupon=max(0.0, round(float(obj.get("coupon") or 0), 2)),
            coupon_memo=config.env("YNAB_DISCOUNT_MEMO") or str(obj.get("coupon_memo") or "Discount").strip() or "Discount",
            rewards=max(0.0, round(float(obj.get("rewards") or 0), 2)),
            rewards_memo=config.env("YNAB_REWARDS_MEMO") or str(obj.get("rewards_memo") or "Rewards").strip() or "Rewards",
        ))
    return receipts


def _to_ynab_date(purchase_date: str) -> str:
    try:
        return datetime.strptime(purchase_date, "%m/%d/%Y").strftime("%Y-%m-%d")
    except ValueError:
        return datetime.today().strftime("%Y-%m-%d")


def _parse_date_override(raw: str) -> str:
    """Parse M/D, M/D/YY, or M/D/YYYY from a memo date hint into YYYY-MM-DD."""
    parts = raw.strip().split("/")
    month, day = int(parts[0]), int(parts[1])
    if len(parts) >= 3:
        year = int(parts[2])
        if year < 100:
            year += 2000
    else:
        year = datetime.now().year
    return f"{year}-{month:02d}-{day:02d}"


def _tier_accounts(accounts: list[dict]) -> tuple[list[dict], list[dict], list[dict]]:
    """Split accounts into (credit, cash, tracking) tiers."""
    credit, cash, tracking = [], [], []
    for a in accounts:
        if a.get("type") in _CREDIT_TYPES:
            credit.append(a)
        elif a.get("on_budget"):
            cash.append(a)
        else:
            tracking.append(a)
    return credit, cash, tracking


def _item_memo(item: dict) -> str:
    qty = item.get("quantity", 1)
    return f"{item['name']} ({qty})" if qty > 1 else item["name"]


def _build_subtransactions(receipt: YnabReceipt, total_millis: int) -> list[dict]:
    """Build the YNAB subtransaction list from a receipt's line items."""
    tax_millis = -int(round(receipt.tax * 1000)) if receipt.tax > 0 else 0
    shipping_millis = -int(round(receipt.shipping * 1000)) if receipt.shipping > 0 else 0
    coupon_millis = int(round(receipt.coupon * 1000)) if receipt.coupon > 0 else 0
    rewards_millis = int(round(receipt.rewards * 1000)) if receipt.rewards > 0 else 0
    # items at discounted prices sum to: total + coupon + rewards - tax - shipping
    item_total_millis = total_millis - coupon_millis - rewards_millis - tax_millis - shipping_millis
    subs: list[dict] = []
    allocated = 0
    for i, item in enumerate(receipt.line_items):
        if i < len(receipt.line_items) - 1:
            amt = -int(round(item["amount"] * 1000))
            allocated += amt
        else:
            amt = item_total_millis - allocated  # last item absorbs rounding
        subs.append({"amount": amt, "memo": _item_memo(item)})
    if coupon_millis:
        subs.append({"amount": coupon_millis, "memo": receipt.coupon_memo})
    if rewards_millis:
        subs.append({"amount": rewards_millis, "memo": receipt.rewards_memo})
    if shipping_millis:
        subs.append({"amount": shipping_millis, "memo": "Shipping"})
    if tax_millis:
        subs.append({"amount": tax_millis, "memo": "Tax"})
    return subs


def _find_matching_txn(
    account_id: str | None, total_millis: int, iso_date: str, payees: list[dict], merchant: str
) -> dict | None:
    """Find an existing unprocessed transaction matching amount and date ±4 days.
    If account_id is given, only searches that account; otherwise searches all accounts."""
    budget = _budget_id()
    try:
        center = datetime.strptime(iso_date, "%Y-%m-%d")
    except ValueError:
        return None
    since = (center - timedelta(days=4)).strftime("%Y-%m-%d")
    until = center + timedelta(days=4)
    if account_id:
        url = f"/budgets/{budget}/accounts/{account_id}/transactions?since_date={since}"
    else:
        url = f"/budgets/{budget}/transactions?since_date={since}"
    txns = _api("GET", url)["data"]["transactions"]
    payee_by_id = {p["id"]: p["name"] for p in payees}
    candidates = []
    for t in txns:
        if t.get("deleted"):
            continue
        if t.get("amount") != total_millis:
            continue
        try:
            txn_date = datetime.strptime(t["date"], "%Y-%m-%d")
        except ValueError:
            continue
        if not (center - timedelta(days=4) <= txn_date <= until):
            continue
        # Skip transactions that already have both a category and a blue flag (already processed).
        if t.get("category_id") and t.get("flag_color"):
            continue
        candidates.append(t)
    if not candidates:
        return None
    # Prefer the candidate whose payee best matches the receipt merchant.
    best: dict | None = None
    best_score = -1
    for t in candidates:
        payee_name = payee_by_id.get(t.get("payee_id", ""), t.get("payee_name") or "")
        if payee_name:
            score = fuzz.WRatio(merchant.lower(), payee_name.lower())
            if score > best_score:
                best_score = score
                best = t
    return best or candidates[0]


def post_transaction(receipt: YnabReceipt, routing_hint: str) -> str:
    """Resolve account from routing hint, match an existing transaction if possible,
    update it with subtransactions (preserving top-level memo), or create new if none found."""
    all_accounts = _active_accounts()
    payees = _active_payees()

    # Always try credit first, then cash, then tracking.
    credit_accs, cash_accs, tracking_accs = _tier_accounts(all_accounts)
    account = (
        _fuzzy_pick(routing_hint, credit_accs, _ACCOUNT_THRESHOLD)
        or _fuzzy_pick(routing_hint, cash_accs, _ACCOUNT_THRESHOLD)
        or _fuzzy_pick(routing_hint, tracking_accs, _ACCOUNT_THRESHOLD)
    )
    if not account:
        available = ", ".join(a["name"] for a in all_accounts[:10])
        raise RuntimeError(
            f"No YNAB account matched {routing_hint!r}. "
            f"Available accounts: {available}"
        )

    budget = _budget_id()
    payee = _fuzzy_pick(receipt.merchant, payees, _PAYEE_THRESHOLD)
    payee_display: str = payee["name"] if payee else receipt.merchant
    total_millis = -int(round(receipt.total * 1000))
    iso_date = _to_ynab_date(receipt.purchase_date)

    existing = _find_matching_txn(account["id"], total_millis, iso_date, payees, receipt.merchant)

    if existing:
        # Update the existing transaction — preserve top-level memo, add subtransactions.
        update: dict = {"flag_color": "blue"}
        if receipt.line_items:
            update["subtransactions"] = _build_subtransactions(receipt, total_millis)
        _api("PUT", f"/budgets/{budget}/transactions/{existing['id']}", {"transaction": update})
        item_names = ", ".join(_item_memo(item) for item in receipt.line_items)
        return (
            f"YNAB updated {account['name']!r}: {payee_display} "
            f"${receipt.total:.2f} on {existing['date']} "
            f"-> {len(update.get('subtransactions', []))} subtxns [{item_names}] (txn {existing['id']})"
        )

    # No match — create a new transaction.
    payee_id: str | None = payee["id"] if payee else None
    txn: dict = {
        "account_id": account["id"],
        "date": iso_date,
        "amount": total_millis,
        "cleared": "uncleared",
        "approved": False,
    }
    if payee_id:
        txn["payee_id"] = payee_id
    else:
        txn["payee_name"] = receipt.merchant
    if receipt.line_items:
        txn["subtransactions"] = _build_subtransactions(receipt, total_millis)

    resp = _api("POST", f"/budgets/{budget}/transactions", {"transaction": txn})
    txn_id = resp["data"]["transaction"]["id"]
    item_names = ", ".join(item["name"] for item in receipt.line_items)
    return (
        f"YNAB -> {account['name']!r}: {payee_display} "
        f"${receipt.total:.2f} [{item_names}] (txn {txn_id})"
    )


def enter_receipt(receipt: YnabReceipt, date_override: str | None = None) -> str:
    """Find an existing YNAB transaction matching this receipt and split it into subtransactions.

    Matches on: date ±4 days, exact amount (milliunits), fuzzy merchant name.
    date_override: optional "M/D[/YY[YY]]" string from the email memo that takes priority
                   over the OCR-parsed date on the receipt.
    Sets flag_color='blue' on the updated transaction to mark it as processed.
    """
    if not receipt.line_items:
        return f"enter_receipt: no line items parsed from receipt for {receipt.merchant!r}"

    budget = _budget_id()
    if date_override:
        iso_date = _parse_date_override(date_override)
    else:
        iso_date = _to_ynab_date(receipt.purchase_date)
    try:
        datetime.strptime(iso_date, "%Y-%m-%d")
    except ValueError:
        return f"enter_receipt: bad date {date_override or receipt.purchase_date!r}"

    total_millis = -int(round(receipt.total * 1000))  # outflow = negative
    payees = _active_payees()
    best = _find_matching_txn(None, total_millis, iso_date, payees, receipt.merchant)

    if best is None:
        return (
            f"enter_receipt: no YNAB transaction found for {receipt.merchant!r} "
            f"${receipt.total:.2f} near {iso_date} (±4 days)"
        )

    payee_by_id = {p["id"]: p["name"] for p in payees}
    payee_display = payee_by_id.get(best.get("payee_id", ""), best.get("payee_name") or receipt.merchant)

    if len(receipt.line_items) == 1:
        memo = _item_memo(receipt.line_items[0])
        _api(
            "PUT",
            f"/budgets/{budget}/transactions/{best['id']}",
            {"transaction": {"memo": memo, "flag_color": "blue"}},
        )
        return (
            f"enter_receipt: memo {payee_display!r} ${receipt.total:.2f} on {best['date']} "
            f"-> {memo!r}"
        )

    subs = _build_subtransactions(receipt, total_millis)
    _api(
        "PUT",
        f"/budgets/{budget}/transactions/{best['id']}",
        {"transaction": {"subtransactions": subs, "flag_color": "blue"}},
    )

    item_names = ", ".join(_item_memo(item) for item in receipt.line_items)
    if receipt.coupon > 0:
        item_names += f", {receipt.coupon_memo} (+${receipt.coupon:.2f})"
    if receipt.rewards > 0:
        item_names += f", {receipt.rewards_memo} (+${receipt.rewards:.2f})"
    if receipt.shipping > 0:
        item_names += f", Shipping (${receipt.shipping:.2f})"
    if receipt.tax > 0:
        item_names += f", Tax (${receipt.tax:.2f})"
    return (
        f"enter_receipt: split {payee_display!r} ${receipt.total:.2f} on {best['date']} "
        f"into {len(subs)} subtxns [{item_names}]"
    )


# ---------------------------------------------------------------------------
# Returns placeholder sync
# ---------------------------------------------------------------------------

_RETURNS_PLACEHOLDER_MEMO = "Pending Returns"


def sync_returns_placeholder() -> str:
    """Upsert a single inflow transaction in the returns account whose amount
    equals the absolute net outflow sitting in the configured return categories.

    This lets YNAB show a counterbalancing inflow while merchandise is in-flight
    for return. The placeholder adjusts automatically as items are processed
    (i.e. recategorised out of the return categories).

    Returns a one-line summary string.
    """
    budget = _budget_id()

    # --- Config ---------------------------------------------------------------
    account_hint = config.env("YNAB_RETURNS_ACCOUNT", "Planned~")
    cat_names_raw = config.env(
        "YNAB_RETURN_CATEGORIES",
        "Create Return ~,Pack & Drop Off ~,Expected to Clear ~",
    )
    return_cat_names = {n.strip() for n in cat_names_raw.split(",")}

    # --- Resolve account -------------------------------------------------------
    planned = next(
        (a for a in _active_accounts() if account_hint.lower() in a["name"].lower()),
        None,
    )
    if not planned:
        raise RuntimeError(f"YNAB account matching {account_hint!r} not found")

    # --- Resolve return category IDs ------------------------------------------
    groups = _api("GET", f"/budgets/{budget}/categories")["data"]["category_groups"]
    all_cats = [c for g in groups for c in g["categories"] if not c.get("deleted")]

    return_cat_ids: set[str] = set()
    for c in all_cats:
        # strip both sides to handle "Create Return ~" vs "Create Return~" variants
        if c["name"].strip().rstrip("~").rstrip().rstrip("~") in {n.strip().rstrip("~").rstrip() for n in return_cat_names} \
                or c["name"].strip() in return_cat_names:
            return_cat_ids.add(c["id"])

    if not return_cat_ids:
        raise RuntimeError(
            f"No YNAB categories matched {sorted(return_cat_names)}. "
            "Check YNAB_RETURN_CATEGORIES in config/.env."
        )

    # --- Inflow: Ready to Assign category ID ----------------------------------
    rta_cat = next((c for c in all_cats if c["name"] == "Inflow: Ready to Assign"), None)

    # --- Sum pending return amounts -------------------------------------------
    all_txns = _api("GET", f"/budgets/{budget}/transactions")["data"]["transactions"]
    pending_millis = 0
    for t in all_txns:
        if t.get("deleted"):
            continue
        subs = t.get("subtransactions") or []
        if subs:
            # Split transaction: only count the subtransaction lines in return categories.
            for s in subs:
                if s.get("category_id") in return_cat_ids and not s.get("deleted"):
                    pending_millis += s["amount"]
        else:
            if t.get("category_id") in return_cat_ids:
                pending_millis += t["amount"]
    # pending_millis is net outflow (≤ 0 in the normal case); placeholder inflow = absolute value.
    placeholder_millis = max(0, -pending_millis)

    # --- Find existing placeholder in the returns account ---------------------
    planned_txns = _api(
        "GET", f"/budgets/{budget}/transactions?account_id={planned['id']}"
    )["data"]["transactions"]
    placeholder = next(
        (t for t in planned_txns
         if not t.get("deleted") and t.get("memo") == _RETURNS_PLACEHOLDER_MEMO),
        None,
    )

    # --- Build the transaction body -------------------------------------------
    txn_body: dict = {
        "account_id": planned["id"],
        "date": datetime.today().strftime("%Y-%m-%d"),
        "amount": placeholder_millis,
        "cleared": "uncleared",
        "approved": True,
        "payee_id": None,
        "payee_name": None,
        "memo": _RETURNS_PLACEHOLDER_MEMO,
    }
    if rta_cat:
        txn_body["category_id"] = rta_cat["id"]

    # --- Create or update -----------------------------------------------------
    if placeholder:
        if placeholder["amount"] == placeholder_millis:
            return (
                f"returns-placeholder: no change (${placeholder_millis / 1000:.2f})"
            )
        _api(
            "PUT",
            f"/budgets/{budget}/transactions/{placeholder['id']}",
            {"transaction": txn_body},
        )
        old = placeholder["amount"] / 1000
        new = placeholder_millis / 1000
        return f"returns-placeholder: updated ${old:.2f} -> ${new:.2f}"
    else:
        _api("POST", f"/budgets/{budget}/transactions", {"transaction": txn_body})
        return f"returns-placeholder: created ${placeholder_millis / 1000:.2f}"
