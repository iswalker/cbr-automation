"""Import Starbucks card transaction history into YNAB."""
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

STARBUCKS_URL = "https://www.starbucks.com/account/history"

# Order type markers from the Starbucks history SPA.
_ORDER_TYPES = {"in-store order", "mobile order", "order"}

# "for June 22, 2026 at 11:01 AM" — full line captured for use as click target
_FOR_DATE_RE = re.compile(r"^(for ([A-Za-z]+ \d{1,2}, \d{4}) at \d{1,2}:\d{2} (?:AM|PM))$", re.IGNORECASE)

# Bare amount line like "$12.00" — no leading "+" (reloads/modifiers have "+$...")
_BARE_AMOUNT_RE = re.compile(r"^\$(\d[\d,]*\.\d{2})$")
# Add-on modifier line like "+$1.25" — rolled into the preceding item's amount
_ADD_ON_RE = re.compile(r"^\+\$(\d[\d,]*\.\d{2})$")
# Inline discount like "-$8.00" — becomes a #member inflow subtransaction
_DISCOUNT_LINE_RE = re.compile(r"^-\$(\d[\d,]*\.\d{2})$")

_DATE_FMTS = ["%B %d, %Y", "%b %d, %Y", "%b. %d, %Y"]

# These labels appear in the receipt modal before a "$X.XX" but are NOT line items.
_SKIP_LABELS = {"subtotal", "total", "tip", "tax", "discount", "savings"}


def _parse_date(s: str) -> str:
    s = s.strip().rstrip(",")
    for fmt in _DATE_FMTS:
        try:
            return datetime.strptime(s, fmt).strftime("%Y-%m-%d")
        except ValueError:
            pass
    raise ValueError(f"Cannot parse Starbucks date: {s!r}")


def _parse_transactions(body: str) -> list[dict]:
    """Walk the page text line-by-line; collect order metadata including the
    exact 'for [date] at [time]' line used as a click target to open the receipt."""
    lines = [ln.strip() for ln in body.splitlines()]
    results: list[dict] = []
    i = 0
    while i < len(lines):
        line = lines[i]
        if line.lower() in _ORDER_TYPES:
            for_text = None
            date = None
            for j in range(i + 1, min(i + 6, len(lines))):
                m = _FOR_DATE_RE.match(lines[j])
                if m:
                    try:
                        date = _parse_date(m.group(2))
                        for_text = m.group(1)
                    except ValueError:
                        pass
                    break
            if date is None:
                i += 1
                continue
            for k in range(i + 1, min(i + 20, len(lines))):
                am = _BARE_AMOUNT_RE.match(lines[k])
                if am:
                    millis = -int(round(float(am.group(1).replace(",", "")) * 1000))
                    results.append({
                        "date": date,
                        "for_text": for_text,
                        "amount_millis": millis,
                    })
                    break
        i += 1
    return results


def _parse_receipt_modal(body: str) -> list[dict]:
    """Extract line items from a receipt modal.

    Bare "$X.XX" preceded by a non-skip-label name → new item.
    "+$X.XX" add-on → rolled into the last item's amount.
    "-$X.XX" preceded by a non-skip-label → discount accumulated as #member inflow.
    "-$X.XX" preceded by a skip-label (e.g. "Discount") → summary row, skipped.
    """
    lines = [ln.strip() for ln in body.splitlines() if ln.strip()]
    items: list[dict] = []
    discount_millis = 0

    for i, line in enumerate(lines):
        bare = _BARE_AMOUNT_RE.match(line)
        addon = _ADD_ON_RE.match(line)
        discount = _DISCOUNT_LINE_RE.match(line)

        if bare:
            name = lines[i - 1] if i > 0 else ""
            if (
                name
                and name.lower() not in _SKIP_LABELS
                and not _BARE_AMOUNT_RE.match(name)
                and not _ADD_ON_RE.match(name)
                and not name.startswith("$")
            ):
                millis = -int(round(float(bare.group(1).replace(",", "")) * 1000))
                items.append({"name": name, "amount_millis": millis})

        elif addon and items:
            # Roll add-on price into the preceding item (e.g. "+$1.25 Vanilla Cold Foam").
            add_val = int(round(float(addon.group(1).replace(",", "")) * 1000))
            items[-1]["amount_millis"] -= add_val

        elif discount:
            # Skip summary discount rows (e.g. "Discount\n-$8.00" already counted above).
            prev = lines[i - 1].lower() if i > 0 else ""
            if prev not in _SKIP_LABELS:
                disc_val = int(round(float(discount.group(1).replace(",", "")) * 1000))
                discount_millis += disc_val

    if discount_millis:
        memo = config.env("YNAB_DISCOUNT_MEMO", "#member") or "#member"
        items.append({"name": memo, "amount_millis": discount_millis})

    return items


