"""Enrich unenriched Target YNAB transactions with order line items from Target.com."""
from __future__ import annotations

import base64
import json
import re
import subprocess
import time
from pathlib import Path

import anthropic
from playwright.sync_api import Page, sync_playwright

from . import config
from . import ynab as _ynab

TARGET_ORDERS_URL = "https://www.target.com/orders"
_LOGIN_PATTERNS = ["/login", "/signin", "guest/sign-in", "/auth"]

_FIND_ORDER_PROMPT = (
    "This is Target's order history page. "
    "Find the order with a total of exactly {amount_str} and return ONLY the full URL "
    "of the link to view that order's details (URL typically contains '/orders/' followed "
    "by digits or an order ID). Return ONLY the URL, nothing else. "
    "If the amount is not visible on this page, return null."
)

_ORDER_DETAIL_PROMPT = """\
This is a Target order detail or receipt page. Extract all purchased items and any discounts.
Return ONLY a JSON object:
{
  "items": [
    {"name": "short name 3-5 words", "unit_price": 7.99, "qty": 1},
    {"name": "short name", "unit_price": 6.99, "qty": 2}
  ],
  "discounts": [
    {"label": "Target Circle Card 5%", "amount": 3.24},
    {"label": "Coupon", "amount": 1.00}
  ]
}
Rules:
- name: 3-5 words max. Keep brand + key product descriptor. Drop size/weight/count/color/age suffixes.
  Examples:
    "Jeni's Buttercream Birthday Cake Frozen Ice Cream - 16oz"  → "Jeni's Buttercream Birthday Cake"
    "Jeni's Frozen Double Dough Ice Cream - 16oz"               → "Jeni's Double Dough"
    "Talenti Madagascan Vanilla Bean Gelato - 16oz"             → "Talenti Vanilla Bean Gelato"
    "Vital Farms Organic Pasture-Raised Grade A Large Eggs"     → "Vital Farms Organic Eggs"
    "10ct Markers Broad Tip Classic Colors - Mondo Llama™"      → "Mondo Llama Markers"
    "6pk 9\"x12\" Canvas Boards - Mondo Llama™"                → "Mondo Llama Canvas Boards"
    "Goldfish Cheddar Cheese Crackers Bag - 6.6oz"              → "Goldfish Cheddar Crackers"
    "Toddler Girls' Gingham Knit Dress - Cat & Jack™ Blue 3T"   → "Cat & Jack Toddler Dress"
    "Baby Girls' Gingham Knit Dress - Cat & Jack™ Blue 12M"     → "Cat & Jack Baby Dress"
- unit_price: price for ONE unit (when shown as "$X.XX each", that's the unit price).
  If qty=2 and total shown is $1.00, unit_price=0.50.
- discounts: every line in the Discounts or Savings section. amount is a positive number.
  Common labels: "Target Circle Card 5%", "Target Circle", coupon names, etc.
- Do NOT include Fulfillment/Shipping, Tax, Subtotal, or Total as items or discounts.
"""


def _screenshot_b64(page: Page) -> str:
    return base64.standard_b64encode(page.screenshot(full_page=True)).decode()


