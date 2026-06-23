"""Import Starbucks card transaction history into YNAB."""
from __future__ import annotations

import re
import subprocess
import time
from datetime import datetime
from pathlib import Path

from playwright.sync_api import Page, sync_playwright

from . import config
from . import ynab as _ynab

STARBUCKS_URL = "https://www.starbucks.com/account/history"

# Order type markers from the Starbucks history SPA.
_ORDER_TYPES = {"in-store order", "mobile order", "order"}

# "for June 22, 2026 at 11:01 AM" — date is group 1
_FOR_DATE_RE = re.compile(r"^for ([A-Za-z]+ \d{1,2}, \d{4})", re.IGNORECASE)

# Bare amount line like "$12.00" — no leading "+" (reloads have "+$100.00")
_BARE_AMOUNT_RE = re.compile(r"^\$(\d[\d,]*\.\d{2})$")

_DATE_FMTS = ["%B %d, %Y", "%b %d, %Y", "%b. %d, %Y"]


def _parse_date(s: str) -> str:
    s = s.strip().rstrip(",")
    for fmt in _DATE_FMTS:
        try:
            return datetime.strptime(s, fmt).strftime("%Y-%m-%d")
        except ValueError:
            pass
    raise ValueError(f"Cannot parse Starbucks date: {s!r}")


def _parse_transactions(body: str) -> list[dict]:
    """Walk the page text line-by-line; collect (date, amount_millis) for each order."""
    lines = [ln.strip() for ln in body.splitlines()]
    results: list[dict] = []
    i = 0
    while i < len(lines):
        line = lines[i]
        if line.lower() in _ORDER_TYPES:
            # Scan the next few lines for "for [date] at [time]"
            date = None
            for j in range(i + 1, min(i + 6, len(lines))):
                m = _FOR_DATE_RE.match(lines[j])
                if m:
                    try:
                        date = _parse_date(m.group(1))
                    except ValueError:
                        pass
                    break
            if date is None:
                i += 1
                continue
            # Scan the next 20 lines for the first bare "$X.XX" amount.
            for k in range(i + 1, min(i + 20, len(lines))):
                am = _BARE_AMOUNT_RE.match(lines[k])
                if am:
                    millis = -int(round(float(am.group(1).replace(",", "")) * 1000))
                    results.append({"date": date, "amount_millis": millis})
                    break
        i += 1
    return results


