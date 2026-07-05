"""Parse Accenture paystub PDFs and post the paycheck transaction to YNAB.

Transaction structure (parent = primary direct deposit, split into subtransactions):
  1. Tithe                 inflow    10% of gross pay, rounded UP
  2. Deductions            inflow    pre-tax + post-tax totals → RTA
  3. HSA                   outflow   transfer to HSA account
  4. Medical (Aetna HDHP)  outflow   BODY_INSURANCE category
  5. Dental (DMO)          outflow   BODY_INSURANCE category
  6. Life Opt              outflow   BODY_INSURANCE category
  7. CI                    outflow   BODY_INSURANCE category
  8. Taxes                 inflow    total taxes → RTA (offset by 9-14)
  9. Fed W/H               outflow   FED_TAXES category
 10. FICA EE SS            outflow   FICA_TAXES category
 11. FICA EE Medicare      outflow   FICA_TAXES category
 12. Delaware (combined)   outflow   STATE_TAXES category
 13. Massachusetts         outflow   STATE_TAXES category
 14. New Jersey            outflow   STATE_TAXES category (skipped if 0)
 15. Other direct deposits outflow   transfers to each secondary DD account
 16. Remaining balance     inflow    auto-calculated → RTA
"""
from __future__ import annotations

import base64
import json
import math
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import Any

import anthropic

from . import config
from . import ynab as _ynab

_PAYSTUB_PROMPT = """\
Extract payroll data from this Accenture paystub PDF.

Return ONLY a JSON object with these fields. All monetary amounts must be positive decimal
numbers (no $ or commas). Use 0.0 for any line item that is blank or absent in the
CURRENT period column (not the YTD column).

{
  "pay_date": "YYYY-MM-DD",
  "pay_rate": 0.0,
  "direct_deposits": [{"account_last4": "XXXX", "amount": 0.0}],
  "pre_tax_deductions": 0.0,
  "post_tax_deductions": 0.0,
  "hsa": 0.0,
  "aetna_hdhp": 0.0,
  "dental_dmo": 0.0,
  "life_opt": 0.0,
  "ci": 0.0,
  "taxes_total": 0.0,
  "fed_wh": 0.0,
  "fica_ee": 0.0,
  "fed_mwt_ee": 0.0,
  "de_wh": 0.0,
  "de_epfl": 0.0,
  "de_epfv": 0.0,
  "de_emli": 0.0,
  "de_emlv": 0.0,
  "de_plve": 0.0,
  "ma_wh": 0.0,
  "nj_wh": 0.0
}

Field notes:
- pay_date: "Pay Date" at the top right. Format as YYYY-MM-DD.
- pay_rate: current-period gross Earnings total (the bold "Earnings" section Amount, e.g. $8,962.50).
- direct_deposits: each row in the Net Pay section with an Account # and Amount.
  Use only the last 4 digits of the Account # (e.g. "XXXXX9721" → "9721").
- pre_tax_deductions: section subtotal labeled "Pre-Tax Deductions" in the Current column.
- post_tax_deductions: section subtotal labeled "Post-Tax Deductions" in the Current column.
- hsa: "HSA" line in Pre-Tax Deductions (Current column).
- aetna_hdhp: "Aetna HDHP" line in Pre-Tax Deductions (Current column).
- dental_dmo: "Dental DMO" line in Pre-Tax Deductions (Current column).
- life_opt: "Life Opt" line in Post-Tax Deductions (Current column).
- ci: "CI" line in Post-Tax Deductions (Current column).
- taxes_total: section subtotal labeled "Taxes" in the Current column.
- fed_wh: "Fed W/H" tax line (Current column).
- fica_ee: "FICA EE" tax line (Current column).
- fed_mwt_ee: "Fed MWT EE" tax line (Current column).
- de_wh, de_epfl, de_epfv, de_emli, de_emlv, de_plve: Delaware tax lines (Current column).
- ma_wh: "MA W/H" tax line (Current column).
- nj_wh: "NJ W/H" tax line (Current column).
"""


@dataclass
class ParsedPaystub:
    pay_date: str = ""
    pay_rate: float = 0.0
    primary_dd_last4: str = ""
    primary_dd_amount: float = 0.0
    other_direct_deposits: list[dict] = field(default_factory=list)
    pre_tax_deductions: float = 0.0
    post_tax_deductions: float = 0.0
    hsa: float = 0.0
    aetna_hdhp: float = 0.0
    dental_dmo: float = 0.0
    life_opt: float = 0.0
    ci: float = 0.0
    taxes_total: float = 0.0
    fed_wh: float = 0.0
    fica_ee: float = 0.0
    fed_mwt_ee: float = 0.0
    de_wh: float = 0.0
    de_epfl: float = 0.0
    de_epfv: float = 0.0
    de_emli: float = 0.0
    de_emlv: float = 0.0
    de_plve: float = 0.0
    ma_wh: float = 0.0
    nj_wh: float = 0.0


def _f(obj: dict, key: str) -> float:
    return max(0.0, round(float(obj.get(key) or 0), 2))