def _vision(img_b64: str, prompt: str, extra_text: str = "") -> str:
    client = anthropic.Anthropic()
    model = config.env("OCR_MODEL", "claude-haiku-4-5")
    content: list = [
        {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": img_b64}},
    ]
    if extra_text:
        content.append({"type": "text", "text": f"Page text:\n\n{extra_text}\n\n---\n\n{prompt}"})
    else:
        content.append({"type": "text", "text": prompt})
    msg = client.messages.create(
        model=model, max_tokens=1024,
        messages=[{"role": "user", "content": content}],
    )
    return "".join(b.text for b in msg.content if b.type == "text").strip()


def _kill_profile_locks(profile_dir: str) -> None:
    profile_name = Path(profile_dir).name
    try:
        subprocess.run(
            ["powershell", "-Command",
             f"Get-WmiObject Win32_Process -Filter \"Name='chrome.exe'\" "
             f"| Where-Object {{ $_.CommandLine -like '*{profile_name}*' }} "
             f"| ForEach-Object {{ Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }}"],
            capture_output=True, timeout=15,
        )
    except Exception:
        pass
    for lock in ("SingletonLock", "lockfile"):
        try:
            (Path(profile_dir) / lock).unlink(missing_ok=True)
        except OSError:
            pass
    time.sleep(2)


def _launch_ctx(pw):
    profile_dir = config.env("TARGET_PROFILE_DIR", "")
    if not profile_dir:
        raise RuntimeError("TARGET_PROFILE_DIR not set in config/.env.")
    headless = config.env("TARGET_HEADLESS", "true").lower() != "false"
    _kill_profile_locks(profile_dir)
    return pw.chromium.launch_persistent_context(
        user_data_dir=profile_dir,
        channel="chrome",
        headless=headless,
        args=["--disable-blink-features=AutomationControlled"],
        ignore_default_args=["--enable-automation"],
    )


def _is_login_page(page: Page) -> bool:
    url = page.url.lower()
    return any(p in url for p in _LOGIN_PATTERNS)


def _dom_find_order_link(page: Page, amount_str: str) -> str | None:
    """Find order URL by pairing 'View purchase' links (DOM) with amounts (inner_text).

    Target renders order prices in a way createTreeWalker misses (CSS/React portals),
    but page.inner_text() does see them. The page text pattern for each order is:
        [date]
        View purchase       <- corresponds to the N-th /orders/<id> link in DOM order
        $XX.XX
        #order-number
        [status]
    """
    links: list[str] = page.evaluate("""
        () => [...document.querySelectorAll('a[href*="/orders/"]')]
              .map(a => a.href)
              .filter(h => /\\/orders\\/(\\d{10,}|stores\\/)/.test(h))
    """)
    if not links:
        return None

    body_text = page.inner_text("body")
    lines = [ln.strip() for ln in body_text.splitlines() if ln.strip()]

    link_idx = 0
    for i, line in enumerate(lines):
        if line.lower() == "view purchase":
            if i + 1 < len(lines):
                next_line = lines[i + 1]
                if next_line == amount_str or next_line.startswith(amount_str):
                    if link_idx < len(links):
                        return links[link_idx]
            link_idx += 1

    return None


def _try_switch_to_instore_tab(page: Page) -> bool:
    """Click the In-store tab via JS to bypass any overlay intercepting pointer events."""
    try:
        clicked: bool = page.evaluate("""
            () => {
                const tabs = [...document.querySelectorAll('[role="tab"]')];
                const tab = tabs.find(t =>
                    /in.?store/i.test(t.innerText || t.textContent || '')
                );
                if (tab) { tab.click(); return true; }
                return false;
            }
        """)
        if clicked:
            try:
                page.wait_for_load_state("networkidle", timeout=8_000)
            except Exception:
                pass
            time.sleep(3)
            return True
    except Exception:
        pass
    return False


def _find_order_url(page: Page, amount_dollars: float) -> str | None:
    """Navigate to Target orders and return the detail URL for the matching order amount."""
    page.goto(TARGET_ORDERS_URL, wait_until="load", timeout=60_000)
    time.sleep(4)

    if _is_login_page(page):
        raise RuntimeError(
            "Target session expired. Run `python -m src.main target-enrich --setup` to log in."
        )

    amount_str = f"${amount_dollars:.2f}"

    # 1. Try Online orders tab (default).
    url = _dom_find_order_link(page, amount_str)
    if url:
        return url

    page_text = page.inner_text("body")
    resp = _vision(_screenshot_b64(page), _FIND_ORDER_PROMPT.format(amount_str=amount_str), extra_text=page_text)
    if resp and resp.lower() not in ("null", "none", "") and "http" in resp:
        return resp.strip()

    # 2. Try In-store / Purchases tab.
    if _try_switch_to_instore_tab(page):
        url = _dom_find_order_link(page, amount_str)
        if url:
            return url
        page_text = page.inner_text("body")
        resp = _vision(_screenshot_b64(page), _FIND_ORDER_PROMPT.format(amount_str=amount_str), extra_text=page_text)
        if resp and resp.lower() not in ("null", "none", "") and "http" in resp:
            return resp.strip()

    return None


def _extract_order_details(page: Page, order_url: str) -> dict:
    """Navigate to the order detail page and extract items + discounts via Claude vision."""
    page.goto(order_url, wait_until="load", timeout=60_000)
    time.sleep(3)

    if _is_login_page(page):
        raise RuntimeError("Target session expired mid-enrichment.")

    page_text = page.inner_text("body")
    raw = _vision(_screenshot_b64(page), _ORDER_DETAIL_PROMPT, extra_text=page_text)

    if raw.startswith("```"):
        raw = raw.split("```", 2)[1]
        if raw.startswith("json"):
            raw = raw[4:]
    start, end = raw.find("{"), raw.rfind("}")
    if start == -1:
        raise ValueError(f"No JSON from Claude: {raw!r}")
    return json.loads(raw[start:end + 1])


def _build_subtransactions(
    items: list[dict],
    discounts: list[dict],
    total_millis: int,
) -> tuple[list[dict] | None, str | None]:
    """Return (subtransactions, memo) — exactly one is non-None.

    Rules:
    - 1 item + only Target Circle Card discount(s) → memo = item name (net amount already correct)
    - All other cases → subtransactions:
        * Items at full price (unit_price * qty)
        * "#member" inflow for Target Circle Card discount(s) when 2+ items
        * Separate inflow per non-Circle discount regardless of item count
    """
    member_memo = config.env("YNAB_DISCOUNT_MEMO", "#member") or "#member"

    tc_discounts = [d for d in discounts if "target circle" in d["label"].lower()]
    other_discounts = [d for d in discounts if "target circle" not in d["label"].lower()]

    # Single item, no non-Circle discounts → just a memo (amount already nets discount)
    if len(items) == 1 and not other_discounts:
        item = items[0]
        qty = item.get("qty", 1)
        name = item["name"]
        if qty > 1:
            name = f"{name} ({qty})"
        return None, name

    # Build subtransaction list
    subs: list[dict] = []
    for item in items:
        qty = item.get("qty", 1)
        amt = -int(round(item["unit_price"] * qty * 1000))
        name = item["name"]
        if qty > 1:
            name = f"{name} ({qty})"
        subs.append({"amount": amt, "memo": name})

    # "#member" for Target Circle Card (only when 2+ items)
    if tc_discounts and len(items) >= 2:
        tc_total = sum(d["amount"] for d in tc_discounts)
        subs.append({"amount": int(round(tc_total * 1000)), "memo": member_memo})

    # Other discounts always get their own labeled inflow line
    for d in other_discounts:
        subs.append({"amount": int(round(d["amount"] * 1000)), "memo": d["label"]})

    # Absorb any rounding drift in the last outflow subtransaction
    allocated = sum(s["amount"] for s in subs)
    diff = total_millis - allocated
    if diff:
        for i in range(len(subs) - 1, -1, -1):
            if subs[i]["amount"] < 0:
                subs[i]["amount"] += diff
                break

    return subs, None


def setup_login() -> None:
    """Open a visible browser window so the user can log in to Target."""
    profile_dir = config.env("TARGET_PROFILE_DIR", "")
    if not profile_dir:
        raise RuntimeError("Set TARGET_PROFILE_DIR in config/.env before running --setup.")
    print(f"Opening browser with profile: {profile_dir}")
    _kill_profile_locks(profile_dir)
    with sync_playwright() as pw:
        ctx = pw.chromium.launch_persistent_context(
            user_data_dir=profile_dir,
            channel="chrome",
            headless=False,
            args=["--disable-blink-features=AutomationControlled"],
            ignore_default_args=["--enable-automation"],
        )
        page = ctx.new_page()
        page.add_init_script(
            "Object.defineProperty(navigator, 'webdriver', {get: () => undefined})"
        )
        page.goto(TARGET_ORDERS_URL, wait_until="load", timeout=30_000)
        print("Log in to Target in the browser window. Waiting up to 4 hours...")
        for _ in range(480):  # up to 4 h (30 s intervals)
            time.sleep(30)
            try:
                if not _is_login_page(page):
                    print(f"Signed in — session saved. (url: {page.url})")
                    break
            except Exception:
                break
        else:
            print("Login window timed out after 4 hours.")
        try:
            ctx.close()
        except Exception:
            pass


def enrich(dry_run: bool = False) -> list[str]:
    """Find unenriched Target YNAB transactions and populate them with order line items."""
    profile_dir = config.env("TARGET_PROFILE_DIR", "")
    if not profile_dir:
        raise RuntimeError(
            "TARGET_PROFILE_DIR not set in config/.env. "
            "Set it and run `python -m src.main target-enrich --setup` once to log in."
        )
    headless = config.env("TARGET_HEADLESS", "true").lower() != "false"

    budget = _ynab._budget_id()
    all_txns = _ynab._api("GET", f"/budgets/{budget}/transactions")["data"]["transactions"]
    payees = {p["id"]: p["name"] for p in _ynab._active_payees()}

    unenriched = [
        t for t in all_txns
        if "target" in (payees.get(t.get("payee_id")) or t.get("payee_name") or "").lower()
        and not t.get("deleted")
        and t.get("amount", 0) < 0
        and not t.get("memo")
        and not t.get("subtransactions")
    ]
    # Most-recent first.
    unenriched.sort(key=lambda t: t.get("date", ""), reverse=True)

    if not unenriched:
        return ["No unenriched Target transactions found."]

    results: list[str] = []
    with sync_playwright() as pw:
        ctx = pw.chromium.launch_persistent_context(
            user_data_dir=profile_dir,
            channel="chrome",
            headless=headless,
            args=["--disable-blink-features=AutomationControlled"],
            ignore_default_args=["--enable-automation"],
        )
        page = ctx.new_page()
        page.add_init_script(
            "Object.defineProperty(navigator, 'webdriver', {get: () => undefined})"
        )
        try:
            for txn in unenriched:
                amount_dollars = abs(txn["amount"]) / 1000.0
                txn_id = txn["id"]
                try:
                    order_url = _find_order_url(page, amount_dollars)
                    if not order_url:
                        results.append(f"${amount_dollars:.2f}: no matching Target order found")
                        continue

                    details = _extract_order_details(page, order_url)
                    items = details.get("items") or []
                    discounts = details.get("discounts") or []

                    if not items:
                        results.append(f"${amount_dollars:.2f}: Claude returned no items")
                        continue

                    subs, memo = _build_subtransactions(items, discounts, txn["amount"])

                    update: dict = {
                        "account_id": txn["account_id"],
                        "date": txn["date"],
                        "amount": txn["amount"],
                        "cleared": txn.get("cleared", "uncleared"),
                        "approved": txn.get("approved", False),
                    }
                    if txn.get("payee_id"):
                        update["payee_id"] = txn["payee_id"]
                    elif txn.get("payee_name"):
                        update["payee_name"] = txn["payee_name"]

                    if subs is not None:
                        update["subtransactions"] = subs
                    else:
                        update["memo"] = memo

                    if not dry_run:
                        _ynab._api(
                            "PUT",
                            f"/budgets/{budget}/transactions/{txn_id}",
                            {"transaction": update},
                        )

                    if subs:
                        summary = " | ".join(
                            f"{s['memo']} ${abs(s['amount'])/1000:.2f}" for s in subs
                        )
                    else:
                        summary = memo or ""
                    tag = " [dry-run]" if dry_run else ""
                    results.append(f"${amount_dollars:.2f} ({txn['date']}): {summary}{tag}")

                except Exception as exc:  # noqa: BLE001
                    results.append(f"${amount_dollars:.2f}: ERROR {type(exc).__name__}: {exc}")
        finally:
            ctx.close()

    return results
