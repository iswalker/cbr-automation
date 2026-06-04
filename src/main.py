"""CLI orchestrator: ingest -> review -> submit.

Usage:
    python -m src.main ingest            # parse new images in inbox/ into data/queue.csv
    python -m src.main process <image>   # parse a specific image and enqueue it
    python -m src.main review            # print queued rows
    python -m src.main submit            # fill + submit pending rows (pauses before submit)
    python -m src.main serve             # start web upload server (default port 5000)
"""
from __future__ import annotations

import argparse
import shutil
import sys
from pathlib import Path

from . import config, email_ingest, pipeline, queue_store
from .parse_receipt import parse_image
from .submit_rebate import RebateInput, submit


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


def cmd_process(args) -> None:
    config.ensure_dirs()
    img = Path(args.image)
    if not img.exists():
        print(f"File not found: {img}")
        sys.exit(1)
    if img.suffix.lower() not in config.IMAGE_EXTS:
        print(f"Unsupported file type: {img.suffix}")
        sys.exit(1)
    if queue_store.already_queued(img):
        print(f"Already queued: {img.name}")
        return

    print(f"Parsing {img.name} …")
    try:
        parsed = parse_image(img)
    except Exception as exc:
        print(f"ERROR: {exc}")
        sys.exit(1)

    row = pipeline.enqueue(img, parsed, source="chat")
    flag = "" if row["status"] == "pending" else "  <-- REVIEW (edit merchant in queue.csv)"
    print(f"  {parsed.merchant!r} -> {row['merchant_matched']!r} ({row['match_score']}) "
          f"${parsed.amount} +ship ${parsed.shipping}  [{row['status']}]{flag}")

    if not args.submit:
        return

    if row["status"] != "pending":
        print("  Skipping submit: status is not pending. Fix merchant match first.")
        return

    merchant = row["merchant_matched"] or row["merchant_raw"]
    data = RebateInput(
        merchant=merchant,
        order_number=row["order_number"],
        purchase_date=row["purchase_date"],
        amount=float(row["amount"] or 0),
        shipping=float(row["shipping"] or 0),
        rebate_type=row["rebate_type"],
        image_path=img,
    )
    ok, msg = submit(data, review=not args.auto, dry_run=args.dry_run)
    if args.dry_run:
        print(f"  {'DRY RUN OK' if ok else 'DRY RUN FAILED'}: {msg}")
        return
    if ok:
        dest = config.PROCESSED_DIR / img.name
        shutil.move(str(img), str(dest))
        queue_store.update_status(row["id"], "submitted", msg, submitted=True)
        print(f"  OK: {msg}")
    else:
        status = "pending" if "skipped" in msg else "error"
        queue_store.update_status(row["id"], status, msg)
        print(f"  {status.upper()}: {msg}")


def cmd_submit(args) -> None:
    config.ensure_dirs()
    pending = queue_store.read_rows({"pending"})
    if not pending:
        print("Nothing pending to submit. (needs_review rows must be fixed to 'pending' first.)")
        return

    for r in pending:
        img = Path(r["image_path"])
        if not img.exists():
            queue_store.update_status(r["id"], "error", "image file missing")
            print(f"  {r['id']}: image missing, skipped")
            continue
        merchant = r["merchant_matched"] or r["merchant_raw"]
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
        ok, msg = submit(data, review=not args.auto, dry_run=args.dry_run)
        if args.dry_run:
            # Verification only: leave status/files untouched.
            print(f"  {'DRY RUN OK' if ok else 'DRY RUN FAILED'}: {msg}")
            continue
        if ok:
            dest = config.PROCESSED_DIR / img.name
            shutil.move(str(img), str(dest))
            queue_store.update_status(r["id"], "submitted", msg, submitted=True)
            print(f"  OK: {msg}")
        else:
            status = "pending" if "skipped" in msg else "error"
            queue_store.update_status(r["id"], status, msg)
            print(f"  {status.upper()}: {msg}")


def cmd_serve(args) -> None:
    from .web_server import run as _run
    print(f"Starting upload server on http://0.0.0.0:{args.port}/ — open this URL in a browser to upload receipts.")
    _run(port=args.port)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="cbr", description="Receipt -> Christianbook rebate automation")
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("ingest", help="parse new inbox images into the queue").set_defaults(func=cmd_ingest)
    sub.add_parser("fetch-email", help="pull receipt emails over IMAP into the queue").set_defaults(func=cmd_fetch_email)
    sub.add_parser("review", help="print queued rows").set_defaults(func=cmd_review)

    p = sub.add_parser("process", help="parse a specific image file and enqueue it")
    p.add_argument("image", help="path to the receipt image")
    p.add_argument("--submit", action="store_true", help="also submit to CBR portal after enqueuing")
    p.add_argument("--auto", action="store_true", help="do not pause before final submit (with --submit)")
    p.add_argument("--dry-run", action="store_true", help="fill + screenshot but never submit (with --submit)")
    p.set_defaults(func=cmd_process)

    s = sub.add_parser("submit", help="submit pending rows")
    s.add_argument("--auto", action="store_true", help="do not pause before final submit")
    s.add_argument("--dry-run", action="store_true", help="fill + screenshot but never submit")
    s.set_defaults(func=cmd_submit)

    sv = sub.add_parser("serve", help="start web upload server for chat/browser receipt uploads")
    sv.add_argument("--port", type=int, default=5000, help="port to listen on (default: 5000)")
    sv.set_defaults(func=cmd_serve)

    args = parser.parse_args(argv)
    args.func(args)
    return 0


if __name__ == "__main__":
    sys.exit(main())
