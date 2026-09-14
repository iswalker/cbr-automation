"""Pull receipt emails over IMAP and turn them into queued rebate rows.

Designed for a dedicated mailbox where every message is a receipt:
  - image attachment (photo / screenshot) -> saved to inbox/, parsed via vision
  - receipt in the body                    -> rendered to a PDF proof, body parsed as text

Marks each processed message as \\Seen so it isn't picked up again.
"""
from __future__ import annotations

import email
import imaplib
import json
import os
import re
from datetime import datetime
from email.header import decode_header, make_header
from email.message import Message
from pathlib import Path

from playwright.sync_api import sync_playwright

from . import config, pipeline, queue_store
from .parse_receipt import parse_image, parse_text

IMAGE_MIME_PREFIX = "image/"

# "enter_receipt"/"route" emails that can't yet be matched to a YNAB transaction (e.g.
# the bank hasn't posted the charge) are left unread so fetch() retries them next run.
# Cap how many times that happens so one stuck receipt can't retry forever (once per
# scheduled run, indefinitely) and flood NOTIFY_EMAIL — after the cap it is reported
# once via the normal troubles email and archived instead of retried again.
MAX_ENTER_RECEIPT_RETRIES = int(os.environ.get("ENTER_RECEIPT_MAX_RETRIES", "5"))
_RETRY_STATE_PATH = config.DATA_DIR / "enter_receipt_retries.json"


def _load_retry_state() -> dict:
    try:
        return json.loads(_RETRY_STATE_PATH.read_text(encoding="utf-8"))
    except (FileNotFoundError, ValueError):
        return {}


def _save_retry_state(state: dict) -> None:
    config.DATA_DIR.mkdir(parents=True, exist_ok=True)
    _RETRY_STATE_PATH.write_text(json.dumps(state), encoding="utf-8")


def _bump_retry_count(message_id: str) -> int:
    """Record another failed match attempt for this message and return the new count."""
    if not message_id:
        return 1
    state = _load_retry_state()
    count = state.get(message_id, 0) + 1
    state[message_id] = count
    _save_retry_state(state)
    return count


def _clear_retry_count(message_id: str) -> None:
    if not message_id:
        return
    state = _load_retry_state()
    if message_id in state:
        del state[message_id]
        _save_retry_state(state)

# Subjects matching any of these patterns are silently archived and skipped.
_IGNORE_SUBJECT_RES = [
    re.compile(r"new sign-in to your account", re.IGNORECASE),
]

# Stop capturing before "& submit …" or ", submit …" suffixes so that
# "Enter to PayPal Credit & submit CBR with shipping" yields "PayPal Credit".
_ROUTE_RE = re.compile(r"^(?:route|enter)\s+to\s+(.+?)(?:\s*[,&]\s*submit\b.*)?$", re.IGNORECASE)
# "Enter paystub to <account hint>" — must be checked before _ROUTE_RE.
_PAYSTUB_ROUTE_RE = re.compile(r"^(?:enter|route)\s+paystub\s+to\s+(.+?)$", re.IGNORECASE)
# Optional date between "enter" and "receipt": "Enter 6/16 receipt..." or "Enter receipt..."
_ENTER_RECEIPT_RE = re.compile(
    r"^enter\s+(?:(\d{1,2}/\d{1,2}(?:/\d{2,4})?)\s+)?receipt", re.IGNORECASE
)


def _decode(value: str | None) -> str:
    if not value:
        return ""
    return str(make_header(decode_header(value)))


def _safe_slug(text: str, default: str) -> str:
    slug = re.sub(r"[^A-Za-z0-9._-]+", "-", text).strip("-")
    return slug[:60] or default


def _html_to_pdf(html: str, out_path: Path) -> None:
    with sync_playwright() as p:
        browser = p.chromium.launch()
        page = browser.new_page()
        page.set_content(html, wait_until="networkidle")
        page.pdf(path=str(out_path), format="A4", print_background=True)
        browser.close()


def _body_parts(msg: Message) -> tuple[str, str]:
    """Return (html, plain) bodies, preferring the richest available."""
    html, plain = "", ""
    for part in msg.walk():
        if part.get_content_maintype() == "multipart":
            continue
        if part.get_filename():
            continue  # attachment, not body
        ctype = part.get_content_type()
        try:
            payload = part.get_payload(decode=True)
        except Exception:
            continue
        if payload is None:
            continue
        charset = part.get_content_charset() or "utf-8"
        text = payload.decode(charset, errors="replace")
        if ctype == "text/html" and not html:
            html = text
        elif ctype == "text/plain" and not plain:
            plain = text
    return html, plain


