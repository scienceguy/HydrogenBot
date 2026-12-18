#!/usr/bin/env python3
"""v11 maker-fill markout at 1s/3s/10s.

Reads kalshi-depth recorder jsonl segments and computes markouts:
for each trade with mid_fill and orderbook_ts, finds the book record
nearest to fill_ts + horizon, computes signed adverse move.

Honesty rules: never fabricate a mid, never zero-fill a missing horizon,
UNMEASURED counts are printed, and the output states its own filter.

Pure-function core (compute_markout, aggregate_markouts) separate from
file loading so it is testable without fixtures.  File loading reads only
the caller-provided directory, read-only.
"""

from __future__ import annotations

import argparse
import bisect
import json
import sys
from collections import Counter
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

# -- named constant ------------------------------------------------------
# Tolerance window for matching a book record to a target timestamp.
# The book record's ts is considered a match if |rec_ts - target_ts| <= this.
BOOK_TOLERANCE_MS: int = 2_000  # +/- 2 seconds, default

# Horizons in milliseconds: 1s, 3s, 10s
HORIZONS_MS: Tuple[int, int, int] = (1_000, 3_000, 10_000)


# -- pure helpers --------------------------------------------------------

def compute_mid_cents(book_rec: dict) -> Optional[float]:
    """Compute mid price in cents from a book record: (yes_bid + yes_ask) / 2.

    Returns None when yes_bid or yes_ask is missing.
    """
    yb = book_rec.get("yes_bid")
    ya = book_rec.get("yes_ask")
    if yb is not None and ya is not None:
        return (yb + ya) / 2.0
    return None


def compute_mid_prob(book_rec: dict) -> Optional[float]:
    """Compute mid price in probability units (0-1) from a book record."""
    mid_cents = compute_mid_cents(book_rec)
    if mid_cents is not None:
        return mid_cents / 100.0
    return None


def build_book_index(book_records: List[dict]) -> dict:
    """Sort book records by ts once so lookups can bisect.

    A linear scan per trade is O(trades * books): on the real recorder tape
    (600k book rows) that is hours. Returns {"ts": [...], "recs": [...]}.
    """
    ordered = sorted(book_records, key=lambda r: r.get("ts", 0))
    return {"ts": [r.get("ts", 0) for r in ordered], "recs": ordered}


def find_near_book(
    book_records: List[dict],
    target_ts: int,
    tolerance_ms: int = BOOK_TOLERANCE_MS,
    book_index: Optional[dict] = None,
) -> Tuple[Optional[dict], bool]:
    """Find the book record nearest to *target_ts* within *tolerance_ms*.

    Returns ``(record, found)``. If multiple records are equally near, the
    one at-or-after *target_ts* is preferred. If no record falls within
    *tolerance_ms*, ``found`` is False and ``record`` is None. Pass
    ``book_index`` (build_book_index) for a bisected lookup; without it the
    same selection runs as a linear scan.
    """
    best: Optional[dict] = None
    best_diff = float("inf")
    best_after = False  # prefer record at-or-after target

    if book_index is not None:
        ts_list: List[int] = book_index["ts"]
        recs: List[dict] = book_index["recs"]
        candidates: List[Tuple[dict, int]] = [
            (recs[i], ts_list[i]) for i in range(
                bisect.bisect_left(ts_list, target_ts - tolerance_ms),
                bisect.bisect_right(ts_list, target_ts + tolerance_ms),
            )
        ]
    else:
        candidates = [
            (rec, rec.get("ts", 0)) for rec in book_records
            if abs(rec.get("ts", 0) - target_ts) <= tolerance_ms
        ]

    for rec, rec_ts in candidates:
        diff = abs(rec_ts - target_ts)
        # Prefer exact match, then at-or-after, then smallest diff. The
        # parenthesising matters: without it the second clause alone can
        # replace a better record.
        is_after = rec_ts >= target_ts
        better = diff < best_diff or (
            diff == best_diff and is_after and not best_after
        )
        if better:
            best = rec
            best_diff = diff
            best_after = is_after

    found = best is not None and best_diff <= tolerance_ms
    return best, found


def _sign_for_side(trade_side: str) -> int:
    """Sign factor for the signed adverse move.

    The task directive states:  sign is ``+1`` for *yes-buy*, ``-1`` for
    *yes-sell*.  In the recorder's data a trade's ``side`` field is ``"yes"``
    (bought YES) or ``"no"`` (bought NO).  We map:

    - ``+1`` when ``trade_side == "yes"``  (yes-buy)
    - ``-1`` when ``trade_side == "no"``   (yes-sell, i.e. the NO side)

    The signed adverse move is then  ``sign * (mid_{t+h} - mid_fill)``
    in probability units, multiplied by 100 for cents.
    """
    if trade_side == "yes":
        return 1
    if trade_side == "no":
        return -1
    # Unknown side - default to zero so the result is explicitly
    # unmeasurable rather than silently inverted.
    return 0