def parse_paystub(pdf_path: Path) -> ParsedPaystub:
    """Use Claude to extract structured payroll data from a paystub PDF."""
    model = config.env("OCR_MODEL", "claude-haiku-4-5") or "claude-haiku-4-5"
    client = anthropic.Anthropic()
    pdf_b64 = base64.standard_b64encode(pdf_path.read_bytes()).decode()

    msg = client.messages.create(
        model=model,
        max_tokens=2048,
        messages=[{
            "role": "user",
            "content": [
                {
                    "type": "document",
                    "source": {
                        "type": "base64",
                        "media_type": "application/pdf",
                        "data": pdf_b64,
                    },
                },
                {"type": "text", "text": _PAYSTUB_PROMPT},
            ],
        }],
    )
    raw = "".join(b.text for b in msg.content if b.type == "text").strip()
    if raw.startswith("```"):
        raw = raw.split("```", 2)[1]
        if raw.startswith("json"):
            raw = raw[4:]
    start, end = raw.find("{"), raw.rfind("}")
    obj: dict = json.loads(raw[start : end + 1])

    primary_last4 = config.env("PAYSTUB_DD_ACCOUNT_LAST4", "9721") or "9721"
    deposits: list[dict] = obj.get("direct_deposits") or []
    primary_dd = next(
        (d for d in deposits if str(d.get("account_last4", "")) == primary_last4), None
    )
    other_dds = [d for d in deposits if str(d.get("account_last4", "")) != primary_last4]

    return ParsedPaystub(
        pay_date=str(obj.get("pay_date") or ""),
        pay_rate=_f(obj, "pay_rate"),
        primary_dd_last4=primary_last4,
        primary_dd_amount=float(primary_dd["amount"]) if primary_dd else 0.0,
        other_direct_deposits=other_dds,
        pre_tax_deductions=_f(obj, "pre_tax_deductions"),
        post_tax_deductions=_f(obj, "post_tax_deductions"),
        hsa=_f(obj, "hsa"),
        aetna_hdhp=_f(obj, "aetna_hdhp"),
        dental_dmo=_f(obj, "dental_dmo"),
        life_opt=_f(obj, "life_opt"),
        ci=_f(obj, "ci"),
        taxes_total=_f(obj, "taxes_total"),
        fed_wh=_f(obj, "fed_wh"),
        fica_ee=_f(obj, "fica_ee"),
        fed_mwt_ee=_f(obj, "fed_mwt_ee"),
        de_wh=_f(obj, "de_wh"),
        de_epfl=_f(obj, "de_epfl"),
        de_epfv=_f(obj, "de_epfv"),
        de_emli=_f(obj, "de_emli"),
        de_emlv=_f(obj, "de_emlv"),
        de_plve=_f(obj, "de_plve"),
        ma_wh=_f(obj, "ma_wh"),
        nj_wh=_f(obj, "nj_wh"),
    )


def _millis(dollars: float) -> int:
    return round(dollars * 1000)


