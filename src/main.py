"""CLI orchestrator: ingest -> review -> submit.

Usage:
    python -m src.main ingest     # parse new images in inbox/ into data/queue.csv
    python -m src.main review     # print queued rows
    python -m src.main submit     # fill + submit pending rows (pauses before submit)
"""
from __future__ import annotations

import argparse
import shutil
import sys
from pathlib import Path

from . import config, queue_store
from .parse_receipt import parse_image, rebate_type_for
from .retailers import match_merchant
from .submit_rebate import RebateInput, submit


def cmd_ingest(_args) -> None:
    config.ensure_dirs()
    threshold = float(config.env("MATCH_THRESHOLD", "80"))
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
        matched, score = match_merchant(parsed.merchant)
        status = "pending" if score >= threshold else "needs_review"
        row = {
            "id": queue_store.make_id(matched or parsed.merchant),
            "image_path": str(img),
            "merchant_raw": parsed.merchant,
            "merchant_matched": matched or "",
            "match_score": f"{score:.0f}",
            "order_number": parsed.order_number,
            "purchase_date": parsed.purchase_date,
            "amount": f"{parsed.amount:.2f}",
            "shipping": f"{parsed.shipping:.2f}",
            "rebate_type": rebate_type_for(parsed.shipping),
            "status": status,
            "message": "" if status == "pending" else f"low match score {score:.0f}",
            "parsed_at": queue_store.now(),
            "submitted_at": "",
        }
        queue_store.append_row(row)
        flag = "" if status == "pending" else "  <-- REVIEW (edit merchant in queue.csv)"
        print(f"    {parsed.merchant!r} -> {matched!r} ({score:.0f}) "
              f"${parsed.amount} +ship ${parsed.shipping}{flag}")


def cmd_review(_args) -> None:
    rows = queue_store.read_rows()
    if not rows:
        print("Queue is empty.")
        return
    for r in rows:
        print(f"[{r['status']:>12}] {r['merchant_matched'] or r['merchant_raw']:<14} "
              f"{r['purchase_date']:<10} ${r['amount']:>7} +ship ${r['shipping']:>6} "
              f"{r['rebate_type']:<22} {r['message']}")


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
        ok, msg = submit(data, review=not args.auto)
        if ok:
            dest = config.PROCESSED_DIR / img.name
            shutil.move(str(img), str(dest))
            queue_store.update_status(r["id"], "submitted", msg, submitted=True)
            print(f"  OK: {msg}")
        else:
            status = "pending" if "skipped" in msg else "error"
            queue_store.update_status(r["id"], status, msg)
            print(f"  {status.upper()}: {msg}")


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="cbr", description="Receipt -> Christianbook rebate automation")
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("ingest", help="parse new inbox images into the queue").set_defaults(func=cmd_ingest)
    sub.add_parser("review", help="print queued rows").set_defaults(func=cmd_review)
    s = sub.add_parser("submit", help="submit pending rows")
    s.add_argument("--auto", action="store_true", help="do not pause before final submit")
    s.set_defaults(func=cmd_submit)

    args = parser.parse_args(argv)
    args.func(args)
    return 0


if __name__ == "__main__":
    sys.exit(main())
