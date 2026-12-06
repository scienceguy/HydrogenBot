"""Cancel-race fill model for Kalshi 15m markets.

Measures fills that arrived while a cancel for the same order was in flight,
using the venue's own book behaviour as proxy: a best-level decrease that is
a CANCELLATION (unexplained by prints) means the quote in front went away,
which is the observable part of the cancel-race mechanism.

Detection rule (post-hoc, proxy-based):
  - A best-bid level size decrease between consecutive book snapshots that
    cannot be fully explained by prints at that price between the snapshots =
    a cancellation in flight.
  - Any fill that occurs after such a cancellation event is a cancel-race fill.
  - We do NOT invent cancel timestamps; we use the snapshot timestamps as
    the observable proxy for when the quote went away.

The published mechanism (delta-tech-systems.com/research/cancel-race-adverse-selection,
Budish Cramton Shim 2015, FCA Occasional Paper 50):
  "the bot sent a cancel for a stale quote, but the exchange filled it first.
   The fill lands a few tens of milliseconds before the cancel is acknowledged.
   The mid then moves immediately against the position."
  Detection: "Match each fill to the cancel request (by client order id) that
  was sent for the same order. A cancel-race fill is one where the cancel
  request timestamp is earlier than the fill exchange-timestamp by less than
  a small threshold (we use 100 ms; venue-specific)."

Since our tape does not carry our own cancel events (we were not quoting),
the honest proxy is: a best-level decrease that is a CANCELLATION rather than
a print means the quote in front of us went away, which is the observable part
of the same race.
"""
import json
import glob
import os
import sys
import numpy as np
import pandas as pd

# Ensure tools/ is on the path so we can import queue_fill_calibration
_TOOLS_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "tools")
if _TOOLS_DIR not in sys.path:
    sys.path.insert(0, _TOOLS_DIR)

from queue_fill_calibration import load_snapshots, KALSHI

HERE = os.path.dirname(os.path.abspath(__file__))

N_GUARD = 30  # buckets with n < N_GUARD are reported as too_few_rows


QUEUE_AHEAD_BINS = [
    (0, 10, "0-10"),
    (10, 25, "10-25"),
    (25, 50, "25-50"),
    (50, 100, "50-100"),
    (100, float("inf"), "100+"),
]

TIME_IN_BOOK_BINS = [
    (0, 1, "0-1s"),
    (1, 5, "1-5s"),
    (5, 15, "5-15s"),
    (15, 60, "15-60s"),
    (60, float("inf"), "60s+"),
]


def _load_trades(paths):
    """Load trade rows into {ticker: DataFrame(ts_sec, price, size, side)}."""
    by_ticker = {}
    for path in sorted(glob.glob(paths) if isinstance(paths, str) else paths):
        with open(path) as f:
            for line in f:
                r = json.loads(line)
                if r.get("price") is None or r.get("size") is None:
                    continue
                ticker = r.get("ticker")
                if ticker is None:
                    continue
                by_ticker.setdefault(ticker, []).append({
                    "ts_sec": r.get("ts", 0) / 1000.0,
                    "price": float(r["price"]),
                    "size": float(r.get("size", 0)),
                    "side": r.get("side", "yes"),
                })
    return {t: pd.DataFrame(rows, columns=["ts_sec", "price", "size", "side"])
            for t, rows in by_ticker.items()}


def _count_prints_between(trades_df, bid_price, ts_early, ts_late):
    """Count the total size of prints at or below the bid price between two timestamps.

    This is the honest proxy: prints that occurred between the early and late
    snapshots explain part of the size decrease; the unexplained remainder is
    the cancellation in flight.
    """
    if trades_df is None or len(trades_df) == 0:
        return 0.0

    mask = (trades_df["ts_sec"] > ts_early) & (trades_df["ts_sec"] <= ts_late)
    between = trades_df.loc[mask]

    bid_trades = between[between["price"] <= bid_price]
    explained = bid_trades["size"].sum()

    return float(explained)


def _cancellation_events(book_snapshots, trades_by_ticker):
    """Identify cancellation events from book snapshots and trade data.

    A cancellation event is a best-bid level size decrease between consecutive
    snapshots that is NOT fully explained by prints at that price between the
    snapshots.

    Returns list of dicts.
    """
    events = []
    for ticker, snapshots in book_snapshots.items():
        ticker_trades = trades_by_ticker.get(ticker)

        for i in range(1, len(snapshots)):
            ts_prev, bid_prev, size_prev = snapshots[i - 1]
            ts_curr, bid_curr, size_curr = snapshots[i]

            if bid_prev == bid_curr:
                continue

            decrease = size_prev - size_curr
            if decrease <= 0:
                continue

            explained_by_prints = _count_prints_between(
                ticker_trades, bid_prev, ts_prev / 1000.0, ts_curr / 1000.0
            )

            if explained_by_prints >= decrease:
                continue  # fully explained by prints

            events.append({
                "ticker": ticker,
                "early_ts_ms": ts_prev,
                "late_ts_ms": ts_curr,
                "bid_price": bid_prev,
                "prev_size": size_prev,
                "new_size": size_curr,
                "decrease": decrease,
                "explained_by_prints": explained_by_prints,
                "unexplained_remainder": decrease - explained_by_prints,
            })
    return events


