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
       "RPC SUNGLAS" -> "Sunglasses", "COM TG 1PC" -> "Card Game".
- For multi-unit lines like "2 AT 1 FOR 2.97", set amount to the line total (5.94).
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


def _try_captcha(page: Page) -> None:
    """Click the reCAPTCHA checkbox if visible. No-op if not found."""
    try:
        for frame in page.frames:
            if "recaptcha" in frame.url.lower():
                cb = frame.locator(".recaptcha-checkbox-border").first
                if cb.is_visible(timeout=3_000):
                    cb.click()
                    time.sleep(4)
                    return
    except Exception:
        pass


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
    Returns a status string. Runs with the caller's Playwright page.
    """
    # 1. Store zip
    zip_code = _get_store_zip(page, store_num)
    if not zip_code:
        return f"could not resolve zip for Walmart store #{store_num}"

    # 2. Receipt lookup page
    page.goto(RECEIPT_LOOKUP_URL, wait_until="load", timeout=30_000)
    time.sleep(3)

    # 3. Enter zip and find stores
    try:
        zip_inp = page.locator(
            "input[placeholder*='zip' i], input[id*='zip' i], input[name*='zip' i], "
            "input[aria-label*='zip' i], input[aria-label*='location' i]"
        ).first
        zip_inp.wait_for(state="visible", timeout=8_000)
        zip_inp.fill(zip_code)
    except Exception as exc:
        return f"zip input not found: {exc}"

    try:
        page.locator(
            "button:has-text('Find'), button:has-text('Search'), "
            "button[type='submit'], button[aria-label*='find' i]"
        ).first.click()
        time.sleep(3)
    except Exception:
        page.keyboard.press("Enter")
        time.sleep(3)

    # 4. Select the matching store
    try:
        page.locator(f"text=#{store_num}").first.click()
        time.sleep(2)
    except Exception as exc:
        return f"store #{store_num} not found in list after entering zip {zip_code}: {exc}"

    # 5. Purchase date
    date_obj = datetime.strptime(date, "%Y-%m-%d")
    date_filled = False
    for sel in [
        "input[placeholder='MM/DD/YYYY']",
        "input[placeholder*='date' i]",
        "input[aria-label*='date' i]",
        "input[type='date']",
    ]:
        try:
            inp = page.locator(sel).first
            if inp.is_visible(timeout=3_000):
                inp.fill(date_obj.strftime("%m/%d/%Y"))
                date_filled = True
                break
        except Exception:
            pass
    if not date_filled:
        # Try separate MM / DD / YYYY inputs
        try:
            fields = page.locator("input[maxlength='2'], input[maxlength='4']").all()
            if len(fields) >= 3:
                fields[0].fill(date_obj.strftime("%m"))
                fields[1].fill(date_obj.strftime("%d"))
                fields[2].fill(date_obj.strftime("%Y"))
                date_filled = True
        except Exception:
            pass
    if not date_filled:
        return "purchase date field not found"

    # 6. Card type → Debit
    try:
        page.locator("select").first.select_option(label="Debit")
    except Exception:
        try:
            page.locator("label:has-text('Debit'), input[value*='debit' i]").first.click()
        except Exception:
            pass

    # 7. Last 4 digits
    try:
        last4 = page.locator(
            "input[maxlength='4'], input[placeholder*='last 4' i], "
            "input[aria-label*='last 4' i], input[aria-label*='card' i]"
        ).first
        last4.wait_for(state="visible", timeout=5_000)
        last4.fill(card_last4)
    except Exception as exc:
        return f"last-4 input not found: {exc}"

    # 8. Receipt total
    try:
        amt_inp = page.locator(
            "input[placeholder*='total' i], input[placeholder*='amount' i], "
            "input[aria-label*='total' i], input[aria-label*='amount' i]"
        ).first
        amt_inp.wait_for(state="visible", timeout=5_000)
        amt_inp.fill(f"{amount:.2f}")
    except Exception as exc:
        return f"total amount input not found: {exc}"

    time.sleep(1)

    # 9. Captcha
    _try_captcha(page)

    # 10. Submit
    try:
        page.locator(
            "button:has-text('Look up'), button:has-text('Submit'), "
            "button[type='submit']:visible"
        ).last.click()
        time.sleep(5)
    except Exception as exc:
        return f"submit button not found: {exc}"

    # 11. Parse the receipt via Claude vision
    items = _vision_parse(page)
    if not items:
        return "submitted but no line items parsed from receipt page"

    # 12. Build subtransactions (last item absorbs rounding)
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