def post_paystub(p: ParsedPaystub, routing_hint: str, dry_run: bool = False) -> str:
    """Build and post the paycheck split transaction to YNAB."""
    budget = _ynab._budget_id()
    all_accounts = _ynab._active_accounts()
    cats_raw = _ynab._api("GET", f"/budgets/{budget}/categories")["data"]["category_groups"]
    all_cats = [c for g in cats_raw for c in g["categories"] if not c.get("deleted")]

    from .ynab import _tier_accounts, _fuzzy_pick, _ACCOUNT_THRESHOLD
    _cr, ca, tr = _tier_accounts(all_accounts)
    # Paychecks always land in a cash/checking account, never a credit card.
    account = (
        _fuzzy_pick(routing_hint, ca, _ACCOUNT_THRESHOLD)
        or _fuzzy_pick(routing_hint, tr, _ACCOUNT_THRESHOLD)
    )
    if not account:
        return f"ERROR: no YNAB account matched {routing_hint!r}"

    hsa_account = next((a for a in all_accounts if "hsa" in a["name"].lower()), None)
    rta = next((c for c in all_cats if c["name"] == "Inflow: Ready to Assign"), None)
    rta_id: str | None = rta["id"] if rta else None

    # Build account_id → transfer payee_id map (subtransaction transfers need the
    # special "Transfer : [Account]" payee, not transfer_account_id directly).
    all_payees = _ynab._active_payees()
    xfer_payee: dict[str, str] = {
        p["transfer_account_id"]: p["id"]
        for p in all_payees
        if p.get("transfer_account_id")
    }

    tithe_cat   = config.env("PAYSTUB_TITHE_CATEGORY_ID", "") or ""
    body_ins_cat = config.env("PAYSTUB_BODY_INSURANCE_CATEGORY_ID", "") or ""
    fed_tax_cat  = config.env("PAYSTUB_FED_TAXES_CATEGORY_ID", "") or ""
    fica_cat     = config.env("PAYSTUB_FICA_TAXES_CATEGORY_ID", "") or ""
    state_cat    = config.env("PAYSTUB_STATE_TAXES_CATEGORY_ID", "") or ""

    subs: list[dict[str, Any]] = []

    def add(dollars: float, *, memo: str = "", cat_id: str = "",
            transfer_acct_id: str = "", outflow: bool = False) -> None:
        if dollars == 0.0:
            return
        amt = _millis(dollars)
        if outflow:
            amt = -abs(amt)
        s: dict[str, Any] = {"amount": amt, "memo": memo}
        if transfer_acct_id:
            # Subtransaction transfers require the "Transfer : X" payee_id.
            s["payee_id"] = xfer_payee.get(transfer_acct_id)
        elif cat_id:
            s["category_id"] = cat_id
        elif rta_id:
            s["category_id"] = rta_id
        subs.append(s)

    # 1. Tithe — 10% of gross, rounded UP to the nearest cent (inflow)
    tithe = math.ceil(p.pay_rate * 0.1 * 100) / 100
    add(tithe, cat_id=tithe_cat)

    # 2. Deductions inflow → RTA (pre-tax + post-tax totals combined)
    deductions = round(p.pre_tax_deductions + p.post_tax_deductions, 2)
    add(deductions, memo="Deductions", cat_id=rta_id or "")

    # 3. HSA → transfer to HSA account
    if hsa_account:
        add(p.hsa, transfer_acct_id=hsa_account["id"], outflow=True)

    # 4–7. Benefit deductions
    add(p.aetna_hdhp, memo="Medical",   cat_id=body_ins_cat, outflow=True)
    add(p.dental_dmo, memo="Dental",    cat_id=body_ins_cat, outflow=True)
    add(p.life_opt,   memo="Life",      cat_id=body_ins_cat, outflow=True)
    add(p.ci,         memo="Emergency", cat_id=body_ins_cat, outflow=True)

    # 8. Taxes inflow → RTA (offset by lines 9–14 below)
    taxes = p.taxes_total or round(
        p.fed_wh + p.fica_ee + p.fed_mwt_ee
        + p.de_wh + p.de_epfl + p.de_epfv + p.de_emli + p.de_emlv + p.de_plve
        + p.ma_wh + p.nj_wh,
        2,
    )
    add(taxes, memo="Taxes", cat_id=rta_id or "")

    # 9. Federal income tax
    add(p.fed_wh, cat_id=fed_tax_cat, outflow=True)

    # 10–11. FICA
    add(p.fica_ee,    memo="Social Security", cat_id=fica_cat, outflow=True)
    add(p.fed_mwt_ee, memo="Medicare",        cat_id=fica_cat, outflow=True)

    # 12. Delaware — computed as taxes_total minus all other known tax lines so that
    # OCR errors on individual DE sub-items don't distort the total.
    de_total = round(taxes - p.fed_wh - p.fica_ee - p.fed_mwt_ee - p.ma_wh - p.nj_wh, 2)
    add(de_total, memo="Delaware",     cat_id=state_cat, outflow=True)

    # 13–14. Other state taxes
    add(p.ma_wh, memo="Massachusetts", cat_id=state_cat, outflow=True)
    add(p.nj_wh, memo="New Jersey",   cat_id=state_cat, outflow=True)

    # 15. Secondary direct deposits → transfers to their YNAB accounts
    for dd in p.other_direct_deposits:
        last4 = str(dd.get("account_last4", ""))
        acct_id = config.env(f"PAYSTUB_DD_{last4}", "") or ""
        if acct_id and float(dd.get("amount") or 0) > 0:
            add(float(dd["amount"]), transfer_acct_id=acct_id, outflow=True)

    # 16. Remaining balance → RTA (auto-calculated)
    parent_millis = _millis(p.primary_dd_amount)
    remaining = parent_millis - sum(s["amount"] for s in subs)
    if remaining:
        r: dict[str, Any] = {"amount": remaining, "memo": ""}
        if rta_id:
            r["category_id"] = rta_id
        subs.append(r)

    # Date = earlier of today or pay_date (paycheck may not have landed yet)
    today_str = date.today().isoformat()
    txn_date = min(today_str, p.pay_date) if p.pay_date else today_str

    txn: dict[str, Any] = {
        "account_id": account["id"],
        "date": txn_date,
        "amount": parent_millis,
        "payee_name": "Accenture",
        "memo": "",
        "cleared": "uncleared",
        "approved": True,
        "subtransactions": subs,
    }

    if dry_run:
        lines = [
            f"Account : {account['name']}",
            f"Date    : {txn_date}",
            f"Amount  : ${p.primary_dd_amount:,.2f}",
            f"Subs ({len(subs)}):",
        ]
        for s in subs:
            lines.append(
                f"  {s['amount'] / 1000:+10.2f}  {s.get('memo', '')!r:22s}"
                f"  cat={s.get('category_id', '')[:8] or '—':8s}"
                f"  xfer_payee={s.get('payee_id', '')[:8] or '—'}"
            )
        return "\n".join(lines)

    resp = _ynab._api("POST", f"/budgets/{budget}/transactions", {"transaction": txn})
    txn_id = resp["data"]["transaction"]["id"]
    return (
        f"paystub posted: {txn_date}  ${p.primary_dd_amount:,.2f}"
        f"  -> {account['name']!r}  (txn {txn_id[:8]})"
    )