def _image_attachments(msg: Message, min_bytes: int) -> list[tuple[str, bytes]]:
    out: list[tuple[str, bytes]] = []
    for part in msg.walk():
        if part.get_content_maintype() == "multipart":
            continue
        filename = part.get_filename()
        ctype = part.get_content_type()
        is_image = ctype.startswith(IMAGE_MIME_PREFIX) or (
            filename and Path(filename).suffix.lower() in config.IMAGE_EXTS
        )
        if not is_image:
            continue
        payload = part.get_payload(decode=True)
        if not payload or len(payload) < min_bytes:
            continue  # skip tiny inline logos / signatures
        ext = Path(filename or "").suffix.lower() or ".jpg"
        out.append((ext, payload))
    return out


def _pdf_attachments(msg: Message, min_bytes: int) -> list[tuple[str, bytes]]:
    """Return (ext, data) tuples for PDF attachments."""
    out: list[tuple[str, bytes]] = []
    for part in msg.walk():
        if part.get_content_maintype() == "multipart":
            continue
        filename = part.get_filename()
        ctype = part.get_content_type()
        is_pdf = ctype == "application/pdf" or (
            filename and Path(filename).suffix.lower() == ".pdf"
        )
        if not is_pdf:
            continue
        payload = part.get_payload(decode=True)
        if not payload or len(payload) < min_bytes:
            continue
        out.append((".pdf", payload))
    return out


def _extract_directive(plain: str) -> tuple[str, str | None, str]:
    """Parse the first non-empty line for a known directive.

    Returns (kind, value, remainder) where kind is:
      'route'         - "Route to <hint>" or "Enter to <hint>", value is the routing hint
      'enter_receipt' - "Enter [M/D[/YY]] receipt...", value is the date string or None
      ''              - no directive, remainder is the full original text
    """
    lines = plain.splitlines()
    for i, line in enumerate(lines):
        stripped = line.strip()
        if not stripped:
            continue
        m = _PAYSTUB_ROUTE_RE.match(stripped)
        if m:
            return "paystub_route", m.group(1).strip(), "\n".join(lines[i + 1:]).strip()
        m = _ROUTE_RE.match(stripped)
        if m:
            return "route", m.group(1).strip(), "\n".join(lines[i + 1:]).strip()
        m2 = _ENTER_RECEIPT_RE.match(stripped)
        if m2:
            return "enter_receipt", m2.group(1), "\n".join(lines[i + 1:]).strip()
        break
    return "", None, plain


def _extract_routing(plain: str) -> tuple[str | None, str]:
    kind, value, remainder = _extract_directive(plain)
    if kind == "route":
        return value, remainder
    return None, plain