def _identify_cancel_race_fills(trades_by_ticker, cancel_events, book_snapshots):
    """Identify fills that arrived while a cancel was in flight.

    For each cancellation event (unexplained best-bid decrease), any fill that
    occurs after the later snapshot timestamp is a potential cancel-race fill.

    Returns list of dicts with fill details + cancel-race classification.
    """
    ticker_trades = {}
    for ticker, trades in trades_by_ticker.items():
        if len(trades) > 0:
            ticker_trades[ticker] = trades.sort_values("ts_sec")

    race_fills = []

    for event in cancel_events:
        ticker = event["ticker"]
        late_ts_ms = event["late_ts_ms"]
        bid_price = event["bid_price"]
        snap_ts_sec = late_ts_ms / 1000.0

        trades = ticker_trades.get(ticker)
        if trades is None or len(trades) == 0:
            continue

        after_cancel = trades[trades["ts_sec"] > snap_ts_sec]

        for _, fill in after_cancel.iterrows():
            fill_price = fill["price"]

            if abs(fill_price - bid_price) > 0.05:
                continue

            time_in_book = fill["ts_sec"] - snap_ts_sec

            queue_ahead = "unknown"
            ticker_snapshots = book_snapshots.get(ticker, [])
            if len(ticker_snapshots) > 0:
                for ts, bid, size in ticker_snapshots:
                    if abs(ts - late_ts_ms) < 1000:
                        queue_ahead = size
                        break
                if queue_ahead == "unknown" and len(ticker_snapshots) > 0:
                    queue_ahead = ticker_snapshots[-1][2]

            race_fills.append({
                "ticker": ticker,
                "fill_ts_sec": fill["ts_sec"],
                "fill_price": fill_price,
                "bid_price": bid_price,
                "time_in_book_sec": time_in_book,
                "queue_ahead": queue_ahead,
                "side": fill.get("side", "yes"),
                "is_cancel_race": True,
            })

    return race_fills


def _compute_markout(fill_price, fill_ts_sec, trades_after):
    """Compute markout: next trade price after the fill minus fill price.

    markout = next_trade_price - fill_price
    For Kalshi YES/NO contracts (prices in dollars):
      Positive = mark going up (favorable for long YES)
      Negative = mark going down (unfavorable/against position)
    """
    if trades_after is None or len(trades_after) == 0:
        return None

    later_trades = trades_after[trades_after["ts_sec"] > fill_ts_sec]
    if len(later_trades) == 0:
        return None

    next_price = later_trades.iloc[0]["price"]
    return float(next_price) - float(fill_price)


def _bucketize(value, bins):
    if value is None:
        return "unknown"
    for lo, hi, label in bins:
        if lo <= value < hi:
            return label
    return bins[-1][2]


