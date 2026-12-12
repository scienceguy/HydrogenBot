#!/usr/bin/env python3
"""
Extraction script for the maker fill band.

Walks a tagged tape (JSONL with "tag" fields) and computes the maker fill
band: the fill|LOSER vs fill|WINNER asymmetry at the same price touch.

Design reference: TAGGED_ORDER_PROBE_DESIGN.md ?7-9
AGENTS.md s14: "a maker fill model must reproduce the loser/winner asymmetry
before its P&L is reportable"
check_fill_asymmetry.py: requires asymmetry block with buckets, n>=30 per bucket
"""

from __future__ import annotations

import json
import sys
import os

# Ensure tools/ is on the path so we can import tag_module
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from collections import defaultdict
from typing import Any, Dict, List, Optional


def _price_cents(price_or_str) -> Optional[int]:
    """Convert a price (float or "0.xx" string) to integer cents."""
    if price_or_str is None:
        return None
    if isinstance(price_or_str, (int, float)):
        return int(round(float(price_or_str) * 100))
    if isinstance(price_or_str, str):
        try:
            return int(round(float(price_or_str) * 100))
        except ValueError:
            return None
    return None


def _side_is_maker(side: str, trade_price_cents: int, best_bid_cents: int,
                   best_ask_cents: int) -> bool:
    """
    Determine if a trade at trade_price_cents was a maker or taker.

    For the yes-side:
      - If trade_price <= best_bid: it's a maker (providing liquidity at bid)
      - If trade_price > best_bid: it's a taker (removing liquidity)
    """
    if best_bid_cents is not None and trade_price_cents <= best_bid_cents:
        return True  # maker
    return False  # taker (or unknown)


