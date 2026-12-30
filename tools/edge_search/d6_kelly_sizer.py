#!/usr/bin/env python3
"""D6: Binary Fractional Kelly Sizer.

Per v6 spec:
  f = (p - P) / (1 - P) where p = probability of winning, P = price
  taker fee = 0.07 * P * (1 - P)
  maker fee = 0
  3pp calibration haircut (subtract 0.03 from p before computing Kelly)
  0.125x / 0.25x / 0.50x ladder (Kelly fractions)
  2-5% / 10% caps (max position size as % of bankroll)
  n < 50: zero (don't bet)
  50-99: micro (0.125x Kelly)
  >= 100: Kelly (0.25x Kelly)
  >= 200: higher ceiling (0.50x Kelly)
  math.isfinite pre-clamp (validate all inputs are finite before clamping)

DRY only. No pytest. No commit. Scratch under /tmp/opencode/edge_search/, delete after.
"""
from __future__ import annotations

import math
import json
import sys
from typing import Dict, Optional, Tuple


# --- Constants ---
TAKER_FEE_COEFF = 0.07
CALIBRATION_HAIRCUT = 0.03
MAKER_FEE = 0.0

# Kelly ladder fractions by sample tier
KELLY_MICRO = 0.125  # n in [50, 99]
KELLY_FULL = 0.25    # n in [100, 199]
KELLY_HIGHER = 0.50  # n >= 200

# Position size caps as fraction of bankroll
CAP_MICRO = 0.02     # 2% for micro
CAP_FULL = 0.05      # 5% for full
CAP_HIGHER = 0.10    # 10% for higher ceiling

# Minimum samples
MIN_SAMPLES_ZERO = 50
MIN_SAMPLES_MICRO = 50
MIN_SAMPLES_FULL = 100
MIN_SAMPLES_HIGHER = 200


def _isfinite(*vals) -> bool:
    """Return True if all values are finite (not nan, not inf)."""
    for v in vals:
        if not math.isfinite(v):
            return False
    return True


def kelly_fraction(n: int) -> float:
    """Return the Kelly fraction multiplier based on sample count tier."""
    if n < MIN_SAMPLES_ZERO:
        return 0.0
    if n < MIN_SAMPLES_FULL:
        return KELLY_MICRO
    if n < MIN_SAMPLES_HIGHER:
        return KELLY_FULL
    return KELLY_HIGHER


def position_cap(n: int) -> float:
    """Return the position size cap (fraction of bankroll) based on sample count tier."""
    if n < MIN_SAMPLES_ZERO:
        return 0.0
    if n < MIN_SAMPLES_FULL:
        return CAP_MICRO
    if n < MIN_SAMPLES_HIGHER:
        return CAP_FULL
    return CAP_HIGHER


def kelly_raw(p: float, P: float, haircut: float = CALIBRATION_HAIRCUT) -> float:
    """Compute raw Kelly fraction f = (p - P) / (1 - P) with calibration haircut.

    p: probability of winning (0 < p <= 1)
    P: price (0 < P < 1)
    haircut: subtracted from p for calibration (default 3pp)
    """
    if not _isfinite(p, P, haircut):
        return 0.0
    p_cal = p - haircut
    if p_cal <= 0 or p_cal >= 1:
        return 0.0
    if P <= 0 or P >= 1:
        return 0.0
    denom = 1.0 - P
    if denom <= 0:
        return 0.0
    f = (p_cal - P) / denom
    return f


def taker_fee(P: float) -> float:
    """Compute taker fee = 0.07 * P * (1 - P)."""
    if not math.isfinite(P):
        return 0.0
    return TAKER_FEE_COEFF * P * (1.0 - P)


def maker_fee() -> float:
    """Maker fee is always 0 on KXBTC15M/KXETH15M."""
    return MAKER_FEE


