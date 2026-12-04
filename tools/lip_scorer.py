"""Reward-surface scorer: Kalshi LIP and Polymarket CLOB rewards, one signature.

venue="kalshi" (published rule, recorded 2026-12-04):
  Reference Price = walking down from the best bid to the first level whose
  CUMULATIVE resting size reaches one fifth of the Target Size. Orders at or
  better than the reference score size * 1.0; orders k ticks worse score
  size * discount^k (0.5 default, from discount_factor_bps). Sides are scored
  separately. Our share = our score / (our score + visible book score);
  reward = share * period reward * unexcluded snapshot share.

venue="polymarket" (published rule, recorded 2026-12-04):
  Per sample S = ((v - s) / v)^2 * size -- a QUADRATIC in distance, steeper
  than Kalshi's discount^k. v is the market's max-spread distance from the
  size-cutoff-adjusted midpoint; s is our order's distance from that same
  midpoint. Two-sided liquidity takes the MINIMUM of the two sides' scores
  (the weakest side caps you); a single-sided order still scores. Paid daily
  by score share, $1 minimum per market.

Both sides use poly_us_incentives.lip_score for the discount^k leg so the
house model stays the single implementation of that rule.

Recorded venue constants (source: polymarket.us pages read 2026-12-04;
variable by market -- read the per-market value when the API exposes it, else
these defaults apply):
  MAKER_REBATE_BPS_BY_CATEGORY: a share of the TAKER fee returned when our
    resting order fills -- crypto 20% (2000 bps), sports 15% (1500), most
    others 25% (2500), up to 50% (5000) for finance. A crypto maker fill nets
    ~0.8x the taker fee instead of 1.0x. Paid daily in pUSD, $1 minimum.
  HOLDING_REWARD_ANNUAL_PCT: Polymarket publishes BOTH 3.25% and 4.00% for the
    same program; the market's own figure governs (variable and capped).
    Sampled hourly at random, paid daily.
"""

from __future__ import annotations

import argparse
import datetime
import json
import sys
from pathlib import Path

from poly_us_incentives import lip_score

POLY_MIN_PAYOUT_USD = 1.0
MAKER_REBATE_BPS_BY_CATEGORY = {
    "crypto": 2000,   # 20% of the taker fee, venue pages 2026-12-04
    "sports": 1500,   # 15%
    "finance": 5000,  # up to 50%
    "default": 2500,  # most others 25%
}
HOLDING_REWARD_ANNUAL_PCT = (3.25, 4.00)  # both published; market's own figure governs


# ---------------------------------------------------------------- Kalshi ----
def kalshi_reference_price(bids, target_size):
    """Walk down from the best bid to the first level whose CUMULATIVE resting
    size reaches target_size / 5. bids: [(price, size)] best-first."""
    if not bids or target_size <= 0:
        return None
    need = target_size / 5.0
    cum = 0.0
    for price, size in bids:
        cum += size
        if cum >= need:
            return price
    return None


def _ticks(reference, price):
    """Whole cents worse than the reference price (0 = at or better)."""
    if price is None or reference is None:
        return None
    return max(0, int(round((reference - price) * 100)))


def kalshi_side(our_price, our_size, bids, target_size, discount):
    """(our_score, visible_score, reference_price) for one side, or (0, 0, None)."""
    ref = kalshi_reference_price(bids, target_size)
    if ref is None:
        return 0.0, 0.0, None
    ticks = _ticks(ref, our_price)
    if ticks is None or our_size <= 0:
        return 0.0, 0.0, ref
    visible = sum(lip_score(discount, _ticks(ref, p) or 0, s) or 0.0
                  for p, s in bids if s > 0)
    return lip_score(discount, ticks, our_size), visible, ref


# ------------------------------------------------------------- Polymarket ----
def poly_adjusted_midpoint(bids, asks, min_size):
    """Midpoint of the best qualifying bid and ask (size >= min_size cutoff)."""
    qbids = [(p, s) for p, s in bids if s >= min_size]
    qasks = [(p, s) for p, s in asks if s >= min_size]
    best_bid = max((p for p, _ in qbids), default=None)
    best_ask = min((p for p, _ in qasks), default=None)
    if best_bid is not None and best_ask is not None:
        return (best_bid + best_ask) / 2.0
    if best_bid is not None:
        return best_bid
    if best_ask is not None:
        return best_ask
    return None


def poly_side(our_price, our_size, bids, asks, max_spread_ticks, min_size):
    """Quadratic score ((v - s) / v)^2 * size for one side; (score, visible, mid).

    max_spread_ticks is in cents on the wire; converted to price units here.
    """
    mid = poly_adjusted_midpoint(bids, asks, min_size)
    if mid is None or max_spread_ticks <= 0:
        return 0.0, 0.0, None
    v = max_spread_ticks / 100.0
    visible = _poly_visible(bids, asks, v, mid, min_size)
    s = abs(our_price - mid) if our_price is not None else None
    if s is None or s >= v or our_size <= 0:
        return 0.0, visible, mid
    return ((v - s) / v) ** 2 * our_size, visible, mid


def _poly_visible(bids, asks, v, mid, min_size):
    """Visible book score: every qualifying resting level, same quadratic."""
    total = 0.0
    for side in (bids, asks):
        for p, s in side:
            if s < min_size:
                continue
            dist = abs(p - mid)
            if dist >= v:
                continue
            total += ((v - dist) / v) ** 2 * s
    return total


