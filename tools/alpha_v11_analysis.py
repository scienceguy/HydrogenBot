#!/usr/bin/env python3
"""Alpha v11 population analysis - read-only, no money-path changes."""

import collections
import json
import math
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from v11_loss_attribution import load_trades, calibration_lambda


def main():
    trades, stats = load_trades()
    
    # Filter Kalshi only
    kalshi_trades = [t for t in trades if t.get("venue") == "kalshi"]
    
    print("=" * 60)
    print("TASK 1: Kalshi population overview")
    print("=" * 60)
    print(f"Total Kalshi rows: {len(kalshi_trades)}")
    
    measurable = [t for t in kalshi_trades if t.get("realized_pnl_dollars") is not None]
    print(f"Rows with realized_pnl_dollars not None: {len(measurable)}")
    
    # Entry price distribution
    in_band_72_83 = [t for t in kalshi_trades if isinstance(t.get("entry_price_cents"), int) and 72 <= t["entry_price_cents"] <= 83]
    in_band_72_84 = [t for t in kalshi_trades if isinstance(t.get("entry_price_cents"), int) and 72 <= t["entry_price_cents"] <= 84]
    outside_72_83 = [t for t in kalshi_trades if isinstance(t.get("entry_price_cents"), int) and not (72 <= t["entry_price_cents"] <= 83)]
    outside_72_84 = [t for t in kalshi_trades if isinstance(t.get("entry_price_cents"), int) and not (72 <= t["entry_price_cents"] <= 84)]
    no_price = [t for t in kalshi_trades if not isinstance(t.get("entry_price_cents"), int)]
    
    print(f"\nEntry price distribution:")
    print(f"  In [72,83]: {len(in_band_72_83)}")
    print(f"  In [72,84]: {len(in_band_72_84)}")
    print(f"  Outside [72,83]: {len(outside_72_83)}")
    print(f"  Outside [72,84]: {len(outside_72_84)}")
    print(f"  No price: {len(no_price)}")
    
    # Model_prob + market_prob both present
    both_probs = [t for t in kalshi_trades if t.get("model_prob") is not None and t.get("market_prob") is not None]
    print(f"\nRows with both model_prob and market_prob: {len(both_probs)}")
    
    # Chronological 70/30 split
    sorted_trades = sorted(kalshi_trades, key=lambda t: t.get("order_ts", ""))
    split_idx = int(len(sorted_trades) * 0.7)
    is_trades = sorted_trades[:split_idx]
    oos_trades = sorted_trades[split_idx:]
    
    print(f"\nChronological 70/30 split:")
    print(f"  IS (first 70%): {len(is_trades)}")
    print(f"  OOS (last 30%): {len(oos_trades)}")
    
    # OOS measurable and in-band
    oos_measurable = [t for t in oos_trades if t.get("realized_pnl_dollars") is not None]
    oos_in_band_72_83 = [t for t in oos_measurable if isinstance(t.get("entry_price_cents"), int) and 72 <= t["entry_price_cents"] <= 83]
    oos_in_band_72_84 = [t for t in oos_measurable if isinstance(t.get("entry_price_cents"), int) and 72 <= t["entry_price_cents"] <= 84]
    
    print(f"  OOS measurable: {len(oos_measurable)}")
    print(f"  OOS in-band [72,83] measurable: {len(oos_in_band_72_83)}")
    print(f"  OOS in-band [72,84] measurable: {len(oos_in_band_72_84)}")
    
    # Full in-band measurable
    full_in_band_72_83 = [t for t in measurable if isinstance(t.get("entry_price_cents"), int) and 72 <= t["entry_price_cents"] <= 83]
    full_in_band_72_84 = [t for t in measurable if isinstance(t.get("entry_price_cents"), int) and 72 <= t["entry_price_cents"] <= 84]
    
    print(f"\nFull population in-band measurable:")
    print(f"  [72,83]: {len(full_in_band_72_83)}")
    print(f"  [72,84]: {len(full_in_band_72_84)}")
    
    print("\n" + "=" * 60)
    print("TASK 2: >=50 OOS trades criterion achievability")
    print("=" * 60)
    print(f"Total OOS trades (all statuses): {len(oos_trades)}")
    print(f"OOS measurable: {len(oos_measurable)}")
    print(f"OOS in-band [72,83] measurable: {len(oos_in_band_72_83)}")
    print(f"OOS in-band [72,84] measurable: {len(oos_in_band_72_84)}")
    
    achievable = []
    if len(oos_trades) >= 50:
        achievable.append("All OOS trades (no filter)")
    if len(oos_measurable) >= 50:
        achievable.append("OOS measurable only")
    if len(oos_in_band_72_83) >= 50:
        achievable.append("OOS in-band [72,83] measurable")
    if len(oos_in_band_72_84) >= 50:
        achievable.append("OOS in-band [72,84] measurable")
    
    if achievable:
        print(f"\nACHIEVABLE under: {', '.join(achievable)}")
    else:
        print(f"\nNOT ACHIEVABLE - no filter combination yields >=50 OOS trades")
        print(f"Max OOS trades available: {len(oos_trades)} (all statuses)")
    
    print("\n" + "=" * 60)
    print("TASK 3: OOS in-band measurable subset metrics")
    print("=" * 60)
    
    for band_name, band_trades in [("[72,83]", oos_in_band_72_83), ("[72,84]", oos_in_band_72_84)]:
        if band_trades:
            wins = sum(1 for t in band_trades if t.get("market_won") == 1)
            losses = sum(1 for t in band_trades if t.get("market_won") == 0)
            total_settled = wins + losses
            win_rate = wins / total_settled if total_settled > 0 else 0
            net_pnl = sum(t.get("realized_pnl_dollars") or 0 for t in band_trades)
            print(f"\nOOS in-band {band_name} measurable:")
            print(f"  n = {len(band_trades)} (settled: {total_settled}, early_exit: {len(band_trades) - total_settled})")
            print(f"  Win rate (settled): {wins}/{total_settled} = {win_rate:.3f}")
            print(f"  Net realized P&L: ${net_pnl:.4f}")
        else:
            print(f"\nOOS in-band {band_name} measurable: EMPTY")
    
    print("\nFull in-band population (IS+OOS) diagnostic:")
    for band_name, band_trades in [("[72,83]", full_in_band_72_83), ("[72,84]", full_in_band_72_84)]:
        if band_trades:
            wins = sum(1 for t in band_trades if t.get("market_won") == 1)
            losses = sum(1 for t in band_trades if t.get("market_won") == 0)
            total_settled = wins + losses
            win_rate = wins / total_settled if total_settled > 0 else 0
            net_pnl = sum(t.get("realized_pnl_dollars") or 0 for t in band_trades)
            print(f"\nFull in-band {band_name} measurable:")
            print(f"  n = {len(band_trades)} (settled: {total_settled}, early_exit: {len(band_trades) - total_settled})")
            print(f"  Win rate (settled): {wins}/{total_settled} = {win_rate:.3f}")
            print(f"  Net realized P&L: ${net_pnl:.4f}")
        else:
            print(f"\nFull in-band {band_name} measurable: EMPTY")
    
    print("\n" + "=" * 60)
    print("TASK 4: Empirical shrinkage diagnostic")
    print("=" * 60)
    
    # Settled rows only with model_prob
    settled_with_model = [t for t in kalshi_trades 
                          if t.get("trade_type") == "buy_to_settlement" 
                          and t.get("model_prob") is not None
                          and t.get("market_won") in (0, 1)]
    
    print(f"Settled rows with model_prob: {len(settled_with_model)}")
    
    # Bucket by model_prob (using CAL_BUCKETS from v11_loss_attribution)
    cal_buckets = [
        ("<0.50", lambda p: p < 0.50),
        ("0.50-0.60", lambda p: 0.50 <= p < 0.60),
        ("0.60-0.70", lambda p: 0.60 <= p < 0.70),
        ("0.70-0.75", lambda p: 0.70 <= p < 0.75),
        ("0.75-0.80", lambda p: 0.75 <= p < 0.80),
        ("0.80-0.85", lambda p: 0.80 <= p < 0.85),
        (">=0.85", lambda p: p >= 0.85),
    ]
    
    bucket_stats = collections.defaultdict(lambda: {"n": 0, "wins": 0, "model_ps": [], "market_ps": []})
    
    for t in settled_with_model:
        mp = t["model_prob"]
        for label, test in cal_buckets:
            if test(mp):
                bucket_stats[label]["n"] += 1
                bucket_stats[label]["wins"] += t["market_won"]
                bucket_stats[label]["model_ps"].append(mp)
                if t.get("market_prob") is not None:
                    bucket_stats[label]["market_ps"].append(t["market_prob"])
                break
    
    print("\nPer-bucket realized win rate (settled only):")
    print(f"{'Bucket':<12} {'n':>4} {'Wins':>5} {'Win Rate':>10} {'Mean Model':>12} {'Mean Market':>12}")
    print("-" * 60)
    
    all_model_ps = []
    all_market_ps = []
    all_wins = []
    
    for label, _ in cal_buckets:
        b = bucket_stats.get(label)
        if not b or b["n"] == 0:
            print(f"{label:<12} {'0':>4} {'0':>5} {'-':>10} {'-':>12} {'-':>12}")
            continue
        win_rate = b["wins"] / b["n"]
        mean_model = sum(b["model_ps"]) / len(b["model_ps"])
        mean_market = sum(b["market_ps"]) / len(b["market_ps"]) if b["market_ps"] else None
        all_model_ps.extend(b["model_ps"])
        all_market_ps.extend(b["market_ps"])
        all_wins.extend([1] * b["wins"] + [0] * (b["n"] - b["wins"]))
        market_str = f"{mean_market:.4f}" if mean_market is not None else "-"
        print(f"{label:<12} {b['n']:>4} {b['wins']:>5} {win_rate:>10.3f} {mean_model:>12.4f} {market_str:>12}")
    
    # Calibration lambda on full settled-with-model set
    lam = calibration_lambda(all_model_ps, all_market_ps, all_wins)
    print(f"\nCalibration lambda (full settled-with-model): {lam:.3f}" if lam is not None else "\nCalibration lambda: unavailable")
    
    # Brier score grid search over lambda in [0, 0.1, ..., 1.0]
    if all_model_ps and all_market_ps and len(all_model_ps) == len(all_market_ps) == len(all_wins):
        print("\nBrier score grid search (lambda in [0, 0.1, ..., 1.0]):")
        best_lam = None
        best_brier = float('inf')
        for lam_test in [i * 0.1 for i in range(11)]:
            shrunk = [lam_test * mp + (1 - lam_test) * mp_mkt for mp, mp_mkt in zip(all_model_ps, all_market_ps)]
            brier = sum((s - w) ** 2 for s, w in zip(shrunk, all_wins)) / len(all_wins)
            print(f"  lambda={lam_test:.1f}: Brier={brier:.4f}")
            if brier < best_brier:
                best_brier = brier
                best_lam = lam_test
        print(f"\nBest lambda (min Brier): {best_lam:.1f} (Brier={best_brier:.4f})")
        
        # Also check if n is too small per bucket
        min_bucket_n = min(b["n"] for b in bucket_stats.values() if b["n"] > 0) if any(b["n"] > 0 for b in bucket_stats.values()) else 0
        if min_bucket_n < 10:
            print(f"\nWARNING: Smallest non-empty bucket has n={min_bucket_n}. Estimates are underpowered.")
    
    print("\n" + "=" * 60)
    print("TASK 5: Verdict")
    print("=" * 60)
    
    return {
        "total_kalshi": len(kalshi_trades),
        "measurable": len(measurable),
        "in_band_72_83": len(in_band_72_83),
        "in_band_72_84": len(in_band_72_84),
        "both_probs": len(both_probs),
        "is_count": len(is_trades),
        "oos_count": len(oos_trades),
        "oos_measurable": len(oos_measurable),
        "oos_in_band_72_83_measurable": len(oos_in_band_72_83),
        "oos_in_band_72_84_measurable": len(oos_in_band_72_84),
        "full_in_band_72_83_measurable": len(full_in_band_72_83),
        "full_in_band_72_84_measurable": len(full_in_band_72_84),
        "achievable_filters": achievable,
        "calibration_lambda": lam,
        "best_lambda_brier": best_lam if 'best_lam' in locals() else None,
        "best_brier": best_brier if 'best_brier' in locals() else None,
    }


if __name__ == "__main__":
    result = main()
    with open("/tmp/opencode/alpha_v11_analysis.json", "w") as f:
        json.dump(result, f, indent=2)
