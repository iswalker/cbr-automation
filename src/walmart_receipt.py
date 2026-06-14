"""Fetch Walmart receipt line items from walmart.com/receipt-lookup and split YNAB transactions."""
from __future__ import annotations

import base64
import json
import re
import time
from datetime import datetime

import anthropic
from playwright.sync_api import Page

from . import config
from . import ynab as _ynab

RECEIPT_LOOKUP_URL = "https://www.walmart.com/receipt-lookup"

_STORE_ZIP_CACHE: dict[str, str] = {}

_RECEIPT_PROMPT = """\
This is a Walmart receipt (may be a screen capture or PDF). Extract all purchased line items \
and return ONLY a JSON array:
[{"name": "Item Name", "amount": 5.97}, ...]
Rules:
- name: readable product name (2-5 words) inferred from the abbreviated receipt text.
  E.g. "BLACK PARTY" -> "Black Party Supplies", "TOY FIGURIN" -> "Toy Figure",
       "RPC SUNGLAS" -> "Sunglasses", "COM TG 1PC" -> "Card Game",
       "MS TX BT BR" -> "Massage Body Brush".
- For multi-unit lines like "2 AT 1 FOR 2.97" or "2@2.97", set amount to the line total (5.94).
  Include the quantity in the name only if it adds clarity, e.g. "Splash Pads (2)".
- amount: line total as a positive decimal.
- Exclude SUBTOTAL, TAX, TOTAL, payment tender, and CHANGE DUE lines.
- Return ONLY the JSON array, no commentary.
"""


def _get_store_zip(page: Page, store_num: str) -> str:
    """Scrape the zip code from the Walmart store page (cached)."""
    if store_num in _STORE_ZIP_CACHE:
        return _STORE_ZIP_CACHE[store_num]
    page.goto(f"https://www.walmart.com/store/{store_num}", wait_until="load", timeout=30_000)
    time.sleep(2)
    text = page.inner_text("body")
    m = re.search(r'\b(\d{5})\b', text)
    zip_code = m.group(1) if m else ""
    _STORE_ZIP_CACHE[store_num] = zip_code
    return zip_code


def _react_set_input(page: Page, selector: str, value: str) -> bool:
    """Set a React-controlled input's value by calling its onChange handler directly."""
    result = page.evaluate("""
        ([sel, val]) => {
            const inp = document.querySelector(sel);
            if (!inp) return false;
            const nativeSetter = Object.getOwnPropertyDescriptor(
                window.HTMLInputElement.prototype, 'value').set;
            nativeSetter.call(inp, val);
            if (inp._valueTracker) inp._valueTracker.setValue('');
            const key = Object.keys(inp).find(k => k.startsWith('__reactEventHandlers'));
            const evt = {
                target: inp, type: 'change', bubbles: true, currentTarget: inp,
                nativeEvent: new Event('change', {bubbles: true}),
                preventDefault: () => {}, stopPropagation: () => {},
                isPropagationStopped: () => false, isDefaultPrevented: () => false,
                persist: () => {},
            };
            if (key && inp[key].onChange) {
                inp[key].onChange(evt);
            } else {
                inp.dispatchEvent(new Event('input', {bubbles: true}));
                inp.dispatchEvent(new Event('change', {bubbles: true}));
            }
            return inp.value === val;
        }
    """, [selector, value])
    return bool(result)


def _set_zip(page: Page, zip_code: str) -> None:
    """Enter zip code into the receipt-lookup form's zip field."""
    zip_inp = page.locator("input[aria-label='Enter Zip']").first
    zip_inp.click()
    page.keyboard.press("Control+a")
    page.keyboard.press("Delete")
    time.sleep(0.3)
    _react_set_input(page, "input[aria-label='Enter Zip']", zip_code)
    time.sleep(1)


def _select_store(page: Page, store_num: str) -> bool:
    """Click the store card matching store_num using a JS text walk."""
    result = page.evaluate("""
        (n) => {
            const walker = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT);
            let node;
            while ((node = walker.nextNode())) {
                if (node.textContent.includes('Store #' + n)) {
                    node.parentElement.click();
                    return true;
                }
            }
            return false;
        }
    """, store_num)
    return bool(result)