def _kill_profile_locks(profile_dir: str) -> None:
    profile_name = Path(profile_dir).name
    try:
        subprocess.run(
            ["powershell", "-Command",
             f"Get-WmiObject Win32_Process -Filter \"Name='chrome.exe'\" "
             f"| Where-Object {{ $_.CommandLine -like '*{profile_name}*' }} "
             f"| ForEach-Object {{ Stop-Process -Id $_.ProcessId -Force "
             f"-ErrorAction SilentlyContinue }}"],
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
    profile_dir = config.env("STARBUCKS_PROFILE_DIR", "")
    if not profile_dir:
        raise RuntimeError(
            "STARBUCKS_PROFILE_DIR not set in config/.env. "
            "Run `python -m src.main starbucks --setup` to log in first."
        )
    headless = (
        config.env("STARBUCKS_HEADLESS", config.env("HEADLESS", "false")).lower() != "false"
    )
    _kill_profile_locks(profile_dir)
    return pw.chromium.launch_persistent_context(
        user_data_dir=profile_dir,
        channel="chrome",
        headless=headless,
        args=["--disable-blink-features=AutomationControlled"],
        ignore_default_args=["--enable-automation"],
    )


def _is_login_page(page: Page) -> bool:
    """Detect the Starbucks login form by its field labels, not nav links."""
    try:
        body = page.inner_text("body", timeout=5_000)
        return (
            "username or email address" in body.lower()
            or "forgot your password?" in body.lower()
        )
    except Exception:
        return False


def _scrape_transactions(page: Page) -> list[dict]:
    """Navigate to transaction history and return parsed rows."""
    page.goto(STARBUCKS_URL, wait_until="load", timeout=60_000)
    time.sleep(6)

    if _is_login_page(page):
        raise RuntimeError(
            "Starbucks session expired — run `python -m src.main starbucks --setup` to log in again."
        )

    # Scroll to load any lazy-rendered transactions.
    for _ in range(5):
        page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
        time.sleep(1)

    body = page.inner_text("body")
    results = _parse_transactions(body)

    if not results:
        debug_path = Path(config.ROOT) / "starbucks_debug_pagetext.txt"
        debug_path.write_text(body, encoding="utf-8")
        print(f"    [starbucks] no transactions parsed — raw page text saved to {debug_path.name}")

    return results


def _existing_txn_keys(budget: str, account_id: str) -> dict[str, int]:
    """Return a mapping of 'date|millis' -> count of existing YNAB transactions."""
    txns = _ynab._api(
        "GET", f"/budgets/{budget}/accounts/{account_id}/transactions"
    )["data"]["transactions"]
    counts: dict[str, int] = {}
    for t in txns:
        if t.get("deleted"):
            continue
        key = f"{t['date']}|{t['amount']}"
        counts[key] = counts.get(key, 0) + 1
    return counts


def run_import(account_id: str, dry_run: bool = False, since: str = "") -> list[str]:
    """Scrape Starbucks history and post new order transactions to YNAB.

    Reloads (card top-ups) are skipped — they are transfers, not spending.
    """
    since_date = since or config.env("STARBUCKS_IMPORT_SINCE", "")
    budget = _ynab._budget_id()
    category_id = config.env("STARBUCKS_CATEGORY_ID", "")
    payees = _ynab._active_payees()
    starbucks_payee = _ynab._fuzzy_pick("Starbucks", payees, 60)
    payee_id = starbucks_payee["id"] if starbucks_payee else None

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
        return ["No Starbucks transactions found (check starbucks_debug_pagetext.txt if unexpected)."]

    # Date-gate; reloads are already excluded by _parse_transactions (only picks order blocks).
    orders = [t for t in transactions if not since_date or t["date"] >= since_date]
    if not orders:
        return ["No new Starbucks orders after the import cutoff date."]

    from collections import Counter

    # How many times each date|amount appears in the scrape vs. already in YNAB.
    existing_counts = _existing_txn_keys(budget, account_id)
    scraped_counts = Counter(f"{t['date']}|{t['amount_millis']}" for t in orders)
    posted_this_run: Counter = Counter()

    results: list[str] = []
    for txn in orders:
        key = f"{txn['date']}|{txn['amount_millis']}"
        to_add = max(0, scraped_counts[key] - existing_counts.get(key, 0))
        if posted_this_run[key] >= to_add:
            continue
        posted_this_run[key] += 1

        new_txn: dict = {
            "account_id": account_id,
            "date": txn["date"],
            "amount": txn["amount_millis"],
            "memo": "Starbucks Order",
            "cleared": "cleared",
            "approved": False,
        }
        if payee_id:
            new_txn["payee_id"] = payee_id
        else:
            new_txn["payee_name"] = "Starbucks"
        if category_id:
            new_txn["category_id"] = category_id

        if not dry_run:
            _ynab._api("POST", f"/budgets/{budget}/transactions", {"transaction": new_txn})

        tag = " [dry-run]" if dry_run else ""
        results.append(
            f"{txn['date']} {txn['amount_millis'] / 1000.0:+.2f} 'Starbucks Order'{tag}"
        )

    if not results:
        return ["All Starbucks orders already in YNAB."]
    return results


def setup_login() -> None:
    """Open Chrome so the user can log in to Starbucks."""
    profile_dir = config.env("STARBUCKS_PROFILE_DIR", "")
    if not profile_dir:
        raise RuntimeError("Set STARBUCKS_PROFILE_DIR in config/.env before running --setup.")
    print(f"Opening Chrome with profile: {profile_dir}")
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
        page.goto(STARBUCKS_URL, wait_until="load", timeout=30_000)
        print("Log in to Starbucks in the browser window. Waiting up to 5 minutes...")
        for _ in range(150):
            time.sleep(2)
            try:
                if not _is_login_page(page):
                    print("Signed in — session saved.")
                    break
            except Exception:
                break
        else:
            print("Timed out waiting for login. Re-run --setup if needed.")
        ctx.close()
