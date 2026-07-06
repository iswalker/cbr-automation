"""Enrich Arcadia Power YNAB transactions with Delmarva utility bill details.

Trigger: YNAB transaction with payee matching "Arcadia" and no category assigned.
Flow:
  1. Find the uncategorized Arcadia Power transaction in YNAB.
  2. Navigate to Delmarva MyBillDetails, click "View Bill", download/capture the PDF.
  3. Parse the PDF with Claude to extract kWh, supply, delivery, gas, and total charges.
  4. Split the YNAB transaction into 4 subtransactions:
       - Electric supply (outflow)
       - Electric distribution & taxes (outflow)
       - Gas usage (outflow)
       - Solar #product credit (inflow = Delmarva total - what Arcadia charged)
"""
from __future__ import annotations

import base64
import email as _email_lib
import imaplib
import json
import re
import subprocess
import time
from datetime import datetime, timedelta
from pathlib import Path

import anthropic
from playwright.sync_api import sync_playwright

from . import config
from . import ynab as _ynab

DELMARVA_URL = (
    "https://secure.delmarva.com/MyAccount/MyBillUsage/pages/secure/MyBillDetails.aspx"
)


def _is_login_page(page) -> bool:
    try:
        # Detect actual login form — not URL or text (both false-positive on SSO redirects).
        has_password = page.locator("input[type='password']").count() > 0
        has_username = page.locator(
            "input[type='email'], input[type='text'][name*='user'], "
            "input[type='text'][name*='email'], input[name*='Username']"
        ).count() > 0
        return has_password and has_username
    except Exception:
        return False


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
    profile_dir = config.env("DELMARVA_PROFILE_DIR", "")
    if not profile_dir:
        raise RuntimeError("DELMARVA_PROFILE_DIR not set in config/.env.")
    headless = config.env("DELMARVA_HEADLESS", config.env("HEADLESS", "false")).lower() != "false"
    _kill_profile_locks(profile_dir)
    return pw.chromium.launch_persistent_context(
        user_data_dir=profile_dir,
        channel="chrome",
        headless=headless,
        args=["--disable-blink-features=AutomationControlled"],
        ignore_default_args=["--enable-automation"],
    )


def _download_bill_pdf(page) -> bytes:
    """Navigate to Delmarva bill page, click View Bill, return PDF bytes."""
    page.goto(DELMARVA_URL, wait_until="load", timeout=60_000)
    time.sleep(4)

    if _is_login_page(page):
        raise RuntimeError(
            "Delmarva session expired. "
            "Run `python -m src.main delmarva --setup` to log in."
        )

    tmp_path = config.INBOX_DIR / f"delmarva-bill-{int(time.time())}.pdf"

    # Case 1: "View Bill" triggers a file download.
    try:
        with page.expect_download(timeout=20_000) as dl_info:
            page.click("text=View Bill")
        dl_info.value.save_as(str(tmp_path))
        data = tmp_path.read_bytes()
        tmp_path.unlink(missing_ok=True)
        return data
    except Exception:
        pass

    # Case 2: PDF opens in a new browser tab — fetch via the existing session.
    try:
        with page.context.expect_page(timeout=20_000) as new_page_info:
            page.click("text=View Bill")
        pdf_page = new_page_info.value
        pdf_page.wait_for_load_state("domcontentloaded", timeout=30_000)
        time.sleep(2)
        pdf_url = pdf_page.url
        pdf_page.close()
        resp = page.context.request.get(pdf_url)
        return resp.body()
    except Exception:
        pass

    raise RuntimeError(
        "Could not download Delmarva bill PDF — "
        "'View Bill' not found or PDF not accessible."
    )


_BILL_PROMPT = """\
Extract these fields from this Delmarva utility bill PDF. Return ONLY a JSON object with no extra text:
{
  "kwh": <integer, total kWh consumption this billing period>,
  "supply_charges": <float, Electric Supply Charges from the Electric Charge Details section>,
  "gas_ccf": <string, gas usage e.g. "3 CCF">,
  "gas_total": <float, Service Period Total from Details of Your Gas Charges section>,
  "current_charges": <float, Current Charges total on the bill>
}
Return numbers only (no $ signs). If a field is absent use 0 or "0 CCF"."""


def parse_bill_pdf(pdf_bytes: bytes) -> dict:
    """Use Claude to extract charge details from a Delmarva PDF bill."""
    client = anthropic.Anthropic()
    model = config.env("OCR_MODEL", "claude-haiku-4-5")
    msg = client.messages.create(
        model=model,
        max_tokens=512,
        messages=[{
            "role": "user",
            "content": [
                {
                    "type": "document",
                    "source": {
                        "type": "base64",
                        "media_type": "application/pdf",
                        "data": base64.standard_b64encode(pdf_bytes).decode(),
                    },
                },
                {"type": "text", "text": _BILL_PROMPT},
            ],
        }],
    )
    raw = "".join(b.text for b in msg.content if b.type == "text").strip()
    if raw.startswith("```"):
        raw = raw.split("```", 2)[1]
        if raw.startswith("json"):
            raw = raw[4:]
    start, end = raw.find("{"), raw.rfind("}")
    return json.loads(raw[start:end + 1])


