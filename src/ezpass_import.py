"""Import EZ-Pass DE toll transactions into YNAB."""
from __future__ import annotations

import re
import subprocess
import time
from datetime import datetime
from pathlib import Path

from playwright.sync_api import Page, sync_playwright

from . import config
from . import ynab as _ynab

EZPASS_URL = "https://acct.ezpassde.com/#/Home/Transaction"
_TRANSPONDER_RE = re.compile(r"Transponder[:\s]+([\d\s\-]+)", re.IGNORECASE)


def _is_login_page(page) -> bool:
    """EZ-Pass keeps the original URL even when showing the login form (Angular SPA),
    so we detect login state by page content instead of URL."""
    try:
        body = page.inner_text("body", timeout=5_000)
        return "Username *" in body or ("Password *" in body and "Login" in body)
    except Exception:
        return False
# Matches list rows in both comma-inline and multi-line (Angular SPA) formats:
#   "DMB / Delaware Memorial Br,  06/09/2026, 12:05:49 PM,  ($4.75),"   (inline)
#   "40W / Toll Zone 40 Westbound\n06/13/2026\n07:51:05 PM\n($6.49)"    (multi-line)
# Field separator is [,\n] so either a comma or a bare newline between fields works.
# Location is captured as a single line (no newlines), starting with a word char or '/'.
_ROW_RE = re.compile(
    r"^([\w/][^\n]*?)[,\n]\s*"           # location (single line)
    r"(\d{2}/\d{2}/\d{4})[,\n]\s*"       # date
    r"(\d{2}:\d{2}:\d{2}\s*(?:AM|PM))[,\n]\s*"  # time
    r"(\(\$[\d,.]+\))",                   # amount e.g. ($4.75)
    re.MULTILINE,
)


def _digits(s: str) -> str:
    return re.sub(r"\D", "", s)


def _car_name(transponder_id: str) -> str:
    honda = _digits(config.env("EZPASS_TRANSPONDER_HONDA", "") or "")
    scraped = _digits(transponder_id)
    if honda and scraped and scraped == honda:
        return config.env("EZPASS_CAR_HONDA", "Honda")
    return config.env("EZPASS_CAR_DEFAULT", "Kia")


def _parse_amount(s: str) -> int:
    """Return milliunit amount. Parentheses mean outflow (negative)."""
    negative = "(" in s
    millis = int(round(float(re.sub(r"[^\d.]", "", s)) * 1000))
    return -millis if negative else millis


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
    profile_dir = config.env("EZPASS_PROFILE_DIR", "")
    if not profile_dir:
        raise RuntimeError("EZPASS_PROFILE_DIR not set in config/.env.")
    headless = config.env("EZPASS_HEADLESS", config.env("HEADLESS", "false")).lower() != "false"
    _kill_profile_locks(profile_dir)
    return pw.chromium.launch_persistent_context(
        user_data_dir=profile_dir,
        channel="chrome",
        headless=headless,
        args=["--disable-blink-features=AutomationControlled"],
        ignore_default_args=["--enable-automation"],
    )


def _auto_login(page: Page) -> None:
    """Click through EZ-Pass login using Chrome's saved credentials."""
    # Give Chrome time to autofill username + password before we click.
    time.sleep(3)
    for _ in range(15):
        if not _is_login_page(page):
            return
        try:
            btn = page.locator("button[type='submit'], button:has-text('Login')").first
            btn.wait_for(state="visible", timeout=4_000)
            btn.click()
        except Exception:
            pass
        time.sleep(2)
    raise RuntimeError(
        "EZ-Pass auto-login failed — still on signin page. "
        "Run `python -m src.main ezpass --setup` to log in manually."
    )


def _set_date_filter(page: Page, label: str = "Last 30 Days") -> None:
    """Select the desired date range in the Display dropdown and click Filter.

    The E-ZPass SPA defaults to 'Last 7 Days'; we need at least 30 days to catch
    transactions that posted a week or more after the toll was taken.
    """
    try:
        # Check current value — if already correct, skip.
        body = page.inner_text("body", timeout=5_000)
        if label in body:
            # Already showing the right range; click Filter anyway to refresh.
            filter_btn = page.get_by_role("button", name="Filter")
            if filter_btn.count():
                filter_btn.first.click()
                time.sleep(3)
            return

        # Open the Display dropdown (mat-select or native select).
        display_sel = page.locator("mat-select, select").first
        display_sel.click()
        time.sleep(1)

        # Pick the matching option.
        option = page.get_by_role("option", name=label)
        if not option.count():
            option = page.get_by_text(label)
        option.first.click()
        time.sleep(1)

        # Click the Filter button to apply.
        page.get_by_role("button", name="Filter").first.click()
        time.sleep(4)
    except Exception as exc:
        print(f"    [ezpass] could not set date filter to '{label}': {exc}")


def _scrape_transactions(page: Page) -> list[dict]:
    page.goto(EZPASS_URL, wait_until="load", timeout=60_000)
    time.sleep(4)

    if _is_login_page(page):
        print("  EZ-Pass session expired — attempting auto-login...")
        _auto_login(page)
        page.goto(EZPASS_URL, wait_until="load", timeout=60_000)
        time.sleep(6)

    _set_date_filter(page, "Last 30 Days")

    transactions = _parse_with_transponders(page)
    if not transactions:
        time.sleep(6)
        transactions = _parse_with_transponders(page)
    return transactions


