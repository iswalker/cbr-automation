"""Enrich unenriched Amazon YNAB transactions with order line items from Amazon."""
from __future__ import annotations

import base64
import json
import subprocess
import time
from pathlib import Path

import anthropic
from playwright.sync_api import Page, sync_playwright

from . import config
from . import ynab as _ynab

AMAZON_TRANSACTIONS_URL = "https://www.amazon.com/cpe/yourpayments/transactions"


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

_FIND_TXN_PROMPT = (
    "This is the Amazon Payments transactions page. "
    "Find the transaction row for exactly {amount_str} and return ONLY the full href URL "
    "of the link to the order receipt (the URL will contain 'orderID' or '/order-details/'). "
    "Return ONLY the URL string, nothing else. If not found, return null."
)

_ORDER_PROMPT = """\
This is an Amazon order details page. Return ONLY a JSON object:
{
  "clusters": [
    {"items": [{"name": "short name", "price": 13.99}]},
    {"items": [{"name": "short name", "price": 31.99}, {"name": "short name", "price": 29.99}]}
  ],
  "rewards_discount": 0.77,
  "shipping": 2.99
}
Rules:
- Group items by shipping section ("Arriving [date]", "Delivered", etc.). Each distinct
  section header = one cluster. If all items share one section, return a single-element array.
- name: core product name, 3-5 words max. Strip ALL of:
    • specs, dimensions, quantities, unit counts (e.g. "120ct", "500mg", "3-pack")
    • sold-by / brand suffixes and footnotes
    • form-factor words: Capsules, Powder, Tablets, Softgels, Liquid, Drops, Spray,
      Cream, Oil, Gummies, Chews, Lozenges, Syrup, Extract, Tincture, Gel, Patch
  E.g. "SwitchBot 2025 Automatic Curtain Opener 3 Rod-Bluetooth Remote..." -> "SwitchBot Curtain Opener"
       "Palmitoylethanolamide (PEA) Capsules 120ct" -> "Palmitoylethanolamide"
       "TUDCA Capsules" -> "TUDCA"
- price: the item's line price as a positive decimal.
- rewards_discount: a Rewards Points line item that REDUCES the grand total (shown as a negative
  amount like "-$0.77" in the Order Summary section). Do NOT count future cashback, credit card
  rewards earned, "Earns X% back" text, or Subscribe & Save discounts — only an explicit
  "Rewards Points" deduction in the order total. Set to null if no such deduction appears.
- shipping: the shipping/delivery charge from the Order Summary (e.g. "Shipping & handling: $2.99").
  Set to null if shipping is free or not shown.
"""


def _screenshot_b64(page: Page) -> str:
    return base64.standard_b64encode(page.screenshot()).decode()