def _find_arcadia_txn() -> dict | None:
    """Return the most recent uncategorized Arcadia Power YNAB transaction (last 90 days)."""
    budget = _ynab._budget_id()
    since = (datetime.now() - timedelta(days=90)).strftime("%Y-%m-%d")
    txns = _ynab._api(
        "GET", f"/budgets/{budget}/transactions?since_date={since}"
    )["data"]["transactions"]
    payees = _ynab._active_payees()
    payee_by_id = {p["id"]: p["name"] for p in payees}
    candidates = [
        t for t in txns
        if not t.get("deleted")
        and not t.get("category_id")
        and "arcadia" in payee_by_id.get(
            t.get("payee_id", ""), t.get("payee_name") or ""
        ).lower()
    ]
    if not candidates:
        return None
    candidates.sort(key=lambda t: t["date"], reverse=True)
    return candidates[0]


def run_enrich_from_pdf(pdf_bytes: bytes, dry_run: bool = False) -> list[str]:
    """Parse a Delmarva bill PDF and split the matching Arcadia Power YNAB transaction."""
    cat = config.env("ENERGY_UTILITY_CATEGORY", "")
    if not cat:
        return ["ENERGY_UTILITY_CATEGORY not set in config/.env."]

    txn = _find_arcadia_txn()
    if not txn:
        return ["No uncategorized Arcadia Power transaction found in YNAB (last 90 days)."]

    txn_amount = abs(txn["amount"]) / 1000.0
    print(f"  Found Arcadia Power: ${txn_amount:.2f} on {txn['date']} (id={txn['id']})")

    print("  Parsing Delmarva bill PDF with Claude...")
    bill = parse_bill_pdf(pdf_bytes)
    kwh = int(bill["kwh"])
    supply = float(bill["supply_charges"])
    gas_ccf = str(bill["gas_ccf"])
    gas_total = float(bill["gas_total"])
    current_charges = float(bill["current_charges"])

    # Delivery = everything electric except supply; computed to avoid OCR summing errors.
    delivery = round(current_charges - supply - gas_total, 2)
    supply_rate = supply / kwh if kwh else 0.0
    solar_inflow = round(current_charges - txn_amount, 2)

    print(f"  Electric: {kwh}kWh, supply=${supply:.2f} ({supply_rate:.4f}/kWh), delivery=${delivery:.2f}")
    print(f"  Gas: {gas_ccf} = ${gas_total:.2f}")
    print(f"  Delmarva current=${current_charges:.2f}, Arcadia=${txn_amount:.2f}, solar credit=${solar_inflow:.2f}")

    subs = [
        {
            "amount": -int(round(supply * 1000)),
            "memo": f"{kwh}kWh - {supply_rate:.4f} supply rate",
            "category_id": cat,
        },
        {
            "amount": -int(round(delivery * 1000)),
            "memo": "Electric distribution & taxes",
            "category_id": cat,
        },
        {
            "amount": -int(round(gas_total * 1000)),
            "memo": gas_ccf,
            "category_id": cat,
        },
        {
            "amount": int(round(solar_inflow * 1000)),  # inflow = positive
            "memo": "Solar #product",
            "category_id": cat,
        },
    ]

    sub_total = sum(s["amount"] for s in subs)
    parent = txn["amount"]  # negative milliunits (outflow)
    if sub_total != parent:
        diff = (sub_total - parent) / 1000.0
        return [
            f"Sub-total ${sub_total / 1000:.2f} != parent ${parent / 1000:.2f} (off by {diff:+.2f}). "
            f"Verify bill PDF parsing — line items may not cover all charges."
        ]

    if not dry_run:
        budget = _ynab._budget_id()
        _ynab._api(
            "PUT",
            f"/budgets/{budget}/transactions/{txn['id']}",
            {"transaction": {"subtransactions": subs, "flag_color": "blue"}},
        )

    tag = " [dry-run]" if dry_run else ""
    return [
        f"Delmarva bill enriched{tag}: Arcadia Power ${txn_amount:.2f} on {txn['date']} -> 4 subtxns "
        f"[{kwh}kWh supply, delivery, {gas_ccf} gas, solar +${solar_inflow:.2f}] "
        f"(txn {txn['id']})"
    ]


