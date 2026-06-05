"""Mark a 'Y' in the tracking Google Sheet at (merchant column, purchase-date row).

The sheet has retailer names across header row 2 and dates down column A. On a
successful submission we set the intersecting cell to 'Y'. Auth is a Google service
account (GOOGLE_SA_KEYFILE) that must be granted Editor on the spreadsheet.
"""
from __future__ import annotations

import re
from datetime import date, datetime, timedelta

from . import config

_SHEET_EPOCH = date(1899, 12, 30)  # Google Sheets serial-date origin
HEADER_ROW = 2


def _norm(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", (s or "").lower())


def _serial_to_date(value) -> date | None:
    try:
        return _SHEET_EPOCH + timedelta(days=int(float(value)))
    except (TypeError, ValueError):
        return None


def _find_column(headers: list[str], merchant: str) -> int | None:
    m = _norm(merchant)
    if not m:
        return None
    # exact match first, then prefix-either-way (handles truncated/suffixed headers
    # like "Walmart (Non-Christianbook)" or "Whole Food").
    for want_exact in (True, False):
        for i, h in enumerate(headers, start=1):
            nh = _norm(h)
            if not nh:
                continue
            if (nh == m) if want_exact else (nh.startswith(m) or m.startswith(nh)):
                return i
    return None


def mark_submission(merchant: str, purchase_date: str) -> str:
    """Put 'Y' where the merchant column meets the purchase-date row. Never raises."""
    sheet_id = config.env("GOOGLE_SHEET_ID")
    if not sheet_id:
        return "GOOGLE_SHEET_ID not set; sheet update skipped"
    try:
        import gspread

        keyfile = config.env("GOOGLE_SA_KEYFILE", "config/google-sa.json")
        gc = gspread.service_account(filename=keyfile)
        sh = gc.open_by_key(sheet_id)
        gid = config.env("GOOGLE_SHEET_GID")
        ws = sh.get_worksheet_by_id(int(gid)) if gid else sh.sheet1

        col = _find_column(ws.row_values(HEADER_ROW), merchant)
        if not col:
            return f"sheet: merchant {merchant!r} not in header row"

        target = datetime.strptime(purchase_date, "%m/%d/%Y").date()
        col_a = ws.get_values("A1:A5000", value_render_option="UNFORMATTED_VALUE")
        row = next((i for i, v in enumerate(col_a, start=1)
                    if v and _serial_to_date(v[0]) == target), None)
        if not row:
            return f"sheet: date {purchase_date} not in column A"

        ws.update_cell(row, col, "Y")
        return f"sheet marked Y ({merchant} @ {purchase_date}, R{row}C{col})"
    except Exception as exc:  # noqa: BLE001 - sheet update must not crash a submission
        return f"sheet update FAILED: {type(exc).__name__}: {exc}"
