"""Send a plain-text notification email via Gmail SMTP (reuses the receipts
mailbox app password). Used by the nightly job to flag anything needing attention."""
from __future__ import annotations

import smtplib
from email.message import EmailMessage

from . import config


def send_email(subject: str, body: str) -> str:
    """Email NOTIFY_EMAIL. Returns a short status string; never raises."""
    to = config.env("NOTIFY_EMAIL")
    if not to:
        return "NOTIFY_EMAIL not set; notification skipped"
    host = config.env("SMTP_HOST", "smtp.gmail.com")
    port = int(config.env("SMTP_PORT", "587"))
    user = config.require_env("IMAP_USER")
    password = config.require_env("IMAP_PASSWORD")

    msg = EmailMessage()
    msg["From"] = user
    msg["To"] = to
    msg["Subject"] = subject
    msg.set_content(body)
    try:
        with smtplib.SMTP(host, port, timeout=30) as s:
            s.starttls()
            s.login(user, password)
            s.send_message(msg)
        return f"emailed {to}"
    except Exception as exc:  # noqa: BLE001 - notification must not crash the job
        return f"email FAILED: {type(exc).__name__}: {exc}"
