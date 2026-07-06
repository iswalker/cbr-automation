"""Import Chick-fil-A One® Card transaction history into YNAB."""
from __future__ import annotations

import re
import subprocess
import time
from collections import Counter
from datetime import datetime
from pathlib import Path

from playwright.sync_api import Page, sync_playwright

from . import config
from . import ynab as _ynab

CHICKFILA_URL = "https://order.chick-fil-a.com/account/transaction-history"

# "$12.34" bare amount on its own line.
_AMOUNT_RE = re.compile(r"^\$(\d[\d,]*\.\d{2})$")
# Matches the detail-page URL to confirm navigation succeeded after clicking a button.
_DETAIL_URL_RE = re.compile(r"/transaction-history/\d+$")

# Lines that precede "$X.XX" on the detail page but are NOT purchasable items.
_SKIP_LABELS = {
    "subtotal", "order total", "total", "points earned",
    "back", "rewards", "for you", "order issues",
    "order date", "payment method", "restaurant", "transaction details",
}

# Full month name → number (history page section headers for year inference).
_MONTH_FULL = {
    "january": 1, "february": 2, "march": 3, "april": 4, "may": 5, "june": 6,
    "july": 7, "august": 8, "september": 9, "october": 10, "november": 11, "december": 12,
}
# 3-letter abbreviation → number (per-entry date line).
_MONTH_ABBR = {
    "jan": 1, "feb": 2, "mar": 3, "apr": 4, "may": 5, "jun": 6,
    "jul": 7, "aug": 8, "sep": 9, "oct": 10, "nov": 11, "dec": 12,
}

# Strip the redundant brand prefix from item names (payee already says Chick-fil-A).
_CFA_PREFIX_RE = re.compile(r"^Chick-fil-A®? ", re.IGNORECASE)


def _clean_name(name: str) -> str:
    return _CFA_PREFIX_RE.sub("", name).strip()


def _is_item_metadata(line: str) -> bool:
    """Return True for lines that are page chrome / order metadata, not purchasable items."""
    lower = line.lower()
    return (
        lower in _SKIP_LABELS
        or lower.startswith("scan:")
        or lower.startswith("mobile order:")
        or lower.startswith("delivery")
        or lower.startswith("order #")
        or bool(re.match(r"^total\s*\$\d", lower))  # "Total $14.28" header
        or bool(re.match(r"\d{1,2}/\d{1,2}/\d{4}", line))  # date like "6/15/2026"
        or line.startswith("+")  # "+161pts"
        or bool(re.match(r"^\d+$", line))  # bare numbers
    )


def _parse_detail_body(body: str) -> dict | None:
    """Parse date, order total, and line items from a CFA transaction detail page.

    Returns None if the page doesn't look like a parseable transaction.
    """
    lines = [ln.strip() for ln in body.splitlines() if ln.strip()]

    # --- Order date: first M/D/YYYY pattern in the body ---
    date = None
    for line in lines:
        dm = re.search(r"\b(\d{1,2}/\d{1,2}/\d{4})\b", line)
        if dm:
            try:
                date = datetime.strptime(dm.group(1), "%m/%d/%Y").strftime("%Y-%m-%d")
                break
            except ValueError:
                continue
    if date is None:
        return None

    # --- Order total: "Order total" line immediately followed by "$X.XX" ---
    total_millis = None
    for i, line in enumerate(lines):
        if line.lower() == "order total" and i + 1 < len(lines):
            tm = _AMOUNT_RE.match(lines[i + 1])
            if tm:
                total_millis = -int(round(float(tm.group(1).replace(",", "")) * 1000))
                break
        # Fallback: "Order total $14.28" on the same line
        m = re.match(r"Order total\s+\$(\d[\d,]*\.\d{2})", line, re.IGNORECASE)
        if m:
            total_millis = -int(round(float(m.group(1).replace(",", "")) * 1000))
            break
    if total_millis is None:
        return None

    # --- Line items: forward scan, stop at "Subtotal" ---
    # Meal combos appear as:  Meal Name → Drink/Side (customization) → $Price
    # The first non-metadata, non-price line after the previous price is the item name;
    # any further non-price lines before the next price are customizations (ignored).
    items: list[dict] = []
    current_item: str | None = None
    for line in lines:
        lower = line.lower()
        if lower == "subtotal":
            break
        am = _AMOUNT_RE.match(line)
        if am:
            if current_item is not None:
                millis = -int(round(float(am.group(1).replace(",", "")) * 1000))
                items.append({"name": _clean_name(current_item), "amount_millis": millis})
                current_item = None
        elif _is_item_metadata(line):
            current_item = None  # reset on any header/nav/order-info line
        else:
            if current_item is None:
                current_item = line   # first candidate → item name
            # else: second+ non-price line → customization/drink choice, ignored

    # --- Tax: found in summary section (after Subtotal) ---
    tax_millis = 0
    in_summary = False
    for i, line in enumerate(lines):
        if line.lower() == "subtotal":
            in_summary = True
            continue
        if in_summary and line.lower() == "tax" and i + 1 < len(lines):
            tm = _AMOUNT_RE.match(lines[i + 1])
            if tm:
                tax_millis = -int(round(float(tm.group(1).replace(",", "")) * 1000))
            break

    # Tax is a subtransaction only when there are 2+ food items; otherwise roll into
    # the parent transaction total (single-item orders use a plain memo).
    if tax_millis and len(items) >= 2:
        items.append({"name": "Tax", "amount_millis": tax_millis})

    return {"date": date, "amount_millis": total_millis, "line_items": items}


