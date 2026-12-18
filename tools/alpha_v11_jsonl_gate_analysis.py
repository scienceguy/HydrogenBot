#!/usr/bin/env python3
"""Alpha v11 JSONL gate log analysis - read-only."""

import json
import collections
import sys
from datetime import datetime
from pathlib import Path


def parse_reason(reason_str):
    """Extract gate number and reason type from reason string."""
    # Examples:
    # "gate3: cushion_z 0.45 < min 1.80 (pin risk / spot too close to strike)"
    # "gate2: net_EV $-0.2651 < min_edge $0.0050 (q 0.675 vs break-even 0.940)"
    # "gate5: book age 16.2s > max 5.0s"
    # "gate5: spot age 4.5s > max 1.0s"
    # "gate1: required $12.34 > 1.00x ATR-scaled move $5.67 (ratio 2.18)"
    # "gate0: unsupported underlying"
    # "gate3: high-gamma zone (4.20 <= 5.0 min)"
    # "gate3: pin risk (4.20 min left <= 6.0 min; settle prints near the strike)"
    # "gate3: %d-%dc measured-losing band: realized ROI negative, excluded"
    # "gate4: momentum DOWN opposes no trade"
    # "gate6: BRTI proxy unavailable"
    
    if not reason_str:
        return "unknown", "unknown"
    
    # Extract gate number
    gate_num = "unknown"
    if reason_str.startswith("gate"):
        parts = reason_str.split(":", 1)
        if len(parts) > 0:
            gate_part = parts[0].strip()
            if gate_part.startswith("gate"):
                gate_num = gate_part
    
    # Extract reason type (first descriptive part after gate)
    reason_type = "unknown"
    if ":" in reason_str:
        after_colon = reason_str.split(":", 1)[1].strip()
        # Take first clause before comma or parenthesis
        first_clause = after_colon.split(",")[0].split("(")[0].strip()
        # Normalize common patterns
        if "cushion_z" in first_clause and "< min" in first_clause:
            reason_type = "cushion_z_below_min"
        elif "net_EV" in first_clause and "< min_edge" in first_clause:
            reason_type = "net_ev_below_min_edge"
        elif "book age" in first_clause and "> max" in first_clause:
            reason_type = "book_age_exceeds_max"
        elif "spot age" in first_clause and "> max" in first_clause:
            reason_type = "spot_age_exceeds_max"
        elif "required" in first_clause and "> ATR" in first_clause:
            reason_type = "atr_hurdle_exceeded"
        elif "high-gamma zone" in first_clause:
            reason_type = "high_gamma_zone"
        elif "pin risk" in first_clause:
            reason_type = "pin_risk"
        elif "measured-losing band" in first_clause:
            reason_type = "measured_losing_band"
        elif "momentum" in first_clause and "opposes" in first_clause:
            reason_type = "momentum_opposes"
        elif "momentum" in first_clause and "misaligned" in first_clause:
            reason_type = "momentum_misaligned"
        elif "BRTI" in first_clause:
            reason_type = "brti_unavailable"
        elif "unsupported underlying" in first_clause:
            reason_type = "unsupported_underlying"
        elif "no strike" in first_clause:
            reason_type = "no_strike"
        elif "insufficient candles" in first_clause:
            reason_type = "insufficient_candles"
        elif "no minutes" in first_clause:
            reason_type = "no_minutes_remaining"
        elif "no time" in first_clause:
            reason_type = "no_time_remaining"
        elif "invalid entry price" in first_clause:
            reason_type = "invalid_entry_price"
        elif "no model probability" in first_clause:
            reason_type = "no_model_probability"
        elif "cushion undefined" in first_clause:
            reason_type = "cushion_undefined"
        elif "insufficient volatility" in first_clause:
            reason_type = "insufficient_volatility"
        elif "orderbook missing" in first_clause:
            reason_type = "orderbook_missing_timestamp"
        elif "gates disabled" in first_clause:
            reason_type = "gates_disabled"
        else:
            # Fallback: first few words
            words = first_clause.split()[:5]
            reason_type = "_".join(words).lower().replace("$", "").replace(".", "").replace("-", "_")
    else:
        reason_type = reason_str[:50].replace(" ", "_").lower()
    
    return gate_num, reason_type