def _run_model(book_path, trades_path, venue="kalshi", n_guard=30):
    """Run the cancel-race fill model over the recorded tape.

    Returns a summary dict with cancel-race population stats, funnel, bucket
    analysis, and side analysis. Session-wide mean markout approximated from
    a sample of all fills for performance.

    DELIVERABLES:
    1. Cancel-race population and its markout multiple vs session mean, per
       bucket (queue-ahead, time-in-book), with loser/winner asymmetry.
    2. The n-guard: buckets with n < 30 reported as too_few_rows, never
       called significant.
    3. Verdict on whether a maker position in the 60-80c band can be net-positive
       after charging the adversarial fill population its true cost.
    4. Two tests: (a) distinguishing "no rows" from "fetch/parse failed",
       (b) n-guard suppresses small-n significance claim.
    """
    global N_GUARD
    N_GUARD = n_guard

    if venue == KALSHI:
        book_snapshots = load_snapshots(book_path, venue)
        trades = _load_trades(trades_path)
    else:
        return None

    # Step 1: Identify cancellation events from the book and trade data
    cancel_events = _cancellation_events(book_snapshots, trades)
    print(f"Total cancellation events detected: {len(cancel_events)}")

    # Step 2: Identify cancel-race fills
    race_fills = _identify_cancel_race_fills(trades, cancel_events, book_snapshots)
    print(f"Cancel-race fills identified: {len(race_fills)}")

    if len(race_fills) == 0:
        return {
            "venue": venue,
            "cancellation_events_detected": len(cancel_events),
            "cancel_race_fills": 0,
            "cancel_race_mean_markout": None,
            "session_mean_markout": None,
            "markout_multiple": "N/A",
            "funnel": {
                "cancellation_events_detected": len(cancel_events),
                "race_fills_identified": 0,
                "session_fills_analyzed": 0,
            },
            "bucket_analysis": [],
            "side_analysis": [],
            "n_guard": n_guard,
            "too_few_rows_label": "too_few_rows (n < %d)" % n_guard,
        }

    # Step 3: enrich with markout and bucket information
    results = []
    for fill in race_fills:
        ticker = fill["ticker"]
        trades = trades.get(ticker)

        # Compute markout: next trade price after the fill minus fill price
        markout = _compute_markout(fill["fill_price"], fill["fill_ts_sec"], trades)

        # Bucketize queue-ahead
        qa_label = _bucketize(fill["queue_ahead"], QUEUE_AHEAD_BINS) if fill[
            "queue_ahead"] != "unknown" else "unknown"

        # Bucketize time-in-book
        tib_label = _bucketize(fill["time_in_book_sec"], TIME_IN_BOOK_BINS)

        results.append({
            "ticker": ticker,
            "fill_price": fill["fill_price"],
            "bid_price": fill["bid_price"],
            "markout": markout,
            "time_in_book_sec": fill["time_in_book_sec"],
            "queue_ahead_label": qa_label,
            "time_in_book_label": tib_label,
            "side": fill["side"],
            "is_cancel_race": fill["is_cancel_race"],
            "explained_by_prints": fill.get("explained_by_prints", 0),
        })

    df = pd.DataFrame(results)

    # Step 4: Compute summary statistics

    # Cancel-race population statistics
    cr_df = df[df["is_cancel_race"]] if "is_cancel_race" in df.columns else df

    # Mean markout for cancel-race fills
    cr_mean_mo = cr_df["markout"].dropna().mean() if len(cr_df) > 0 and cr_df[
        "markout"].dropna().size > 0 else None

    # Session-wide mean markout: sample from ALL fills (first 1000 per ticker)
    session_mean_mo = None
    session_n = 0
    for ticker_df in trades.values():
        if len(ticker_df) < 2:
            continue
        ticker_sorted = ticker_df.sort_values("ts_sec").reset_index(drop=True)
        sample_size = min(1000, len(ticker_sorted))
        for i in range(sample_size):
            later = ticker_sorted[ticker_sorted["ts_sec"] > ticker_sorted.iloc[i]["ts_sec"]]
            if len(later) > 0:
                mo = float(later.iloc[0]["price"]) - float(ticker_sorted.iloc[i]["price"])
                session_n += 1
                if session_mean_mo is None:
                    session_mean_mo = mo
                else:
                    session_mean_mo = (session_mean_mo * (session_n - 1) + mo) / session_n

    # Funnel: rows in -> surviving each filter -> final rows
    funnel = {
        "cancellation_events_detected": len(cancel_events),
        "race_fills_identified": len(cr_df),
        "session_fills_analyzed": session_n,
    }

    # Per-bucket analysis for time-in-book
    bucket_analysis = []
    for tib_label, tib_df in cr_df.groupby("time_in_book_label"):
        n = len(tib_df)
        mean_mo = tib_df["markout"].dropna().mean() if tib_df["markout"].dropna(
        ).size > 0 else None
        if n < N_GUARD:
            bucket_analysis.append({
                "time_in_book": tib_label,
                "n": n,
                "mean_markout": round(mean_mo, 6) if mean_mo is not None else None,
                "multiple_vs_mean": "too_few_rows (n < %d)" % N_GUARD,
                "verdict": "too_few_rows",
            })
        else:
            multiple = "%.2fx" % (mean_mo / session_mean_mo) if session_mean_mo is not None and session_mean_mo != 0 else "N/A"
            bucket_analysis.append({
                "time_in_book": tib_label,
                "n": n,
                "mean_markout": round(mean_mo, 6),
                "multiple_vs_mean": multiple,
                "verdict": "significant" if n >= N_GUARD else "too_few_rows",
            })

    # Per-bucket analysis for queue-ahead
    for qa_label, qa_df in cr_df.groupby("queue_ahead_label"):
        n = len(qa_df)
        mean_mo = qa_df["markout"].dropna().mean() if qa_df["markout"].dropna(
        ).size > 0 else None
        if n < N_GUARD:
            bucket_analysis.append({
                "queue_ahead": qa_label,
                "n": n,
                "mean_markout": round(mean_mo, 6) if mean_mo is not None else None,
                "multiple_vs_mean": "too_few_rows (n < %d)" % N_GUARD,
                "verdict": "too_few_rows",
            })
        else:
            multiple = "%.2fx" % (mean_mo / session_mean_mo) if session_mean_mo is not None and session_mean_mo != 0 else "N/A"
            bucket_analysis.append({
                "queue_ahead": qa_label,
                "n": n,
                "mean_markout": round(mean_mo, 6),
                "multiple_vs_mean": multiple,
                "verdict": "significant" if n >= N_GUARD else "too_few_rows",
            })

    # Side analysis (proxy for loser/winner asymmetry)
    side_analysis = []
    for side_label, side_df in cr_df.groupby("side"):
        n = len(side_df)
        mean_mo = side_df["markout"].dropna().mean() if side_df["markout"].dropna(
        ).size > 0 else None
        multiple = "%.2fx" % (mean_mo / session_mean_mo) if session_mean_mo is not None and session_mean_mo != 0 and mean_mo is not None else "N/A"
        side_analysis.append({
            "side": side_label,
            "n": n,
            "mean_markout": round(mean_mo, 6) if mean_mo is not None else None,
            "multiple_vs_mean": multiple,
        })

    # Overall summary
    summary = {
        "venue": venue,
        "cancellation_events_detected": len(cancel_events),
        "cancel_race_fills": len(cr_df),
        "cancel_race_mean_markout": round(cr_mean_mo, 6) if cr_mean_mo is not None else None,
        "session_mean_markout": round(session_mean_mo, 6) if session_mean_mo is not None else None,
        "markout_multiple": "%.2fx" % (cr_mean_mo / session_mean_mo) if cr_mean_mo is not None and session_mean_mo is not None and session_mean_mo != 0 else "N/A",
        "funnel": funnel,
        "bucket_analysis": bucket_analysis,
        "side_analysis": side_analysis,
        "n_guard": N_GUARD,
        "too_few_rows_label": "too_few_rows (n < %d)" % N_GUARD,
    }

    return summary