def _vision(img_b64: str, prompt: str, extra_text: str = "") -> str:
    client = anthropic.Anthropic()
    model = config.env("OCR_MODEL", "claude-haiku-4-5")
    content: list = [
        {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": img_b64}},
    ]
    if extra_text:
        content.append({"type": "text", "text": f"Page text (authoritative for item names and prices):\n\n{extra_text}\n\n---\n\n{prompt}"})
    else:
        content.append({"type": "text", "text": prompt})
    msg = client.messages.create(
        model=model,
        max_tokens=1024,
        messages=[{"role": "user", "content": content}],
    )
    return "".join(b.text for b in msg.content if b.type == "text").strip()


def _find_order_url(page: Page, amount_dollars: float) -> str | None:
    """Navigate to Amazon transactions and return the order URL matching the amount."""
    page.goto(AMAZON_TRANSACTIONS_URL, wait_until="load", timeout=60_000)
    page.wait_for_timeout(2000)

    if "ap/signin" in page.url or "ap/cvf" in page.url:
        raise RuntimeError(
            "Amazon session expired. Set AMAZON_HEADLESS=false and re-run "
            "`python -m src.main enrich --setup` to log in again."
        )

    amount_str = f"${amount_dollars:.2f}"

    # DOM approach: walk text nodes to find the amount, then search upward for an order link.
    url: str | None = page.evaluate("""
        (amountStr) => {
            const walker = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT);
            let node;
            while ((node = walker.nextNode())) {
                if (node.textContent.trim() === amountStr || node.textContent.includes(amountStr)) {
                    let el = node.parentElement;
                    for (let i = 0; i < 12; i++) {
                        if (!el) break;
                        const links = el.querySelectorAll(
                            'a[href*="orderID"], a[href*="order-details"], a[href*="/gp/css/summary"]'
                        );
                        if (links.length) return links[0].href;
                        el = el.parentElement;
                    }
                }
            }
            return null;
        }
    """, amount_str)

    if url:
        return url

    # Vision fallback.
    response = _vision(
        _screenshot_b64(page),
        _FIND_TXN_PROMPT.format(amount_str=amount_str),
    )
    if response and response.lower() not in ("null", "none") and "http" in response:
        return response.strip()
    return None


def _extract_order_details(page: Page, order_url: str, verbose: bool = False) -> dict:
    """Navigate to the order page and extract clusters + rewards discount via Claude vision.

    Returns {"clusters": [{"items": [{"name", "price"}]}], "rewards_discount": float|None}.
    """
    if verbose:
        print(f"    order URL: {order_url}")
    page.goto(order_url, wait_until="load", timeout=60_000)
    page.wait_for_timeout(2000)
    if "ap/signin" in page.url or "ap/cvf" in page.url:
        raise RuntimeError(
            "Amazon session expired. Set AMAZON_HEADLESS=false and re-run "
            "`python -m src.main enrich --setup` to log in again."
        )
    img_b64 = base64.standard_b64encode(page.screenshot(full_page=True)).decode()
    # Extract structured shipping-group text via JS so section boundaries are explicit.
    try:
        page_text: str = page.evaluate("""
            () => {
                const lines = [];

                // Rewards Points deduction from Order Summary
                const bodyText = document.body.innerText || '';
                const rm = bodyText.match(/Rewards Points[^\\n]*\\n?[^\\n]*?-\\s*\\$([\\d.]+)/i)
                           || bodyText.match(/-\\$([\\d.]+)[^\\n]*Rewards/i);
                if (rm) lines.push('ORDER SUMMARY: Rewards Points -$' + rm[1]);

                // Shipping & handling charge from Order Summary
                const sm = bodyText.match(/Shipping(?:\\s*&\\s*handling)?:?\\s*\\$([\\d.]+)/i);
                if (sm) lines.push('ORDER SUMMARY: Shipping & handling $' + sm[1]);

                // Walk all visible text, inserting section markers at "Arriving"/"Delivered" headers
                const walker = document.createTreeWalker(
                    document.body, NodeFilter.SHOW_TEXT,
                    { acceptNode(n) {
                        let el = n.parentElement;
                        while (el) {
                            const tag = (el.tagName || '').toLowerCase();
                            if (tag === 'script' || tag === 'style' || tag === 'noscript') return NodeFilter.FILTER_REJECT;
                            el = el.parentElement;
                        }
                        return NodeFilter.FILTER_ACCEPT;
                    }}
                );
                // Track the nearest block-level ancestor of the last header, not the text
                // itself. Two "Delivered June 21" strings in *different* DOM containers are
                // different sections even though the text is identical.
                let lastHeaderBlock = null;
                let node;
                while ((node = walker.nextNode())) {
                    const t = node.textContent.trim();
                    if (!t) continue;
                    if (/^(Arriving|Delivered|Preparing|Shipped|Not yet shipped|Pickup available)/i.test(t) && t.length < 80) {
                        let blockEl = node.parentElement;
                        while (blockEl) {
                            const tag = (blockEl.tagName || '').toLowerCase();
                            if (['div','section','article','li'].includes(tag)) break;
                            blockEl = blockEl.parentElement;
                        }
                        if (blockEl !== lastHeaderBlock) {
                            lines.push('\\n--- SHIPMENT SECTION: ' + t + ' ---');
                            lastHeaderBlock = blockEl;
                        }
                    } else {
                        lines.push(t);
                    }
                }
                return lines.join('\\n').slice(0, 15000);
            }
        """) or ""
    except Exception:
        page_text = ""
    if verbose:
        print(f"    Page text extracted: {len(page_text)} chars")
    raw = _vision(img_b64, _ORDER_PROMPT, extra_text=page_text)
    if verbose:
        print(f"    Claude raw: {raw}")
    if raw.startswith("```"):
        raw = raw.split("```", 2)[1]
        if raw.startswith("json"):
            raw = raw[4:]
    start, end = raw.find("{"), raw.rfind("}")
    if start == -1:
        raise ValueError(f"No JSON from Claude: {raw!r}")
    obj = json.loads(raw[start:end + 1])
    # Normalise legacy flat-items format to clusters.
    if "items" in obj and "clusters" not in obj:
        obj = {"clusters": [{"items": obj["items"]}], "rewards_discount": obj.get("rewards_discount"), "shipping": obj.get("shipping")}
    return obj


def _match_cluster(clusters: list[dict], rewards: float, shipping: float, target_millis: int) -> tuple[list[dict], float, float]:
    """Return (items, rewards_used, shipping_used) whose prices sum to target_millis.

    Search order (stops at first match):
      1. Each cluster individually (fast path — covers simple single-shipment orders)
      2. All items combined (covers orders where all items are in one section)
      3. Every subset of 1..n-1 items (covers cross-cluster charge batches, i.e. when
         Amazon's delivery groupings differ from the actual charge groupings)
      4. Fall back: return all items as best guess
    """
    from itertools import combinations, product as iproduct

    _TOL = 2  # allow ±$0.002 rounding drift

    def _sum_millis(items: list[dict]) -> int:
        return -int(round(sum(i["price"] for i in items) * 1000))

    rewards_millis = int(round(rewards * 1000)) if rewards else 0
    shipping_millis = -int(round(shipping * 1000)) if shipping else 0
    all_items = [item for c in clusters for item in (c.get("items") or [])]

    def _try(items: list[dict]) -> tuple[list[dict], float, float] | None:
        base = _sum_millis(items)
        for use_rewards, use_shipping in iproduct((False, True), (False, True)):
            if use_rewards and not rewards_millis:
                continue
            if use_shipping and not shipping_millis:
                continue
            total = base + (rewards_millis if use_rewards else 0) + (shipping_millis if use_shipping else 0)
            if abs(total - target_millis) <= _TOL:
                return items, (rewards if use_rewards else 0.0), (shipping if use_shipping else 0.0)
        return None

    # 1. Per-cluster match
    for cluster in clusters:
        result = _try(cluster.get("items") or [])
        if result:
            return result

    # 2. All items combined
    result = _try(all_items)
    if result:
        return result

    # 3. Subset-sum across all items (handles cross-shipment charge splits).
    #    With typical order sizes (≤15 items) this is fast (2^15 = 32 768 subsets max).
    n = len(all_items)
    for size in range(1, n):
        for subset in combinations(all_items, size):
            result = _try(list(subset))
            if result:
                return result

    # 4. No match — return everything without rewards/shipping as best guess.
    return all_items, 0.0, 0.0


def _build_subtransactions(items: list[dict], rewards: float, shipping: float, total_millis: int) -> list[dict]:
    """Build YNAB subtransactions list; last outflow item absorbs rounding remainder."""
    rewards_memo = config.env("AMAZON_REWARDS_MEMO", "Rewards Points")
    subs = []
    allocated = 0
    for item in items:
        amt = -int(round(item["price"] * 1000))
        subs.append({"amount": amt, "memo": item["name"]})
        allocated += amt
    if shipping:
        shipping_millis = -int(round(shipping * 1000))  # outflow = negative
        subs.append({"amount": shipping_millis, "memo": "Shipping"})
        allocated += shipping_millis
    if rewards:
        rewards_millis = int(round(rewards * 1000))  # inflow = positive
        subs.append({"amount": rewards_millis, "memo": rewards_memo})
        allocated += rewards_millis
    diff = total_millis - allocated
    if diff:
        for i in range(len(subs) - 1, -1, -1):
            if subs[i]["amount"] < 0:
                subs[i]["amount"] += diff
                break
    return subs


def setup_login() -> None:
    """Open a visible browser window so the user can log in to Amazon."""
    profile_dir = config.env("AMAZON_PROFILE_DIR", "")
    if not profile_dir:
        raise RuntimeError("Set AMAZON_PROFILE_DIR in config/.env before running --setup.")
    _kill_profile_locks(profile_dir)
    print(f"Opening browser with profile: {profile_dir}")
    print("Sign in to Amazon in the browser window. Session will be saved automatically.")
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
        page.goto("https://www.amazon.com/", wait_until="load", timeout=60_000)
        # Poll until signed in (home page, not redirected to login).
        print("Log in to Amazon in the browser window. Waiting up to 4 hours...")
        for _ in range(480):  # up to 4 h (30 s intervals)
            time.sleep(30)
            try:
                url = page.url
            except Exception:
                break
            if "ap/signin" not in url and "ap/cvf" not in url:
                print(f"Signed in — session saved. (url: {url})")
                break
        else:
            print("Login window timed out after 4 hours.")
        try:
            ctx.close()
        except Exception:
            pass


def enrich(limit: int | None = None, dry_run: bool = False) -> list[str]:
    """Find unenriched Amazon YNAB transactions and populate them from Amazon order pages."""
    profile_dir = config.env("AMAZON_PROFILE_DIR", "")
    if not profile_dir:
        raise RuntimeError(
            "AMAZON_PROFILE_DIR not set in config/.env. "
            "Set it to a directory path and run `python -m src.main enrich --setup` once to log in."
        )
    headless = config.env("AMAZON_HEADLESS", "true").lower() != "false"

    budget = _ynab._budget_id()
    all_txns = _ynab._api("GET", f"/budgets/{budget}/transactions")["data"]["transactions"]
    payees = {p["id"]: p["name"] for p in _ynab._active_payees()}

    unenriched = [
        t for t in all_txns
        if "amazon" in (payees.get(t.get("payee_id")) or t.get("payee_name") or "").lower()
        and not t.get("deleted")
        and not t.get("transfer_account_id")
        and t.get("amount", 0) < 0
        and not t.get("memo")
        and not t.get("category_id")
        and not t.get("subtransactions")
    ]
    # Most-recent first (YNAB returns oldest-first).
    unenriched.sort(key=lambda t: t.get("date", ""), reverse=True)
    if limit is not None:
        unenriched = unenriched[:limit]

    if not unenriched:
        return ["No unenriched Amazon transactions found."]

    _kill_profile_locks(profile_dir)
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
        try:
            for txn in unenriched:
                amount_dollars = abs(txn["amount"]) / 1000.0
                txn_id = txn["id"]
                try:
                    order_url = _find_order_url(page, amount_dollars)
                    if not order_url:
                        results.append(f"${amount_dollars:.2f}: no matching Amazon order found")
                        continue

                    details = _extract_order_details(page, order_url, verbose=dry_run)
                    clusters = details.get("clusters") or []
                    rewards_total = abs(float(details.get("rewards_discount") or 0))

                    all_items = [item for c in clusters for item in (c.get("items") or [])]
                    if not all_items:
                        results.append(f"${amount_dollars:.2f}: Claude returned no items")
                        continue

                    shipping_total = abs(float(details.get("shipping") or 0))
                    total_millis = txn["amount"]
                    items, rewards, shipping = _match_cluster(clusters, rewards_total, shipping_total, total_millis)

                    update: dict = {
                        "account_id": txn["account_id"],
                        "date": txn["date"],
                        "amount": total_millis,
                        "cleared": txn.get("cleared", "uncleared"),
                        "approved": txn.get("approved", False),
                        "flag_color": "blue",
                    }
                    if txn.get("payee_id"):
                        update["payee_id"] = txn["payee_id"]
                    elif txn.get("payee_name"):
                        update["payee_name"] = txn["payee_name"]

                    if len(items) == 1 and not rewards and not shipping:
                        # Single item, no surcharges — memo only (no subtransactions needed).
                        update["memo"] = items[0]["name"]
                    else:
                        update["subtransactions"] = _build_subtransactions(items, rewards, shipping, total_millis)
                        update.pop("memo", None)

                    if not dry_run:
                        _ynab._api(
                            "PUT",
                            f"/budgets/{budget}/transactions/{txn_id}",
                            {"transaction": update},
                        )

                    item_summary = " | ".join(i["name"] for i in items)
                    if shipping:
                        item_summary += f" | +${shipping:.2f} Shipping"
                    if rewards:
                        item_summary += f" | -${rewards:.2f} Rewards"
                    tag = " [dry-run]" if dry_run else ""
                    results.append(f"${amount_dollars:.2f} ({txn['date']}): {item_summary}{tag}")

                except Exception as exc:  # noqa: BLE001
                    results.append(f"${amount_dollars:.2f}: ERROR {type(exc).__name__}: {exc}")
        finally:
            ctx.close()

    return results