def _process_message(msg: Message) -> list[str]:
    """Process one email into one or more queue rows or YNAB transactions."""
    config.ensure_dirs()
    subject = _decode(msg.get("Subject")) or "receipt"
    sender = _decode(msg.get("From"))
    message_id = (msg.get("Message-ID") or "").strip()
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    slug = _safe_slug(subject, "receipt")
    source = f"email:{subject}".strip()
    min_bytes = int(config.env("IMAP_MIN_IMAGE_BYTES", "20000"))

    images = _image_attachments(msg, min_bytes)
    html, plain = _body_parts(msg)
    directive, directive_value, plain_remainder = _extract_directive(plain)

    if directive == "paystub_route":
        from . import paystub_import
        try:
            pdfs = _pdf_attachments(msg, min_bytes=1000)
            if not pdfs:
                return ["paystub directive found but no PDF attachment — forward again with the paystub PDF attached"]
            _ext, data = pdfs[0]
            pdf_path = config.INBOX_DIR / f"{stamp}-{slug}.pdf"
            pdf_path.write_bytes(data)
            parsed = paystub_import.parse_paystub(pdf_path)
            result = paystub_import.post_paystub(parsed, directive_value)
            return [result, archive_message(message_id)]
        except Exception as exc:  # noqa: BLE001
            return [f"PAYSTUB ERROR: {type(exc).__name__}: {exc}"]

    if directive in ("route", "enter_receipt"):
        from . import ynab  # lazy import keeps ynab optional when YNAB_API_KEY absent
        try:
            if directive == "route":
                first_line = plain.splitlines()[0] if plain else ""
                submit_cbr = bool(re.search(r'\bsubmit\s+cbr\b', first_line, re.IGNORECASE))
                include_shipping = bool(re.search(r'\bwith\s+shipping\b', first_line, re.IGNORECASE))

                # Delmarva bill PDF: detect by "Delmarva" keyword in raw PDF bytes.
                for _ext, pdf_data in _pdf_attachments(msg, min_bytes=1000):
                    if b"Delmarva" in pdf_data:
                        from . import delmarva_import
                        results = delmarva_import.run_enrich_from_pdf(pdf_data)
                        results.append(archive_message(message_id))
                        return results

                if images:
                    ext, data = images[0]
                    proof = config.INBOX_DIR / f"{stamp}-{slug}-0{ext}"
                    proof.write_bytes(data)
                    receipts = ynab.parse_image_multi(proof)
                    receipts = [
                        ynab.parse_costco_receipt(proof) if "costco" in r.merchant.lower() else r
                        for r in receipts
                    ]
                elif html:
                    receipts = [ynab.parse_body(html)]
                    proof = None
                elif plain_remainder:
                    receipts = [ynab.parse_body(plain_remainder)]
                    proof = None
                else:
                    return [f"directive found but no receipt content from {sender!r}"]
                results = [ynab.post_transaction(r, directive_value) for r in receipts]
                if submit_cbr:
                    if proof is not None:
                        parsed_cbr = parse_image(proof)
                        row = pipeline.enqueue(proof, parsed_cbr, source, email_id=message_id,
                                               force_shipping=include_shipping)
                        flag = "" if row["status"] == "pending" else "  <-- REVIEW"
                        results.append(
                            f"CBR queued: {row['merchant_matched'] or row['merchant_raw']}"
                            f" ${row['amount']} [{row['rebate_type']}] -> {row['status']}{flag}"
                        )
                    else:
                        results.append(
                            "submit CBR requested but no image/PDF attachment found — "
                            "forward again with a receipt image attached"
                        )
                results.append(archive_message(message_id))
                return results
            else:  # enter_receipt — parse each image (which may contain multiple receipts)
                date_override = directive_value  # "M/D[/YY]" from memo, or None
                # "submit CBR rebate" anywhere on the directive line also queues a CBR submission.
                first_line = plain.splitlines()[0] if plain else ""
                submit_cbr = bool(re.search(r'\bsubmit\s+cbr\s+rebate\b', first_line, re.IGNORECASE))
                results = []
                not_found: list[str] = []
                if images:
                    for i, (ext, data) in enumerate(images):
                        proof = config.INBOX_DIR / f"{stamp}-{slug}-{i}{ext}"
                        proof.write_bytes(data)
                        try:
                            parsed = ynab.parse_image_multi(proof)
                            parsed = [
                                ynab.parse_costco_receipt(proof) if "costco" in r.merchant.lower() else r
                                for r in parsed
                            ]
                            for receipt in parsed:
                                msg_text = ynab.enter_receipt(receipt, date_override=date_override)
                                results.append(msg_text)
                                if msg_text.startswith("enter_receipt: no YNAB transaction found"):
                                    not_found.append(msg_text)
                        except Exception as exc:  # noqa: BLE001
                            results.append(f"YNAB ERROR (image {i}): {type(exc).__name__}: {exc}")
                        if submit_cbr and not not_found:
                            parsed_cbr = parse_image(proof)
                            row = pipeline.enqueue(proof, parsed_cbr, source, email_id=message_id)
                            flag = "" if row["status"] == "pending" else "  <-- REVIEW"
                            results.append(
                                f"CBR queued: {row['merchant_matched'] or row['merchant_raw']}"
                                f" ${row['amount']} -> {row['status']}{flag}"
                            )
                elif html:
                    result = ynab.enter_receipt(ynab.parse_body(html), date_override=date_override)
                    results.append(result)
                    if result.startswith("enter_receipt: no YNAB transaction found"):
                        not_found.append(result)
                elif plain_remainder:
                    result = ynab.enter_receipt(ynab.parse_body(plain_remainder), date_override=date_override)
                    results.append(result)
                    if result.startswith("enter_receipt: no YNAB transaction found"):
                        not_found.append(result)
                else:
                    return [f"directive found but no receipt content from {sender!r}"]
                # Raise so fetch() leaves the email unread for retry next run — but only up
                # to MAX_ENTER_RECEIPT_RETRIES times, so a receipt that can never match (bad
                # amount/date, or the bank never posts it) doesn't retry every run forever.
                if not_found:
                    attempts = _bump_retry_count(message_id)
                    if attempts < MAX_ENTER_RECEIPT_RETRIES:
                        raise RuntimeError(not_found[0])
                    _clear_retry_count(message_id)
                    results.append(f"{not_found[0]} — giving up after {attempts} attempts")
                    results.append(archive_message(message_id))
                    return results
                _clear_retry_count(message_id)
                results.append(archive_message(message_id))
                return results
        except Exception as exc:  # noqa: BLE001
            # Re-raise "not found" so fetch() leaves the email unread for retry.
            if isinstance(exc, RuntimeError) and str(exc).startswith("enter_receipt: no YNAB transaction found"):
                raise
            return [f"YNAB ERROR: {type(exc).__name__}: {exc}"]

    # CBR path (unchanged).
    results: list[str] = []
    if images:
        for i, (ext, data) in enumerate(images):
            proof = config.INBOX_DIR / f"{stamp}-{slug}-{i}{ext}"
            proof.write_bytes(data)
            parsed = parse_image(proof)
            row = pipeline.enqueue(proof, parsed, source, email_id=message_id)
            results.append(f"{row['merchant_matched'] or row['merchant_raw']} (image) -> {row['status']}")
    else:
        proof = config.INBOX_DIR / f"{stamp}-{slug}.pdf"
        if html:
            _html_to_pdf(html, proof)
            parsed = parse_text(html)
        elif plain:
            _html_to_pdf(f"<pre>{plain}</pre>", proof)
            parsed = parse_text(plain)
        else:
            return [f"no usable image or body in message from {sender!r}"]
        row = pipeline.enqueue(proof, parsed, source, email_id=message_id)
        results.append(f"{row['merchant_matched'] or row['merchant_raw']} (body->pdf) -> {row['status']}")
    return results


