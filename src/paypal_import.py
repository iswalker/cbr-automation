"""Import transactions from PayPal activities into YNAB."""
from __future__ import annotations

import json
import re
import subprocess
import time
from datetime import datetime
from pathlib import Path

from playwright.sync_api import Page, sync_playwright

from . import config
from . import ynab as _ynab

PAYPAL_ACTIVITIES_URL = "https://www.paypal.com/myaccount/activities"
PAYPAL_REWARDS_URL = "https://www.paypal.com/myaccount/rewards"

_PAYEE_THRESHOLD = 75  # minimum WRatio score to accept a payee match


def _clean_desc(desc: str) -> str:
    """Normalize a PayPal merchant description before fuzzy matching.

    Strips store/branch numbers, converts hyphens to spaces, and normalises
    apostrophe-like characters so "BB`S" matches "BB's".
    """
    desc = re.sub(r'\s*#\S+', '', desc)         # strip #5436, #11, etc.
    desc = re.sub(r'\s+[A-Z]-\w+$', '', desc)   # strip trailing codes like "L-w04"
    desc = desc.replace('-', ' ').replace('`', "'")
    return ' '.join(desc.split())


def _launch_ctx(pw):
    profile_dir = config.env("PAYPAL_PROFILE_DIR", "")
    if not profile_dir:
        raise RuntimeError(
            "PAYPAL_PROFILE_DIR not set in config/.env. "
            "Run `python -m src.main paypal-setup` to log in."
        )
    headless = config.env("PAYPAL_HEADLESS", config.env("AMAZON_HEADLESS", "true")).lower() != "false"
    _kill_profile_locks(profile_dir)
    return pw.chromium.launch_persistent_context(
        user_data_dir=profile_dir,
        channel="chrome",
        headless=headless,
        args=["--disable-blink-features=AutomationControlled"],
        ignore_default_args=["--enable-automation"],
    )


_LOGIN_PATTERNS = ["signin", "login", "auth", "challenge"]


def _kill_profile_locks(profile_dir: str) -> None:
    """Kill any Chrome processes using this profile and remove stale lock files."""
    profile_name = Path(profile_dir).name  # e.g. ".cbr-paypal-profile"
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


def _auto_login(page: Page) -> None:
    """Click through PayPal's email→Next→password→Login flow using Chrome's saved credentials.

    PayPal's login is two steps: email page (click Next) then password page (click Log In).
    Chrome autofill populates both fields, so we just need to submit each step.
    Gives up after ~30 s and raises if still on a login page.
    """
    for attempt in range(15):
        url = page.url.lower()
        if not any(p in url for p in _LOGIN_PATTERNS):
            return  # past auth
        try:
            btn = page.locator("button[type='submit']").first
            btn.wait_for(state="visible", timeout=4_000)
            btn.click()
        except Exception:
            pass
        time.sleep(2)
    raise RuntimeError(
        "PayPal auto-login failed — still on signin page after 30 s. "
        "Run `python -m src.main paypal --setup` to log in manually."
    )


