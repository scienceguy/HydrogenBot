#!/usr/bin/env python3
"""
d6_cross_venue_safe.py
Safe strict-expiry matcher for cross-venue Kalshi <-> Polymarket US books.

Fixes the D6 crash where expiry_from_ticker() returns None:
- NEVER falls back to asset-only matching when expiry is None (tombstoned).
- Skips rows without a valid asset or expiry token and tracks skip counts.
- Accepts both compact and canonical slug date formats.
"""

from __future__ import annotations

import re
from typing import Iterable, List, Optional, Tuple

MONTHS = {
    "JAN": "01", "FEB": "02", "MAR": "03", "APR": "04", "MAY": "05", "JUN": "06",
    "JUL": "07", "AUG": "08", "SEP": "09", "OCT": "10", "NOV": "11", "DEC": "12",
}
EXPIRY_RE = re.compile(r"(\d{2}[A-Z]{3}\d{2}\d{4}|20\d{2}-\d{2}-\d{2}T\d{2}:\d{2})")
ASSET_MAP = {
    "KXBTCD": "btc",
    "KXBTC15M": "btc",
    "KXBTC": "btc",
    "KXETHD": "eth",
    "KXETH15M": "eth",
    "KXETH": "eth",
    "KXSOL": "sol",
    "KXXRP": "xrp",
}


def asset_from_ticker(ticker: str) -> Optional[str]:
    up = ticker.upper()
    for prefix, asset in sorted(ASSET_MAP.items(), key=lambda kv: -len(kv[0])):
        if prefix in up:
            return asset
    return None


def expiry_from_ticker(ticker: str) -> Optional[str]:
    """Return a canonical YYYY-MM-DD-HHMMz token from a Kalshi ticker."""
    m = EXPIRY_RE.search(ticker.upper())
    if not m:
        return None
    token = m.group(1)
    if "T" in token:
        # ISO form 2026-12-30T06:00
        y, mo, d = token.split("-")[:3]
        hh, mm = token.split("T")[1].split(":")[:2]
        return f"{y}-{mo}-{d}-{hh}{mm}z"
    # Compact form 26DEC300600 -> yy=26, mon=DEC, dd=30, hhmm=0600
    yy, mon, dd, hhmm = token[:2], token[2:5], token[5:7], token[7:]
    if mon not in MONTHS:
        return None
    return f"20{yy}-{MONTHS[mon]}-{dd}-{hhmm}z"


def expiry_from_slug(slug: str) -> Optional[str]:
    """Return a canonical YYYY-MM-DD-HHMMz token from a Poly US slug."""
    up = slug.upper()
    m = re.search(r"(\d{2}[A-Z]{3}\d{2}\d{4})", up)
    if m:
        token = m.group(1)
        dd, mon, yy, hhmm = token[:2], token[2:5], token[5:7], token[7:]
        if mon in MONTHS:
            return f"20{yy}-{MONTHS[mon]}-{dd}-{hhmm}z"
    m = re.search(r"(20\d{2}-\d{2}-\d{2}-\d{4})", up)
    if m:
        return m.group(1).lower() + "z"
    return None


def select_best_poly_slug(
    full_ticker: str,
    poly_slugs: Iterable[str],
) -> Tuple[Optional[str], str]:
    """Return (matched_slug, reason).

    reason is one of: "matched", "skipped_no_asset", "skipped_no_expiry", "skipped_no_poly".
    Strictly refuses asset-only matching when expiry_from_ticker() returns None.
    """
    asset = asset_from_ticker(full_ticker)
    if not asset:
        return None, "skipped_no_asset"
    exp = expiry_from_ticker(full_ticker)
    if exp is None:
        return None, "skipped_no_expiry"

    matching: List[str] = []
    for slug in poly_slugs:
        s_low = slug.lower()
        if asset not in s_low:
            continue
        if expiry_from_slug(slug) != exp:
            continue
        matching.append(slug)

    if not matching:
        return None, "skipped_no_poly"

    matching.sort(key=lambda s: (len(s), s))
    return matching[0], "matched"
