#!/usr/bin/env python3
"""Alpha v11 early-exit drag characterization - read-only."""

import collections
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from v11_loss_attribution import load_trades


def price_bucket_cents(price_cents):
    if not isinstance(price_cents, int) or price_cents <= 0:
        return "unknown"
    if price_cents < 65:
        return "<0.65"
    elif price_cents < 70:
        return "0.65-0.70"
    elif price_cents < 75:
        return "0.70-0.75"
    elif price_cents < 80:
        return "0.75-0.80"
    elif price_cents < 85:
        return "0.80-0.85"
    else:
        return ">=0.85"


def minutes_left_bucket(mins):
    if mins is None:
        return "unknown"
    if mins < 2:
        return "<2m"
    elif mins < 5:
        return "2-5m"
    elif mins < 10:
        return "5-10m"
    elif mins < 15:
        return "10-15m"
    else:
        return ">15m"


def main():
    trades, stats = load_trades()
    
    # All Kalshi early exits (trade_type == "early_exit")
    early_exits = [t for t in trades 
                   if t.get("venue") == "kalshi" 
                   and t.get("trade_type") == "early_exit"]
    
    print("=" * 70)
    print("1. ALL 23 EARLY-EXIT ROWS - DETAIL")
    print("=" * 70)
    print(f"Total early_exit rows (Kalshi): {len(early_exits)}")
    print()
    
    # Sort by order_ts for consistent ordering
    early_exits_sorted = sorted(early_exits, key=lambda t: t.get("order_ts", ""))
    
    print(f"{'#':>2} {'Order ID':<15} {'Ticker':<25} {'Side':<4} {'Entry-':>6} {'MinsL':>6} {'ExitDel(s)':>10} {'P&L':>10} {'Bucket':<10} {'TimeBkt':<8}")
    print("-" * 120)
    
    for i, t in enumerate(early_exits_sorted):
        order_id = t.get("order_id", "unknown")[:12]
        ticker = t.get("ticker", "unknown")[:24]
        side = t.get("side", "?")[:3]
        entry_cents = t.get("entry_price_cents", "?")
        mins_left = t.get("minutes_left")
        exit_delay = t.get("exit_from_entry_s")
        pnl = t.get("realized_pnl_dollars", 0) or 0
        bucket = price_bucket_cents(entry_cents)
        time_bkt = minutes_left_bucket(mins_left)
        
        mins_str = f"{mins_left:.1f}" if mins_left is not None else "?"
        delay_str = f"{exit_delay:.1f}" if exit_delay is not None else "?"
        
        print(f"{i+1:>2} {order_id:<15} {ticker:<25} {side:<4} {str(entry_cents):>6} {mins_str:>6} {delay_str:>10} {pnl:>10.4f} {bucket:<10} {time_bkt:<8}")
    
    print()
    
    # Distributions
    print("=" * 70)
    print("2. DISTRIBUTIONS")
    print("=" * 70)
    
    # By entry bucket
    bucket_stats = collections.defaultdict(lambda: {"n": 0, "pnl": 0.0, "delays": [], "mins_left": []})
    for t in early_exits:
        bucket = price_bucket_cents(t.get("entry_price_cents"))
        bucket_stats[bucket]["n"] += 1
        bucket_stats[bucket]["pnl"] += t.get("realized_pnl_dollars", 0) or 0
        if t.get("exit_from_entry_s") is not None:
            bucket_stats[bucket]["delays"].append(t["exit_from_entry_s"])
        if t.get("minutes_left") is not None:
            bucket_stats[bucket]["mins_left"].append(t["minutes_left"])
    
    print("\nBy entry bucket:")
    print(f"{'Bucket':<12} {'n':>4} {'Total P&L':>12} {'Avg P&L':>10} {'Avg Delay(s)':>12} {'Avg MinsLeft':>12}")
    print("-" * 70)
    for bucket in ["<0.65", "0.65-0.70", "0.70-0.75", "0.75-0.80", "0.80-0.85", ">=0.85", "unknown"]:
        s = bucket_stats.get(bucket)
        if not s or s["n"] == 0:
            continue
        avg_pnl = s["pnl"] / s["n"]
        avg_delay = sum(s["delays"]) / len(s["delays"]) if s["delays"] else None
        avg_mins = sum(s["mins_left"]) / len(s["mins_left"]) if s["mins_left"] else None
        delay_str = f"{avg_delay:.1f}" if avg_delay is not None else "?"
        mins_str = f"{avg_mins:.1f}" if avg_mins is not None else "?"
        print(f"{bucket:<12} {s['n']:>4} {s['pnl']:>12.4f} {avg_pnl:>10.4f} {delay_str:>12} {mins_str:>12}")
    
    # By minutes_left bucket
    time_stats = collections.defaultdict(lambda: {"n": 0, "pnl": 0.0, "delays": []})
    for t in early_exits:
        tb = minutes_left_bucket(t.get("minutes_left"))
        time_stats[tb]["n"] += 1
        time_stats[tb]["pnl"] += t.get("realized_pnl_dollars", 0) or 0
        if t.get("exit_from_entry_s") is not None:
            time_stats[tb]["delays"].append(t["exit_from_entry_s"])
    
    print("\nBy minutes_left bucket:")
    print(f"{'Time Bucket':<10} {'n':>4} {'Total P&L':>12} {'Avg P&L':>10} {'Avg Delay(s)':>12}")
    print("-" * 55)
    for tb in ["<2m", "2-5m", "5-10m", "10-15m", ">15m", "unknown"]:
        s = time_stats.get(tb)
        if not s or s["n"] == 0:
            continue
        avg_pnl = s["pnl"] / s["n"]
        avg_delay = sum(s["delays"]) / len(s["delays"]) if s["delays"] else None
        delay_str = f"{avg_delay:.1f}" if avg_delay is not None else "?"
        print(f"{tb:<10} {s['n']:>4} {s['pnl']:>12.4f} {avg_pnl:>10.4f} {delay_str:>12}")
    
    # Overall exit delay distribution
    all_delays = [t["exit_from_entry_s"] for t in early_exits if t.get("exit_from_entry_s") is not None]
    print(f"\nAll exit delays (seconds): n={len(all_delays)}")
    if all_delays:
        all_delays.sort()
        print(f"  Min: {all_delays[0]:.1f}, Max: {all_delays[-1]:.1f}")
        print(f"  Median: {all_delays[len(all_delays)//2]:.1f}")
        print(f"  Mean: {sum(all_delays)/len(all_delays):.1f}")
        # Fraction inside 120s
        inside_120 = sum(1 for d in all_delays if d <= 120)
        print(f"  Inside 120s: {inside_120}/{len(all_delays)} = {inside_120/len(all_delays):.2%}")
        # Fraction inside 60s
        inside_60 = sum(1 for d in all_delays if d <= 60)
        print(f"  Inside 60s: {inside_60}/{len(all_delays)} = {inside_60/len(all_delays):.2%}")
    
    # Fraction with minutes_left below 15m (hard expiry cutoff candidate)
    mins_left_vals = [t["minutes_left"] for t in early_exits if t.get("minutes_left") is not None]
    print(f"\nMinutes left at entry: n={len(mins_left_vals)}")
    if mins_left_vals:
        mins_left_vals.sort()
        print(f"  Min: {mins_left_vals[0]:.1f}, Max: {mins_left_vals[-1]:.1f}")
        print(f"  Median: {mins_left_vals[len(mins_left_vals)//2]:.1f}")
        below_15 = sum(1 for m in mins_left_vals if m < 15)
        below_5 = sum(1 for m in mins_left_vals if m < 5)
        below_2 = sum(1 for m in mins_left_vals if m < 2)
        print(f"  Below 15m: {below_15}/{len(mins_left_vals)} = {below_15/len(mins_left_vals):.2%}")
        print(f"  Below 5m: {below_5}/{len(mins_left_vals)} = {below_5/len(mins_left_vals):.2%}")
        print(f"  Below 2m: {below_2}/{len(mins_left_vals)} = {below_2/len(mins_left_vals):.2%}")
    
    print("\n" + "=" * 70)
    print("3. COUNTERFACTUAL: HOLD TO SETTLEMENT")
    print("=" * 70)
    print("NOTE: All numbers below are COUNTERFACTUAL (hypothesis), NOT realized P&L.")
    print("They assume the exit row's market would have settled at the same outcome")
    print("as the matched settled order for that ticker/side (if available), or are")
    print("UNMEASURABLE if no settlement outcome exists for that market.\n")
    
    # For counterfactual, we need to know what the market outcome would have been
    # for each early exit's ticker/side. We can look at settled orders for same ticker/side.
    settled_by_market = {}
    for t in trades:
        if t.get("venue") == "kalshi" and t.get("trade_type") == "buy_to_settlement":
            key = (t.get("ticker"), t.get("side"))
            if key not in settled_by_market:
                settled_by_market[key] = []
            if t.get("market_won") in (0, 1):
                settled_by_market[key].append(t["market_won"])
    
    # For each market/side, get the majority outcome or note if mixed/unknown
    market_outcome = {}
    for key, outcomes in settled_by_market.items():
        if not outcomes:
            market_outcome[key] = None
        else:
            wins = sum(outcomes)
            total = len(outcomes)
            # Use majority, but note if not unanimous
            if wins == total:
                market_outcome[key] = 1
            elif wins == 0:
                market_outcome[key] = 0
            else:
                market_outcome[key] = f"mixed({wins}W/{total-wins}L)"
    
    print("Settled outcomes by market/side (for counterfactual reference):")
    for key, outcome in sorted(market_outcome.items()):
        print(f"  {key[0]} {key[1]}: {outcome}")
    
    print()
    print("Per-exit counterfactual:")
    print(f"{'#':>2} {'Ticker':<25} {'Side':<4} {'Entry-':>6} {'Contracts':>10} {'Exit P&L':>10} {'Settled Outcome':<15} {'Counterfactual P&L':>18} {'Delta':>10}")
    print("-" * 120)
    
    counterfactual_total = 0.0
    actual_total = 0.0
    measurable_cf = 0
    
    for i, t in enumerate(early_exits_sorted):
        ticker = t.get("ticker", "unknown")[:24]
        side = t.get("side", "?")[:3]
        entry_cents = t.get("entry_price_cents", "?")
        contracts = t.get("contracts", 0) or 0
        exit_pnl = t.get("realized_pnl_dollars", 0) or 0
        
        key = (ticker, side)
        outcome = market_outcome.get(key)
        
        if isinstance(outcome, int) and contracts and isinstance(entry_cents, int):
            # Counterfactual: if held to settlement, P&L = (100 - entry_price) * contracts / 100 for YES
            # or (entry_price - 0) * contracts / 100 for NO? Need to know side.
            # Actually: for YES side, win = 100, loss = 0. For NO side, win = 100 (if outcome 0), loss = 0.
            # But market_won=1 means YES won (payout 100), market_won=0 means NO won (payout 100).
            # So for a YES position: P&L = (100 - entry_price) * contracts / 100 if market_won=1, else (0 - entry_price) * contracts / 100
            # For a NO position: P&L = (entry_price - 0) * contracts / 100 if market_won=0 (NO won), else (entry_price - 100) * contracts / 100
            # Wait, let's think: price_cents is the price paid. For YES at 72c, if market_won=1, profit = (100-72)/100 = $0.28 per contract.
            # For NO at 72c, if market_won=0 (NO won), profit = (100-72)/100 = $0.28 per contract.
            # Actually the price_cents for NO would be 100 - YES_price. But the order table stores price_cents as the price paid.
            # So for any side: if your side won, P&L = (100 - entry_price_cents) * contracts / 100
            # If your side lost, P&L = (0 - entry_price_cents) * contracts / 100 = -entry_price_cents * contracts / 100
            
            if side.upper() == "YES":
                cf_pnl = ((100 - entry_cents) * contracts / 100.0) if outcome == 1 else (-entry_cents * contracts / 100.0)
            elif side.upper() == "NO":
                cf_pnl = ((100 - entry_cents) * contracts / 100.0) if outcome == 0 else (-entry_cents * contracts / 100.0)
            else:
                # Unknown side, can't compute
                cf_pnl = None
                outcome_str = "UNKNOWN_SIDE"
        else:
            cf_pnl = None
            if outcome is None:
                outcome_str = "UNMEASURED"
            elif isinstance(outcome, str) and outcome.startswith("mixed"):
                outcome_str = outcome
            else:
                outcome_str = "NO_CONTRACTS/PRICE"
        
        actual_total += exit_pnl
        if cf_pnl is not None:
            counterfactual_total += cf_pnl
            measurable_cf += 1
            delta = cf_pnl - exit_pnl
            outcome_str = f"WON" if ((side.upper() == "YES" and outcome == 1) or (side.upper() == "NO" and outcome == 0)) else "LOST"
            print(f"{i+1:>2} {ticker:<25} {side:<4} {str(entry_cents):>6} {contracts:>10} {exit_pnl:>10.4f} {outcome_str:<15} {cf_pnl:>18.4f} {delta:>10.4f}")
        else:
            print(f"{i+1:>2} {ticker:<25} {side:<4} {str(entry_cents):>6} {str(contracts):>10} {exit_pnl:>10.4f} {outcome_str:<15} {'UNMEASURABLE':>18} {'?':>10}")
    
    print(f"\nActual early-exit P&L (23 rows): ${actual_total:.4f}")
    print(f"Counterfactual hold-to-settlement P&L ({measurable_cf} measurable): ${counterfactual_total:.4f}")
    if measurable_cf > 0:
        print(f"Delta (counterfactual - actual): ${counterfactual_total - actual_total:.4f}")
        if counterfactual_total > actual_total:
            print("Holding would have been BETTER (less negative / more positive) in aggregate.")
        else:
            print("Holding would have been WORSE in aggregate.")
    
    print("\n** COUNTERFACTUAL IS A HYPOTHESIS, NOT EVIDENCE. **")
    print("It assumes: (a) exit market would settle same as other orders in same market/side,")
    print("(b) no additional exits would occur, (c) fill price = entry price (no slippage).")
    
    print("\n" + "=" * 70)
    print("4. EXPIRY GUARD ANALYSIS")
    print("=" * 70)
    
    # Fraction of exits inside 120s of entry
    inside_120 = sum(1 for t in early_exits if t.get("exit_from_entry_s") is not None and t["exit_from_entry_s"] <= 120)
    total_with_delay = sum(1 for t in early_exits if t.get("exit_from_entry_s") is not None)
    print(f"Exits with exit delay <= 120s: {inside_120}/{total_with_delay} = {inside_120/total_with_delay:.2%}" if total_with_delay else "No delay data")
    
    # Fraction with minutes_left < 15 at entry
    below_15 = sum(1 for t in early_exits if t.get("minutes_left") is not None and t["minutes_left"] < 15)
    total_with_mins = sum(1 for t in early_exits if t.get("minutes_left") is not None)
    print(f"Exits entered with minutes_left < 15m: {below_15}/{total_with_mins} = {below_15/total_with_mins:.2%}" if total_with_mins else "No minutes_left data")
    
    # Fraction with minutes_left < 5 at entry
    below_5 = sum(1 for t in early_exits if t.get("minutes_left") is not None and t["minutes_left"] < 5)
    print(f"Exits entered with minutes_left < 5m: {below_5}/{total_with_mins} = {below_5/total_with_mins:.2%}" if total_with_mins else "No minutes_left data")
    
    # Fraction with minutes_left < 2 at entry
    below_2 = sum(1 for t in early_exits if t.get("minutes_left") is not None and t["minutes_left"] < 2)
    print(f"Exits entered with minutes_left < 2m: {below_2}/{total_with_mins} = {below_2/total_with_mins:.2%}" if total_with_mins else "No minutes_left data")
    
    # What if we guard at 120s? How many exits would be prevented?
    # If exit happened <= 120s after entry, and we had a "no exit within 120s" rule,
    # those exits wouldn't have happened. But we don't know what would happen instead.
    print(f"\nIf a 120s no-exit guard existed: {inside_120} of {total_with_delay} exits ({inside_120/total_with_delay:.2%}) would be 'prevented' (but outcome unknown).")
    
    return {
        "early_exit_count": len(early_exits),
        "early_exits_detail": [
            {
                "order_id": t.get("order_id"),
                "ticker": t.get("ticker"),
                "side": t.get("side"),
                "entry_price_cents": t.get("entry_price_cents"),
                "minutes_left": t.get("minutes_left"),
                "exit_from_entry_s": t.get("exit_from_entry_s"),
                "realized_pnl_dollars": t.get("realized_pnl_dollars"),
                "entry_bucket": price_bucket_cents(t.get("entry_price_cents")),
                "time_bucket": minutes_left_bucket(t.get("minutes_left")),
            }
            for t in early_exits_sorted
        ],
        "bucket_stats": {k: {"n": v["n"], "pnl": v["pnl"], "avg_delay": sum(v["delays"])/len(v["delays"]) if v["delays"] else None, "avg_mins_left": sum(v["mins_left"])/len(v["mins_left"]) if v["mins_left"] else None} for k, v in bucket_stats.items() if v["n"] > 0},
        "time_stats": {k: {"n": v["n"], "pnl": v["pnl"], "avg_delay": sum(v["delays"])/len(v["delays"]) if v["delays"] else None} for k, v in time_stats.items() if v["n"] > 0},
        "all_delays": all_delays,
        "inside_120s_fraction": inside_120 / total_with_delay if total_with_delay else None,
        "inside_60s_fraction": sum(1 for d in all_delays if d <= 60) / len(all_delays) if all_delays else None,
        "below_15m_fraction": below_15 / total_with_mins if total_with_mins else None,
        "below_5m_fraction": below_5 / total_with_mins if total_with_mins else None,
        "below_2m_fraction": below_2 / total_with_mins if total_with_mins else None,
        "counterfactual": {
            "actual_total_pnl": actual_total,
            "counterfactual_total_pnl": counterfactual_total,
            "measurable_rows": measurable_cf,
            "delta": counterfactual_total - actual_total if measurable_cf > 0 else None,
            "holding_better": counterfactual_total > actual_total if measurable_cf > 0 else None,
        },
        "expiry_guard": {
            "exits_inside_120s": inside_120,
            "total_with_delay": total_with_delay,
            "fraction_inside_120s": inside_120 / total_with_delay if total_with_delay else None,
            "exits_below_15m": below_15,
            "total_with_mins": total_with_mins,
            "fraction_below_15m": below_15 / total_with_mins if total_with_mins else None,
        },
    }


if __name__ == "__main__":
    result = main()
    with open("/tmp/opencode/alpha_v11_exit_drag.json", "w") as f:
        json.dump(result, f, indent=2, default=str)