def _scrape_transactions(page: Page) -> list[dict]:
    """Return a list of {date, amount_millis, description} dicts from the activities page."""
    page.goto(PAYPAL_ACTIVITIES_URL, wait_until="load", timeout=60_000)
    time.sleep(4)

    url = page.url.lower()
    if any(p in url for p in _LOGIN_PATTERNS):
        print("  PayPal session expired — attempting auto-login...")
        _auto_login(page)
        # Navigate to activities now that we're logged in.
        page.goto(PAYPAL_ACTIVITIES_URL, wait_until="load", timeout=60_000)
        time.sleep(6)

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

        # PayPal labels bank/ACH transfers in the detail line: "Transfer via Debit Card" etc.
        detail_line = lines[i + 2].lower()
        is_transfer = "transfer" in detail_line

        results.append({
            "date": f"{year}-{month:02d}-{day:02d}",
            "amount_millis": int(round(amount_float * 1000)),
            "description": lines[i],
            "is_transfer": is_transfer,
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
    accounts = _ynab._active_accounts()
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

        cleaned = _clean_desc(txn["description"])

        # If PayPal flagged this as a Transfer (e.g. ACH from a bank), match by first word
        # of the description against YNAB account names, then use that account's transfer payee.
        acct_match = None
        if txn.get("is_transfer"):
            first = cleaned.split()[0].lower() if cleaned else ""
            if first:
                candidates = [
                    a for a in accounts
                    if a["name"].lower().split()[0] == first and a.get("transfer_payee_id")
                ]
                if candidates:
                    acct_match = candidates[0]  # take first; names are specific enough

        if acct_match:
            payee_display = f"Transfer : {acct_match['name']}"
            new_txn: dict = {
                "account_id": account_id,
                "date": txn["date"],
                "amount": txn["amount_millis"],
                "cleared": "cleared",
                "approved": False,
                "payee_id": acct_match["transfer_payee_id"],
            }
        else:
            # Use the first word to avoid location-suffix false positives, but only if
            # it's long enough to be specific (short words like "WAL" partial-match anything).
            first_word = cleaned.split()[0] if cleaned else cleaned
            match_query = first_word if len(first_word) >= 4 else cleaned
            match = _ynab._fuzzy_pick(match_query, payees, _PAYEE_THRESHOLD)
            payee_display = match["name"] if match else txn["description"]
            new_txn = {
                "account_id": account_id,
                "date": txn["date"],
                "amount": txn["amount_millis"],
                "cleared": "cleared",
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


def redeem_rewards(dry_run: bool = False) -> list[str]:
    """Check PayPal rewards balance; if above PAYPAL_REWARDS_THRESHOLD redeem as cash
    and record an inflow YNAB transaction.

    Steps on the rewards page:
      Redeem -> Cash back -> enter points -> Redeem
    """
    account_id = config.env("PAYPAL_ACCOUNT_ID", "")
    category_id = config.env("PAYPAL_REWARDS_CATEGORY_ID", "")
    threshold = float(config.env("PAYPAL_REWARDS_THRESHOLD", "30"))
    memo = config.env("PAYPAL_REWARDS_MEMO", "#product")

    if not account_id:
        return ["paypal-rewards: PAYPAL_ACCOUNT_ID not set — skipped"]

    with sync_playwright() as pw:
        ctx = _launch_ctx(pw)
        page = ctx.new_page()
        page.add_init_script(
            "Object.defineProperty(navigator, 'webdriver', {get: () => undefined})"
        )
        try:
            page.goto(PAYPAL_REWARDS_URL, wait_until="load", timeout=60_000)
            time.sleep(4)

            if any(p in page.url.lower() for p in _LOGIN_PATTERNS):
                print("  PayPal session expired — attempting auto-login...")
                _auto_login(page)
                page.goto(PAYPAL_REWARDS_URL, wait_until="load", timeout=60_000)
                time.sleep(4)

            # --- Read points balance ------------------------------------------
            text = page.inner_text("body")
            pts_match = re.search(r'([\d,]+)\s+points?', text, re.IGNORECASE)
            if not pts_match:
                return ["paypal-rewards: could not find points balance on page"]

            points = int(pts_match.group(1).replace(",", ""))
            dollars = round(points / 100.0, 2)

            if dollars <= threshold:
                return [
                    f"paypal-rewards: {points:,} pts (${dollars:.2f}) "
                    f"at or below ${threshold:.2f} threshold — skipped"
                ]

            if dry_run:
                return [
                    f"paypal-rewards: {points:,} pts (${dollars:.2f}) "
                    f"would be redeemed [dry-run]"
                ]

            # Wait for the SPA to finish rendering before interacting.
            try:
                page.wait_for_load_state("networkidle", timeout=15_000)
            except Exception:
                pass
            time.sleep(2)

            # Use vision at each step so we aren't brittle against UI changes.
            import base64
            import anthropic as _anthropic

            def _screenshot_b64() -> str:
                return base64.standard_b64encode(page.screenshot()).decode()

            def _ask_vision(prompt: str) -> str:
                client = _anthropic.Anthropic()
                msg = client.messages.create(
                    model=config.env("OCR_MODEL", "claude-haiku-4-5"),
                    max_tokens=512,
                    messages=[{"role": "user", "content": [
                        {"type": "image", "source": {
                            "type": "base64", "media_type": "image/png",
                            "data": _screenshot_b64(),
                        }},
                        {"type": "text", "text": prompt},
                    ]}],
                )
                return "".join(b.text for b in msg.content if b.type == "text").strip()

            # --- Step 1: click "Redeem" ---------------------------------------
            try:
                redeem_btn = page.get_by_role("button", name=re.compile(r"^redeem$", re.IGNORECASE))
                redeem_btn.first.wait_for(state="visible", timeout=10_000)
                redeem_btn.first.click()
            except Exception:
                # Try any clickable element with "redeem" text
                page.locator("text=Redeem").first.click()
            time.sleep(3)

            # --- Step 2: click "Cash back" option -----------------------------
            try:
                cb = page.get_by_text(re.compile(r"cash\s*back", re.IGNORECASE))
                cb.first.wait_for(state="visible", timeout=8_000)
                cb.first.click()
            except Exception:
                vision_hint = _ask_vision(
                    "Look at this PayPal rewards redemption screen. "
                    "What is the exact text of the button or option I should click to select 'Cash back'? "
                    "Reply with ONLY the exact button text, nothing else."
                )
                if vision_hint:
                    page.get_by_text(re.compile(re.escape(vision_hint), re.IGNORECASE)).first.click()
                else:
                    return [
                        f"paypal-rewards: found {points:,} pts (${dollars:.2f}) but "
                        f"could not find Cash back option — redeem manually"
                    ]
            time.sleep(3)

            # --- Step 3: fill in the points amount ----------------------------
            inp = None
            for sel in (
                "input[type='number']",
                "input[type='text']",
                "input[type='tel']",
                "input:not([type='hidden']):not([type='checkbox']):not([type='radio'])",
            ):
                try:
                    loc = page.locator(sel).first
                    loc.wait_for(state="visible", timeout=5_000)
                    inp = loc
                    break
                except Exception:
                    continue
            if inp is None:
                return [
                    f"paypal-rewards: found {points:,} pts (${dollars:.2f}) but "
                    f"could not locate points input field — redeem manually at "
                    f"{PAYPAL_REWARDS_URL}"
                ]
            inp.click()
            inp.fill(str(points))
            time.sleep(1)

            # --- Step 4: confirm Redeem ---------------------------------------
            confirm_btns = page.get_by_role("button", name=re.compile(r"redeem", re.IGNORECASE))
            confirm_btns.last.click()
            time.sleep(5)

            # Verify: the balance should now show 0 or a success/confirmation message.
            page_after = page.inner_text("body")
            success_signals = ["success", "redeemed", "cash back added", "0 points", "thank you"]
            confirmed = any(s in page_after.lower() for s in success_signals)
            if not confirmed:
                return [
                    f"paypal-rewards: redeemed {points:,} pts (${dollars:.2f}) "
                    f"— confirmation unclear, check PayPal manually"
                ]

        finally:
            ctx.close()

    # --- Post YNAB inflow transaction -----------------------------------------
    budget = _ynab._budget_id()
    amount_millis = int(round(dollars * 1000))
    txn: dict = {
        "account_id": account_id,
        "date": datetime.today().strftime("%Y-%m-%d"),
        "amount": amount_millis,
        "cleared": "cleared",
        "approved": True,
        "memo": memo,
        "payee_id": "d1ca0191-f54d-474c-a6bf-2870e57f5e4d",  # PayPal payee
    }
    if category_id:
        txn["category_id"] = category_id
    _ynab._api("POST", f"/budgets/{budget}/transactions", {"transaction": txn})

    return [f"paypal-rewards: redeemed {points:,} pts -> +${dollars:.2f} YNAB inflow created"]


def setup_login() -> None:
    """Open a Chrome window so the user can log in to PayPal."""
    profile_dir = config.env("PAYPAL_PROFILE_DIR", "")
    if not profile_dir:
        raise RuntimeError("Set PAYPAL_PROFILE_DIR in config/.env before running --setup.")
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
        page.add_init_script(
            "Object.defineProperty(navigator, 'webdriver', {get: () => undefined})"
        )
        page.goto("https://www.paypal.com/signin", wait_until="load", timeout=30_000)
        time.sleep(2)
        if any(p in page.url.lower() for p in _LOGIN_PATTERNS):
            print("Attempting auto-login with saved credentials...")
            try:
                _auto_login(page)
                print("Signed in — session saved.")
            except RuntimeError:
                print("Auto-login failed. Please log in manually in the browser window.")
                # Fall back to polling for manual login.
                print("Waiting up to 4 hours for manual login...")
                for _ in range(480):  # up to 4 h (30 s intervals)
                    time.sleep(30)
                    try:
                        if not any(p in page.url.lower() for p in _LOGIN_PATTERNS):
                            print("Signed in — session saved.")
                            break
                    except Exception:
                        break
                else:
                    print("Login window timed out after 4 hours.")
        else:
            print("Already signed in — session is valid.")
        try:
            ctx.close()
        except Exception:
            pass
