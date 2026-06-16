"""Load the canonical retailer list and fuzzy-match parsed merchant names."""
from __future__ import annotations

import csv
from functools import lru_cache

from rapidfuzz import fuzz, process, utils

from . import config

# Merchants that must never be auto-submitted to CBR, regardless of match score.
# Add entries here (exact canonical name as it appears in Retailers.csv).
MERCHANT_BLACKLIST: frozenset[str] = frozenset({
    "Total Diabetes Supply",
})


@lru_cache(maxsize=1)
def load_retailers() -> list[str]:
    """Read retailer names from Retailers.csv (first column, header skipped)."""
    names: list[str] = []
    with open(config.RETAILERS_CSV, newline="", encoding="utf-8-sig") as f:
        for i, row in enumerate(csv.reader(f)):
            if not row:
                continue
            value = row[0].strip()
            if not value:
                continue
            if i == 0 and value.lower() in {"merchants", "merchant", "retailer", "retailers"}:
                continue  # header
            names.append(value)
    if not names:
        raise SystemExit(f"No retailers found in {config.RETAILERS_CSV}")
    return names


def match_merchant(raw: str) -> tuple[str | None, float]:
    """Return (best_canonical_name, score 0-100) for a raw parsed merchant string."""
    if not raw:
        return None, 0.0
    result = process.extractOne(
        raw, load_retailers(), scorer=fuzz.WRatio, processor=utils.default_process
    )
    if result is None:
        return None, 0.0
    name, score, _ = result
    return name, float(score)