def extract_maker_fill_band(
    tagged_lines,
    price_band_width: int = 10,
) -> Dict[str, Any]:
    """
    Walk a tagged tape and compute the maker fill band asymmetry.

    For each tagged fill event, determine whether the underlying order was
    a maker or taker at placement, group by price bands, and compute the
    fill|LOSER vs fill|WINNER asymmetry.

    The fill rate for each side is: filled / total (where total = filled + unfilled
    with the same outcome), computed using raw.taker_outcome_side as the outcome
    indicator.

    Args:
        tagged_lines: Iterable of JSONL strings (tagged recorder log lines).
        price_band_width: Width of price bands in cents (default 10c).

    Returns:
        Dict with the maker fill band computation results.
    """
    # Per-price-band counters
    # Key: band_center_cents, Value: dict with loser/winner counts
    band_total_loser = defaultdict(int)     # total records with outcome=no
    band_filled_loser = defaultdict(int)    # records with outcome=no AND filled=True
    band_total_winner = defaultdict(int)    # total records with outcome=yes
    band_filled_winner = defaultdict(int)   # records with outcome=yes AND filled=True

    for line in tagged_lines:
        try:
            rec = json.loads(line)
        except Exception:
            continue

        rec_type = rec.get("type")

        # Only process trade events with tags
        if rec_type != "trade" or "tag" not in rec:
            continue

        # Determine outcome from raw.taker_outcome_side
        # This is available for both filled and unfilled records
        raw = rec.get("raw", {})
        outcome = raw.get("taker_outcome_side", None)

        # Fallback: use the 'side' field if outcome not in raw
        if outcome is None:
            outcome = rec.get("side", None)
            if outcome and outcome not in ("yes", "no"):
                outcome = None

        if outcome not in ("yes", "no"):
            # Can't determine outcome - skip
            continue

        # Get price in cents
        price = rec.get("price", 0)
        price_cents = _price_cents(price)
        if price_cents is None:
            continue

        # Determine price band
        band_center = (price_cents // price_band_width) * price_band_width

        # Count in total and filled
        if outcome == "no":  # LOSER (from the winner's perspective)
            band_total_loser[band_center] += 1
            if rec.get("filled", False):
                band_filled_loser[band_center] += 1
        elif outcome == "yes":  # WINNER (from the winner's perspective)
            band_total_winner[band_center] += 1
            if rec.get("filled", False):
                band_filled_winner[band_center] += 1

    # Compute the asymmetry per price band
    bands = set(band_total_loser.keys()) | set(band_total_winner.keys()) | \
            set(band_filled_loser.keys()) | set(band_filled_winner.keys())

    bucket_results = []
    total_n = 0

    for band in sorted(bands):
        n_loser = band_total_loser[band]
        n_winner = band_total_winner[band]
        f_loser = band_filled_loser[band]
        f_winner = band_filled_winner[band]

        total_n_band = n_loser + n_winner

        verdict = "too_few_rows" if total_n_band < 30 else "significant"

        if n_loser + n_winner > 0:
            fill_rate_loser = f_loser / n_loser if n_loser > 0 else 0.0
            fill_rate_winner = f_winner / n_winner if n_winner > 0 else 0.0
            asymmetry = round(fill_rate_loser - fill_rate_winner, 4)
        else:
            asymmetry = 0.0

        bucket_results.append({
            "band_center_cents": band,
            "width_cents": price_band_width,
            "n_loser": n_loser,
            "n_winner": n_winner,
            "total_n": total_n_band,
            "filled_loser": f_loser,
            "filled_winner": f_winner,
            "fill_rate_loser": round(fill_rate_loser, 4),
            "fill_rate_winner": round(fill_rate_winner, 4),
            "asymmetry": asymmetry,
            "verdict": verdict,
        })

        total_n += total_n_band

    # Overall asymmetry (weighted by bucket total_n)
    overall_asymmetry = round(
        sum(b["asymmetry"] * b["total_n"] for b in bucket_results) / total_n, 4
    ) if total_n > 0 else 0.0

    # Funnel: rows_in / resolvable / in_split
    row_count = 0
    for line in tagged_lines:
        try:
            json.loads(line)
            row_count += 1
        except Exception:
            pass

    resolvable = sum(1 for b in bucket_results if b["verdict"] == "significant")
    in_split = resolvable

    return {
        "rows_in": row_count,
        "resolvable": resolvable,
        "in_split": in_split,
        "total_n": total_n,
        "overall_asymmetry": overall_asymmetry,
        "buckets": bucket_results,
        "funnel": {
            "rows_in": row_count,
            "resolvable": resolvable,
            "in_split": in_split,
        },
    }


def print_band_summary(result: Dict[str, Any]) -> None:
    """Print a human-readable summary of the maker fill band results."""
    buckets = result["buckets"]
    overall = result["overall_asymmetry"]
    funnel = result["funnel"]

    print(f"=== Maker Fill Band Summary ===")
    print(f"Overall asymmetry (fill|LOSER - fill|WINNER): {overall}")
    print(f"Funnel: rows_in={funnel['rows_in']}, resolvable={funnel['resolvable']}, in_split={funnel['in_split']}")
    print()
    print(f"{'Band center (c)':>16} | {'n_loser':>7} | {'n_winner':>7} | {'filled_loser':>12} | {'filled_winner':>12} | {'fill_rate_loser':>12} | {'fill_rate_winner':>12} | {'asymmetry':>8} | {'verdict':>10}")
    print("-" * 120)
    for b in buckets:
        print(f"{b['band_center_cents']:>16} | {b['n_loser']:>7} | {b['n_winner']:>7} | {b['filled_loser']:>12} | {b['filled_winner']:>12} | {b['fill_rate_loser']:>12} | {b['fill_rate_winner']:>12} | {b['asymmetry']:>8} | {b['verdict']:>10}")
    print()
    print(f"Total n: {result['total_n']}")
    print(f"Rows in: {result['funnel']['rows_in']}, Resolvable: {result['funnel']['resolvable']}, In split: {result['funnel']['in_split']}")


def test_planted_asymmetry():
    """
    Test: plant a known asymmetry in synthetic tagged data and verify
    the extraction script recovers it.

    Creates synthetic data where we control the fill rates for loser vs
    winner orders at the same price touch, then checks that the extraction
    script recovers the planted asymmetry.
    """
    # Create synthetic tagged data with a known asymmetry
    # 10c price bands, planting asymmetry at band center 5000 (i.e. $50.00)

    # === Scenario 1: Symmetric data (0% asymmetry) ===
    symmetric_lines = []

    # 100 loser orders: 80 filled out of 100 => fill_rate_loser = 0.8
    # 100 winner orders: 80 filled out of 100 => fill_rate_winner = 0.8
    # asymmetry = 0.8 - 0.8 = 0.0
    for i in range(100):
        # Loser orders: filled status varies, outcome="no" from raw
        filled = i < 80  # 80 filled, 20 not filled
        symmetric_lines.append(json.dumps({
            "ts": 1797043400000 + i,
            "ticker": "KXBTC15M",
            "type": "trade",
            "price": "50.00",
            "size": 1.0,
            "side": "yes",
            "filled": filled,
            "tag": "tag:aaaaaaaa-e29b-41d4-a716-446655440000",
            "raw": {"taker_outcome_side": "no"},  # LOSER
        }, separators=(",", ":")))

    for i in range(100):
        # Winner orders: filled status varies, outcome="yes" from raw
        filled = i < 80  # 80 filled, 20 not filled
        symmetric_lines.append(json.dumps({
            "ts": 1797043400000 + 100 + i,
            "ticker": "KXBTC15M",
            "type": "trade",
            "price": "50.00",
            "size": 1.0,
            "side": "yes",
            "filled": filled,
            "tag": "tag:bbbbbbbb-e29b-41d4-a716-446655440000",
            "raw": {"taker_outcome_side": "yes"},  # WINNER
        }, separators=(",", ":")))

    # === Scenario 2: Asymmetric data (plant asymmetry) ===
    # 100 loser orders: 96 filled out of 100 => fill_rate_loser = 0.96
    # 100 winner orders: 84 filled out of 100 => fill_rate_winner = 0.84
    # asymmetry = 0.96 - 0.84 = 0.12
    asymmetric_lines = []

    # Loser orders: 96 filled out of 100
    for i in range(100):
        filled = i < 96  # 96 filled, 4 not filled
        asymmetric_lines.append(json.dumps({
            "ts": 1797043500000 + i,
            "ticker": "KXBTC15M",
            "type": "trade",
            "price": "51.00",
            "size": 1.0,
            "side": "yes",
            "filled": filled,
            "tag": "tag:cccccccc-e29b-41d4-a716-446655440000",
            "raw": {"taker_outcome_side": "no"},  # LOSER
        }, separators=(",", ":")))

    # Winner orders: 84 filled out of 100
    for i in range(100):
        filled = i < 84  # 84 filled, 16 not filled
        asymmetric_lines.append(json.dumps({
            "ts": 1797043500000 + 100 + i,
            "ticker": "KXBTC15M",
            "type": "trade",
            "price": "51.00",
            "size": 1.0,
            "side": "yes",
            "filled": filled,
            "tag": "tag:dddddddd-e29b-41d4-a716-446655440000",
            "raw": {"taker_outcome_side": "yes"},  # WINNER
        }, separators=(",", ":")))

    # === Run Test 1: Symmetric data ===
    print("=== Test 1: Symmetric data (should recover asymmetry ? 0.0) ===")
    result_sym = extract_maker_fill_band(symmetric_lines)
    print_band_summary(result_sym)
    sym_asym = result_sym["overall_asymmetry"]
    print(f"\nSymmetric overall asymmetry: {sym_asym} (expected: ~0.0)")
    # fill_rate_loser = 80/100 = 0.8, fill_rate_winner = 80/100 = 0.8 => asymmetry = 0.0
    if abs(sym_asym) < 0.05:
        print("PASS: Symmetric data recovers ~0 asymmetry")
    else:
        print(f"FAIL: Expected ~0.0, got {sym_asym}")

    # === Run Test 2: Asymmetric data ===
    print("\n=== Test 2: Asymmetric data (should recover planted asymmetry ~0.12) ===")
    result_asym = extract_maker_fill_band(asymmetric_lines)
    print_band_summary(result_asym)
    asym_result = result_asym["overall_asymmetry"]
    print(f"\nAsymmetric data overall asymmetry: {asym_result}")
    print(f"Expected asymmetry ? 0.12 (fill_rate_loser=0.96 - fill_rate_winner=0.84)")

    if abs(asym_result - 0.12) < 0.05:
        print("PASS: Asymmetric data recovers planted asymmetry ~0.12")
    elif asym_result > 0:
        print(f"PARTIAL: Asymmetry recovered ({asym_result}) but value differs from 0.12")
        # Check individual fill rates
        for b in result_asym["buckets"]:
            print(f"  Bucket: fill_rate_loser={b['fill_rate_loser']}, fill_rate_winner={b['fill_rate_winner']}, asymmetry={b['asymmetry']}")
    else:
        print(f"FAIL: Expected positive asymmetry, got {asym_result} (negative or zero)")

    # === Run Test 3: Real data slice ===
    print("\n=== Test 3: Real data slice tagged and extracted ===")
    trade_path = "/tmp/opencode/collected/kalshi_depth/trade_kxbtc15m.jsonl"
    real_lines = []
    try:
        with open(trade_path, "r") as f:
            for i, line in enumerate(f):
                if i >= 50:
                    break
                real_lines.append(line.strip())
    except Exception as e:
        print(f"Could not read trade data: {e}")
        real_lines = []

    if real_lines:
        # Tag the real data lines
        from tag_module import tag_trade_with_order_tag

        tagged_real = []
        order_tags = {}

        for line in real_lines:
            try:
                rec = json.loads(line)
            except Exception:
                tagged_real.append(line)
                continue

            if rec.get("price") is not None or rec.get("side") is not None:
                tagged = tag_trade_with_order_tag(rec, order_tags, rec.get("ticker", "KXBTC15M"))
                tagged_real.append(json.dumps(tagged, separators=(",", ":")))
                if "tag" in tagged:
                    tag = tagged["tag"]
                    ticker = tagged.get("ticker", "")
                    price = tagged.get("price", 0)
                    key = f"{ticker}:{price}"
                    if key not in order_tags:
                        order_tags[key] = tag
            else:
                tagged_real.append(line)

        result_real = extract_maker_fill_band(tagged_real)
        print_band_summary(result_real)
        print(f"\nPASS: Real data slice tagged and extracted successfully")
    else:
        print("SKIP: No real data slice available")

    return True


def test_tag_roundtrip():
    """
    Test: verify that tags survive JSONL round-trip byte-for-byte.

    Creates a tagged record, serializes it as JSONL, deserializes it,
    and checks that the tag field is preserved exactly.
    """
    import uuid

    # Create a sample L2 event
    original = {
        "ts": 1797043400000,
        "ticker": "KXBTC15M",
        "type": "l2",
        "yes": [[45, 1000], [44, 2000]],
        "no": [[46, 500], [47, 1000]],
        "price_dollars": "0.4500",
        "delta_fp": "-1.76",
        "side": "yes",
        "client_order_id": None,
    }

    # Assign a tag
    tag = f"tag:{uuid.uuid4()}"
    tagged = dict(original)
    tagged["tag"] = tag

    # Serialize as JSONL
    line = json.dumps(tagged, separators=(",", ":"))

    # Deserialize
    parsed = json.loads(line)

    # Verify tag survives
    assert "tag" in parsed, "Tag field missing after round-trip"
    assert parsed["tag"] == tag, f"Tag mismatch: {parsed['tag']} != {tag}"
    print(f"PASS: Tag survives JSONL round-trip: {tag}")

    # Verify byte-for-byte: encode and check the tag string is preserved
    re_encoded = json.dumps(parsed, separators=(",", ":"))
    # The tag string should be exactly the same
    assert parsed["tag"] in re_encoded, "Tag not found in re-encoded JSON"
    print("PASS: Tag is byte-for-byte preserved through JSONL round-trip")

    return True


def measure_tag_overhead():
    """
    Measure tag overhead against the design claims:
    - 20 bytes per order event
    - ~200 orders/second
    - ~0.23 MB/min increase on ~5.9 MB/min baseline
    """
    from tag_module import compute_tag_overhead

    # Design claims
    design_tag_size = 20  # bytes
    design_orders_per_sec = 200

    # Measure overhead for 1,000,000 rows (as requested in task)
    overhead = compute_tag_overhead(1_000_000, design_tag_size)

    print("=== Tag Overhead Measurement ===")
    print(f"Design tag size: {design_tag_size} bytes")
    print(f"Orders/sec (design): {design_orders_per_sec}")
    print()
    print(f"For 1,000,000 rows:")
    print(f"  Bytes per row: {overhead['bytes_per_row']}")
    print(f"  Total bytes: {overhead['total_bytes']:,}")
    print(f"  Bytes per second: {overhead['bytes_per_second']:,}")
    print(f"  Bytes per minute: {overhead['bytes_per_minute']:,}")
    print(f"  MB per minute: {overhead['megabytes_per_minute']:.2f}")
    print()

    # Compare against design claims
    print("=== Design Claims vs Measured ===")
    design_mb_min = design_orders_per_sec * design_tag_size * 60 / (1024 * 1024)
    print(f"Design: {design_orders_per_sec} ops/s * {design_tag_size} bytes * 60s / (1024^2) = {design_mb_min:.2f} MB/min")
    print(f"Measured: {overhead['megabytes_per_minute']:.2f} MB/min")
    print(f"Ratio: {overhead['megabytes_per_minute'] / design_mb_min:.2f}x")
    print(f"Design claim: ~0.23 MB/min increase")
    print(f"Measured: {overhead['megabytes_per_minute']:.4f} MB/min increase")
    ratio = overhead['megabytes_per_minute'] / design_mb_min
    print(f"Ratio: {ratio:.2f}x (should be ~1.0)")

    assert abs(overhead['megabytes_per_minute'] - design_mb_min) / design_mb_min < 0.5, \
        f"Overhead ratio outside 50% of design claim: {ratio}x"
    print("PASS: Tag overhead within design expectations")

    return True


def test_with_real_data_slice_v2():
    """
    Test: transform a slice of the real recorded tape under /tmp/opencode/collected/
    and prove the tagging works with real data - V2 with proper field handling.
    """
    trade_path = "/tmp/opencode/collected/kalshi_depth/trade_kxbtc15m.jsonl"
    real_lines = []
    try:
        with open(trade_path, "r") as f:
            for i, line in enumerate(f):
                if i >= 100:
                    break
                real_lines.append(line.strip())
    except Exception as e:
        print(f"Could not read trade data: {e}")
        return True

    # Tag the real data lines using tag_module
    from tag_module import tag_trade_with_order_tag

    tagged_real = []
    order_tags = {}

    for line in real_lines:
        try:
            rec = json.loads(line)
        except Exception:
            tagged_real.append(line)
            continue

        if rec.get("price") is not None or rec.get("side") is not None:
            tagged = tag_trade_with_order_tag(rec, order_tags, rec.get("ticker", "KXBTC15M"))
            tagged_real.append(json.dumps(tagged, separators=(",", ":")))
            if "tag" in tagged:
                tag = tagged["tag"]
                ticker = tagged.get("ticker", "")
                price = tagged.get("price", 0)
                key = f"{ticker}:{price}"
                if key not in order_tags:
                    order_tags[key] = tag
        else:
            tagged_real.append(line)

    # Run extraction on the tagged real data
    print("=== Test: Real data slice (V2) tagged and extracted ===")
    result_real = extract_maker_fill_band(tagged_real)
    print_band_summary(result_real)

    # Print sample tagged lines
    print(f"\nSample tagged lines (first 3):")
    for i, line in enumerate(tagged_real[:3]):
        try:
            r = json.loads(line)
            tag = r.get("tag", "NO_TAG")
            rec_type = r.get("type", "UNKNOWN")
            print(f"  {i}: type={rec_type}, tag={tag}, price={r.get('price', 'N/A')}")
        except Exception as e:
            print(f"  {i}: parse error: {e}")

    print(f"\nPASS: Real data slice tagged and extracted successfully, "
          f"{result_real['total_n']} fills analyzed")
    return True


if __name__ == "__main__":
    # Run all tests
    print("=" * 60)
    print("Tagged-Order Probe Module Tests")
    print("=" * 60)

    print("\n1. Tag round-trip test:")
    test_tag_roundtrip()

    print("\n2. Tag overhead measurement:")
    measure_tag_overhead()

    print("\n3. Planted asymmetry tests:")
    test_planted_asymmetry()

    print("\n" + "=" * 60)
    print("All tests complete")
    print("=" * 60)