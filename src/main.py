"""CLI orchestrator: ingest -> review -> submit.

Usage:
    python -m src.main ingest     # parse new images in inbox/ into data/queue.csv
    python -m src.main review     # print queued rows
    python -m src.main submit     # fill + submit pending rows (pauses before submit)
"""
from __future__ import annotations

import argparse
import shutil
import subprocess
import sys
import time
from pathlib import Path

from . import amazon_enrich, chickfila_import, config, delmarva_import, email_ingest, ezpass_import, notify, paypal_import, paystub_import, pipeline, queue_store, sheet, starbucks_import, target_enrich
from .parse_receipt import parse_image
from .retailers import MERCHANT_BLACKLIST
from .submit_rebate import RebateInput, submit


_SESSION_HINTS = ("--setup", "session expired", "auto-login failed")


def _run_with_reauth(
    tag: str,
    run_fn,
    setup_fn,  # unused in daily path; kept so cmd_* callers don't need updating
    troubles: list[str],
    setup_subcmd: list[str] | None = None,
    pending_reauth: dict | None = None,
    browsers_launched: dict | None = None,
) -> None:
    """Run run_fn(). On session-expiry errors, launch the login browser non-blocking
    and queue the task in pending_reauth for cmd_daily's polling loop to retry.

    setup_subcmd: e.g. ["starbucks", "--setup"]
    pending_reauth: dict mapping subcmd key -> list of {"tag", "run_fn"} to retry
    browsers_launched: dict mapping subcmd key -> Popen process (deduplicated)
    """
    def _execute() -> list[str]:
        lines = list(run_fn())
        # Some importers return session errors as "ERROR …" lines rather than raising.
        for ln in lines:
            if "ERROR" in ln and any(h in ln.lower() for h in _SESSION_HINTS):
                raise RuntimeError(ln)
        return lines

    try:
        lines = _execute()
    except Exception as exc:  # noqa: BLE001
        if any(h in str(exc).lower() for h in _SESSION_HINTS):
            if setup_subcmd is not None and pending_reauth is not None and browsers_launched is not None:
                key = tuple(setup_subcmd)
                if key not in browsers_launched:
                    print(f"  [{tag}] session expired — opening re-auth browser (log in when ready)...")
                    browsers_launched[key] = subprocess.Popen(
                        [sys.executable, "-m", "src.main"] + list(key),
                        cwd=str(config.ROOT),
                    )
                else:
                    print(f"  [{tag}] session expired — re-auth browser already open.")
                pending_reauth.setdefault(key, []).append({"tag": tag, "run_fn": run_fn})
            else:
                troubles.append(f"{tag} FAILED (session expired): {type(exc).__name__}: {exc}")
        else:
            troubles.append(f"{tag} FAILED: {type(exc).__name__}: {exc}")
        return
    for line in lines:
        print(f"  [{tag}] {line}")
        if "ERROR" in line:
            troubles.append(f"{tag}: {line}")


def cmd_ingest(_args) -> None:
    config.ensure_dirs()
    images = sorted(
        p for p in config.INBOX_DIR.iterdir()
        if p.is_file() and p.suffix.lower() in config.IMAGE_EXTS
    )
    if not images:
        print(f"No images in {config.INBOX_DIR}")
        return

    for img in images:
        if queue_store.already_queued(img):
            print(f"  skip (already queued): {img.name}")
            continue
        print(f"  parsing: {img.name} ...")
        try:
            parsed = parse_image(img)
        except Exception as exc:  # noqa: BLE001
            print(f"    ERROR parsing {img.name}: {exc}")
            continue
        row = pipeline.enqueue(img, parsed, source="folder")
        flag = "" if row["status"] == "pending" else "  <-- REVIEW (edit merchant in queue.csv)"
        print(f"    {parsed.merchant!r} -> {row['merchant_matched']!r} ({row['match_score']}) "
              f"${parsed.amount} +ship ${parsed.shipping}{flag}")


def cmd_fetch_email(_args) -> None:
    email_ingest.fetch()


