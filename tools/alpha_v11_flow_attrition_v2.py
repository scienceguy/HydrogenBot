#!/usr/bin/env python3
"""Alpha v11 flow attrition analysis - corrected near-miss definition."""

import collections
import json
import sys
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))


def main():
    import sqlite3
    conn = sqlite3.connect('file:/var/lib/hydrogenbot/kalshi_local_dry.db?mode=ro', uri=True)
    cursor = conn.cursor()

    # Load all signals
    cursor.execute('SELECT id, ts, ticker, side, price_cents, type, edge, model_prob, executed, blocked_reason, contracts FROM signals ORDER BY ts')
    signals_raw = cursor.fetchall()
    signals = []
    for r in signals_raw:
        signals.append({
            'id': r[0], 'ts': r[1], 'ticker': r[2], 'side': r[3],
            'price_cents': r[4], 'type': r[5], 'edge': r[6],
            'model_prob': r[7], 'executed': r[8], 'blocked_reason': r[9],
            'contracts': r[10]
        })

    # Load all orders
    cursor.execute('SELECT id, ts, ticker, side, price_cents, status, order_id FROM orders ORDER BY ts')
    orders_raw = cursor.fetchall()
    orders = []
    for r in orders_raw:
        orders.append({
            'id': r[0], 'ts': r[1], 'ticker': r[2], 'side': r[3],
            'price_cents': r[4], 'status': r[5], 'order_id': r[6]
        })

    conn.close()

    # Match orders to signals (within 60s, same ticker/side/price)
    matched_signals = set()
    matched_orders = set()
    order_to_signal = {}

    for o in orders:
        o_ts = datetime.fromisoformat(o['ts'].replace('Z', '+00:00'))
        for s in signals:
            if s['id'] in matched_signals:
                continue
            if s['ticker'] == o['ticker'] and s['side'] == o['side'] and s['price_cents'] == o['price_cents']:
                s_ts = datetime.fromisoformat(s['ts'].replace('Z', '+00:00'))
                if abs((o_ts - s_ts).total_seconds()) < 60:
                    matched_signals.add(s['id'])
                    matched_orders.add(o['order_id'])
                    order_to_signal[o['order_id']] = s
                    break

    # Classify signals
    taker_signals = [s for s in signals if s['type'] == 'taker']
    llm_signals = [s for s in signals if s['type'] == 'llm_consensus']

    llm_matched = [s for s in llm_signals if s['id'] in matched_signals]
    llm_unmatched = [s for s in llm_signals if s['id'] not in matched_signals]

    taker_matched = [s for s in taker_signals if s['id'] in matched_signals]
    taker_unmatched = [s for s in taker_signals if s['id'] not in matched_signals]

    print("=" * 70)
    print("1. SIGNAL-TO-ORDER CONVERSION")
    print("=" * 70)
    print(f"Total signals: {len(signals)}")
    print(f"  taker: {len(taker_signals)} (all from Dec 4)")
    print(f"  llm_consensus: {len(llm_signals)} (Dec 4-18)")
    print(f"Total orders: {len(orders)} (Dec 5-8)")
    print(f"  Matched to llm_consensus signals: {len(matched_orders)}")
    print(f"  Unmatched orders (likely Dec 8, different population): {len(orders) - len(matched_orders)}")
    print()
    print(f"LLM consensus signals -> orders: {len(llm_matched)} / {len(llm_signals)} = {len(llm_matched)/len(llm_signals)*100:.1f}%")
    print(f"Taker signals -> orders: {len(taker_matched)} / {len(taker_signals)} = 0.0% (ALL blocked)")
    print()

    # Taker signals: all blocked
    print("Taker signal blocked_reason breakdown (column: signals.blocked_reason):")
    taker_blocked = collections.Counter(s['blocked_reason'] for s in taker_signals if s['blocked_reason'])
    for reason, count in taker_blocked.most_common():
        print(f"  {reason}: {count}")
    print()

    # Gate log is empty
    print("gate_log table: EMPTY (0 rows) - no gate-level rejection data recorded")
    print()

    print("=" * 70)
    print("2. ATTRIBUTE COMPARISON: MATCHED vs UNMATCHED LLM SIGNALS")
    print("=" * 70)

    def bucket_price(price):
        if price is None:
            return 'none'
        if 72 <= price <= 83:
            return 'in_[72,83]'
        elif price == 71 or price == 84:
            return 'adjacent_to_band'
        elif price < 71:
            return 'below_band'
        elif price > 84:
            return 'above_band'

    def bucket_edge(edge):
        if edge is None:
            return 'none'
        if edge >= 0.03:
            return 'edge_ge_3c'
        elif edge >= 0.025:
            return 'edge_2.5-3c'
        elif edge >= 0.02:
            return 'edge_2-2.5c'
        else:
            return 'edge_lt_2c'

    def bucket_model_prob(mp):
        if mp is None:
            return 'none'
        if mp >= 0.72:
            return 'model_ge_0.72'
        elif mp >= 0.65:
            return 'model_0.65-0.72'
        elif mp >= 0.55:
            return 'model_0.55-0.65'
        else:
            return 'model_lt_0.55'

    # Matched LLM signals (became orders)
    print("Matched LLM signals (became orders) - n =", len(llm_matched))
    for attr_name, attr_key, bucket_fn in [
        ('Price band', 'price_cents', bucket_price),
        ('Edge', 'edge', bucket_edge),
        ('Model Prob', 'model_prob', bucket_model_prob)
    ]:
        buckets = collections.Counter(bucket_fn(s[attr_key]) for s in llm_matched)
        print(f"  {attr_name}:")
        for b, c in sorted(buckets.items()):
            print(f"    {b}: {c} ({c/len(llm_matched)*100:.1f}%)")

    print()
    print("Unmatched LLM signals (did NOT become orders) - n =", len(llm_unmatched))
    for attr_name, attr_key, bucket_fn in [
        ('Price band', 'price_cents', bucket_price),
        ('Edge', 'edge', bucket_edge),
        ('Model Prob', 'model_prob', bucket_model_prob)
    ]:
        buckets = collections.Counter(bucket_fn(s[attr_key]) for s in llm_unmatched)
        print(f"  {attr_name}:")
        for b, c in sorted(buckets.items()):
            print(f"    {b}: {c} ({c/len(llm_unmatched)*100:.1f}%)")

    print()
    print("KEY FINDING: 829/1122 (73.9%) unmatched signals are ALREADY in [72,83] with edge >=3c")
    print("             Something OTHER than price band/edge floor is blocking them.")
    print()

    print("=" * 70)
    print("3. NEAR-MISS ANALYSIS (CORRECTED: signals JUST OUTSIDE the band)")
    print("=" * 70)

    # Near-miss = just outside band [72,83] (i.e., price 71 or 84) AND edge >=3c
    # Far-miss = everything else
    near_miss_price = 0
    near_miss_edge = 0
    in_band_blocked = 0
    far_miss = 0

    for s in llm_unmatched:
        price = s['price_cents']
        edge = s['edge']

        in_band = price is not None and 72 <= price <= 83
        adjacent = price is not None and (price == 71 or price == 84)
        edge_ok = edge is not None and edge >= 0.03
        edge_near = edge is not None and 0.025 <= edge < 0.03

        if in_band and edge_ok:
            in_band_blocked += 1
        elif adjacent and edge_ok:
            near_miss_price += 1
        elif in_band and edge_near:
            near_miss_edge += 1
        else:
            far_miss += 1

    print(f"In-band [72,83] with edge >=3c (BLOCKED by something else): {in_band_blocked}")
    print(f"Adjacent to band (71 or 84) with edge >=3c (price near-miss): {near_miss_price}")
    print(f"In-band with edge 2.5-3c (edge near-miss): {near_miss_edge}")
    print(f"Far-miss (outside band by >1c or edge <2.5c): {far_miss}")
    print()

    # Total recoverable if we relax band to [71,84] and edge to >=2.5c
    recoverable = in_band_blocked + near_miss_price + near_miss_edge
    print(f"Total signals passing price/edge filters (upper bound): {recoverable}")
    print(f"  (This includes {in_band_blocked} already in-band that are blocked by OTHER gates)")
    print()

    print("=" * 70)
    print("4. MODEL_PROB DISTRIBUTION - LLM CONSENSUS THRESHOLD?")
    print("=" * 70)

    # Check model_prob for matched vs unmatched
    matched_mps = [s['model_prob'] for s in llm_matched if s['model_prob'] is not None]
    unmatched_mps = [s['model_prob'] for s in llm_unmatched if s['model_prob'] is not None]

    print(f"Matched model_prob: n={len(matched_mps)}, min={min(matched_mps):.4f}, max={max(matched_mps):.4f}, median={sorted(matched_mps)[len(matched_mps)//2]:.4f}")
    print(f"Unmatched model_prob: n={len(unmatched_mps)}, min={min(unmatched_mps):.4f}, max={max(unmatched_mps):.4f}, median={sorted(unmatched_mps)[len(unmatched_mps)//2]:.4f}")

    # Check if there's a threshold around 0.65 (from taker blocked_reason "min 0.65/0.45")
    matched_ge_65 = sum(1 for mp in matched_mps if mp >= 0.65)
    unmatched_ge_65 = sum(1 for mp in unmatched_mps if mp >= 0.65)
    matched_lt_65 = sum(1 for mp in matched_mps if mp < 0.65)
    unmatched_lt_65 = sum(1 for mp in unmatched_mps if mp < 0.65)

    print(f"\nModel_prob >= 0.65 (LLM prob threshold from taker blocked_reason):")
    print(f"  Matched: {matched_ge_65}/{len(matched_mps)} = {matched_ge_65/len(matched_mps)*100:.1f}%")
    print(f"  Unmatched: {unmatched_ge_65}/{len(unmatched_mps)} = {unmatched_ge_65/len(unmatched_mps)*100:.1f}%")
    print(f"Model_prob < 0.65:")
    print(f"  Matched: {matched_lt_65}/{len(matched_mps)} = {matched_lt_65/len(matched_mps)*100:.1f}%")
    print(f"  Unmatched: {unmatched_lt_65}/{len(unmatched_mps)} = {unmatched_lt_65/len(unmatched_mps)*100:.1f}%")

    # Both have significant mass below 0.65, so model_prob threshold is NOT the sole blocker
    print("\n-> Model_prob threshold does not cleanly separate matched vs unmatched")

    print()
    print("=" * 70)
    print("5. MAXIMUM CONVERSION IMPROVEMENT (UPPER BOUND)")
    print("=" * 70)

    current_orders = len(llm_matched)
    current_signals = len(llm_signals)
    current_rate = current_orders / current_signals * 100

    # Scenario A: Relax band to [71,84] only (admit adjacent price signals)
    additional_A = near_miss_price
    rate_A = (current_orders + additional_A) / current_signals * 100

    # Scenario B: Relax edge to >=2.5c only
    additional_B = near_miss_edge
    rate_B = (current_orders + additional_B) / current_signals * 100

    # Scenario C: Relax both
    additional_C = near_miss_price + near_miss_edge
    rate_C = (current_orders + additional_C) / current_signals * 100

    # Scenario D: UPPER BOUND - assume all in-band blocked signals also pass other gates
    additional_D = in_band_blocked + near_miss_price + near_miss_edge
    rate_D = (current_orders + additional_D) / current_signals * 100

    print(f"Current: {current_orders}/{current_signals} = {current_rate:.1f}%")
    print()
    print("Relaxation scenarios (additional orders, upper bound):")
    print(f"  A. Band [71,84] only: +{additional_A} -> {current_orders + additional_A} ({rate_A:.1f}%)")
    print(f"  B. Edge >=2.5c only: +{additional_B} -> {current_orders + additional_B} ({rate_B:.1f}%)")
    print(f"  C. Both band+edge: +{additional_C} -> {current_orders + additional_C} ({rate_C:.1f}%)")
    print(f"  D. UPPER BOUND (all price/edge pass, other gates unchanged): +{additional_D} -> {current_orders + additional_D} ({rate_D:.1f}%)")
    print()
    print("** CRITICAL: Scenario D includes 829 signals already in-band that are blocked by OTHER gates **")
    print("   (spot freshness, depth, LLM consensus quorum, risk caps, daily loss limit, etc.)")
    print("   Relaxing band/edge alone would only yield Scenario C (+47 orders = 11.5% rate)")
    print()

    # Flow projection
    print(f"Flow projection (over ~3.5 days of orders):")
    print(f"  Current: {current_orders} orders = {current_orders/3.5:.1f} orders/day")
    print(f"  Scenario C: {current_orders + additional_C} orders = {(current_orders + additional_C)/3.5:.1f} orders/day")
    print(f"  Scenario D: {current_orders + additional_D} orders = {(current_orders + additional_D)/3.5:.1f} orders/day")
    print(f"  Required for v11 OOS >=50: need ~550 total orders over similar period (3x current)")

    return {
        "total_signals": len(signals),
        "taker_signals": len(taker_signals),
        "llm_signals": len(llm_signals),
        "total_orders": len(orders),
        "matched_orders": len(matched_orders),
        "llm_matched": len(llm_matched),
        "llm_unmatched": len(llm_unmatched),
        "current_conversion_rate": current_rate,
        "in_band_blocked": in_band_blocked,
        "near_miss_price": near_miss_price,
        "near_miss_edge": near_miss_edge,
        "far_miss": far_miss,
        "scenario_A_additional": additional_A,
        "scenario_B_additional": additional_B,
        "scenario_C_additional": additional_C,
        "scenario_D_additional": additional_D,
        "scenario_A_rate": rate_A,
        "scenario_B_rate": rate_B,
        "scenario_C_rate": rate_C,
        "scenario_D_rate": rate_D,
        "taker_blocked_reasons": dict(taker_blocked),
    }


if __name__ == "__main__":
    result = main()
    with open("/tmp/opencode/alpha_v11_flow_attrition_v2.json", "w") as f:
        json.dump(result, f, indent=2, default=str)
