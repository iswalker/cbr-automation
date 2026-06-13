"""Import transactions from PayPal activities into YNAB."""
from __future__ import annotations

import json
import re
import time
from datetime import datetime

from playwright.sync_api import Page, sync_playwright

from . import config
from . import ynab as _ynab

PAYPAL_ACTIVITIES_URL = "https://www.paypal.com/myaccount/activities"

# Match threshold for fuzzy payee lookup — lower than account matching
# since payee names like "AMAZON" vs "Amazon.com" need to connect.
_PAYEE_THRESHOLD = 60


def _launch_ctx(pw):
    profile_dir = config.env("PAYPAL_PROFILE_DIR", "")
    if not profile_dir:
        raise RuntimeError(
            "PAYPAL_PROFILE_DIR not set in config/.env. "
            "Run `python -m src.main paypal-setup` to log in."
        )
    headless = config.env("PAYPAL_HEADLESS", config.env("AMAZON_HEADLESS", "true")).lower() != "false"
    return pw.chromium.launch_persistent_context(
        user_data_dir=profile_dir,
        channel="chrome",
        headless=headless,
        args=["--disable-blink-features=AutomationControlled"],
        ignore_default_args=["--enable-automation"],
    )


def _scrape_transactions(page: Page) -> list[dict]:
    """Return a list of {date, amount_millis, description} dicts from the activities page."""
    page.goto(PAYPAL_ACTIVITIES_URL, wait_until="load", timeout=60_000)
    time.sleep(6)

    url = page.url.lower()
    if "signin" in url or "login" in url or "auth" in url:
        raise RuntimeError(
            "PayPal session expired. Run `python -m src.main paypal --setup` to log in again."
        )

    # Parse the rendered page text directly — more reliable than CSS selectors.
    text = page.inner_text("body")
    results = _parse_inner_text(text)
    if results:
        return results

    # Give the page extra time in case of slow JS rendering, then retry once.
    time.sleep(6)
    text = page.inner_text("body")
    results = _parse_inner_text(text)
    if results:
        return results

    # Last resort: Claude vision on a full-page screenshot.
    return _parse_with_vision(page)


def _parse_inner_text(text: str) -> list[dict]:
    """Parse PayPal's activity page inner_text.

    Each transaction block looks like:
        MERCHANT NAME
        −$66.48   (or +$350.00)
        Jun 12 . Payment - PayPal Debit Mastercard x-9881
        (optional: 332 points)
    """
    # Unicode minus (−) used by PayPal for outflows; also handle plain '-'.
    amount_re = re.compile(r'^[−\-+]?\$[\d,]+\.\d{2}$')
    date_re = re.compile(
        r'^(Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)\s+(\d{1,2})(?:,?\s*(\d{4}))?\s*[.\-]'
    )

    lines = [l.strip() for l in text.splitlines() if l.strip()]
    results = []
    now = datetime.now()
    i = 0

    while i < len(lines) - 2:
        amount_line = lines[i + 1]
        amount_norm = amount_line.replace('−', '-')
        if not amount_re.match(amount_norm):
            i += 1
            continue

        date_m = date_re.match(lines[i + 2])
        if not date_m:
            i += 1
            continue

        month_str, day_str, year_str = date_m.group(1), date_m.group(2), date_m.group(3)
        month = datetime.strptime(month_str, "%b").month
        day = int(day_str)
        year = int(year_str) if year_str else now.year
        # Dates from late December showing up in January belong to the prior year.
        if not year_str and month > now.month:
            year -= 1

        amount_str = amount_norm.replace('$', '').replace(',', '')
        try:
            amount_float = float(amount_str)
        except ValueError:
            i += 1
            continue

        results.append({
            "date": f"{year}-{month:02d}-{day:02d}",
            "amount_millis": int(round(amount_float * 1000)),
            "description": lines[i],
        })
        i += 3

    return results