def cmd_review(_args) -> None:
    rows = queue_store.read_rows()
    if not rows:
        print("Queue is empty.")
        return
    for r in rows:
        print(f"[{r['status']:>12}] {r['merchant_matched'] or r['merchant_raw']:<14} "
              f"{r['purchase_date']:<10} ${r['amount']:>7} +ship ${r['shipping']:>6} "
              f"{r['rebate_type']:<22} {r['message']}")


def run_submit(auto: bool, dry_run: bool, limit: int | None = None) -> list[dict]:
    """Submit pending rows. Returns a result per row: {merchant, source, status, msg}."""
    config.ensure_dirs()
    pending = queue_store.read_rows({"pending"})
    if limit is not None:
        pending = pending[:limit]
    if not pending:
        print("Nothing pending to submit. (needs_review rows must be fixed to 'pending' first.)")
        return []

    results: list[dict] = []
    for r in pending:
        merchant = r["merchant_matched"] or r["merchant_raw"]
        img = Path(r["image_path"])
        if not img.exists():
            queue_store.update_status(r["id"], "error", "image file missing")
            print(f"  {r['id']}: image missing, skipped")
            results.append({"merchant": merchant, "source": r.get("source", ""),
                            "status": "error", "msg": "image file missing"})
            continue
        if merchant in MERCHANT_BLACKLIST:
            msg = f"merchant {merchant!r} is on the blacklist — skipped"
            queue_store.update_status(r["id"], "needs_review", msg)
            print(f"  {r['id']}: {msg}")
            results.append({"merchant": merchant, "source": r.get("source", ""),
                            "status": "needs_review", "msg": msg})
            continue

        print(f"\n=== {merchant} | {r['purchase_date']} | ${r['amount']} ===")
        data = RebateInput(
            merchant=merchant,
            order_number=r["order_number"],
            purchase_date=r["purchase_date"],
            amount=float(r["amount"] or 0),
            shipping=float(r["shipping"] or 0),
            rebate_type=r["rebate_type"],
            image_path=img,
        )
        ok, msg = submit(data, review=not auto, dry_run=dry_run)
        if dry_run:
            print(f"  {'DRY RUN OK' if ok else 'DRY RUN FAILED'}: {msg}")
            results.append({"merchant": merchant, "source": r.get("source", ""),
                            "status": "dry-run", "msg": msg})
            continue
        if ok:
            dest = config.PROCESSED_DIR / img.name
            shutil.move(str(img), str(dest))
            if r.get("email_id"):  # archive the source email (the "done" signal)
                msg = f"{msg}; email {email_ingest.archive_message(r['email_id'])}"
            msg = f"{msg}; {sheet.mark_submission(merchant, r['purchase_date'])}"
            queue_store.update_status(r["id"], "submitted", msg, submitted=True)
            print(f"  OK: {msg}")
            status = "submitted"
        else:
            status = "pending" if "skipped" in msg else "error"
            queue_store.update_status(r["id"], status, msg)
            print(f"  {status.upper()}: {msg}")
        results.append({"merchant": merchant, "source": r.get("source", ""),
                        "status": status, "msg": msg})
    return results


def cmd_submit(args) -> None:
    run_submit(auto=args.auto, dry_run=args.dry_run, limit=args.limit)


def cmd_returns(_args) -> None:
    """Manually sync the pending-returns placeholder in YNAB."""
    from . import ynab
    line = ynab.sync_returns_placeholder()
    print(line)


def cmd_enrich(args) -> None:
    if args.setup:
        amazon_enrich.setup_login()
        return
    lines = amazon_enrich.enrich(limit=args.limit, dry_run=args.dry_run)
    for line in lines:
        print(f"  {line}")


def cmd_target_enrich(args) -> None:
    if args.setup:
        target_enrich.setup_login()
        return
    lines = target_enrich.enrich(dry_run=args.dry_run)
    for line in lines:
        print(f"  {line}")


def cmd_ezpass(args) -> None:
    if args.setup:
        ezpass_import.setup_login()
        return
    account_id = config.env("EZPASS_ACCOUNT_ID", "") or args.account
    if not account_id:
        print("Specify --account <ynab-account-id> or set EZPASS_ACCOUNT_ID in config/.env")
        return
    lines = ezpass_import.run_import(account_id=account_id, dry_run=args.dry_run)
    for line in lines:
        print(f"  {line}")


