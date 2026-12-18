#!/usr/bin/env python3
"""Alpha v11 acceptance feasibility analysis - read-only."""

import collections
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from v11_loss_attribution import load_trades


def main():
    trades, stats = load_trades()
    
    # All measurable rows (venue-agnostic)
    measurable = [t for t in trades if t.get("realized_pnl_dollars") is not None]
    kalshi_measurable = [t for t in measurable if t.get("venue") == "kalshi"]
    poly_measurable = [t for t in measurable if t.get("venue") == "polymarket_us"]
    
    print("=" * 60)
    print("1. COMBINED-VENUE FEASIBILITY")
    print("=" * 60)
    print(f"Total measurable rows (all venues): {len(measurable)}")
    print(f"  Kalshi: {len(kalshi_measurable)}")
    print(f"  Polymarket US: {len(poly_measurable)}")
    
    # Chronological 70/30 split on all measurable
    sorted_all = sorted(measurable, key=lambda t: t.get("order_ts", ""))
    split_idx = int(len(sorted_all) * 0.7)
    is_all = sorted_all[:split_idx]
    oos_all = sorted_all[split_idx:]
    
    print(f"\nCombined chronological 70/30 split:")
    print(f"  IS (first 70%): {len(is_all)}")
    print(f"  OOS (last 30%): {len(oos_all)}")
    
    # OOS in-band for both bands
    for band_name, band_min, band_max in [("[72,83]", 72, 83), ("[72,84]", 72, 84)]:
        oos_in_band = [t for t in oos_all 
                       if isinstance(t.get("entry_price_cents"), int) 
                       and band_min <= t["entry_price_cents"] <= band_max]
        print(f"  OOS in-band {band_name}: {len(oos_in_band)}")
    
    print("\n" + "=" * 60)
    print("2. FULL-TAPE (IS+OOS) DIAGNOSTIC - ALL MEASURABLE ROWS")
    print("=" * 60)
    
    for band_name, band_min, band_max in [("[72,83]", 72, 83), ("[72,84]", 72, 84)]:
        in_band = [t for t in measurable 
                   if isinstance(t.get("entry_price_cents"), int) 
                   and band_min <= t["entry_price_cents"] <= band_max]
        
        print(f"\n--- Band {band_name} ---")
        print(f"Total measurable in-band: {len(in_band)}")
        
        # By trade_type
        by_type = collections.defaultdict(list)
        for t in in_band:
            by_type[t.get("trade_type", "unknown")].append(t)
        
        for tt, rows in sorted(by_type.items()):
            settled = [t for t in rows if t.get("market_won") in (0, 1)]
            wins = sum(1 for t in settled if t.get("market_won") == 1)
            losses = sum(1 for t in settled if t.get("market_won") == 0)
            win_rate = wins / (wins + losses) if (wins + losses) > 0 else 0
            net_pnl = sum(t.get("realized_pnl_dollars") or 0 for t in rows)
            gross_win = sum((t.get("realized_pnl_dollars") or 0) for t in rows 
                          if (t.get("realized_pnl_dollars") or 0) > 0)
            gross_loss = -sum((t.get("realized_pnl_dollars") or 0) for t in rows 
                            if (t.get("realized_pnl_dollars") or 0) < 0)
            pf = gross_win / gross_loss if gross_loss > 0 else None
            
            print(f"  {tt}: n={len(rows)}, settled={len(settled)} ({wins}W/{losses}L), "
                  f"win_rate={win_rate:.3f}, net_pnl=${net_pnl:.4f}, "
                  f"gross_win=${gross_win:.4f}, gross_loss=${gross_loss:.4f}, PF={pf:.4f}" if pf else
                  f"  {tt}: n={len(rows)}, settled={len(settled)} ({wins}W/{losses}L), "
                  f"win_rate={win_rate:.3f}, net_pnl=${net_pnl:.4f}, PF=undefined")
        
        # Overall
        settled = [t for t in in_band if t.get("market_won") in (0, 1)]
        wins = sum(1 for t in settled if t.get("market_won") == 1)
        losses = sum(1 for t in settled if t.get("market_won") == 0)
        win_rate = wins / (wins + losses) if (wins + losses) > 0 else 0
        net_pnl = sum(t.get("realized_pnl_dollars") or 0 for t in in_band)
        gross_win = sum((t.get("realized_pnl_dollars") or 0) for t in in_band 
                      if (t.get("realized_pnl_dollars") or 0) > 0)
        gross_loss = -sum((t.get("realized_pnl_dollars") or 0) for t in in_band 
                        if (t.get("realized_pnl_dollars") or 0) < 0)
        pf = gross_win / gross_loss if gross_loss > 0 else None
        
        print(f"  OVERALL: n={len(in_band)}, settled={len(settled)} ({wins}W/{losses}L), "
              f"win_rate={win_rate:.3f}, net_pnl=${net_pnl:.4f}, "
              f"gross_win=${gross_win:.4f}, gross_loss=${gross_loss:.4f}, PF={pf:.4f}" if pf else
              f"  OVERALL: n={len(in_band)}, settled={len(settled)} ({wins}W/{losses}L), "
              f"win_rate={win_rate:.3f}, net_pnl=${net_pnl:.4f}, PF=undefined")
    
    print("\n" + "=" * 60)
    print("3. REQUIREMENT ARITHMETIC")
    print("=" * 60)
    
    # In-band population share
    total_measurable = len(measurable)
    in_band_72_83 = len([t for t in measurable if isinstance(t.get("entry_price_cents"), int) and 72 <= t["entry_price_cents"] <= 83])
    in_band_72_84 = len([t for t in measurable if isinstance(t.get("entry_price_cents"), int) and 72 <= t["entry_price_cents"] <= 84])
    
    share_72_83 = in_band_72_83 / total_measurable if total_measurable > 0 else 0
    share_72_84 = in_band_72_84 / total_measurable if total_measurable > 0 else 0
    
    print(f"Total measurable: {total_measurable}")
    print(f"In-band [72,83] share: {in_band_72_83}/{total_measurable} = {share_72_83:.3f} ({share_72_83*100:.1f}%)")
    print(f"In-band [72,84] share: {in_band_72_84}/{total_measurable} = {share_72_84:.3f} ({share_72_84*100:.1f}%)")
    
    # Required total measurable for >=50 OOS in-band after 70/30 split
    # OOS = 30% of total, in-band share = s
    # Required: 0.3 * total * s >= 50
    # total >= 50 / (0.3 * s)
    
    for band_name, share in [("[72,83]", share_72_83), ("[72,84]", share_72_84)]:
        if share > 0:
            required_total = 50 / (0.3 * share)
            required_total_ceil = int(required_total) + 1
            print(f"\nFor band {band_name}:")
            print(f"  Required total measurable rows: {required_total:.0f} -> {required_total_ceil} (ceiling)")
            print(f"  Formula: 50 / (0.3 * {share:.3f}) = {required_total:.0f}")
            print(f"  Current tape: {total_measurable} rows -> GAP: {required_total_ceil - total_measurable} rows short")
        else:
            print(f"\nFor band {band_name}: share=0, impossible")
    
    # Also check: what if we only need 50 OOS trades TOTAL (not in-band)?
    print(f"\nIf criterion was >=50 OOS trades total (no band filter):")
    required_total_no_band = 50 / 0.3
    required_total_no_band_ceil = int(required_total_no_band) + 1
    print(f"  Required total measurable: {required_total_no_band:.0f} -> {required_total_no_band_ceil}")
    print(f"  Current: {total_measurable} -> GAP: {required_total_no_band_ceil - total_measurable}")
    
    print("\n" + "=" * 60)
    print("4. P&L LOSS ATTRIBUTION - BAND [72,83]")
    print("=" * 60)
    
    band_72_83 = [t for t in measurable 
                  if isinstance(t.get("entry_price_cents"), int) 
                  and 72 <= t["entry_price_cents"] <= 83]
    
    # By trade_type
    by_type = collections.defaultdict(list)
    for t in band_72_83:
        by_type[t.get("trade_type", "unknown")].append(t)
    
    print("\nBy trade_type:")
    for tt, rows in sorted(by_type.items()):
        net_pnl = sum(t.get("realized_pnl_dollars") or 0 for t in rows)
        print(f"  {tt}: n={len(rows)}, net_pnl=${net_pnl:.4f}")
    
    # By entry_bucket (using PRICE_BUCKETS from v11_loss_attribution)
    price_buckets = [
        ("<0.65", lambda p: p < 65),
        ("0.65-0.70", lambda p: 65 <= p < 70),
        ("0.70-0.75", lambda p: 70 <= p < 75),
        ("0.75-0.80", lambda p: 75 <= p < 80),
        ("0.80-0.85", lambda p: 80 <= p < 85),
        (">=0.85", lambda p: p >= 85),
    ]
    
    bucket_stats = collections.defaultdict(lambda: {"n": 0, "pnl": 0.0, "by_type": collections.defaultdict(lambda: {"n": 0, "pnl": 0.0})})
    
    for t in band_72_83:
        price = t.get("entry_price_cents")
        if not isinstance(price, int):
            continue
        for label, test in price_buckets:
            if test(price):
                bucket_stats[label]["n"] += 1
                bucket_stats[label]["pnl"] += t.get("realized_pnl_dollars") or 0
                tt = t.get("trade_type", "unknown")
                bucket_stats[label]["by_type"][tt]["n"] += 1
                bucket_stats[label]["by_type"][tt]["pnl"] += t.get("realized_pnl_dollars") or 0
                break
    
    print("\nBy entry_bucket (cents) within [72,83]:")
    for label, _ in price_buckets:
        b = bucket_stats.get(label)
        if not b or b["n"] == 0:
            continue
        print(f"  {label}: n={b['n']}, net_pnl=${b['pnl']:.4f}")
        for tt, v in sorted(b["by_type"].items()):
            if v["n"] > 0:
                print(f"    {tt}: n={v['n']}, net_pnl=${v['pnl']:.4f}")
    
    # Early exit contribution
    early_exits = [t for t in band_72_83 if t.get("trade_type") == "early_exit"]
    early_exit_pnl = sum(t.get("realized_pnl_dollars") or 0 for t in early_exits)
    print(f"\nEarly-exit contribution to [72,83] P&L: ${early_exit_pnl:.4f} from {len(early_exits)} rows")
    print(f"  (Net P&L total = ${sum(t.get('realized_pnl_dollars') or 0 for t in band_72_83):.4f})")
    
    return {
        "combined_measurable": len(measurable),
        "combined_oos": len(oos_all),
        "combined_oos_in_band_72_83": len([t for t in oos_all if isinstance(t.get("entry_price_cents"), int) and 72 <= t["entry_price_cents"] <= 83]),
        "combined_oos_in_band_72_84": len([t for t in oos_all if isinstance(t.get("entry_price_cents"), int) and 72 <= t["entry_price_cents"] <= 84]),
        "full_tape_band_72_83": {
            "n": len(band_72_83),
            "by_type": {tt: {"n": len(rows), "net_pnl": sum(t.get("realized_pnl_dollars") or 0 for t in rows)} 
                       for tt, rows in by_type.items()},
            "by_bucket": {label: {"n": b["n"], "pnl": b["pnl"], 
                                  "by_type": {tt: {"n": v["n"], "pnl": v["pnl"]} for tt, v in b["by_type"].items()}}
                         for label, b in bucket_stats.items() if b["n"] > 0},
        },
        "requirement_arithmetic": {
            "share_72_83": share_72_83,
            "share_72_84": share_72_84,
            "required_total_72_83": 50 / (0.3 * share_72_83) if share_72_83 > 0 else None,
            "required_total_72_84": 50 / (0.3 * share_72_84) if share_72_84 > 0 else None,
            "required_total_no_band": 50 / 0.3,
        },
        "early_exit_pnl_72_83": early_exit_pnl,
        "early_exit_count_72_83": len(early_exits),
    }


if __name__ == "__main__":
    result = main()
    with open("/tmp/opencode/alpha_v11_acceptance.json", "w") as f:
        json.dump(result, f, indent=2, default=str)