def _parse_with_vision(page: Page) -> list[dict]:
    """Use Claude vision to extract transactions when DOM scraping yields nothing."""
    import base64
    import anthropic

    img_b64 = base64.standard_b64encode(page.screenshot(full_page=True)).decode()
    client = anthropic.Anthropic()
    model = config.env("OCR_MODEL", "claude-haiku-4-5")
    prompt = (
        "This is a PayPal transactions/activity page. "
        "Extract all visible transactions and return ONLY a JSON array:\n"
        '[{"date": "YYYY-MM-DD", "amount": -32.92, "description": "Merchant Name"}, ...]\n'
        "amount is negative for outflows, positive for inflows. No currency symbols."
    )
    msg = client.messages.create(
        model=model, max_tokens=2048,
        messages=[{"role": "user", "content": [
            {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": img_b64}},
            {"type": "text", "text": prompt},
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
    objs = json.loads(raw[start:end + 1])
    return [
        {
            "date": o["date"],
            "amount_millis": int(round(float(o["amount"]) * 1000)),
            "description": str(o.get("description", "PayPal")),
        }
        for o in objs if "date" in o and "amount" in o
    ]


def _existing_txn_keys(budget: str, account_id: str) -> set[str]:
    """Return a set of 'date|amount_millis' strings for existing transactions in the account."""
    txns = _ynab._api(
        "GET", f"/budgets/{budget}/accounts/{account_id}/transactions"
    )["data"]["transactions"]
    return {f"{t['date']}|{t['amount']}" for t in txns if not t.get("deleted")}


def run_import(account_id: str, dry_run: bool = False, since: str = "") -> list[str]:
    """Scrape PayPal activities and create new YNAB transactions for unseen entries.

    since: optional ISO date string (YYYY-MM-DD); skip transactions on or before this date.
    """
    budget = _ynab._budget_id()
    payees = _ynab._active_payees()
    existing_keys = _existing_txn_keys(budget, account_id)

    results: list[str] = []
    with sync_playwright() as pw:
        ctx = _launch_ctx(pw)
        page = ctx.new_page()
        page.add_init_script(
            "Object.defineProperty(navigator, 'webdriver', {get: () => undefined})"
        )
        try:
            transactions = _scrape_transactions(page)
        finally:
            ctx.close()

    if not transactions:
        return ["No transactions found on PayPal activities page."]

    if since:
        transactions = [t for t in transactions if t["date"] > since]

    for txn in transactions:
        key = f"{txn['date']}|{txn['amount_millis']}"
        if key in existing_keys:
            continue  # already imported

        # Fuzzy-match description against existing YNAB payees.
        match = _ynab._fuzzy_pick(txn["description"], payees, _PAYEE_THRESHOLD)
        payee_display = match["name"] if match else txn["description"]

        new_txn: dict = {
            "account_id": account_id,
            "date": txn["date"],
            "amount": txn["amount_millis"],
            "cleared": "uncleared",
            "approved": False,
        }
        if match:
            new_txn["payee_id"] = match["id"]
        else:
            new_txn["payee_name"] = txn["description"]

        if not dry_run:
            _ynab._api(
                "POST",
                f"/budgets/{budget}/transactions",
                {"transaction": new_txn},
            )

        amount_dollars = txn["amount_millis"] / 1000.0
        tag = " [dry-run]" if dry_run else ""
        results.append(
            f"{txn['date']} {amount_dollars:+.2f} -> {payee_display}{tag}"
        )

    if not results:
        return ["All PayPal transactions already in YNAB."]
    return results


def setup_login() -> None:
    """Open a Chrome window so the user can log in to PayPal."""
    profile_dir = config.env("PAYPAL_PROFILE_DIR", "")
    if not profile_dir:
        raise RuntimeError("Set PAYPAL_PROFILE_DIR in config/.env before running --setup.")
    login_patterns = ["signin", "login", "auth", "challenge"]
    print(f"Opening Chrome with profile: {profile_dir}")
    print("Log in to PayPal — browser will close automatically once signed in.")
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
        page.goto("https://www.paypal.com/signin")
        for _ in range(150):
            time.sleep(2)
            try:
                url = page.url.lower()
            except Exception:
                break
            if not any(p in url for p in login_patterns):
                print(f"Signed in — session saved.")
                break
        else:
            print("Timed out. Re-run --setup if needed.")
        ctx.close()
