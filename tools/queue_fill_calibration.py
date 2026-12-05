"""Calibrate the queue-advance assumption against the venue's own tape.

The honest fill model (tools/honest_fill_simulator.py) advances a resting
order's queue only on prints, and treats an unexplained level-size decrease
either as "behind us" (phi=0, conservative) or "ahead of us" (phi=1, optimistic).
That bracket was an assumption. The recorded L1/L2 tape makes it measurable:

  a best-bid level size decrease between two snapshots is either
    (a) explained by prints at that price - a REAL FILL at the venue, or
    (b) unexplained - a CANCELLATION.

So the share of decrease explained by prints is a lower bound on how much of
the queue is consumed by genuine fills, and 1 - that share is the only room in
which phi can matter. If the explained share is high, phi=0 is nearly exact and
the bracket collapses; if it is low, the bracket is wide and must be reported.

Print side is attributed by PRICE EQUALITY with the prevailing book (a print at
the bid consumed the bid, a print at the ask consumed the ask). This avoids
relying on any venue's taker-side field naming, and works identically for
Kalshi (cents) and Polymarket US (0-1 dollars).

Usage:
  .venv/bin/python tools/queue_fill_calibration.py \
      --book /tmp/opencode/collected/kalshi_depth/book_kxbtc15m.jsonl \
      --trades /tmp/opencode/collected/kalshi_depth/trade_kxbtc15m.jsonl \
      --venue kalshi
"""
import argparse
import json
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

# price is expressed in cents for kalshi and dollars for poly; keep the
# comparison in the file's own units and only compare for equality.
KALSHI = "kalshi"
POLY = "polymarket_us"


def _iter_rows(path):
    if path.endswith(".zst"):
        import subprocess
        proc = subprocess.Popen(["zstd", "-dc", path], stdout=subprocess.PIPE)
        for line in proc.stdout:
            yield line
        proc.wait()
        return
    with open(path, "rb") as f:
        for line in f:
            yield line


def load_snapshots(path, venue):
    """{key: [(ts, bid_price, bid_size)]} in file order (already time-ordered)."""
    out = {}
    for raw in _iter_rows(path):
        try:
            r = json.loads(raw)
        except ValueError:
            continue
        if venue == KALSHI:
            key, ts = r.get("ticker"), r.get("ts")
            bid, size = r.get("yes_bid"), r.get("yes_bid_size")
        else:
            key, ts = r.get("slug"), r.get("ts")
            bid, size = r.get("bestBid"), None
            ladder = r.get("ladder") or {}
            for p, s in ladder.get("yes_bids") or []:
                if bid is not None and float(p) == float(bid):
                    size = s
                    break
        if key is None or ts is None or bid is None or size is None:
            continue
        out.setdefault(key, []).append((float(ts), float(bid), float(size)))
    return out


def load_trades(path, venue):
    """{key: [(ts, price, size)]}."""
    out = {}
    for raw in _iter_rows(path):
        try:
            r = json.loads(raw)
        except ValueError:
            continue
        if venue == KALSHI:
            key, ts = r.get("ticker"), r.get("ts")
            price, size = r.get("price"), r.get("size")
        else:
            key = r.get("slug")
            ts = r.get("recv_ts")
            price, size = r.get("price"), r.get("qty")
        if key is None or ts is None or price is None or size is None:
            continue
        out.setdefault(key, []).append((float(ts), float(price), float(size)))
    return out


def _trades_between(trades, lo, hi, price):
    return sum(s for ts, p, s in trades if lo < ts <= hi and p == price)