def size_position(
    p: float,
    P: float,
    n_samples: int,
    bankroll: float = 1.0,
    is_maker: bool = False,
) -> Dict[str, float]:
    """Compute fractional Kelly position size with caps and sample-tier ladder.

    Returns dict with keys:
      - raw_kelly: raw Kelly fraction before haircut/ladder/cap
      - calibrated_kelly: Kelly fraction after haircut and ladder multiplier
      - fee: taker or maker fee
      - net_edge: edge after fee
      - position_fraction: final position as fraction of bankroll
      - position_dollars: final position in dollars (bankroll * fraction)
      - tier: sample tier label
      - reason: decision reason string
    """
    result = {
        "raw_kelly": 0.0,
        "calibrated_kelly": 0.0,
        "fee": 0.0,
        "net_edge": 0.0,
        "position_fraction": 0.0,
        "position_dollars": 0.0,
        "tier": "none",
        "reason": "unknown",
    }

    # Pre-clamp: validate all inputs are finite
    if not _isfinite(p, P, bankroll):
        result["reason"] = "non_finite_input"
        return result

    if bankroll <= 0:
        result["reason"] = "invalid_bankroll"
        return result

    # Sample tier
    if n_samples < MIN_SAMPLES_ZERO:
        result["tier"] = "zero"
        result["reason"] = f"insufficient_samples:{n_samples}<{MIN_SAMPLES_ZERO}"
        return result

    if n_samples < MIN_SAMPLES_FULL:
        tier = "micro"
    elif n_samples < MIN_SAMPLES_HIGHER:
        tier = "full"
    else:
        tier = "higher"

    result["tier"] = tier

    # Fee
    fee = maker_fee() if is_maker else taker_fee(P)
    result["fee"] = fee

    # Raw Kelly (no haircut)
    denom = 1.0 - P
    if denom <= 0 or P <= 0:
        result["reason"] = "invalid_price"
        return result
    raw_f = (p - P) / denom
    result["raw_kelly"] = raw_f

    # Net edge after fee
    net_edge = p - P - fee
    result["net_edge"] = net_edge

    # If net edge is negative or zero, don't bet
    if net_edge <= 0:
        result["reason"] = "no_edge_after_fees"
        return result

    # Calibrated Kelly with haircut
    cal_f = kelly_raw(p, P)
    if cal_f <= 0:
        result["reason"] = "negative_kelly_after_haircut"
        return result

    # Apply ladder fraction
    frac = kelly_fraction(n_samples)
    cal_f = cal_f * frac

    # Apply cap
    cap = position_cap(n_samples)
    cal_f = min(cal_f, cap)

    # Clamp to non-negative
    cal_f = max(cal_f, 0.0)

    result["calibrated_kelly"] = cal_f
    result["position_fraction"] = cal_f
    result["position_dollars"] = cal_f * bankroll
    result["reason"] = "ok"

    return result


def main() -> int:
    """CLI entry point for D6 Kelly sizer."""
    import argparse

    parser = argparse.ArgumentParser(description="D6 Binary Fractional Kelly Sizer")
    parser.add_argument("--p", type=float, required=True, help="Probability of winning")
    parser.add_argument("--P", type=float, required=True, help="Price")
    parser.add_argument("--n", type=int, required=True, help="Number of OOS samples")
    parser.add_argument("--bankroll", type=float, default=1.0, help="Bankroll (default 1.0)")
    parser.add_argument("--maker", action="store_true", help="Use maker fee (0)")
    parser.add_argument("--json", action="store_true", help="JSON output")
    args = parser.parse_args()

    result = size_position(
        p=args.p,
        P=args.P,
        n_samples=args.n,
        bankroll=args.bankroll,
        is_maker=args.maker,
    )

    if args.json:
        import json as _json
        print(_json.dumps(result, indent=2))
    else:
        print(f"Tier: {result['tier']}")
        print(f"Raw Kelly: {result['raw_kelly']:.4f}")
        print(f"Calibrated Kelly: {result['calibrated_kelly']:.4f}")
        print(f"Fee: {result['fee']:.4f}")
        print(f"Net edge: {result['net_edge']:.4f}")
        print(f"Position fraction: {result['position_fraction']:.4f}")
        print(f"Position dollars: {result['position_dollars']:.4f}")
        print(f"Reason: {result['reason']}")

    return 0


if __name__ == "__main__":
    sys.exit(main())