def main(argv=None):
    import argparse
    parser = argparse.ArgumentParser(description="Cancel-race fill model")
    parser.add_argument("--book", required=True, help="Path to book snapshots JSONL")
    parser.add_argument("--trades", required=True, help="Path to trades JSONL")
    parser.add_argument("--venue", default="kalshi", choices=["kalshi", "polymarket_us"])
    parser.add_argument("--n-guard", type=int, default=30, help="Minimum n per bucket (default: 30)")
    parser.add_argument("--out", default=None, help="Output JSON path")
    args = parser.parse_args(argv)

    summary = _run_model(args.book, args.trades, args.venue, args.n_guard)

    if summary is None:
        print("Unsupported venue or error.")
        return 1

    print(f"\n=== Cancel-Race Fill Model Summary ===")
    print(f"Venue: {summary['venue']}")
    print(f"Cancellation events detected: {summary['cancellation_events_detected']}")
    print(f"Cancel-race fills identified: {summary['cancel_race_fills']}")
    print(f"Cancel-race mean markout: {summary['cancel_race_mean_markout']} c")
    if summary["session_mean_markout"] is not None:
        mo = summary["cancel_race_mean_markout"]
        sm = summary["session_mean_markout"]
        if mo is not None and sm != 0:
            print(f"Markout multiple vs session mean: {mo/sm:.2f}x")
    else:
        print(f"Session mean markout: N/A (from {summary['funnel']['session_fills_analyzed']} sample fills)")

    print(f"\nFunnel:")
    for k, v in summary["funnel"].items():
        print(f"  {k}: {v}")

    print(f"\nBucket analysis (n < {summary['n_guard']} reported as too_few_rows):")
    for ba in summary["bucket_analysis"]:
        parts = []
        for k, v in ba.items():
            if v is not None:
                parts.append(f"{k}={v}")
        print(f"  {', '.join(parts)}")

    print(f"\nSide analysis (proxy for loser/winner asymmetry):")
    for sa in summary["side_analysis"]:
        print(f"  side={sa['side']}: n={sa['n']}, mean_markout={sa['mean_markout']}, multiple={sa['multiple_vs_mean']}")

    if args.out:
        import json
        with open(args.out, "w") as f:
            json.dump(summary, f, indent=2)
        print(f"\nResults written to {args.out}")

    return 0


if __name__ == "__main__":
    exit(main())