def _parse_with_transponders(page: Page) -> list[dict]:
    """Parse the transaction list, clicking each row to read the transponder."""
    body = page.inner_text("body")
    rows = _ROW_RE.findall(body)
    if not rows:
        return []

    results = []
    for location, date_str, time_str, amount_str in rows:
        location = location.strip()
        time_str = time_str.strip()
        date = datetime.strptime(date_str, "%m/%d/%Y").strftime("%Y-%m-%d")
        amount_millis = _parse_amount(amount_str)

        # Click the row to expand and reveal transponder.
        transponder = ""
        try:
            row_el = page.locator(f"text={location}").first
            row_el.click()
            time.sleep(1)
            detail = page.inner_text("body")
            tm = _TRANSPONDER_RE.search(detail)
            if tm:
                transponder = tm.group(1).strip()
            row_el.click()  # collapse
            time.sleep(0.3)
        except Exception:
            pass

        results.append({
            "date": date,
            "time": time_str,
            "amount_millis": amount_millis,
            "location": location,
            "transponder": transponder,
        })

    return results


def _existing_txn_keys(budget: str, account_id: str) -> set[str]:
    """Return dedup keys for existing YNAB transactions.

    New format memo: "Honda - DMB / Delaware Memorial Br @ 08:28:10 PM"
      → key "2026-06-13|-4750|DMB / Delaware Memorial Br @ 08:28:10 PM"
    Legacy format memo (no time): "Honda - DMB / Delaware Memorial Br"
      → key "2026-06-13|-4750|DMB / Delaware Memorial Br"

    Both forms are stored so old transactions are still de-duped.
    """
    txns = _ynab._api(
        "GET", f"/budgets/{budget}/accounts/{account_id}/transactions"
    )["data"]["transactions"]
    keys = set()
    for t in txns:
        if t.get("deleted"):
            continue
        memo = (t.get("memo") or "").strip()
        location_part = memo.split(" - ", 1)[-1] if " - " in memo else memo
        keys.add(f"{t['date']}|{t['amount']}|{location_part}")
    return keys


def run_import(account_id: str, dry_run: bool = False) -> list[str]:
    """Scrape EZ-Pass DE and post new toll transactions to YNAB."""
    budget = _ynab._budget_id()
    payees = _ynab._active_payees()
    existing_keys = _existing_txn_keys(budget, account_id)
    since_date = config.env("EZPASS_IMPORT_SINCE", "")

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
        return ["No EZ-Pass toll transactions found."]

    ezpass_payee = _ynab._fuzzy_pick("E-ZPass", payees, 60)
    payee_id = ezpass_payee["id"] if ezpass_payee else None

    results: list[str] = []
    seen_in_this_run: set[str] = set()  # prevent within-run duplicates
    for txn in transactions:
        if since_date and txn["date"] < since_date:
            continue
        car = _car_name(txn["transponder"]) if txn["transponder"] else config.env("EZPASS_CAR_DEFAULT", "Kia")
        location_with_time = f"{txn['location']} @ {txn['time']}"
        memo = f"{car} - {location_with_time}"
        # Primary key includes time → uniquely identifies each toll pass even if same
        # location/amount/date (e.g. two bridge crossings in one day).
        key = f"{txn['date']}|{txn['amount_millis']}|{location_with_time}"
        # Legacy key (no time) covers transactions imported before this change.
        legacy_key = f"{txn['date']}|{txn['amount_millis']}|{txn['location']}"
        if key in existing_keys or legacy_key in existing_keys or key in seen_in_this_run:
            continue
        seen_in_this_run.add(key)

        new_txn: dict = {
            "account_id": account_id,
            "date": txn["date"],
            "amount": txn["amount_millis"],
            "memo": memo,
            "cleared": "cleared",
            "approved": False,
        }
        if payee_id:
            new_txn["payee_id"] = payee_id
        else:
            new_txn["payee_name"] = "E-ZPass"

        if not dry_run:
            _ynab._api("POST", f"/budgets/{budget}/transactions", {"transaction": new_txn})

        tag = " [dry-run]" if dry_run else ""
        results.append(
            f"{txn['date']} {txn['amount_millis'] / 1000.0:+.2f} {memo!r}{tag}"
        )

    if not results:
        return ["All EZ-Pass transactions already in YNAB."]
    return results


def setup_login() -> None:
    """Open Chrome so the user can log in to EZ-Pass DE."""
    profile_dir = config.env("EZPASS_PROFILE_DIR", "")
    if not profile_dir:
        raise RuntimeError("Set EZPASS_PROFILE_DIR in config/.env before running --setup.")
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
        page.goto(EZPASS_URL, wait_until="load", timeout=30_000)
        print("Log in to EZ-Pass in the browser window. Waiting up to 5 minutes...")
        for _ in range(150):
            time.sleep(2)
            try:
                if not _is_login_page(page):
                    print("Signed in — session saved.")
                    break
            except Exception:
                break
        else:
            print("Timed out. Re-run --setup if needed.")
        ctx.close()