def fetch() -> None:
    host = config.env("IMAP_HOST", "imap.gmail.com")
    user = config.require_env("IMAP_USER")
    password = config.require_env("IMAP_PASSWORD")
    folder = config.env("IMAP_FOLDER", "INBOX")
    search = config.env("IMAP_SEARCH", "UNSEEN")

    conn = imaplib.IMAP4_SSL(host)
    try:
        conn.login(user, password)
        conn.select(folder)
        typ, data = conn.search(None, search)
        if typ != "OK":
            print(f"IMAP search failed: {typ}")
            return
        ids = data[0].split()
        if not ids:
            print(f"No matching messages in {folder!r} (search={search!r}).")
            return
        print(f"Found {len(ids)} message(s) to process.")
        for num in ids:
            typ, msg_data = conn.fetch(num, "(RFC822)")
            if typ != "OK":
                print(f"  fetch failed for {num!r}")
                continue
            msg = email.message_from_bytes(msg_data[0][1])
            subject = _decode(msg.get("Subject"))
            print(f"\n  Subject: {subject!r}")
            if any(pat.search(subject) for pat in _IGNORE_SUBJECT_RES):
                all_mail = _all_mail_folder(conn)
                typ2, uid_data = conn.fetch(num, "(UID)")
                if typ2 == "OK":
                    uid_match = re.search(rb"UID\s+(\d+)", uid_data[0])
                    if uid_match:
                        conn.uid("MOVE", uid_match.group(1), f'"{all_mail}"')
                conn.store(num, "+FLAGS", "\\Seen")
                print("    [ignored] subject matched ignore list — archived")
                continue
            message_id = (msg.get("Message-ID") or "").strip()
            if message_id and queue_store.email_already_queued(message_id):
                conn.store(num, "+FLAGS", "\\Seen")
                print("    [skip] already in queue — marking read")
                continue
            try:
                for line in _process_message(msg):
                    print(f"    {line}")
                conn.store(num, "+FLAGS", "\\Seen")
            except Exception as exc:  # noqa: BLE001
                print(f"    ERROR: {type(exc).__name__}: {exc} (left unread)")
    finally:
        try:
            conn.logout()
        except Exception:
            pass


def _all_mail_folder(conn: imaplib.IMAP4) -> str:
    """Locate Gmail's All Mail folder by its \\All special-use flag (name can vary)."""
    typ, lines = conn.list()
    if typ == "OK":
        for line in lines:
            s = line.decode(errors="replace")
            if "\\All" in s:
                return s.split(' "/" ')[-1].strip().strip('"')
    return "[Gmail]/All Mail"


def archive_message(message_id: str) -> str:
    """Archive the email with this Message-ID by MOVE-ing it out of the inbox into
    All Mail (Gmail's archive). This keeps the message but removes it from the inbox,
    and — unlike a \\Deleted+EXPUNGE — never risks trashing it. Returns a status
    string. Safe to call repeatedly (a no-op once archived)."""
    if not message_id:
        return "no email_id; nothing to archive"
    host = config.env("IMAP_HOST", "imap.gmail.com")
    user = config.require_env("IMAP_USER")
    password = config.require_env("IMAP_PASSWORD")
    folder = config.env("IMAP_FOLDER", "INBOX")

    conn = imaplib.IMAP4_SSL(host)
    try:
        conn.login(user, password)
        all_mail = _all_mail_folder(conn)
        conn.select(folder)
        typ, data = conn.uid("SEARCH", None, "HEADER", "Message-ID", f'"{message_id}"')
        uids = data[0].split() if typ == "OK" else []
        if not uids:
            return f"not in {folder} (already archived?)"
        for uid in uids:
            conn.uid("MOVE", uid, f'"{all_mail}"')
        return f"archived ({len(uids)} msg)"
    finally:
        try:
            conn.logout()
        except Exception:
            pass
