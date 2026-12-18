#!/usr/bin/env python3
"""Alpha v11 markout asymmetry analysis - read-only from recorder files."""

import json
import bisect
import sys
from collections import defaultdict
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

BOOK_TOLERANCE_MS = 2000
HORIZONS_MS = (1000, 3000, 10000)

def compute_mid_cents(book_rec: dict) -> Optional[float]:
    yb = book_rec.get("yes_bid")
    ya = book_rec.get("yes_ask")
    if yb is not None and ya is not None:
        return (yb + ya) / 2.0
    return None

def compute_mid_prob(book_rec: dict) -> Optional[float]:
    mid_cents = compute_mid_cents(book_rec)
    if mid_cents is not None:
        return mid_cents / 100.0
    return None

def build_book_index(book_records: List[dict]) -> dict:
    ordered = sorted(book_records, key=lambda r: r.get("ts", 0))
    return {"ts": [r.get("ts", 0) for r in ordered], "recs": ordered}

def find_near_book(
    book_records: List[dict],
    target_ts: int,
    tolerance_ms: int = BOOK_TOLERANCE_MS,
    book_index: Optional[dict] = None,
) -> Tuple[Optional[dict], bool]:
    if book_index is not None:
        ts_list = book_index["ts"]
        recs = book_index["recs"]
        candidates = [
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

    best = None
    best_diff = float("inf")
    best_after = False

    for rec, rec_ts in candidates:
        diff = abs(rec_ts - target_ts)
        is_after = rec_ts >= target_ts
        better = diff < best_diff or (diff == best_diff and is_after and not best_after)
        if better:
            best = rec
            best_diff = diff
            best_after = is_after

    found = best is not None and best_diff <= tolerance_ms
    return best, found

def _sign_for_side(trade_side: str) -> int:
    if trade_side == "yes":
        return 1
    if trade_side == "no":
        return -1
    return 0

def compute_markout(
    book_records: List[dict],
    trade: dict,
    horizon_ms: int,
    tolerance_ms: int = BOOK_TOLERANCE_MS,
    book_index: Optional[dict] = None,
) -> dict:
    mid_fill_prob = trade.get("mid_fill")
    if mid_fill_prob is not None:
        # Era-aware conversion. The recorder changed mid_fill's units on
        # 2026-12-18T09:30Z: rows before carry CENTS (e.g. 41.5), rows at
        # or after carry PROBABILITY (e.g. 0.165). A bare /100.0 now
        # double-converts (0.165 -> 0.00165). The era boundary is
        # ts < 1797586140000 cents, ts >= 1797586200000 probability.
        if mid_fill_prob > 1.0:
            mid_fill_prob = mid_fill_prob / 100.0
        # values already in (0,1] are probability-era rows: untouched
    
    fill_ts = trade.get("orderbook_ts") or trade.get("ts")
    if fill_ts is None:
        return {"computable": False, "reason": "no fill timestamp"}
    
    if mid_fill_prob is None:
        return {"computable": False, "reason": "mid_fill absent"}
    
    target_ts = fill_ts + horizon_ms
    book_rec, found = find_near_book(book_records, target_ts, tolerance_ms, book_index)
    
    if not found:
        return {"computable": False, "reason": f"no book record within {tolerance_ms//1000}s of t+{horizon_ms//1000}s"}
    
    mid_target_prob = compute_mid_prob(book_rec)
    if mid_target_prob is None:
        return {"computable": False, "reason": "book record missing yes_bid/yes_ask"}
    
    trade_side = trade.get("side", "")
    sign = _sign_for_side(trade_side)
    
    if sign == 0:
        return {"computable": False, "reason": "unknown trade side"}
    
    adverse_prob = sign * (mid_target_prob - mid_fill_prob)
    adverse_cents = adverse_prob * 100.0
    
    return {
        "computable": True,
        "mid_fill_cents": trade.get("mid_fill"),
        "mid_target_cents": mid_target_prob * 100.0,
        "adverse_cents": adverse_cents,
        "reason": "computable",
    }

def _series_key_from_ticker(ticker: str) -> str:
    if not ticker:
        return ""
    if ticker.startswith("KX"):
        return ticker.split("-")[0]
    return ticker[:6] if len(ticker) >= 6 else ticker

def load_book_records(recorder_dir: str) -> Dict[str, List[dict]]:
    books = defaultdict(list)
    data_path = Path(recorder_dir)
    for f in sorted(data_path.glob("book_*.jsonl")):
        series_key = f.stem[5:].upper()  # strip "book_" prefix
        for line in f.open("r", encoding="utf-8"):
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
                books[series_key].append(rec)
            except json.JSONDecodeError:
                continue
    return dict(books)

def load_trade_records(recorder_dir: str) -> List[dict]:
    trades = []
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

def bucket_price(price_cents):
    if price_cents is None:
        return "none"
    if price_cents < 50:
        return "<50"
    elif price_cents < 60:
        return "50-60"
    elif price_cents < 70:
        return "60-70"
    elif price_cents < 80:
        return "70-80"
    elif price_cents < 90:
        return "80-90"
    else:
        return "90-100"

def main():
    recorder_dir = "/tmp/opencode/markout_sample"
    
    print("Loading book records...")
    book_by_series = load_book_records(recorder_dir)
    for sk, recs in book_by_series.items():
        print(f"  {sk}: {len(recs)} book records")
    
    print("Loading trade records...")
    trades = load_trade_records(recorder_dir)
    print(f"  Total trades: {len(trades)}")
    
    # Index book records by series
    book_index_cache = {}
    for sk, recs in book_by_series.items():
        book_index_cache[sk] = build_book_index(recs)
    
    # Process trades
    results_by_horizon = {1000: [], 3000: [], 10000: []}
    unmeasurable_counts = defaultdict(int)
    total_trades = 0
    
    for trade in trades:
        ticker = trade.get("ticker", "")
        series_key = _series_key_from_ticker(ticker)
        
        # Find matching book records
        book_recs = book_by_series.get(series_key, [])
        if not book_recs:
            unmeasurable_counts["no_book_for_series"] += 1
            continue
        
        book_index = book_index_cache.get(series_key)
        
        for horizon_ms in HORIZONS_MS:
            total_trades += 1
            result = compute_markout(book_recs, trade, horizon_ms, BOOK_TOLERANCE_MS, book_index)
            result["horizon"] = f"+{horizon_ms//1000}s"
            result["trade"] = trade
            results_by_horizon[horizon_ms].append(result)
            if not result["computable"]:
                unmeasurable_counts[result["reason"]] += 1
    
    print(f"\nTotal trade-horizon pairs: {total_trades}")
    print(f"Unmeasurable counts:")
    for reason, count in sorted(unmeasurable_counts.items(), key=lambda x: -x[1]):
        print(f"  {reason}: {count}")
    
    # Aggregate by horizon
    for horizon_ms in HORIZONS_MS:
        label = f"+{horizon_ms//1000}s"
        results = results_by_horizon[horizon_ms]
        computable = [r for r in results if r["computable"]]
        adverse_vals = [r["adverse_cents"] for r in computable]
        
        print(f"\n{label}: computable={len(computable)}/{len(results)} ({len(computable)/len(results)*100:.1f}%)")
        if adverse_vals:
            mean_adv = sum(adverse_vals) / len(adverse_vals)
            sorted_vals = sorted(adverse_vals)
            n = len(sorted_vals)
            median_adv = sorted_vals[n//2] if n % 2 == 1 else (sorted_vals[n//2-1] + sorted_vals[n//2]) / 2
            print(f"  Mean adverse: {mean_adv:.2f} cents")
            print(f"  Median adverse: {median_adv:.2f} cents")
        else:
            print(f"  Mean adverse: UNMEASURED")
            print(f"  Median adverse: UNMEASURED")
    
    # Bucket analysis for computable trades
    print("\n" + "="*70)
    print("ASYMMETRY BY SIDE AND PRICE BUCKET (computable trades only)")
    print("="*70)
    
    for horizon_ms in HORIZONS_MS:
        label = f"+{horizon_ms//1000}s"
        results = results_by_horizon[horizon_ms]
        computable = [r for r in results if r["computable"]]
        
        if not computable:
            print(f"\n{label}: No computable trades")
            continue
        
        # Group by side and price bucket
        side_bucket_stats = defaultdict(lambda: defaultdict(list))
        
        for r in computable:
            trade = r["trade"]
            side = trade.get("side", "unknown")
            entry_price = trade.get("price")
            if entry_price is None:
                continue
            bucket = bucket_price(entry_price)
            side_bucket_stats[side][bucket].append(r["adverse_cents"])
        
        print(f"\n--- {label} ---")
        for side in ["yes", "no"]:
            print(f"\n  Side: {side}")
            for bucket in ["<50", "50-60", "60-70", "70-80", "80-90", "90-100"]:
                vals = side_bucket_stats[side].get(bucket, [])
                if not vals:
                    continue
                n = len(vals)
                mean_adv = sum(vals) / n
                sorted_vals = sorted(vals)
                median_adv = sorted_vals[n//2] if n % 2 == 1 else (sorted_vals[n//2-1] + sorted_vals[n//2]) / 2
                # Dollar-weighted
                dollar_weighted = sum(vals) / n  # same as mean for equal size
                print(f"    {bucket}: n={n}, mean_adv={mean_adv:.2f}, median_adv={median_adv:.2f}")
    
    # Dollar-weighted asymmetry across all buckets
    print("\n" + "="*70)
    print("OVERALL ASYMMETRY (dollar-weighted)")
    print("="*70)
    
    for horizon_ms in HORIZONS_MS:
        label = f"+{horizon_ms//1000}s"
        results = results_by_horizon[horizon_ms]
        computable = [r for r in results if r["computable"]]
        
        if not computable:
            print(f"{label}: No computable trades")
            continue
        
        # Total adverse move (sum of adverse_cents)
        total_adverse = sum(r["adverse_cents"] for r in computable)
        n = len(computable)
        mean_overall = total_adverse / n if n > 0 else 0
        
        # By side
        yes_vals = [r["adverse_cents"] for r in computable if r["trade"].get("side") == "yes"]
        no_vals = [r["adverse_cents"] for r in computable if r["trade"].get("side") == "no"]
        
        yes_mean = sum(yes_vals) / len(yes_vals) if yes_vals else 0
        no_mean = sum(no_vals) / len(no_vals) if no_vals else 0
        
        print(f"\n{label}: n={n}, overall_mean={mean_overall:.2f} cents")
        print(f"  yes buys: n={len(yes_vals)}, mean={yes_mean:.2f}")
        print(f"  no buys:  n={len(no_vals)}, mean={no_mean:.2f}")
        print(f"  Asymmetry (yes - no): {yes_mean - no_mean:.2f} cents")

if __name__ == "__main__":
    main()