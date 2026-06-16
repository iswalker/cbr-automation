"""Drive the Christianbook Rewards rebate form with Playwright.

Selectors below were verified against the live, logged-in site (see scripts/ probes):
  login    : #Email, #Password, button[aria-label='sign in button']
  step 1   : select#SelectedRebateType (values CashBack / Shopping) + NEXT
  step 2   : #RetailerName is a typeahead autocomplete (must pick a suggestion so the
             merchant validates); #OrderNumber, #OrderTotal, #ShippingAmount; the date
             is set via JS so the datepicker calendar never opens over the NEXT button.
  step 3   : radio #RebateAttachmentUploadRadio, file input #RebateAttachmentFiles
             (accepts image/* and application/pdf), then the UPLOAD button submits.
A Cookiebot consent banner can intercept clicks, so it is dismissed after each load.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

from playwright.sync_api import Page, sync_playwright

from . import config

COOKIE_ACCEPT = "#CybotCookiebotDialogBodyLevelButtonLevelOptinAllowAll"


@dataclass
class RebateInput:
    merchant: str
    order_number: str
    purchase_date: str
    amount: float
    shipping: float
    rebate_type: str  # "5% Cash Back" or "5% Cash Back + Shipping"
    image_path: Path


def _dismiss_cookies(page: Page) -> None:
    try:
        page.locator(COOKIE_ACCEPT).click(timeout=4000)
    except Exception:
        pass  # banner not present


def _login(page: Page) -> None:
    page.goto(config.env("CBR_LOGIN_URL", "https://www.christianbookrewards.com/sign-in"),
              wait_until="networkidle")
    _dismiss_cookies(page)
    page.fill("#Email", config.require_env("CBR_USERNAME"))
    page.fill("#Password", config.require_env("CBR_PASSWORD"))
    page.locator("button[aria-label='sign in button']").click()
    page.wait_for_load_state("networkidle")


def _select_rebate_type(page: Page, rebate_type: str) -> None:
    page.goto(config.env("CBR_REBATES_URL", "https://www.christianbookrewards.com/rebates"),
              wait_until="networkidle")
    _dismiss_cookies(page)
    value = "Shopping" if "Shipping" in rebate_type else "CashBack"
    page.select_option("#SelectedRebateType", value=value)
    page.get_by_role("button", name="NEXT").click()
    page.wait_for_load_state("networkidle")
    _dismiss_cookies(page)


def _fill_order_info(page: Page, data: RebateInput) -> None:
    # Retailer is a typeahead autocomplete; the server only accepts a value chosen from
    # its suggestion list. We click the suggestion whose text matches data.merchant
    # rather than blindly taking the first result, which may be a different retailer.
    page.click("#RetailerName")
    page.fill("#RetailerName", "")
    page.type("#RetailerName", data.merchant, delay=60)
    page.wait_for_selector(".tt-suggestion.tt-selectable", timeout=8000)

    suggestions = page.locator(".tt-suggestion.tt-selectable")
    target = data.merchant.strip().lower()
    # Try exact match first, then "contains" as fallback.
    matched_idx: int | None = None
    for strategy in ("exact", "contains"):
        for i in range(suggestions.count()):
            text = suggestions.nth(i).inner_text().strip().lower()
            if (strategy == "exact" and text == target) or (strategy == "contains" and target in text):
                matched_idx = i
                break
        if matched_idx is not None:
            break
    if matched_idx is None:
        visible = [suggestions.nth(i).inner_text().strip() for i in range(suggestions.count())]
        raise RuntimeError(
            f"Retailer {data.merchant!r} not found in typeahead suggestions: {visible}"
        )
    suggestions.nth(matched_idx).click()

    if data.order_number:
        page.fill("#OrderNumber", data.order_number)
    page.fill("#OrderTotal", f"{data.amount:.2f}")
    if data.shipping > 0:
        page.fill("#ShippingAmount", f"{data.shipping:.2f}")
    # Set the date without focusing the input so the datepicker calendar never opens
    # (it otherwise overlays and blocks the NEXT button).
    page.eval_on_selector(
        "#PurchaseDate",
        "(el, v) => { el.value = v; el.dispatchEvent(new Event('change', {bubbles:true})); }",
        data.purchase_date,
    )
    page.get_by_role("button", name="NEXT").click()
    page.wait_for_load_state("networkidle")
    _dismiss_cookies(page)


def _attach_proof(page: Page, image_path: Path) -> None:
    page.check("#RebateAttachmentUploadRadio")
    # set_input_files works even though the input is visually hidden.
    page.set_input_files("#RebateAttachmentFiles", str(image_path))


def _click_final_submit(page: Page) -> None:
    # The orange "SUBMIT" button appears once a file is attached. Use exact match so
    # we don't accidentally hit the blue "UPLOAD MORE" button.
    page.get_by_role("button", name="Submit", exact=True).click()
    page.wait_for_load_state("networkidle")


def submit(data: RebateInput, review: bool = True, dry_run: bool = False) -> tuple[bool, str]:
    """Run the full flow. Returns (success, message). Pauses before final submit
    when review=True (headed mode). When dry_run=True, fills the form and screenshots
    but never submits (and never prompts) — used to verify selectors safely."""
    headless = (config.env("HEADLESS", "false") or "false").lower() == "true"
    config.SCREENSHOTS_DIR.mkdir(parents=True, exist_ok=True)

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=headless)
        page = browser.new_page()
        page.set_default_timeout(20000)
        try:
            _login(page)
            _select_rebate_type(page, data.rebate_type)
            _fill_order_info(page, data)
            _attach_proof(page, data.image_path)

            shot = config.SCREENSHOTS_DIR / f"{data.image_path.stem}-prefilled.png"
            page.screenshot(path=str(shot), full_page=True)

            if dry_run:
                return True, f"dry-run: form filled, not submitted (screenshot: {shot})"

            if review:
                print(f"\n  Browser filled and ready. Screenshot: {shot}")
                print(f"  Merchant={data.merchant!r} Date={data.purchase_date} "
                      f"Amount={data.amount} Shipping={data.shipping} Type={data.rebate_type!r}")
                answer = input("  Submit this rebate? [y/N] ").strip().lower()
                if answer != "y":
                    return False, "skipped by reviewer"

            _click_final_submit(page)
            done = config.SCREENSHOTS_DIR / f"{data.image_path.stem}-result.png"
            page.screenshot(path=str(done), full_page=True)
            m = re.search(r"claim number[^:]*:\s*([A-Za-z0-9-]+)", page.inner_text("body"), re.I)
            claim = f"claim {m.group(1)}" if m else "submitted"
            return True, f"{claim} (screenshot: {done})"
        except Exception as exc:  # noqa: BLE001 - record any failure to the queue
            err = config.SCREENSHOTS_DIR / f"{data.image_path.stem}-error.png"
            try:
                page.screenshot(path=str(err), full_page=True)
            except Exception:
                pass
            return False, f"{type(exc).__name__}: {exc}"
        finally:
            browser.close()