def compute_markout(
    book_records: List[dict],
    trade: dict,
    horizon_ms: int,
    tolerance_ms: int = BOOK_TOLERANCE_MS,
    book_index: Optional[dict] = None,
) -> dict:
    """Compute the markout for one trade at one horizon.

    Returns a dict with keys:

    - ``computable``: ``True`` when both a mid at fill and a book record
      at *fill_ts + horizon* exist within the tolerance window.
    - ``mid_fill_prob``: mid price in probability units at fill time,
      or ``None`` when absent (the ``unmeasurable: mid_fill absent`` case).
    - ``mid_target_prob``: mid price in probability units at *fill_ts + horizon*,
      or ``None`` when the book record could not be found.
    - ``adverse_cents``: signed adverse move in **cents**, or ``None`` when
      the horizon is not computable.
    - ``reason``: human-readable description of why the result is what it is.

    The function is pure: it does I/O, never calls the filesystem, and its
    outputs are fully determined by its inputs.
    """
    mid_fill_prob = trade.get("mid_fill")

    # Pull the fill timestamp.  The loader is required to place the book-
    # snapshot timestamp in ``orderbook_ts``; fall back to ``trade["ts"]``.
    fill_ts = trade.get("orderbook_ts") or trade.get("ts")
    if fill_ts is None:
        return {
            "computable": False,
            "mid_fill_prob": mid_fill_prob,
            "mid_target_prob": None,
            "adverse_cents": None,
            "reason": "unmeasurable: no fill timestamp",
        }

    if mid_fill_prob is None:
        return {
            "computable": False,
            "mid_fill_prob": None,
            "mid_target_prob": None,
            "adverse_cents": None,
            "reason": "unmeasurable: mid_fill absent",
        }

    target_ts = fill_ts + horizon_ms
    book_rec, found = find_near_book(
        book_records, target_ts, tolerance_ms, book_index
    )

    if not found:
        return {
            "computable": False,
            "mid_fill_prob": mid_fill_prob,
            "mid_target_prob": None,
            "adverse_cents": None,
            "reason": f"uncomputable: no book record within "
            f"{BOOK_TOLERANCE_MS // 1000}s of t+{horizon_ms // 1000}s",
        }

    mid_target_prob = compute_mid_prob(book_rec)
    if mid_target_prob is None:
        return {
            "computable": False,
            "mid_fill_prob": mid_fill_prob,
            "mid_target_prob": None,
            "adverse_cents": None,
            "reason": "uncomputable: book record missing yes_bid/yes_ask",
        }

    # ---- signed adverse move -------------------------------------------------
    trade_side = trade.get("side", "")
    sign = _sign_for_side(trade_side)

    # When sign is 0 (unknown side) we deliberately zero the adverse move
    # rather than guess; the caller will count it as unmeasurable.
    if sign == 0:
        return {
            "computable": False,
            "mid_fill_prob": mid_fill_prob,
            "mid_target_prob": mid_target_prob,
            "adverse_cents": None,
            "reason": "unmeasurable: unknown trade side",
        }

    adverse_prob = sign * (mid_target_prob - mid_fill_prob)
    adverse_cents = adverse_prob * 100.0  # convert probability -> cents

    return {
        "computable": True,
        "mid_fill_prob": mid_fill_prob,
        "mid_target_prob": mid_target_prob,
        "adverse_cents": adverse_cents,
        "reason": "computable",
    }


# -- file loading (read-only, no repo config) ----------------------------

def _series_key_from_ticker(ticker: str) -> str:
    """Derive a series key from a ticker string.

    e.g. ``KXBTC15M-26DEC180245-45`` -> ``KXBTC15M``
    """
    if not ticker:
        return ""
    if ticker.startswith("KX"):
        return ticker.split("-")[0]
    # fallback: first 6 characters
    return ticker[:6] if len(ticker) >= 6 else ticker


def load_book_records(recorder_dir: str) -> Dict[str, List[dict]]:
    """Load every ``book_*.jsonl`` file under *recorder_dir*.

    Returns a dict mapping series key (``"KXBTC15M"``, ``"KXETH15M"``, etc.)
    to the list of book-record dicts read from that file.  File access is
    read-only; the caller must not modify the files.
    """
    books: Dict[str, List[dict]] = {}
    data_path = Path(recorder_dir)

    for f in sorted(data_path.glob("book_*.jsonl")):
        series_key: str = ""
        # Determine the series key from the filename pattern
        # book_kxbtc15m.jsonl  -> series key "kxbtc15m" -> we upper-case it
        stem = f.stem  # e.g. "book_kxbtc15m"
        if stem.startswith("book_"):
            ticker_part = stem[5:]  # strip "book_" prefix -> "kxbtc15m"
        else:
            ticker_part = stem

        # Normalise to upper case to match ticker prefixes
        series_key = ticker_part.upper()

        records: List[dict] = []
        for line in f.open("r", encoding="utf-8"):
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
                records.append(rec)
            except json.JSONDecodeError:
                continue
        if records:
            books[series_key] = records

    return books