def bucket_entry_price(price):
    if price is None:
        return "none"
    if price < 72:
        return "<72"
    elif 72 <= price <= 83:
        return "[72,83]"
    elif price == 84:
        return "84"
    elif 85 <= price <= 90:
        return "85-90"
    else:
        return ">90"


def bucket_minutes_left(mins):
    if mins is None:
        return "none"
    if mins < 1:
        return "<1m"
    elif mins < 2:
        return "1-2m"
    elif mins < 5:
        return "2-5m"
    elif mins < 10:
        return "5-10m"
    elif mins < 15:
        return "10-15m"
    else:
        return ">=15m"


def bucket_spot_age(age):
    if age is None:
        return "none"
    if age <= 1.0:
        return "<=1.0s"
    elif age <= 2.0:
        return "1-2s"
    elif age <= 5.0:
        return "2-5s"
    elif age <= 10.0:
        return "5-10s"
    elif age <= 30.0:
        return "10-30s"
    else:
        return ">30s"


def bucket_book_age(age):
    if age is None:
        return "none"
    if age <= 1.0:
        return "<=1.0s"
    elif age <= 2.0:
        return "1-2s"
    elif age <= 5.0:
        return "2-5s"
    elif age <= 10.0:
        return "5-10s"
    elif age <= 30.0:
        return "10-30s"
    else:
        return ">30s"


def bucket_cushion_z(z):
    if z is None:
        return "none"
    if z < 0:
        return "<0"
    elif z < 1.0:
        return "0-1.0"
    elif z < 1.8:
        return "1.0-1.8"
    elif z < 2.0:
        return "1.8-2.0"
    elif z < 3.0:
        return "2.0-3.0"
    else:
        return ">=3.0"


def bucket_net_ev(ev):
    if ev is None:
        return "none"
    if ev < -0.1:
        return "<-0.10"
    elif ev < -0.05:
        return "-0.10 to -0.05"
    elif ev < -0.01:
        return "-0.05 to -0.01"
    elif ev < 0:
        return "-0.01 to 0"
    elif ev < 0.01:
        return "0 to 0.01"
    elif ev < 0.05:
        return "0.01 to 0.05"
    else:
        return ">=0.05"


def bucket_q(q):
    if q is None:
        return "none"
    if q < 0.5:
        return "<0.50"
    elif q < 0.6:
        return "0.50-0.60"
    elif q < 0.7:
        return "0.60-0.70"
    elif q < 0.75:
        return "0.70-0.75"
    elif q < 0.8:
        return "0.75-0.80"
    elif q < 0.85:
        return "0.80-0.85"
    elif q < 0.9:
        return "0.85-0.90"
    elif q < 0.95:
        return "0.90-0.95"
    else:
        return ">=0.95"