def _order_header_texts(page: Page) -> list[str]:
    """Return the hidden accessible texts for all order h3 headers, in DOM order.

    Used to map our parsed order list (by for_text) to a DOM index so we can click
    by index rather than by text — React re-renders the spans after each modal
    close, making text-based re-queries unreliable.
    """
    return page.evaluate(
        """() => {
            const spans = [...document.querySelectorAll('.hiddenVisually')];
            return spans
                .filter(s => s.textContent.trim().startsWith('for '))
                .map(s => s.textContent.trim());
        }"""
    )


def _click_order_by_index(page: Page, idx: int) -> bool:
    """Click the idx-th order header (0-based) using JS to find the h3 ancestor."""
    return page.evaluate(
        """(idx) => {
            const spans = [...document.querySelectorAll('.hiddenVisually')]
                .filter(s => s.textContent.trim().startsWith('for '));
            if (idx >= spans.length) return false;
            let el = spans[idx].parentElement;
            while (el) {
                const tag = el.tagName;
                if (tag === 'H3' || tag === 'BUTTON' || tag === 'A'
                        || el.getAttribute('role') === 'button') {
                    el.click();
                    return true;
                }
                el = el.parentElement;
            }
            return false;
        }""",
        idx,
    )


def _fetch_line_items(page: Page, for_text: str, dom_idx: int, expected_millis: int) -> list[dict]:
    """Click an order row by DOM index to open its receipt modal and parse line items."""
    try:
        clicked = _click_order_by_index(page, dom_idx)
        if not clicked:
            print(f"    [starbucks] could not click order index {dom_idx} ({for_text!r})")
            return []
        time.sleep(2)

        # Wait for the receipt modal to appear, then read only its text.
        modal_sel = "[role='dialog'], [aria-modal='true']"
        try:
            page.wait_for_selector(modal_sel, state="visible", timeout=5_000)
        except Exception:
            pass
        modal_text = None
        for sel in (modal_sel, "[class*='receipt']", "[class*='modal']"):
            try:
                loc = page.locator(sel).first
                if loc.count() and loc.is_visible(timeout=1_000):
                    modal_text = loc.inner_text(timeout=3_000)
                    break
            except Exception:
                pass
        if modal_text is None:
            modal_text = page.inner_text("body")
        items = _parse_receipt_modal(modal_text)

        # Close modal; wait until it's fully gone before moving to the next order.
        closed = False
        for close_action in [
            lambda: page.keyboard.press("Escape"),
            lambda: page.locator("button[aria-label*='lose'], button[aria-label*='ismiss']").first.click(),
        ]:
            try:
                close_action()
                page.wait_for_selector(modal_sel, state="hidden", timeout=3_000)
                closed = True
                break
            except Exception:
                pass
        if not closed:
            time.sleep(1)

        if not items:
            return []

        # Verify the modal is showing the right receipt by checking for the receipt's
        # "Total $X.XX" footer line (unique to the modal; the history list shows bare amounts).
        expected_str = f"${abs(expected_millis)/1000:.2f}"
        receipt_footer = f"Total\n{expected_str}"
        if receipt_footer not in modal_text and f"Total {expected_str}" not in modal_text:
            return []

        total = sum(it["amount_millis"] for it in items)
        if abs(total - expected_millis) <= 2:
            return items

        # Handle small tax discrepancy: items may be pre-tax, total includes tax.
        diff = expected_millis - total
        if diff < 0 and abs(diff) <= abs(expected_millis) * 0.15:
            items.append({"name": "Tax", "amount_millis": diff})
            return items

        print(
            f"    [starbucks] receipt items sum {total/1000:.2f} "
            f"!= expected {expected_millis/1000:.2f} — keeping as single transaction"
        )
        return []

    except Exception as exc:
        print(f"    [starbucks] could not fetch line items for {for_text!r}: {exc}")
        return []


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
    """Detect Starbucks auth challenges.

    'username or email address' = full login form.
    're-enter password' / 'we need your password' = re-auth challenge modal.
    'forgot your password?' is excluded — it appears in the site footer even when
    fully logged in.
    """
    try:
        body = page.inner_text("body", timeout=5_000)
        lower = body.lower()
        return (
            "username or email address" in lower
            or "re-enter password" in lower
            or "we need your password" in lower
        )
    except Exception:
        return False