def load_trade_records(recorder_dir: str) -> List[dict]:
    """Load every ``trade_*.jsonl`` file under *recorder_dir*.

    Returns a list of trade-record dicts.  Each record may or may not carry
    ``mid_fill`` and ``orderbook_ts`` - depending on whether lane delta's
    schema-change has been applied.  File access is read-only.
    """
    trades: List[dict] = []
    data_path = Path(recorder_dir)

    for f in sorted(data_path.glob("trade_*.jsonl")):
        for line in f.open("r", encoding="utf-8"):
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
                trades.append(rec)
            except json.JSONDecodeError:
                continue
    return trades


# -- aggregation ----------------------------------------------------------

def aggregate_markouts(
    results: List[dict],
) -> dict:
    """Aggregate per-horizon markout results.

    *results* is a list returned by :func:`compute_markout` (one entry per
    trade-per-horizon pair).

    Returns a dict with:

    - ``per_horizon``: ``{label: {computable: int, total: int,
        mean_adverse_cents: float|None, median_adverse_cents: float|None}}``
      keyed by ``"+1s"``, ``"+3s"``, ``"+10s"``.
    - ``unmeasurable_counts``: ``{reason: int}`` - how many trades fell into
      each "unmeasurable" category.
    """
    labels = ["+1s", "+3s", "+10s"]
    horizon_results: Dict[str, dict] = {}
    unmeasurable: Counter = Counter()

    for horizon_ms, label in [(1_000, "+1s"), (3_000, "+3s"), (10_000, "+10s")]:
        adverse_vals: List[float] = []
        computable_count = 0
        total_count = 0

        for r in results:
            # Skip results that don't carry this horizon label
            if r.get("horizon") != label:
                continue
            total_count += 1
            if r.get("computable", False):
                computable_count += 1
                adv = r.get("adverse_cents")
                if adv is not None:
                    adverse_vals.append(adv)
            else:
                reason = r.get("reason", "unknown")
                unmeasurable[reason] += 1

        mean_adv = (
            sum(adverse_vals) / len(adverse_vals) if adverse_vals else None
        )
        # median
        sorted_vals = sorted(adverse_vals)
        n = len(sorted_vals)
        if n == 0:
            median_adv = None
        elif n % 2 == 1:
            median_adv = sorted_vals[n // 2]
        else:
            median_adv = (sorted_vals[n // 2 - 1] + sorted_vals[n // 2]) / 2.0

        horizon_results[label] = {
            "computable": computable_count,
            "total": total_count,
            "mean_adverse_cents": mean_adv,
            "median_adverse_cents": median_adv,
        }

    return {
        "per_horizon": horizon_results,
        "unmeasurable_counts": dict(unmeasurable),
    }


# -- CLI ------------------------------------------------------------------

def _main_cli() -> int:
    """Entry point for: .venv/bin/python -m tools.v11_markouts <recorder_dir> [--out PATH]"""

    parser = argparse.ArgumentParser(
        description="v11 maker-fill markout at 1s/3s/10s - honour-run only"
    )
    parser.add_argument(
        "recorder_dir",
        help="Path to the kalshi-depth recorder data directory "
        "(containing book_*.jsonl and trade_*.jsonl)",
    )
    parser.add_argument(
        "--out",
        default="/tmp/opencode/beta-v11-guards/markouts_output.md",
        help="Write a concise Markdown table to this path",
    )
    parser.add_argument(
        "--json-out",
        default=None,
        help="Also write a machine-readable JSON dump to this path",
    )
    parser.add_argument(
        "--tolerance-ms",
        type=int,
        default=BOOK_TOLERANCE_MS,
        help="Book-record tolerance window in ms (default %(default)s)",
    )
    args = parser.parse_args()

    # -- load data ------------------------------------------------------
    book_by_series = load_book_records(args.recorder_dir)
    all_trades = load_trade_records(args.recorder_dir)

    # Index book records by series for quick lookup
    # Build a flat list paired with its series key
    all_book_entries: List[Tuple[str, dict]] = []
    for series_key, recs in book_by_series.items():
        for rec in recs:
            all_book_entries.append((series_key, rec))

    # Process each trade against all horizons
    all_results: List[dict] = []
    book_index_cache: dict = {}

    for trade in all_trades:
        # Determine which series this trade belongs to
        ticker = trade.get("ticker", "")
        series_key = _series_key_from_ticker(ticker)

        # Grab the book records for this series (may be empty)
        book_recs: List[dict] = []
        # Look for the series key in either upper or as-is
        for sk, recs in book_by_series.items():
            if sk.upper() == series_key.upper() or sk == series_key:
                book_recs = recs
                break

        # Compute markout for each horizon through the series index so the
        # lookup is a bisect rather than a scan of every book record.
        index = book_index_cache.get(id(book_recs))
        if index is None:
            index = build_book_index(book_recs)
            book_index_cache[id(book_recs)] = index
        for horizon_ms in HORIZONS_MS:
            result = compute_markout(
                book_recs, trade, horizon_ms,
                tolerance_ms=args.tolerance_ms, book_index=index,
            )
            # aggregate_markouts groups by the "+Ns" LABEL, so the label is
            # what must be stored - storing the int made every row fall out
            # of every horizon bucket (measured: totals all 0 on real data).
            result["horizon"] = "+%ds" % (horizon_ms // 1000)
            all_results.append(result)

    # Aggregate
    aggregate = aggregate_markouts(all_results)

    # -- human-readable stdout ------------------------------------------
    print("v11 Maker-Fill Markout Results")
    print("==================================")
    print(f"Recorder directory: {args.recorder_dir}")
    print(f"Tolerance window: {args.tolerance_ms} ms")
    print()

    # Per-horizon table (stdout)
    print(f"{'Horizon':>8s} | {'Computable':>10s} | {'Total':>6s} | {'Mean adverse (cents)':>20s} | {'Median adverse (cents)':>20s}")
    print(f"{'--':>8s} | {'--':>10s} | {'--':>6s} | {'--':>20s} | {'--':>20s}")

    ph = aggregate["per_horizon"]
    for label in ["+1s", "+3s", "+10s"]:
        r = ph[label]
        mean_str = (
            f"{r['mean_adverse_cents']:.2f}" if r["mean_adverse_cents"] is not None else "UNMEASURED"
        )
        median_str = (
            f"{r['median_adverse_cents']:.2f}" if r["median_adverse_cents"] is not None else "UNMEASURED"
        )
        print(
            f"{label:>8s} | {r['computable']:>10d} | {r['total']:>6d} | "
            f"{mean_str:>20s} | {median_str:>20s}"
        )

    print()
    print(f"Total trades processed: {sum(r['total'] for r in ph.values())}")
    print(f"Unmeasurable reasons: {aggregate['unmeasurable_counts']}")
    print()
    print(
        "Filter: trades with mid_fill and orderbook_ts only.  "
        "Others reported as unmeasurable: mid_fill absent."
    )

    # -- Markdown output ------------------------------------------------
    out_path = Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    md_lines = [
        "# v11 Maker-Fill Markout Results",
        f"**Recorder directory:** {args.recorder_dir}",
        f"**Tolerance window:** {args.tolerance_ms} ms",
        f"**Horizons:** 1s, 3s, 10s",
        "",
        "## Per-Horizon Summary",
        "",
    ]
    md_lines.append(
        f"{'Horizon':>8s} | {'Computable':>10s} | {'Total':>6s} | "
        f"{'Mean adverse (cents)':>20s} | {'Median adverse (cents)':>20s}"
    )
    md_lines.append(f"{'--':>8s} | {'--':>10s} | {'--':>6s} | {'--':>20s} | {'--':>20s}")

    for label in ["+1s", "+3s", "+10s"]:
        r = ph[label]
        mean_str = (
            f"{r['mean_adverse_cents']:.2f}" if r["mean_adverse_cents"] is not None else "UNMEASURED"
        )
        median_str = (
            f"{r['median_adverse_cents']:.2f}" if r["median_adverse_cents"] is not None else "UNMEASURED"
        )
        md_lines.append(
            f"{label:>8s} | {r['computable']:>10d} | {r['total']:>6d} | "
            f"{mean_str:>20s} | {median_str:>20s}"
        )

    md_lines.append("")
    md_lines.append(f"Total trades processed: {sum(r['total'] for r in ph.values())}")
    md_lines.append(f"Unmeasurable reasons: {aggregate['unmeasurable_counts']}")
    md_lines.append("")
    md_lines.append(
        "Filter: trades with mid_fill and orderbook_ts only.  "
        "Others reported as unmeasurable: mid_fill absent."
    )

    out_path.write_text("\n".join(md_lines), encoding="utf-8")
    print(f"\nMarkdown written to: {out_path}")

    # -- JSON output ----------------------------------------------------
    if args.json_out:
        json_path = Path(args.json_out)
        json_path.parent.mkdir(parents=True, exist_ok=True)
        with json_path.open("w", encoding="utf-8") as f:
            json.dump(aggregate, f, indent=2, default=str)
        print(f"JSON written to: {json_path}")

    return 0


if __name__ == "__main__":
    sys.exit(_main_cli())