def main():
    path = Path("/var/lib/hydrogenbot/logs/kalshi-gates.jsonl")
    
    total_lines = 0
    parse_failures = 0
    records = []
    
    with open(path, "r") as f:
        for line_num, line in enumerate(f, 1):
            line = line.strip()
            if not line:
                continue
            total_lines += 1
            try:
                rec = json.loads(line)
                records.append(rec)
            except json.JSONDecodeError as e:
                parse_failures += 1
                if parse_failures <= 5:
                    print(f"Parse failure line {line_num}: {e}", file=sys.stderr)
    
    print(f"Total lines: {total_lines}")
    print(f"Parse failures: {parse_failures}")
    print(f"Parsed records: {len(records)}")
    
    # Quote one real record's field names
    if records:
        sample = records[0]
        print(f"\nSample record fields ({len(sample)} fields):")
        for k in sorted(sample.keys()):
            v = sample[k]
            v_type = type(v).__name__
            if isinstance(v, dict):
                v_type = f"dict({len(v)} keys)"
            elif isinstance(v, list):
                v_type = f"list({len(v)} items)"
            print(f"  {k}: {v_type}")
    
    # Aggregate by decision
    decision_counts = collections.Counter(r.get("decision", "unknown") for r in records)
    print(f"\nDecisions:")
    for dec, cnt in decision_counts.most_common():
        print(f"  {dec}: {cnt} ({cnt/len(records)*100:.1f}%)")
    
    # Per-day counts
    daily_counts = collections.Counter()
    for r in records:
        ts = r.get("ts", "")
        if ts:
            try:
                day = ts[:10]  # YYYY-MM-DD
                daily_counts[day] += 1
            except:
                pass
    print(f"\nPer-day:")
    for day, cnt in sorted(daily_counts.items()):
        print(f"  {day}: {cnt}")
    
    # Rejection reasons
    print(f"\n" + "="*70)
    print("REJECTION REASONS AGGREGATION")
    print("="*70)
    
    reason_counts = collections.Counter()
    gate_reason_counts = collections.Counter()
    
    # For each reason, collect the values it was decided on
    reason_values = collections.defaultdict(lambda: {
        "entry_price": [],
        "minutes_left": [],
        "spot_age": [],
        "book_age": [],
        "cushion_z": [],
        "net_ev": [],
        "q": [],
    })
    
    for r in records:
        reasons = r.get("reasons", [])
        decision = r.get("decision", "unknown")
        
        entry_price = r.get("entry_price_cents")
        minutes_left = r.get("minutes_left")
        spot_age = r.get("spot_age_seconds")
        book_age = r.get("book_age_seconds")
        cushion_z = r.get("cushion_z")
        net_ev = r.get("net_ev")
        q = r.get("q")
        
        for reason in reasons:
            gate_num, reason_type = parse_reason(reason)
            reason_counts[reason_type] += 1
            gate_reason_counts[f"{gate_num}:{reason_type}"] += 1
            
            # Collect values for this reason
            rv = reason_values[reason_type]
            if entry_price is not None:
                rv["entry_price"].append(entry_price)
            if minutes_left is not None:
                rv["minutes_left"].append(minutes_left)
            if spot_age is not None:
                rv["spot_age"].append(spot_age)
            if book_age is not None:
                rv["book_age"].append(book_age)
            if cushion_z is not None:
                rv["cushion_z"].append(cushion_z)
            if net_ev is not None:
                rv["net_ev"].append(net_ev)
            if q is not None:
                rv["q"].append(q)
    
    print(f"\nTop rejection reasons (by count):")
    for reason, cnt in reason_counts.most_common(20):
        pct = cnt / len(records) * 100
        print(f"  {reason}: {cnt} ({pct:.1f}%)")
    
    # Distribution for each top reason
    print(f"\nDISTRIBUTIONS BY REJECTION REASON")
    print("="*70)
    
    for reason_type, cnt in reason_counts.most_common(15):
        rv = reason_values[reason_type]
        print(f"\n--- {reason_type} (n={cnt}) ---")
        
        if rv["entry_price"]:
            buckets = collections.Counter(bucket_entry_price(p) for p in rv["entry_price"])
            print(f"  entry_price: {dict(sorted(buckets.items()))}")
        
        if rv["minutes_left"]:
            buckets = collections.Counter(bucket_minutes_left(m) for m in rv["minutes_left"])
            print(f"  minutes_left: {dict(sorted(buckets.items()))}")
        
        if rv["spot_age"]:
            buckets = collections.Counter(bucket_spot_age(a) for a in rv["spot_age"])
            print(f"  spot_age: {dict(sorted(buckets.items()))}")
        
        if rv["book_age"]:
            buckets = collections.Counter(bucket_book_age(a) for a in rv["book_age"])
            print(f"  book_age: {dict(sorted(buckets.items()))}")
        
        if rv["cushion_z"]:
            buckets = collections.Counter(bucket_cushion_z(z) for z in rv["cushion_z"])
            print(f"  cushion_z: {dict(sorted(buckets.items()))}")
        
        if rv["net_ev"]:
            buckets = collections.Counter(bucket_net_ev(e) for e in rv["net_ev"])
            print(f"  net_ev: {dict(sorted(buckets.items()))}")
        
        if rv["q"]:
            buckets = collections.Counter(bucket_q(q) for q in rv["q"])
            print(f"  q: {dict(sorted(buckets.items()))}")
    
    # Reconcile with DB signal-to-order
    print(f"\n" + "="*70)
    print("RECONCILIATION WITH DB SIGNALS")
    print("="*70)
    
    # Count unique (ticker, side, entry_price_cents) in JSONL vs orders
    jsonl_candidates = set()
    jsonl_allowed = set()
    jsonl_blocked = set()
    
    for r in records:
        key = (r.get("ticker"), r.get("side"), r.get("entry_price_cents"))
        if r.get("decision") == "allow":
            jsonl_allowed.add(key)
        elif r.get("decision") in ("block", "would_block"):
            jsonl_blocked.add(key)
        jsonl_candidates.add(key)
    
    print(f"JSONL unique candidates: {len(jsonl_candidates)}")
    print(f"JSONL allowed: {len(jsonl_allowed)}")
    print(f"JSONL blocked/would_block: {len(jsonl_blocked)}")
    print(f"DB signal-to-order (llm_consensus): 92/1214 = 7.6%")
    print(f"JSONL conversion (allowed/candidates): {len(jsonl_allowed)}/{len(jsonl_candidates)} = {len(jsonl_allowed)/len(jsonl_candidates)*100:.1f}%")
    print(f"Note: JSONL covers Dec 3-18; DB orders cover Dec 5-8 (different windows)")
    
    # Near-miss analysis for the 829 in-band blocked
    print(f"\n" + "="*70)
    print("NEAR-MISS ANALYSIS (for 829 in-band blocked signals)")
    print("="*70)
    
    # Focus on blocked (not would_block) signals in [72,83] band
    in_band_blocked = []
    for r in records:
        if r.get("decision") in ("block", "would_block"):
            price = r.get("entry_price_cents")
            if price is not None and 72 <= price <= 83:
                in_band_blocked.append(r)
    
    print(f"In-band [72,83] blocked/would_block: {len(in_band_blocked)}")
    
    # Which rejection reason kills the most in-band?
    in_band_reasons = collections.Counter()
    for r in in_band_blocked:
        for reason in r.get("reasons", []):
            gate_num, reason_type = parse_reason(reason)
            in_band_reasons[reason_type] += 1
    
    print(f"\nTop rejection reasons for in-band [72,83] blocked:")
    for reason, cnt in in_band_reasons.most_common(10):
        print(f"  {reason}: {cnt}")
    
    # Near-miss thresholds
    print(f"\nNEAR-MISS ADMISSION ESTIMATES")
    
    # Spot age: currently >1.0s fails. How many would pass if cap raised?
    spot_age_cap_candidates = [r for r in in_band_blocked 
                               if any("spot age" in rea and "> max 1.0s" in rea for rea in r.get("reasons", []))]
    print(f"Rejected for spot_age > 1.0s: {len(spot_age_cap_candidates)}")
    
    # Book age: currently >5.0s fails
    book_age_cap_candidates = [r for r in in_band_blocked
                               if any("book age" in rea and "> max 5.0s" in rea for rea in r.get("reasons", []))]
    print(f"Rejected for book_age > 5.0s: {len(book_age_cap_candidates)}")
    
    # cushion_z: currently <1.80 fails (GATES_MIN_CUSHION_Z=1.80)
    cushion_z_cap_candidates = [r for r in in_band_blocked
                                if any("cushion_z" in rea and "< min 1.80" in rea for rea in r.get("reasons", []))]
    print(f"Rejected for cushion_z < 1.80: {len(cushion_z_cap_candidates)}")
    
    # net_ev: currently <0.005 (GATES_MIN_EDGE=$0.005) fails
    net_ev_cap_candidates = [r for r in in_band_blocked
                             if any("net_EV" in rea and "< min_edge" in rea for rea in r.get("reasons", []))]
    print(f"Rejected for net_EV < $0.005: {len(net_ev_cap_candidates)}")
    
    # high_gamma_zone (minutes <= GATES_HIGH_GAMMA_MINUTES)
    high_gamma_candidates = [r for r in in_band_blocked
                             if any("high-gamma zone" in rea for rea in r.get("reasons", []))]
    print(f"Rejected for high_gamma_zone: {len(high_gamma_candidates)}")
    
    # pin_risk (minutes <= GATES_PIN_RISK_MINUTES)
    pin_risk_candidates = [r for r in in_band_blocked
                           if any("pin risk" in rea for rea in r.get("reasons", []))]
    print(f"Rejected for pin_risk: {len(pin_risk_candidates)}")
    
    # measured_losing_band
    losing_band_candidates = [r for r in in_band_blocked
                              if any("measured-losing band" in rea for rea in r.get("reasons", []))]
    print(f"Rejected for measured_losing_band: {len(losing_band_candidates)}")
    
    # momentum_opposes
    momentum_candidates = [r for r in in_band_blocked
                           if any("momentum" in rea and "opposes" in rea for rea in r.get("reasons", []))]
    print(f"Rejected for momentum_opposes: {len(momentum_candidates)}")
    
    # What if we relax spot_age to 2.0s?
    spot_age_2s = [r for r in spot_age_cap_candidates
                   if r.get("spot_age_seconds") is not None and r["spot_age_seconds"] <= 2.0]
    print(f"\nIf spot_age cap relaxed to 2.0s: +{len(spot_age_2s)} admitted")
    
    # What if we relax spot_age to 5.0s?
    spot_age_5s = [r for r in spot_age_cap_candidates
                   if r.get("spot_age_seconds") is not None and r["spot_age_seconds"] <= 5.0]
    print(f"If spot_age cap relaxed to 5.0s: +{len(spot_age_5s)} admitted")
    
    # What if we relax book_age to 10.0s?
    book_age_10s = [r for r in book_age_cap_candidates
                    if r.get("book_age_seconds") is not None and r["book_age_seconds"] <= 10.0]
    print(f"If book_age cap relaxed to 10.0s: +{len(book_age_10s)} admitted")
    
    # What if we relax cushion_z to 1.5?
    cushion_z_15 = [r for r in cushion_z_cap_candidates
                    if r.get("cushion_z") is not None and r["cushion_z"] >= 1.5]
    print(f"If cushion_z min relaxed to 1.5: +{len(cushion_z_15)} admitted")
    
    # What if we relax cushion_z to 1.0?
    cushion_z_10 = [r for r in cushion_z_cap_candidates
                    if r.get("cushion_z") is not None and r["cushion_z"] >= 1.0]
    print(f"If cushion_z min relaxed to 1.0: +{len(cushion_z_10)} admitted")
    
    # What if we relax net_ev to $0.001?
    net_ev_001 = [r for r in net_ev_cap_candidates
                  if r.get("net_ev") is not None and r["net_ev"] >= -0.001]
    print(f"If net_ev min relaxed to $0.001: +{len(net_ev_001)} admitted")
    
    # What if we relax net_ev to $0 (allow slightly negative)?
    net_ev_0 = [r for r in net_ev_cap_candidates
                if r.get("net_ev") is not None and r["net_ev"] >= 0]
    print(f"If net_ev min relaxed to $0: +{len(net_ev_0)} admitted")
    
    # What if we disable high_gamma_zone denial?
    print(f"If high_gamma_zone denial disabled: +{len(high_gamma_candidates)} admitted")
    
    # What if we disable pin_risk denial?
    print(f"If pin_risk denial disabled: +{len(pin_risk_candidates)} admitted")
    
    # What if we disable measured_losing_band?
    print(f"If measured_losing_band disabled: +{len(losing_band_candidates)} admitted")
    
    return {
        "total_lines": total_lines,
        "parse_failures": parse_failures,
        "records": len(records),
        "decision_counts": dict(decision_counts),
        "daily_counts": dict(daily_counts),
        "reason_counts": dict(reason_counts),
        "gate_reason_counts": dict(gate_reason_counts),
        "jsonl_candidates": len(jsonl_candidates),
        "jsonl_allowed": len(jsonl_allowed),
        "jsonl_blocked": len(jsonl_blocked),
        "in_band_blocked": len(in_band_blocked),
        "in_band_reasons": dict(in_band_reasons),
        "spot_age_rejected": len(spot_age_cap_candidates),
        "book_age_rejected": len(book_age_cap_candidates),
        "cushion_z_rejected": len(cushion_z_cap_candidates),
        "net_ev_rejected": len(net_ev_cap_candidates),
        "high_gamma_rejected": len(high_gamma_candidates),
        "pin_risk_rejected": len(pin_risk_candidates),
        "losing_band_rejected": len(losing_band_candidates),
        "momentum_rejected": len(momentum_candidates),
    }


if __name__ == "__main__":
    result = main()
    with open("/tmp/opencode/alpha_v11_jsonl_gate.json", "w") as f:
        json.dump(result, f, indent=2, default=str)