def _vision_parse(page: Page) -> list[dict]:
    """Full-page screenshot → Claude vision → list of {name, amount} dicts."""
    img = base64.standard_b64encode(page.screenshot(full_page=True)).decode()
    client = anthropic.Anthropic()
    model = config.env("OCR_MODEL", "claude-haiku-4-5")
    msg = client.messages.create(
        model=model, max_tokens=1024,
        messages=[{"role": "user", "content": [
            {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": img}},
            {"type": "text", "text": _RECEIPT_PROMPT},
        ]}],
    )
    raw = "".join(b.text for b in msg.content if b.type == "text").strip()
    if raw.startswith("```"):
        raw = raw.split("```", 2)[1]
        if raw.startswith("json"):
            raw = raw[4:]
    start, end = raw.find("["), raw.rfind("]")
    if start == -1:
        return []
    try:
        return json.loads(raw[start:end + 1])
    except json.JSONDecodeError:
        return []


def fetch_and_split(
    page: Page,
    budget: str,
    ynab_txn_id: str,
    ynab_txn_millis: int,   # negative milliunits (outflow)
    store_num: str,
    date: str,              # YYYY-MM-DD
    amount: float,          # positive dollars
    card_last4: str,
) -> str:
    """
    Fill out walmart.com/receipt-lookup, parse line items, split the YNAB transaction.
    Returns a status string. Runs with the caller's Playwright page (channel='chrome').
    """
    # 1. Store zip
    zip_code = _get_store_zip(page, store_num)
    if not zip_code:
        return f"could not resolve zip for Walmart store #{store_num}"

    # 2. Receipt lookup page
    page.goto(RECEIPT_LOOKUP_URL, wait_until="load", timeout=30_000)
    time.sleep(4)

    # 3. Enter zip and find stores
    _set_zip(page, zip_code)

    # Click "Select Location" to search
    try:
        page.locator("button:has-text('Select Location')").first.click()
        time.sleep(5)
    except Exception:
        page.keyboard.press("Enter")
        time.sleep(5)

    # Verify stores appeared
    text = page.inner_text("body")
    if f"Store #{store_num}" not in text:
        return f"store #{store_num} not found after entering zip {zip_code}"

    # 4. Select the matching store
    if not _select_store(page, store_num):
        return f"could not click store #{store_num} in list"
    time.sleep(2)

    # 5. Purchase date
    date_obj = datetime.strptime(date, "%Y-%m-%d")
    date_str = date_obj.strftime("%m/%d/%Y")
    _react_set_input(page, "#purchase-date-field", date_str)
    time.sleep(0.3)

    # 6. Card type → Mastercard (Walmart debit card is Mastercard)
    try:
        page.locator("select#card-type").select_option(label="Mastercard")
    except Exception:
        try:
            page.locator("select#card-type").select_option(label="Debit")
        except Exception:
            pass
    time.sleep(0.3)

    # 7. Last 4 digits
    _react_set_input(page, "#last-digit", card_last4)
    time.sleep(0.3)

    # 8. Receipt total
    _react_set_input(page, "#bill-amount", f"{amount:.2f}")
    time.sleep(1)

    # 9. Submit
    try:
        page.locator("button:has-text('Lookup receipt')").first.click(timeout=10_000)
        time.sleep(8)
    except Exception as exc:
        return f"submit button not found: {exc}"

    # 10. Parse the receipt via Claude vision
    items = _vision_parse(page)
    if not items:
        return "submitted but no line items parsed from receipt page"

    # 11. Build subtransactions (last item absorbs rounding)
    subs: list[dict] = []
    allocated = 0
    for i, item in enumerate(items):
        if i < len(items) - 1:
            amt = -int(round(float(item["amount"]) * 1000))
            allocated += amt
        else:
            amt = ynab_txn_millis - allocated
        subs.append({"amount": amt, "memo": str(item["name"])})

    _ynab._api(
        "PUT",
        f"/budgets/{budget}/transactions/{ynab_txn_id}",
        {"transaction": {"subtransactions": subs, "flag_color": "blue"}},
    )

    item_names = ", ".join(i["name"] for i in items)
    return f"split into {len(subs)} subtxns [{item_names}]"