def cmd_paypal(args) -> None:
    if args.setup:
        paypal_import.setup_login()
        return
    account_id = config.env("PAYPAL_ACCOUNT_ID", "") or args.account
    if not account_id:
        print("Specify --account <ynab-account-id> or set PAYPAL_ACCOUNT_ID in config/.env")
        return
    since = args.since or config.env("PAYPAL_IMPORT_SINCE", "")
    lines = paypal_import.run_import(account_id=account_id, dry_run=args.dry_run, since=since)
    for line in lines:
        print(f"  {line}")


def cmd_starbucks(args) -> None:
    if args.setup:
        starbucks_import.setup_login()
        return
    account_id = config.env("STARBUCKS_ACCOUNT_ID", "") or args.account
    if not account_id:
        print("Specify --account <ynab-account-id> or set STARBUCKS_ACCOUNT_ID in config/.env")
        return
    since = args.since or config.env("STARBUCKS_IMPORT_SINCE", "")
    lines = starbucks_import.run_import(account_id=account_id, dry_run=args.dry_run, since=since)
    for line in lines:
        print(f"  {line}")


def cmd_chickfila(args) -> None:
    if args.setup:
        chickfila_import.setup_login()
        return
    account_id = config.env("CHICKFILA_ACCOUNT_ID", "") or args.account
    if not account_id:
        print("Specify --account <ynab-account-id> or set CHICKFILA_ACCOUNT_ID in config/.env")
        return
    since = args.since or config.env("CHICKFILA_IMPORT_SINCE", "")
    lines = chickfila_import.run_import(account_id=account_id, dry_run=args.dry_run, since=since)
    for line in lines:
        print(f"  {line}")


def cmd_rewards(args) -> None:
    """Manually redeem PayPal Rewards points as cash (if above threshold)."""
    lines = paypal_import.redeem_rewards(dry_run=getattr(args, "dry_run", False))
    for line in lines:
        print(f"  {line}")


def cmd_delmarva(args) -> None:
    if args.setup:
        delmarva_import.setup_login()
        return
    if args.pdf:
        pdf_bytes = Path(args.pdf).read_bytes()
        lines = delmarva_import.run_enrich_from_pdf(pdf_bytes, dry_run=args.dry_run)
    else:
        lines = delmarva_import.run_enrich(dry_run=args.dry_run)
    for line in lines:
        print(f"  {line}")


def cmd_paystub(args) -> None:
    """Parse a paystub PDF and post the paycheck transaction to YNAB."""
    pdf_path = Path(args.pdf)
    if not pdf_path.exists():
        print(f"ERROR: file not found: {pdf_path}")
        return
    print(f"Parsing {pdf_path.name}...")
    parsed = paystub_import.parse_paystub(pdf_path)
    print(f"  pay_date={parsed.pay_date}  pay_rate=${parsed.pay_rate:,.2f}")
    print(f"  primary DD ({parsed.primary_dd_last4}): ${parsed.primary_dd_amount:,.2f}")
    print(f"  other DDs: {parsed.other_direct_deposits}")
    print(f"  deductions: pre=${parsed.pre_tax_deductions}  post=${parsed.post_tax_deductions}")
    print(f"  taxes total: ${parsed.taxes_total}")
    print()
    result = paystub_import.post_paystub(parsed, args.account, dry_run=args.dry_run)
    print(result)


def _retry_task(task: dict, troubles: list[str]) -> None:
    """Retry a single queued task after re-auth and record any failures."""
    tag, run_fn = task["tag"], task["run_fn"]
    print(f"  [{tag}] re-auth complete — retrying...")
    try:
        lines = list(run_fn())
        for ln in lines:
            if "ERROR" in ln and any(h in ln.lower() for h in _SESSION_HINTS):
                raise RuntimeError(ln)
        for line in lines:
            print(f"  [{tag}] {line}")
            if "ERROR" in line:
                troubles.append(f"{tag}: {line}")
    except Exception as retry_exc:  # noqa: BLE001
        troubles.append(f"{tag} FAILED (after re-auth): {type(retry_exc).__name__}: {retry_exc}")


