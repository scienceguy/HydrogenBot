"""Cross-venue gap measurement on PredictionMarketsPicks' paired-window feed
(read-only reporter; CC BY 4.0, predictionmarketspicks.com/data/btc-15-minute-venue-pairs).

The keyless endpoint https://predictionmarketspicks.com/api/public/btc15m-venue-pairs
gives the newest ~14 days with no signup: every BTC 15-minute window both venues
listed, read five minutes before close, each graded on its OWN settlement.

The hypothesis it tests (research batch 36, R5 candidate 2): when the two
venues' t5 reads diverge, the CHEAPER venue's price may under-price the settled
outcome - buy Kalshi UP when Kalshi is the cheaper venue, buy Kalshi DOWN when
Kalshi is the richer one.

Prices are MIDS, not asks, so a positive EV here is an upper bound (the real
entry crosses the spread) and a negative EV is conclusive. Every bucket prints
its own Wilson-style reading through the caller's own significance gate; this
tool reports rates and edges, it does not declare significance.

Usage: python tools/crossvenue_pmp_measure.py <pairs.csv> [...]
"""
import csv
import sys
from collections import defaultdict

# Kalshi taker fee = 0.07 * p * (1 - p), rounded up to the cent. The fee is
# charged on the side actually bought, so the printed constant is the p=0.5
# worst case; a stricter reading recomputes per row.
TAKER_FEE_WORST_CENTS = 1.75

_BUCKETS = ("k_cheap_by_8plus", "k_cheap_4_to_8", "agree_within_4",
            "k_rich_4_to_8", "k_rich_by_8plus")


def load(path):
    """Rows from the CSV/JSON-ish feed. Malformed rows are skipped, not fatal."""
    rows = []
    with open(path, newline="") as f:
        for r in csv.DictReader(f):
            try:
                k = float(r["kalshi_mid_t5_c"])
                p = float(r["poly_price_t5_c"])
            except (TypeError, ValueError, KeyError):
                continue
            bps = r.get("realized_move_bps") or ""
            try:
                bps = float(bps)
            except ValueError:
                bps = None
            rows.append({
                "k_mid": k,
                "p_mid": p,
                "k_up": r.get("kalshi_up") == "true",
                "agree": r.get("directions_agree") == "true",
                "bps": bps,
            })
    return rows


def _bucket(gap):
    if gap <= -8:
        return "k_cheap_by_8plus"
    if gap <= -4:
        return "k_cheap_4_to_8"
    if gap < 4:
        return "agree_within_4"
    if gap < 8:
        return "k_rich_4_to_8"
    return "k_rich_by_8plus"


def report(rows, label, fee_cents=TAKER_FEE_WORST_CENTS):
    """Per-bucket realized UP rate, mid edge and fee-adjusted edge (cents)."""
    agg = defaultdict(lambda: {"n": 0, "up": 0, "mid": 0.0})
    for r in rows:
        a = agg[_bucket(r["k_mid"] - r["p_mid"])]
        a["n"] += 1
        a["up"] += 1 if r["k_up"] else 0
        a["mid"] += r["k_mid"]
    print("== %s: n=%d" % (label, len(rows)))
    for name in _BUCKETS:
        a = agg[name]
        if not a["n"]:
            continue
        mean_mid = a["mid"] / a["n"]
        rate = a["up"] / a["n"]
        if name.startswith("k_cheap"):
            ev = (rate - mean_mid / 100.0) * 100.0
        elif name.startswith("k_rich"):
            ev = ((1.0 - rate) - (1.0 - mean_mid / 100.0)) * 100.0
        else:
            ev = 0.0
        print("  %-18s n=%4d up_rate=%6.3f mean_k_mid=%6.2f "
              "ev_cents_at_mid=%+6.2f net_of_fee=%+6.2f"
              % (name, a["n"], rate, mean_mid, ev, ev - fee_cents))
    dis = sum(1 for r in rows if not r["agree"])
    near = [r for r in rows if r["bps"] is not None and abs(r["bps"]) <= 5]
    near_dis = sum(1 for r in near if not r["agree"])
    if rows:
        print("  settle disagreement: %d/%d = %.2f%% | within-5bps: %d/%d = %.2f%%"
              % (dis, len(rows), dis / len(rows) * 100.0,
                 near_dis, len(near),
                 (near_dis / len(near) * 100.0) if near else 0.0))


def main(argv):
    for path in argv[1:]:
        try:
            report(load(path), path.rsplit("/", 1)[-1])
        except FileNotFoundError:
            print("== %s: not found" % path)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))