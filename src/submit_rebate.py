"""Drive the Christianbook Rewards rebate form with Playwright.

NOTE ON SELECTORS
-----------------
The portal is behind a login, so the exact DOM could not be inspected while writing
this. The locators below use Playwright's accessibility-based selectors
(get_by_label / get_by_role) matched to the visible labels in the screenshots, which
are resilient to markup changes. The few spots that genuinely need live verification
are marked `# VERIFY:`. Run once in headed mode and adjust those if a step fails.
"""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from playwright.sync_api import Page, TimeoutError as PWTimeout, sync_playwright

from . import config


@dataclass
class RebateInput:
    merchant: str
    order_number: str
    purchase_date: str
    amount: float
    shipping: float
    rebate_type: str  # "5% Cash Back" or "5% Cash Back + Shipping"
    image_path: Path


def _login(page: Page) -> None:
    login_url = config.require_env("CBR_LOGIN_URL") if config.env("CBR_LOGIN_URL") else None
    user = config.require_env("CBR_USERNAME")
    pw = config.require_env("CBR_PASSWORD")

    page.goto(config.env("CBR_LOGIN_URL", "https://www.christianbookrewards.com/account/login"))
    # VERIFY: field labels on the login page.
    try:
        page.get_by_label("Email", exact=False).first.fill(user)
    except PWTimeout:
        page.get_by_label("Username", exact=False).first.fill(user)
    page.get_by_label("Password", exact=False).first.fill(pw)
    page.get_by_role("button", name="Log In", exact=False).first.click()
    page.wait_for_load_state("networkidle")


def _select_rebate_type(page: Page, rebate_type: str) -> None:
    page.goto(config.env("CBR_REBATES_URL", "https://www.christianbookrewards.com/rebates/"))
    # Step 1 is a native <select> dropdown.
    select = page.get_by_role("combobox").first  # VERIFY: single select on the page
    select.select_option(label=rebate_type)


def _fill_order_info(page: Page, data: RebateInput) -> None:
    # Step 2 form fields, keyed off their visible labels.
    page.get_by_label("Retailer Name", exact=False).fill(data.merchant)
    if data.order_number:
        page.get_by_label("Order Number", exact=False).fill(data.order_number)
    page.get_by_label("Purchase Date", exact=False).fill(data.purchase_date)
    page.get_by_label("Order Subtotal", exact=False).fill(f"{data.amount:.2f}")
    if data.shipping > 0:
        page.get_by_label("Shipping", exact=False).fill(f"{data.shipping:.2f}")
    page.get_by_role("button", name="Next", exact=False).click()
    page.wait_for_load_state("networkidle")


def _attach_proof(page: Page, image_path: Path) -> None:
    # Step 3: choose the "Upload your proof of purchase" radio, then UPLOAD.
    page.get_by_role("radio").first.check()  # VERIFY: upload radio is the first one
    with page.expect_file_chooser() as fc_info:
        page.get_by_role("button", name="Upload", exact=True).click()
    fc_info.value.set_files(str(image_path))


def submit(data: RebateInput, review: bool = True) -> tuple[bool, str]:
    """Run the full flow. Returns (success, message). Pauses before final submit
    when review=True (headed mode)."""
    headless = (config.env("HEADLESS", "false") or "false").lower() == "true"
    config.SCREENSHOTS_DIR.mkdir(parents=True, exist_ok=True)

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=headless)
        page = browser.new_page()
        try:
            _login(page)
            _select_rebate_type(page, data.rebate_type)
            _fill_order_info(page, data)
            _attach_proof(page, data.image_path)

            shot = config.SCREENSHOTS_DIR / f"{data.image_path.stem}-prefilled.png"
            page.screenshot(path=str(shot), full_page=True)

            if review:
                print(f"\n  Browser filled and ready. Screenshot: {shot}")
                print(f"  Merchant={data.merchant!r} Date={data.purchase_date} "
                      f"Amount={data.amount} Shipping={data.shipping} Type={data.rebate_type!r}")
                answer = input("  Submit this rebate? [y/N] ").strip().lower()
                if answer != "y":
                    return False, "skipped by reviewer"

            # VERIFY: final submit button label on the upload step.
            page.get_by_role("button", name="Submit", exact=False).first.click()
            page.wait_for_load_state("networkidle")
            done = config.SCREENSHOTS_DIR / f"{data.image_path.stem}-result.png"
            page.screenshot(path=str(done), full_page=True)
            return True, f"submitted (result screenshot: {done})"
        except Exception as exc:  # noqa: BLE001 - record any failure to the queue
            err = config.SCREENSHOTS_DIR / f"{data.image_path.stem}-error.png"
            try:
                page.screenshot(path=str(err), full_page=True)
            except Exception:
                pass
            return False, f"{type(exc).__name__}: {exc}"
        finally:
            browser.close()