def run_enrich(dry_run: bool = False) -> list[str]:
    # TODO: Re-enable browser automation once Delmarva SSO session persistence is resolved.
    # The Exelon/Azure B2C SSO flow (secure.exeloncorp.com) does not persist across
    # Chrome profile restarts. Use the email PDF path (run_enrich_from_pdf) instead:
    # forward the Delmarva bill PDF to the receipt inbox with "Enter to <account>".
    return [
        "Delmarva browser automation is currently disabled. "
        "Forward the Delmarva bill PDF to the receipt inbox with 'Enter to <account>' instead."
    ]


def _fetch_mfa_code() -> str | None:
    """Fetch the most recent 6-digit MFA code from Gmail (searches Delmarva/utility senders)."""
    host = config.env("IMAP_HOST", "imap.gmail.com")
    user = config.require_env("IMAP_USER")
    password = config.require_env("IMAP_PASSWORD")
    conn = imaplib.IMAP4_SSL(host)
    try:
        conn.login(user, password)
        conn.select("INBOX")
        # Try Delmarva-related senders first, then fall back to most recent unseen email.
        for search in (
            ["FROM", "delmarva"],
            ["FROM", "exeloncorp"],
            ["FROM", "pepco"],
            ["UNSEEN"],
        ):
            typ, data = conn.search(None, *search)
            if typ == "OK" and data[0]:
                ids = data[0].split()
                # Fetch the most recent matching message
                typ2, msg_data = conn.fetch(ids[-1], "(RFC822)")
                if typ2 != "OK":
                    continue
                msg = _email_lib.message_from_bytes(msg_data[0][1])
                body = ""
                for part in msg.walk():
                    ct = part.get_content_type()
                    if ct == "text/plain":
                        body = (part.get_payload(decode=True) or b"").decode("utf-8", errors="replace")
                        break
                    if ct == "text/html" and not body:
                        body = (part.get_payload(decode=True) or b"").decode("utf-8", errors="replace")
                # Find a standalone 6-digit number
                match = re.search(r'\b(\d{6})\b', body)
                if match:
                    return match.group(1)
        return None
    finally:
        try:
            conn.logout()
        except Exception:
            pass


def _is_mfa_page(page) -> bool:
    """Return True if the page has a 6-digit code entry field (MFA step)."""
    try:
        return page.locator(
            "input[maxlength='6'], "
            "input[autocomplete='one-time-code'], "
            "input[type='tel'][maxlength='6'], "
            "input[name*='code' i], "
            "input[placeholder*='code' i], "
            "input[placeholder*='digit' i]"
        ).count() > 0
    except Exception:
        return False


def setup_login() -> None:
    """Open Chrome so the user can log in to Delmarva.
    Handles MFA automatically: after credentials are submitted, waits ~30 s,
    fetches the 6-digit code from Gmail, and enters it in the browser.
    """
    profile_dir = config.env("DELMARVA_PROFILE_DIR", "")
    if not profile_dir:
        raise RuntimeError("Set DELMARVA_PROFILE_DIR in config/.env before running --setup.")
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
        page.goto(DELMARVA_URL, wait_until="load", timeout=30_000)
        print("Log in to Delmarva in the browser. Claude will auto-enter the MFA code once it arrives.")
        mfa_attempted = False
        for _ in range(480):  # up to 4 h (30 s intervals)
            time.sleep(30)
            try:
                on_login = _is_login_page(page)
                on_mfa = _is_mfa_page(page)

                if on_login:
                    # Still on username/password page — waiting for user.
                    continue

                if on_mfa and not mfa_attempted:
                    # User submitted credentials; MFA code field appeared.
                    # The 30 s sleep above already gave time for the email to arrive.
                    print("  MFA code field detected — fetching code from Gmail...")
                    code = _fetch_mfa_code()
                    if code:
                        print(f"  Entering MFA code: {code}")
                        mfa_input = page.locator(
                            "input[maxlength='6'], "
                            "input[autocomplete='one-time-code'], "
                            "input[type='tel'][maxlength='6'], "
                            "input[name*='code' i], "
                            "input[placeholder*='code' i], "
                            "input[placeholder*='digit' i]"
                        ).first
                        mfa_input.fill(code)
                        time.sleep(1)
                        for btn_sel in [
                            "button[type='submit']",
                            "button:has-text('Submit')",
                            "button:has-text('Verify')",
                            "button:has-text('Continue')",
                            "input[type='submit']",
                        ]:
                            try:
                                page.click(btn_sel, timeout=2_000)
                                break
                            except Exception:
                                pass
                        mfa_attempted = True
                        time.sleep(5)
                        continue
                    else:
                        print("  Could not find MFA code in Gmail — will retry next poll.")
                        continue

                if not on_login and not on_mfa:
                    # Fully past login and MFA — session established.
                    print("Signed in - session saved.")
                    break
            except Exception:
                break
        else:
            print("Login window timed out after 4 hours.")
        try:
            ctx.close()
        except Exception:
            pass
