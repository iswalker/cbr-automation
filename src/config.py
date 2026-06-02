"""Shared paths and environment loading."""
from __future__ import annotations

import os
from pathlib import Path

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent.parent
CONFIG_DIR = ROOT / "config"
INBOX_DIR = ROOT / "inbox"
PROCESSED_DIR = ROOT / "processed"
DATA_DIR = ROOT / "data"
SCREENSHOTS_DIR = ROOT / "screenshots"
QUEUE_CSV = DATA_DIR / "queue.csv"
RETAILERS_CSV = ROOT / "Retailers.csv"

# Load config/.env (no-op if absent so --help etc. still work).
load_dotenv(CONFIG_DIR / ".env")

IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".webp", ".gif"}


def env(name: str, default: str | None = None) -> str | None:
    return os.environ.get(name, default)


def require_env(name: str) -> str:
    val = os.environ.get(name)
    if not val:
        raise SystemExit(
            f"Missing required env var {name!r}. "
            f"Copy config/.env.example to config/.env and fill it in."
        )
    return val


def ensure_dirs() -> None:
    for d in (INBOX_DIR, PROCESSED_DIR, DATA_DIR, SCREENSHOTS_DIR):
        d.mkdir(parents=True, exist_ok=True)