# ----------------------------------------------------------------- driver ----
def score_market(venue, program, book, quotes, unexcluded_share=1.0):
    """Score one market for our quoting plan.

    program: a normalized row from scripts/lip_programs.py.
    book: for venue "kalshi", {"yes": [[price, size], ...], "no": [...]} (each
          side's resting bid ladder in DOLLARS, best-first). For venue
          "polymarket", {"yes": {"bids": [...], "asks": [...]}, "no": {...}}
          with each outcome token's book in dollars.
    quotes: {"yes": (price, size) | None, "no": (price, size) | None}.
    Returns per-side scores, our share of the pool, and reward_per_day_usd.
    """
    if venue == "kalshi":
        return _score_kalshi(program, book, quotes, unexcluded_share)
    if venue == "polymarket":
        return _score_poly(program, book, quotes)
    raise ValueError("unknown venue: " + str(venue))


def _score_kalshi(program, book, quotes, unexcluded_share):
    target = float(program.get("target_size_fp") or 0.0)
    discount = (program.get("discount_factor_bps") or 5000) / 10000.0
    sides, our_scores, visible_scores = {}, [], []
    for side in ("yes", "no"):
        q = quotes.get(side)
        if q is None:
            continue
        ladder = [(float(p), float(s)) for p, s in book.get(side, [])]
        mine, vis, _ref = kalshi_side(float(q[0]), float(q[1]), ladder, target, discount)
        sides[side] = {"our_score": mine, "visible_score": vis}
        our_scores.append(mine)
        visible_scores.append(vis)
    ours = sum(our_scores)
    total = ours + sum(visible_scores)
    share = ours / total if total > 0 else 0.0
    return {"venue": "kalshi", "sides": sides, "share": share,
            "reward_per_day_usd": share * float(program.get("reward_per_day_usd") or 0.0)
            * unexcluded_share}


def _score_poly(program, book, quotes):
    v_ticks = float(program.get("max_spread_cents") or program.get("rewards_max_spread") or 0.0)
    min_size = float(program.get("target_size_fp") or program.get("rewards_min_size") or 0.0)
    sides, scored = {}, []
    for side in ("yes", "no"):
        q = quotes.get(side)
        if q is None:
            continue
        levels = book.get(side, {})
        bids = [(float(p), float(s)) for p, s in levels.get("bids", [])]
        asks = [(float(p), float(s)) for p, s in levels.get("asks", [])]
        mine, vis, _mid = poly_side(float(q[0]), float(q[1]), bids, asks, v_ticks, min_size)
        sides[side] = {"our_score": mine, "visible_score": vis}
        scored.append(mine)
    # Two-sided liquidity takes the MINIMUM of the two sides: the weakest caps us.
    ours = min(scored) if len(scored) == 2 else (scored[0] if scored else 0.0)
    visible = sum(s["visible_score"] for s in sides.values())
    total = ours + visible
    share = ours / total if total > 0 else 0.0
    reward = share * float(program.get("reward_per_day_usd") or 0.0)
    family = program.get("family") or ""
    rebate = next((bps for flag, bps in MAKER_REBATE_BPS_BY_CATEGORY.items()
                   if flag != "default" and flag in family),
                  MAKER_REBATE_BPS_BY_CATEGORY["default"])
    return {"venue": "polymarket", "sides": sides, "share": share,
            "reward_per_day_usd": reward,
            "paid": reward >= POLY_MIN_PAYOUT_USD,
            "maker_rebate_bps": rebate}


def rank_surface(rows, books_by_id, quotes, unexcluded_share=1.0):
    """Ranked per-market reward-per-day at our quoting size, best first."""
    out = []
    for row in rows:
        book = books_by_id.get(row["market_id"])
        if not book:
            continue
        result = score_market(row.get("venue", "kalshi"), row, book, quotes,
                              unexcluded_share)
        out.append({"market_id": row["market_id"], "venue": row.get("venue", "kalshi"),
                    "family": row.get("family", ""), **result})
    out.sort(key=lambda r: -r["reward_per_day_usd"])
    return out


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--surface", required=True,
                    help="reward-surface JSON from scripts/lip_programs.py")
    ap.add_argument("--books", required=True,
                    help="JSON {market_id: {bids:[[p,s]], asks:[[p,s]]}}")
    ap.add_argument("--yes", default=None, help="our YES quote 'price,size'")
    ap.add_argument("--no", default=None, help="our NO quote 'price,size'")
    ap.add_argument("--out", default=None, help="ranked JSON output path")
    args = ap.parse_args(argv)

    rows = json.loads(Path(args.surface).read_text())["rows"]
    books = json.loads(Path(args.books).read_text())
    quotes = {}
    for side, raw in (("yes", args.yes), ("no", args.no)):
        if raw:
            p, s = raw.split(",")
            quotes[side] = (float(p), float(s))
    ranked = rank_surface(rows, books, quotes)
    payload = {"generated_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
               "quotes": {k: list(v) for k, v in quotes.items()},
               "ranked": ranked}
    if args.out:
        Path(args.out).write_text(json.dumps(payload, indent=1))
    for r in ranked[:20]:
        print("%-42s %-11s %-10s share=%.4f $/day=%.2f"
              % (r["market_id"][:42], r["venue"], r["family"], r["share"],
                 r["reward_per_day_usd"]))
    if args.out:
        print("wrote", args.out)
    return 0


if __name__ == "__main__":
    sys.exit(main())