def cmd_daily(_args) -> None:
    """Unattended nightly run: fetch new emails, auto-submit confident rows, and email
    a summary to NOTIFY_EMAIL if anything needs attention."""
    config.ensure_dirs()
    start = queue_store.now()
    troubles: list[str] = []
    # Maps subcmd key -> list of {"tag", "run_fn"} waiting for re-auth
    pending_reauth: dict[tuple, list[dict]] = {}
    # Maps subcmd key -> background Popen process (deduplicated)
    browsers_launched: dict[tuple, subprocess.Popen] = {}

    print(f"[daily] start {start}")
    try:
        email_ingest.fetch()
    except Exception as exc:  # noqa: BLE001
        troubles.append(f"fetch-email FAILED: {type(exc).__name__}: {exc}")

    # Rows parsed this run that couldn't be auto-matched to a retailer.
    for r in queue_store.read_rows({"needs_review"}):
        if r.get("parsed_at", "") >= start:
            troubles.append(f"NEEDS REVIEW: {r['merchant_raw']!r} (low match) — {r['source']}")

    for res in run_submit(auto=True, dry_run=False):
        if res["status"] == "error":
            troubles.append(f"SUBMIT ERROR: {res['merchant']} — {res['source']}: {res['msg']}")
        elif "sheet update FAILED" in res["msg"] or "sheet: " in res["msg"]:
            troubles.append(f"SHEET NOT UPDATED: {res['merchant']} — {res['msg']}")

    ezpass_account = config.env("EZPASS_ACCOUNT_ID", "")
    if config.env("EZPASS_PROFILE_DIR") and ezpass_account:
        _run_with_reauth(
            "ezpass-import",
            lambda: ezpass_import.run_import(account_id=ezpass_account),
            ezpass_import.setup_login,
            troubles,
            setup_subcmd=["ezpass", "--setup"],
            pending_reauth=pending_reauth,
            browsers_launched=browsers_launched,
        )

    paypal_account = config.env("PAYPAL_ACCOUNT_ID", "")
    if config.env("PAYPAL_PROFILE_DIR") and paypal_account:
        _run_with_reauth(
            "paypal-import",
            lambda: paypal_import.run_import(
                account_id=paypal_account,
                since=config.env("PAYPAL_IMPORT_SINCE", ""),
            ),
            paypal_import.setup_login,
            troubles,
            setup_subcmd=["paypal", "--setup"],
            pending_reauth=pending_reauth,
            browsers_launched=browsers_launched,
        )

    # Redeem PayPal Rewards points as cash if above threshold.
    if config.env("PAYPAL_PROFILE_DIR") and config.env("PAYPAL_ACCOUNT_ID"):
        _run_with_reauth(
            "paypal-rewards",
            paypal_import.redeem_rewards,
            paypal_import.setup_login,
            troubles,
            setup_subcmd=["paypal", "--setup"],
            pending_reauth=pending_reauth,
            browsers_launched=browsers_launched,
        )

    starbucks_account = config.env("STARBUCKS_ACCOUNT_ID", "")
    if config.env("STARBUCKS_PROFILE_DIR") and starbucks_account:
        _run_with_reauth(
            "starbucks-import",
            lambda: starbucks_import.run_import(
                account_id=starbucks_account,
                since=config.env("STARBUCKS_IMPORT_SINCE", ""),
            ),
            starbucks_import.setup_login,
            troubles,
            setup_subcmd=["starbucks", "--setup"],
            pending_reauth=pending_reauth,
            browsers_launched=browsers_launched,
        )

    chickfila_account = config.env("CHICKFILA_ACCOUNT_ID", "")
    if config.env("CHICKFILA_PROFILE_DIR") and chickfila_account:
        _run_with_reauth(
            "chickfila-import",
            lambda: chickfila_import.run_import(
                account_id=chickfila_account,
                since=config.env("CHICKFILA_IMPORT_SINCE", ""),
            ),
            chickfila_import.setup_login,
            troubles,
            setup_subcmd=["chickfila", "--setup"],
            pending_reauth=pending_reauth,
            browsers_launched=browsers_launched,
        )

    # Target enrichment — runs before Amazon so both happen in one daily pass.
    if config.env("TARGET_PROFILE_DIR"):
        _run_with_reauth(
            "target-enrich",
            target_enrich.enrich,
            target_enrich.setup_login,
            troubles,
            setup_subcmd=["target-enrich", "--setup"],
            pending_reauth=pending_reauth,
            browsers_launched=browsers_launched,
        )

    # Run Amazon enrich after PayPal import so any Amazon transactions imported this run
    # are enriched in the same daily job rather than waiting until the next day.
    if config.env("AMAZON_PROFILE_DIR"):
        _run_with_reauth(
            "amazon-enrich",
            amazon_enrich.enrich,
            amazon_enrich.setup_login,
            troubles,
            setup_subcmd=["enrich", "--setup"],
            pending_reauth=pending_reauth,
            browsers_launched=browsers_launched,
        )

    # Sync the pending-returns placeholder so YNAB reflects current return queue.
    if config.env("YNAB_API_KEY") and config.env("YNAB_RETURNS_ACCOUNT"):
        try:
            from . import ynab as _ynab
            line = _ynab.sync_returns_placeholder()
            print(f"  [returns] {line}")
        except Exception as exc:  # noqa: BLE001
            troubles.append(f"returns-placeholder FAILED: {type(exc).__name__}: {exc}")

    # Poll for re-auth completions. Browser windows are already open (launched above).
    # Check every 5 minutes for up to 4 hours; retry each task when its browser exits.
    # The email is only sent after this polling finishes so we don't false-alarm.
    if pending_reauth:
        n = len(pending_reauth)
        print(f"[daily] waiting for {n} re-auth login(s) — polling every 5 min for up to 4 hours...")
        POLL_INTERVAL = 300   # 5 minutes
        MAX_POLLS = 48        # 4 hours total
        for _ in range(MAX_POLLS):
            time.sleep(POLL_INTERVAL)
            completed_keys = []
            for key, tasks in list(pending_reauth.items()):
                proc = browsers_launched.get(key)
                if proc is None or proc.poll() is None:
                    continue  # browser still open — user hasn't finished logging in
                completed_keys.append(key)
                for task in tasks:
                    _retry_task(task, troubles)
            for key in completed_keys:
                del pending_reauth[key]
            if not pending_reauth:
                print("[daily] all re-auth logins completed.")
                break
        else:
            # 4-hour timeout: treat remaining pending tasks as hard failures
            for key, tasks in pending_reauth.items():
                for task in tasks:
                    troubles.append(
                        f"{task['tag']} FAILED: re-auth login not completed within 4 hours"
                    )

    if troubles:
        body = ("The nightly CBR rebate run flagged the following items:\n\n"
                + "\n".join(f"- {t}" for t in troubles)
                + "\n\nReview data/queue.csv (and screenshots/) on the automation PC.")
        print("[daily] notifying:", notify.send_email(
            f"CBR rebate automation: {len(troubles)} item(s) need attention", body))
    else:
        print("[daily] all clear; no notification sent")


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="cbr", description="Receipt -> Christianbook rebate automation")
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("ingest", help="parse new inbox images into the queue").set_defaults(func=cmd_ingest)
    sub.add_parser("fetch-email", help="pull receipt emails over IMAP into the queue").set_defaults(func=cmd_fetch_email)
    sub.add_parser("review", help="print queued rows").set_defaults(func=cmd_review)
    s = sub.add_parser("submit", help="submit pending rows")
    s.add_argument("--auto", action="store_true", help="do not pause before final submit")
    s.add_argument("--dry-run", action="store_true", help="fill + screenshot but never submit")
    s.add_argument("--limit", type=int, default=None, help="submit at most N pending rows")
    s.set_defaults(func=cmd_submit)
    sub.add_parser("daily", help="nightly job: fetch-email + auto-submit + email on troubles").set_defaults(func=cmd_daily)
    sub.add_parser("returns", help="sync pending-returns YNAB placeholder").set_defaults(func=cmd_returns)
    s = sub.add_parser("ezpass", help="import EZ-Pass DE toll transactions into YNAB")
    s.add_argument("--account", default="", help="YNAB account ID (or set EZPASS_ACCOUNT_ID in .env)")
    s.add_argument("--dry-run", action="store_true")
    s.add_argument("--setup", action="store_true", help="open Chrome to log in to EZ-Pass")
    s.set_defaults(func=cmd_ezpass)
    s = sub.add_parser("paypal", help="import PayPal activity transactions into YNAB")
    s.add_argument("--account", default="", help="YNAB account ID (or set PAYPAL_ACCOUNT_ID in .env)")
    s.add_argument("--dry-run", action="store_true")
    s.add_argument("--since", default="", metavar="YYYY-MM-DD", help="only import transactions after this date")
    s.add_argument("--setup", action="store_true", help="open Chrome to log in to PayPal")
    s.set_defaults(func=cmd_paypal)
    s = sub.add_parser("rewards", help="redeem PayPal Rewards points as cash (if above threshold)")
    s.add_argument("--dry-run", action="store_true", help="check balance but do not redeem")
    s.set_defaults(func=cmd_rewards)
    s = sub.add_parser("starbucks", help="import Starbucks card orders into YNAB")
    s.add_argument("--account", default="", help="YNAB account ID (or set STARBUCKS_ACCOUNT_ID in .env)")
    s.add_argument("--dry-run", action="store_true")
    s.add_argument("--since", default="", metavar="YYYY-MM-DD", help="only import transactions after this date")
    s.add_argument("--setup", action="store_true", help="open Chrome to log in to Starbucks")
    s.set_defaults(func=cmd_starbucks)
    s = sub.add_parser("chickfila", help="import Chick-fil-A One Card orders into YNAB")
    s.add_argument("--account", default="", help="YNAB account ID (or set CHICKFILA_ACCOUNT_ID in .env)")
    s.add_argument("--dry-run", action="store_true")
    s.add_argument("--since", default="", metavar="YYYY-MM-DD", help="only import transactions after this date")
    s.add_argument("--setup", action="store_true", help="open Chrome to log in to Chick-fil-A")
    s.set_defaults(func=cmd_chickfila)
    s = sub.add_parser("target-enrich", help="enrich Target YNAB transactions with order line items")
    s.add_argument("--dry-run", action="store_true", help="fetch details but do not update YNAB")
    s.add_argument("--setup", action="store_true", help="open browser to log in to Target")
    s.set_defaults(func=cmd_target_enrich)
    s = sub.add_parser("enrich", help="enrich Amazon YNAB transactions with order line items")
    s.add_argument("--limit", type=int, default=None, help="process at most N transactions")
    s.add_argument("--dry-run", action="store_true", help="fetch details but do not update YNAB")
    s.add_argument("--setup", action="store_true", help="open browser to log in to Amazon")
    s.set_defaults(func=cmd_enrich)
    s = sub.add_parser("delmarva", help="enrich Arcadia Power YNAB transaction with Delmarva bill details")
    s.add_argument("--pdf", metavar="PATH", default="", help="path to Delmarva bill PDF (skips browser download)")
    s.add_argument("--dry-run", action="store_true", help="parse and validate but do not update YNAB")
    s.add_argument("--setup", action="store_true", help="open Chrome to log in to Delmarva")
    s.set_defaults(func=cmd_delmarva)
    s = sub.add_parser("paystub", help="parse an Accenture paystub PDF and post to YNAB")
    s.add_argument("--pdf", required=True, metavar="PATH", help="path to the paystub PDF")
    s.add_argument("--account", required=True, metavar="HINT", help="YNAB account routing hint (e.g. 'Presidential')")
    s.add_argument("--dry-run", action="store_true", help="show subtransaction breakdown but do not post")
    s.set_defaults(func=cmd_paystub)

    args = parser.parse_args(argv)
    args.func(args)
    return 0


if __name__ == "__main__":
    sys.exit(main())