def _build_ynab_txn(
    account_id: str,
    txn: dict,
    payee_id: str | None,
    category_id: str,
) -> dict:
    out: dict = {
        "account_id": account_id,
        "date": txn["date"],
        "amount": txn["amount_millis"],
        "cleared": "cleared",
        "approved": False,
    }
    if payee_id:
        out["payee_id"] = payee_id
    else:
        out["payee_name"] = "Chick-fil-A"

    items = txn.get("line_items") or []
    if len(items) == 1:
        out["memo"] = items[0]["name"]
        if category_id:
            out["category_id"] = category_id
    elif items:
        out["subtransactions"] = [
            {
                "amount": it["amount_millis"],
                "memo": it["name"],
                **({"category_id": category_id} if category_id else {}),
            }
            for it in items
        ]
    else:
        out["memo"] = "Chick-fil-A Order"
        if category_id:
            out["category_id"] = category_id

    return out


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
    profile_dir = config.env("CHICKFILA_PROFILE_DIR", "")
    if not profile_dir:
        raise RuntimeError(
            "CHICKFILA_PROFILE_DIR not set in config/.env. "
            "Run `python -m src.main chickfila --setup` to log in first."
        )
    headless = (
        config.env("CHICKFILA_HEADLESS", config.env("HEADLESS", "false")).lower() != "false"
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
    """Detect CFA login / auth redirect pages."""
    url = page.url.lower()
    if any(kw in url for kw in ("login", "signin", "sign-in", "/auth", "sso")):
        return True
    try:
        body = page.inner_text("body", timeout=5_000)
        lower = body.lower()
        # Full login form (email + password fields).
        if (("sign in" in lower or "log in" in lower)
                and ("email" in lower or "password" in lower)
                and "transaction" not in lower):
            return True
        # CFA homepage redirect: "Sign In" is the first non-empty line, no transactions.
        first_line = next((ln.strip() for ln in body.splitlines() if ln.strip()), "")
        if first_line.lower() == "sign in" and "transaction" not in lower:
            return True
        return False
    except Exception:
        return False


def _infer_button_dates(body: str) -> list[dict]:
    """Parse the history page text to assign an inferred date to each TransactionItem button.

    CFA's history page lists transactions newest-first under full-month section headers
    (e.g. "June", "May", ...). The year is inferred by tracking when the month number
    wraps backwards (e.g. December < January → year decrements).

    Returns a list of dicts — one per TransactionItem button in DOM order — each with:
        date (YYYY-MM-DD), is_order (bool, False for "Funds added" reloads).
    """
    lines = [ln.strip() for ln in body.splitlines() if ln.strip()]
    today = datetime.today()
    year = today.year
    prev_month_num = today.month  # start at current month; first group is same year

    entries: list[dict] = []
    i = 0
    while i < len(lines):
        line = lines[i]
        line_lower = line.lower()

        # Full month header → possibly decrement year
        if line_lower in _MONTH_FULL:
            month_num = _MONTH_FULL[line_lower]
            # If this group's month is numerically after the previous group's month,
            # we've wrapped back into the previous calendar year.
            if month_num > prev_month_num:
                year -= 1
            prev_month_num = month_num
            i += 1
            continue

        # Skip "N transactions" count lines
        if re.match(r"^\d+ transactions?$", line):
            i += 1
            continue

        # 3-letter month abbreviation + day on the next line → transaction entry
        if line_lower in _MONTH_ABBR and i + 1 < len(lines) and re.match(r"^\d{1,2}$", lines[i + 1]):
            month_num = _MONTH_ABBR[line_lower]
            day = int(lines[i + 1])
            date = f"{year}-{month_num:02d}-{day:02d}"
            order_type = lines[i + 2] if i + 2 < len(lines) else ""
            is_order = any(kw in order_type for kw in ("Scan", "Mobile order", "Delivery"))
            entries.append({"date": date, "is_order": is_order})
            i += 3
            continue

        i += 1

    return entries


def _scrape_transactions(page: Page, since_date: str = "") -> list[dict]:
    """Load the CFA history page, click each qualifying order button, and parse the detail page."""
    page.goto(CHICKFILA_URL, wait_until="load", timeout=60_000)
    time.sleep(4)

    if _is_login_page(page):
        raise RuntimeError(
            "Chick-fil-A session expired — run `python -m src.main chickfila --setup` to log in again."
        )

    # Scroll to load older transactions.
    for _ in range(4):
        page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
        time.sleep(1)

    body = page.inner_text("body")
    button_dates = _infer_button_dates(body)

    if not button_dates:
        debug_path = Path(config.ROOT) / "chickfila_debug_pagetext.txt"
        debug_path.write_text(body, encoding="utf-8")
        print(f"    [chickfila] no transaction entries parsed — page text saved to {debug_path.name}")
        return []

    btn_sel = page.locator('button[data-cy="TransactionItem"]')
    total_buttons = btn_sel.count()

    transactions: list[dict] = []
    for idx, info in enumerate(button_dates):
        if idx >= total_buttons:
            break
        if not info["is_order"]:
            continue  # skip "Funds added" reloads
        if since_date and info["date"] < since_date:
            continue  # date pre-filter using inferred date

        try:
            btn_sel.nth(idx).click()
            # Wait for URL to change to a detail page
            page.wait_for_url(_DETAIL_URL_RE, timeout=8_000)
            time.sleep(1.5)

            detail_body = page.inner_text("body")
            txn = _parse_detail_body(detail_body)

            # Navigate back to history
            page.go_back(wait_until="load", timeout=30_000)
            time.sleep(2)

            if txn is None:
                print(f"    [chickfila] could not parse detail for button {idx}")
                continue
            if since_date and txn["date"] < since_date:
                continue
            transactions.append(txn)

        except Exception as exc:
            print(f"    [chickfila] error on button {idx}: {exc}")
            # Re-land on history page if we got lost
            try:
                page.goto(CHICKFILA_URL, wait_until="load", timeout=30_000)
                time.sleep(3)
            except Exception:
                pass

    return transactions


def run_import(account_id: str, dry_run: bool = False, since: str = "") -> list[str]:
    """Scrape CFA history and post new transactions to YNAB with line-item splits."""
    since_date = since or config.env("CHICKFILA_IMPORT_SINCE", "")
    budget = _ynab._budget_id()
    category_id = config.env("CHICKFILA_CATEGORY_ID", "") or ""
    payees = _ynab._active_payees()
    cfa_payee = _ynab._fuzzy_pick("Chick-fil-A", payees, 60)
    payee_id = cfa_payee["id"] if cfa_payee else None

    with sync_playwright() as pw:
        ctx = _launch_ctx(pw)
        page = ctx.new_page()
        page.add_init_script(
            "Object.defineProperty(navigator, 'webdriver', {get: () => undefined})"
        )
        try:
            transactions = _scrape_transactions(page, since_date=since_date)
        finally:
            ctx.close()

    if not transactions:
        return ["No Chick-fil-A transactions found (check chickfila_debug_pagetext.txt if unexpected)."]

    existing = [
        t for t in _ynab._api(
            "GET", f"/budgets/{budget}/accounts/{account_id}/transactions"
        )["data"]["transactions"]
        if not t.get("deleted")
    ]
    existing_by_key: dict[str, list[dict]] = {}
    for t in existing:
        k = f"{t['date']}|{t['amount']}"
        existing_by_key.setdefault(k, []).append(t)

    scraped_counts = Counter(f"{o['date']}|{o['amount_millis']}" for o in transactions)
    posted_this_run: Counter = Counter()
    results: list[str] = []

    for txn in transactions:
        key = f"{txn['date']}|{txn['amount_millis']}"
        existing_list = existing_by_key.get(key, [])
        to_add = max(0, scraped_counts[key] - len(existing_list))

        items = txn.get("line_items") or []
        item_summary = (
            " -> " + ", ".join(f"{it['name']} ${abs(it['amount_millis'])/1000:.2f}" for it in items)
            if items else ""
        )
        tag = " [dry-run]" if dry_run else ""

        if posted_this_run[key] < to_add:
            posted_this_run[key] += 1
            payload = _build_ynab_txn(account_id, txn, payee_id, category_id)
            if not dry_run:
                _ynab._api("POST", f"/budgets/{budget}/transactions", {"transaction": payload})
            results.append(f"{txn['date']} {txn['amount_millis']/1000:+.2f} [new]{item_summary}{tag}")

        else:
            idx = posted_this_run[key]
            posted_this_run[key] += 1
            if idx >= len(existing_list):
                continue
            ynab_txn = existing_list[idx]
            if not items:
                continue
            has_subs = bool(ynab_txn.get("subtransactions"))
            existing_memo = (ynab_txn.get("memo") or "").strip()
            if has_subs or (existing_memo and existing_memo != "Chick-fil-A Order"):
                continue

            update: dict = {}
            if payee_id:
                update["payee_id"] = payee_id
            else:
                update["payee_name"] = "Chick-fil-A"

            if len(items) == 1:
                update["memo"] = items[0]["name"]
                if category_id:
                    update["category_id"] = category_id
            else:
                update["subtransactions"] = [
                    {
                        "amount": it["amount_millis"],
                        "memo": it["name"],
                        **({"category_id": category_id} if category_id else {}),
                    }
                    for it in items
                ]

            if not dry_run:
                _ynab._api(
                    "PUT",
                    f"/budgets/{budget}/transactions/{ynab_txn['id']}",
                    {"transaction": update},
                )
            results.append(f"{txn['date']} {txn['amount_millis']/1000:+.2f} [enriched]{item_summary}{tag}")

    if not results:
        return ["All Chick-fil-A transactions already in YNAB."]
    return results


def setup_login() -> None:
    """Open Chrome so the user can log in to the Chick-fil-A order site."""
    profile_dir = config.env("CHICKFILA_PROFILE_DIR", "")
    if not profile_dir:
        raise RuntimeError("Set CHICKFILA_PROFILE_DIR in config/.env before running --setup.")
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
        page.goto(CHICKFILA_URL, wait_until="load", timeout=30_000)
        print("Log in to Chick-fil-A in the browser window. Waiting up to 4 hours...")
        for _ in range(480):  # up to 4 h (30 s intervals)
            time.sleep(30)
            try:
                if not _is_login_page(page):
                    body = page.inner_text("body", timeout=5_000)
                    if "transaction" in body.lower():
                        print("Signed in and history loaded — session saved.")
                        break
            except Exception:
                break
        else:
            print("Login window timed out after 4 hours.")
        try:
            ctx.close()
        except Exception:
            pass