def _load_history_page(page: Page) -> None:
    """Navigate to the history page and wait for order content to render."""
    page.goto(STARBUCKS_URL, wait_until="load", timeout=60_000)
    # Wait for actual order items to appear (SPA lazy-loads the list).
    try:
        page.wait_for_function(
            "() => document.body.innerText.includes('In-store order') "
            "|| document.body.innerText.includes('Mobile order')",
            timeout=20_000,
        )
    except Exception:
        pass
    if _is_login_page(page):
        raise RuntimeError(
            "Starbucks session expired — run `python -m src.main starbucks --setup` to log in again."
        )
    # Scroll to trigger lazy-loading of older transactions.
    for _ in range(5):
        page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
        time.sleep(1)


def _scrape_with_line_items(page: Page, since_date: str = "") -> list[dict]:
    """Load history, parse orders, then click into each one for line items."""
    _load_history_page(page)
    body = page.inner_text("body")
    orders = _parse_transactions(body)

    if not orders:
        debug_path = Path(config.ROOT) / "starbucks_debug_pagetext.txt"
        debug_path.write_text(body, encoding="utf-8")
        print(f"    [starbucks] no orders parsed — raw page text saved to {debug_path.name}")
        return []

    # Filter date before clicking (no need to click orders we won't import).
    if since_date:
        orders = [o for o in orders if o["date"] >= since_date]

    # Build a mapping from for_text -> ALL DOM indices (same for_text can appear at
    # multiple indices for star redemptions, reloads, and order entries at the same time).
    dom_texts = _order_header_texts(page)
    for_text_to_indices: dict[str, list[int]] = {}
    for i, t in enumerate(dom_texts):
        for_text_to_indices.setdefault(t, []).append(i)

    for order in orders:
        ft = order.get("for_text")
        indices = for_text_to_indices.get(ft, []) if ft else []
        found: list[dict] = []
        for dom_idx in indices:
            result = _fetch_line_items(page, ft, dom_idx, order["amount_millis"])
            if result:
                found = result
                break
        order["line_items"] = found

    return orders


def _existing_txns(budget: str, account_id: str) -> list[dict]:
    """Return all non-deleted YNAB transactions for this account."""
    return [
        t for t in _ynab._api(
            "GET", f"/budgets/{budget}/accounts/{account_id}/transactions"
        )["data"]["transactions"]
        if not t.get("deleted")
    ]


def _build_ynab_txn(
    account_id: str,
    order: dict,
    payee_id: str | None,
    category_id: str,
) -> dict:
    """Build the YNAB transaction payload for a scraped order."""
    txn: dict = {
        "account_id": account_id,
        "date": order["date"],
        "amount": order["amount_millis"],
        "cleared": "cleared",
        "approved": False,
    }
    if payee_id:
        txn["payee_id"] = payee_id
    else:
        txn["payee_name"] = "Starbucks"

    items = order.get("line_items") or []
    real_items = [it for it in items if it["amount_millis"] < 0]
    discount_items = [it for it in items if it["amount_millis"] > 0]
    non_tax_real = [it for it in real_items if it["name"].lower() != "tax"]

    if len(non_tax_real) == 1 and not discount_items:
        # Single item — Tax (if any) rolls into parent amount; use memo only.
        txn["memo"] = non_tax_real[0]["name"]
        if category_id:
            txn["category_id"] = category_id
    elif items:
        txn["subtransactions"] = [
            {
                "amount": it["amount_millis"],
                "memo": it["name"],
                **({"category_id": category_id} if category_id else {}),
            }
            for it in items
        ]
    else:
        txn["memo"] = "Starbucks Order"
        if category_id:
            txn["category_id"] = category_id

    return txn