def calibrate(snaps, trades):
    """Measure the fill/cancellation split of every best-bid decrease.

    Returns totals plus the share of decrease explained by prints. An interval
    whose best-bid PRICE changed is skipped: a print at the old price cannot be
    attributed to the new level.
    """
    tot_decrease = 0.0
    tot_explained = 0.0
    intervals = 0
    skipped_price_move = 0
    print_exceeds = 0
    refills = 0
    per_key = {}
    keys_no_trades = []
    decrease_no_trades = 0.0
    for key, rows in snaps.items():
        tr = trades.get(key, [])
        if not tr:
            # A book segment whose trades rotated away cannot be calibrated.
            # Dropping it silently would make the share look like it covers
            # the whole tape (measured 2026-12-05: keys=1 while the book file
            # held two windows). Report what was excluded and how much.
            keys_no_trades.append(key)
            for (t0, p0, s0), (t1, p1, s1) in zip(rows, rows[1:]):
                if p1 == p0 and s1 < s0:
                    decrease_no_trades += s0 - s1
            continue
        kd = ke = 0.0
        ki = 0
        for (t0, p0, s0), (t1, p1, s1) in zip(rows, rows[1:]):
            if p1 != p0:
                skipped_price_move += 1
                continue
            d = s0 - s1
            if d <= 0:
                if d < 0:
                    refills += 1
                continue
            printed = _trades_between(tr, t0, t1, p0)
            explained = min(d, printed)
            if printed > d:
                print_exceeds += 1
            kd += d
            ke += explained
            ki += 1
        if ki:
            per_key[key] = {"intervals": ki, "decrease": round(kd, 4),
                            "explained": round(ke, 4)}
            tot_decrease += kd
            tot_explained += ke
            intervals += ki
    share = (tot_explained / tot_decrease) if tot_decrease else None
    return {
        "intervals": intervals,
        "keys": len(per_key),
        "decrease_total": round(tot_decrease, 4),
        "explained_by_prints": round(tot_explained, 4),
        "fill_explained_share": round(share, 4) if share is not None else None,
        "cancellation_share": (round(1.0 - share, 4)
                               if share is not None else None),
        "phi_room": (round(1.0 - share, 4) if share is not None else None),
        "keys_seen": len(snaps),
        "keys_with_trades": len(per_key),
        "keys_without_trades": len(keys_no_trades),
        "decrease_uncalibrated": round(decrease_no_trades, 4),
        "print_exceeds_decrease": print_exceeds,
        "refill_intervals": refills,
        "skipped_price_move": skipped_price_move,
        "per_key": per_key,
    }


def verdict(summary):
    """Plain-language reading of the measured share."""
    share = summary.get("fill_explained_share")
    if share is None:
        return "no measurable intervals"
    if summary.get("keys_without_trades"):
        return ("partial coverage: %d of %d keys have no trade rows "
                "(%.0f contracts of decrease uncalibrated); share covers the "
                "rest only" % (summary["keys_without_trades"],
                               summary["keys_seen"],
                               summary["decrease_uncalibrated"]))
    if share >= 0.95:
        return ("fills dominate (%.1f%% of decrease is printed volume): "
                "phi=0 is nearly exact, the [0,1] bracket is %.1f%% wide"
                % (share * 100, (1 - share) * 100))
    if share >= 0.80:
        return ("mostly fills (%.1f%%): the phi bracket is real but bounded "
                "at %.1f%% of queue decrease" % (share * 100, (1 - share) * 100))
    return ("cancellations dominate (%.1f%% explained): the phi bracket "
            "materially moves fill rates and must be reported as a range"
            % (share * 100))


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--book", required=True)
    p.add_argument("--trades", required=True)
    p.add_argument("--venue", default=KALSHI, choices=[KALSHI, POLY])
    p.add_argument("--json", default=None)
    a = p.parse_args(argv)
    snaps = load_snapshots(a.book, a.venue)
    trades = load_trades(a.trades, a.venue)
    summary = calibrate(snaps, trades)
    summary["venue"] = a.venue
    summary["book"] = a.book
    summary["trades_file"] = a.trades
    summary["verdict"] = verdict(summary)
    print(json.dumps(summary, indent=2, sort_keys=True))
    if a.json:
        with open(a.json, "w") as f:
            json.dump(summary, f, indent=2, sort_keys=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