def run_import(account_id: str, dry_run: bool = False, since: str = "") -> list[str]:
    """Scrape Starbucks history and post new order transactions to YNAB with line-item splits.

    Reloads (card top-ups) are skipped — they are transfers, not spending.
    Also enriches any previously-imported flat transactions that now have line items.
    """
    since_date = since or config.env("STARBUCKS_IMPORT_SINCE", "")
    budget = _ynab._budget_id()
    category_id = config.env("STARBUCKS_CATEGORY_ID", "") or ""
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
            orders = _scrape_with_line_items(page, since_date=since_date)
        finally:
            ctx.close()

    if not orders:
        return ["No Starbucks orders found (check starbucks_debug_pagetext.txt if unexpected)."]

    existing = _existing_txns(budget, account_id)
    # Map "date|amount" -> list of existing YNAB transactions for dedup + enrichment.
    existing_by_key: dict[str, list[dict]] = {}
    for t in existing:
        k = f"{t['date']}|{t['amount']}"
        existing_by_key.setdefault(k, []).append(t)

    scraped_counts = Counter(f"{o['date']}|{o['amount_millis']}" for o in orders)
    posted_this_run: Counter = Counter()
    results: list[str] = []

    for order in orders:
        key = f"{order['date']}|{order['amount_millis']}"
        existing_list = existing_by_key.get(key, [])

        # How many more of this key do we need to add?
        to_add = max(0, scraped_counts[key] - len(existing_list))

        if posted_this_run[key] < to_add:
            # New transaction.
            posted_this_run[key] += 1
            txn_payload = _build_ynab_txn(account_id, order, payee_id, category_id)
            tag = " [dry-run]" if dry_run else ""
            items = order.get("line_items") or []
            item_summary = (
                " -> " + ", ".join(f"{it['name']} ${abs(it['amount_millis'])/1000:.2f}" for it in items)
                if items else ""
            )
            if not dry_run:
                _ynab._api("POST", f"/budgets/{budget}/transactions", {"transaction": txn_payload})
            results.append(
                f"{order['date']} {order['amount_millis']/1000:+.2f} [new]{item_summary}{tag}"
            )

        else:
            # Already exists — check if it needs enrichment (no subtransactions yet).
            # Use the nth existing transaction for this key, matching our iteration order.
            idx = posted_this_run[key]  # 0-based index among same-key existing txns
            posted_this_run[key] += 1
            if idx >= len(existing_list):
                continue
            ynab_txn = existing_list[idx]
            items = order.get("line_items") or []
            if not items:
                continue
            has_subs = bool(ynab_txn.get("subtransactions"))
            existing_memo = (ynab_txn.get("memo") or "").strip()
            has_custom_memo = bool(existing_memo) and existing_memo != "Starbucks Order"
            if has_subs or has_custom_memo:
                continue

            real_items = [it for it in items if it["amount_millis"] < 0]
            discount_items = [it for it in items if it["amount_millis"] > 0]
            non_tax_real = [it for it in real_items if it["name"].lower() != "tax"]

            update: dict = {}
            if payee_id:
                update["payee_id"] = payee_id
            else:
                update["payee_name"] = "Starbucks"

            if len(non_tax_real) == 1 and not discount_items:
                update["memo"] = non_tax_real[0]["name"]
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

            tag = " [dry-run]" if dry_run else ""
            item_summary = " -> " + ", ".join(
                f"{it['name']} ${abs(it['amount_millis'])/1000:.2f}" for it in items
            )
            if not dry_run:
                _ynab._api(
                    "PUT",
                    f"/budgets/{budget}/transactions/{ynab_txn['id']}",
                    {"transaction": update},
                )
            results.append(
                f"{order['date']} {order['amount_millis']/1000:+.2f} [enriched]{item_summary}{tag}"
            )

    if not results:
        return ["All Starbucks orders already in YNAB and fully enriched."]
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
        print("Log in to Starbucks in the browser window. Waiting up to 4 hours...")
        # Wait until the history page shows actual order content, not just the
        # absence of the login form (the SPA shows "Fetching..." before orders load).
        for _ in range(480):  # up to 4 h (30 s intervals)
            time.sleep(30)
            try:
                body = page.inner_text("body", timeout=5_000)
                has_orders = (
                    "in-store order" in body.lower()
                    or "mobile order" in body.lower()
                    or "starbucks card reload" in body.lower()
                )
                if has_orders:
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
