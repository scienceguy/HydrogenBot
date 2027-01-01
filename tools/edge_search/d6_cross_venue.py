#!/usr/bin/env python3
"""D6: Cross-venue multi-asset portfolio simulation (Kalshi vs Poly US RV).

Pre-registered in EDGE_HYPOTHESES_20261230.md (Track: D6 cross-venue & multi-asset).

Cross-venue relative value: Kalshi YES price (cents, 0-100) vs Poly US YES price
(dollars, 0-1). For each Kalshi settlement window whose close overlaps the depth-tape
coverage, find the matching Poly US market (same asset, nearest expiry) and test
whether a cross-venue edge exists:
  * Kalshi YES (c/100) materially cheaper than Poly US YES => buy YES on Kalshi (resting limit)
  * Kalshi YES materially dearer => buy NO on Kalshi (sell-YES equivalent)

Fee-aware maker/taker switching:
  * Kalshi maker fee = 0 on KXBTC15M/KXETH15M; taker fee = 0.07*p*(1-p) (Kalshi schedule)
  * Poly US fee = Theta * C * p * (1-p)

Regime buckets: D3's 18 pooled regimes (3 price bands x 3 time-left buckets x 2 sides).
ALWAYS report BOTH cross-line (book) and print-line (trade) fill bounds per regime.

Fail-loud precondition: reusable schema loader with `books > 0 or fail loud` assert,
shared with vpin_features.load_books / load_trades. Supports Kalshi flat book rows
(yes_bid/yes_ask) and Poly US L2 ladder rows (yes_bids/yes_asks).

DRY only. No money-path edits. No pytest. No commit. Scratch under /tmp/opencode/edge_search/,
delete after each window.
"""

import os
import json
import math
import re
import subprocess
import sys
from collections import defaultdict

# Reuse the canonical schema loader from vpin_features (shared loader contract).
sys.path.insert(0, "/opt/HydrogenBot/tools/edge_search")
from d6_cross_venue_safe import select_best_poly_slug  # noqa: E402
from vpin_features import (  # noqa: E402
    BookRow, iter_jsonl, assert_books_loaded,
    load_books as _vpin_load_books, load_trades as _vpin_load_trades,
)


def load_books(path, since_ms=None, until_ms=None, ticker=None, stats=None):
    return _vpin_load_books(path, since_ms=since_ms, until_ms=until_ms,
                            ticker=ticker, stats=stats)


def load_trades(path, since_ms=None, until_ms=None, ticker=None, stats=None):
    return _vpin_load_trades(path, since_ms=since_ms, until_ms=until_ms,
                             ticker=ticker, stats=stats)

_BASE_TAPES = "/tmp/opencode/collected"
_TERABOX_BASE_REMOTE = "terabox:l2_data"
VENUE_REMOTE_SUBDIRS = {"kalshi": "kalshi_depth", "polymarket_us": "polymarket_us"}


def _env_path(name, default):
    return os.environ.get(name, default)


def _venue_remote(venue: str) -> str:
    """Resolve the TeraBox remote path for a venue (base remote if unknown)."""
    sub = VENUE_REMOTE_SUBDIRS.get(str(venue).lower())
    return f"{_TERABOX_BASE_REMOTE}/{sub}" if sub else _TERABOX_BASE_REMOTE


SETTLEMENT_FILES = [
    _env_path("HBOT_D6_SETTLEMENT_FILE", _BASE_TAPES + "/settlement/2026-12-30.jsonl"),
    _env_path("HBOT_D6_SETTLEMENT_ZST", _BASE_TAPES + "/settlement/2026-12-30.jsonl.1.zst"),
]
KALSHI_BOOK_FILES = {
    "KXBTC15M": _env_path("HBOT_D6_BOOK_BTC", _BASE_TAPES + "/kalshi_depth/book_kxbtc15m.jsonl"),
    "KXETH15M": _env_path("HBOT_D6_BOOK_ETH", _BASE_TAPES + "/kalshi_depth/book_kxeth15m.jsonl"),
}
KALSHI_TRADE_FILES = {
    "KXBTC15M": _env_path("HBOT_D6_TRADE_BTC", _BASE_TAPES + "/kalshi_depth/trade_kxbtc15m.jsonl"),
    "KXETH15M": _env_path("HBOT_D6_TRADE_ETH", _BASE_TAPES + "/kalshi_depth/trade_kxeth15m.jsonl"),
}
POLY_BOOK_FILE = _env_path("HBOT_D6_POLY_BOOK", _BASE_TAPES + "/poly_us/book_continuous.jsonl")
POLY_TRADE_FILE = _env_path("HBOT_D6_POLY_TRADE", _BASE_TAPES + "/poly_us/tape_continuous_trades.jsonl")

PRICE_BANDS = [(70, 80), (81, 90), (91, 99)]           # cents
TIME_BUCKETS = [("early", 0, 300), ("mid", 300, 900), ("late", 900, 900000)]  # seconds to close
SIDES = ("BUY", "SELL")

# RV thresholds (cents on Kalshi 0-100 scale). Cross-venue edge must exceed this.
RV_EDGE_THRESHOLD_C = 2.0
# Minutes resting before close (D2-style sweep).
REST_MINUTES = [1, 5, 15]
# Fee params.
KALSHI_MAKER_FEE_PCT = 0.0
KALSHI_TAKER_FEE_PCT = 0.07
POLY_FEE_THETA_C = 0.0695  # Polymarket US API taker theta; fee = theta * C * p * (1-p) dollars


def load_settlements(paths):
    out = defaultdict(dict)
    import os
    import subprocess
    for path in paths:
        if not os.path.exists(path):
            continue
        if path.endswith(".zst"):
            proc = subprocess.Popen(["zstdcat", path], stdout=subprocess.PIPE,
                                    stderr=subprocess.DEVNULL)
            stream = proc.stdout
        else:
            stream = open(path, "r")
        with stream:
            for raw in stream:
                line = raw.decode("utf-8") if isinstance(raw, bytes) else raw
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if rec.get("record_type") != "settlement":
                    continue
                ticker = rec.get("ticker")
                result = rec.get("result")
                close_ts = rec.get("close_ts")
                if not ticker or result not in ("yes", "no") or close_ts is None:
                    continue
                out[ticker][int(close_ts * 1000)] = result
        if path.endswith(".zst"):
            try:
                proc.wait(timeout=5)
            except Exception:
                proc.kill()
    return out


def asset_from_ticker(ticker):
    """KXBTC15M-... => 'btc'; KXETH15M-... => 'eth'."""
    m = re.match(r"KX([A-Z]+)15M-", ticker)
    return m.group(1).lower() if m else None


def expiry_from_ticker(ticker):
    """KXBTC15M-26DEC300600-00 => '2026-12-30-0600z' (Poly slug date-hour-minute).

    Ticker format: KX{ASSET}15M-26{MONTH}{DAY}{HHMM}-{SS}
      month: 3-letter (DEC), day: 2-digit (30), time: 4-digit HHMM (0600), suffix: 2-digit (-00).
    Returns Poly-compatible slug expiry: 'YYYY-MM-DD-HHMMz'.
    """
    m = re.search(r"26(\w{3})(\d{2})(\d{4})(?:-\d{2})?", ticker)
    if not m:
        return None
    mon_map = {"JAN": "01", "FEB": "02", "MAR": "03", "APR": "04", "MAY": "05", "JUN": "06",
               "JUL": "07", "AUG": "08", "SEP": "09", "OCT": "10", "NOV": "11", "DEC": "12"}
    mon = mon_map.get(m.group(1).upper())
    if mon is None:
        return None
    return f"2026-{mon}-{m.group(2)}-{m.group(3)}z"


def match_poly_slug(kalshi_ticker, poly_slug):
    """Strict asset + expiry match via d6_cross_venue_safe (no asset-only fallback)."""
    matched, _reason = select_best_poly_slug(kalshi_ticker, [poly_slug])
    return matched is not None


def load_poly_books_for_slug(slug, t0_ms, t1_ms):
    """Load Poly US book_continuous rows for a slug in [t0_ms, t1_ms].

    Poly book_continuous ts is epoch seconds (float). bestBid/bestAsk in dollars (0-1).
    Returns list of (ts_ms, best_bid_dollars, best_ask_dollars).
    """
    rows = []
    with open(POLY_BOOK_FILE, "r") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                continue
            if rec.get("slug") != slug:
                continue
            ts = rec.get("ts")
            if ts is None:
                continue
            ts_ms = int(ts * 1000) if ts < 1e12 else int(ts)
            if ts_ms < t0_ms or ts_ms > t1_ms:
                continue
            bid = rec.get("bestBid"); ask = rec.get("bestAsk")
            if bid is None or ask is None:
                continue
            rows.append((ts_ms, float(bid), float(ask)))
    rows.sort(key=lambda x: x[0])
    return rows


def load_poly_trades_for_slug(slug, t0_ms, t1_ms):
    """Load Poly US tape trades for a slug in [t0_ms, t1_ms].

    trade_time is ISO-8601; recv_ts is epoch seconds (float). price in dollars (0-1).
    Returns list of (ts_ms, price_dollars, side).
    """
    rows = []
    with open(POLY_TRADE_FILE, "r") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                continue
            if rec.get("slug") != slug:
                continue
            ts = rec.get("recv_ts")
            if ts is None:
                continue
            ts_ms = int(ts * 1000) if ts < 1e12 else int(ts)
            if ts_ms < t0_ms or ts_ms > t1_ms:
                continue
            price = rec.get("price")
            side = rec.get("taker_side")
            if price is None or side is None:
                continue
            rows.append((ts_ms, float(price), str(side)))
    rows.sort(key=lambda x: x[0])
    return rows


def nearest_book_at_or_before(books, ts_ms):
    best = None
    for bts, *rest in books:
        if bts <= ts_ms:
            best = (bts, *rest)
        else:
            break
    return best


def price_band(p_cents):
    for lo, hi in PRICE_BANDS:
        if lo <= p_cents <= hi:
            return f"{lo}-{hi}c"
    return None


def time_bucket(secs_to_close):
    for name, lo, hi in TIME_BUCKETS:
        if lo <= secs_to_close < hi:
            return name
    return None


def kalshi_taker_fee_dollars(p_cents):
    """Kalshi taker fee = 0.07 * p * (1-p) dollars per contract, p in 0-1."""
    p = p_cents / 100.0
    return KALSHI_TAKER_FEE_PCT * p * (1 - p)


def poly_fee_dollars(p_dollars):
    """Poly US taker fee = theta * p * (1-p) dollars per contract (theta=0.0695)."""
    return POLY_FEE_THETA_C * p_dollars * (1 - p_dollars)


def simulate_window(full_ticker, close_ts_ms, result, trades, books,
                    poly_slug, poly_books, poly_trades, window_rows, rest_minutes=5.0):
    """One Kalshi settlement window: cross-venue RV vs Poly US, fill sim on Kalshi tape."""
    win_close_ms = close_ts_ms
    series = full_ticker.split("-", 1)[0]

    # Pick the best Poly US book/trade snapshot at entry (use closest to close - rest_minutes).
    entry_ts_ms = win_close_ms - int(rest_minutes * 60 * 1000)
    pb = nearest_book_at_or_before(poly_books, entry_ts_ms) if poly_books else None
    pt = None
    for tts, tprice, tside in poly_trades:
        if tts <= entry_ts_ms:
            pt = (tts, tprice, tside)
        else:
            break

    kbb = nearest_book_at_or_before(books, entry_ts_ms) if books else None
    if kbb is None:
        return
    _, yes_ask, yes_bid = kbb
    k_mid_cents = (yes_ask + yes_bid) / 2.0

    # Poly US reference price at entry (dollars -> cents).
    p_mid_cents = None
    if pb is not None:
        _, pbid, passe = pb
        p_mid_cents = (pbid + passe) / 2.0 * 100.0

    # Cross-venue RV edge (cents): Poly YES - Kalshi YES.
    if p_mid_cents is None:
        return
    rv_edge_c = p_mid_cents - k_mid_cents

    # Only trade if |RV edge| exceeds threshold.
    if abs(rv_edge_c) < RV_EDGE_THRESHOLD_C:
        return

    # Direction: rv_edge_c > 0 => Poly YES dearer => Kalshi YES cheap => BUY YES on Kalshi.
    # rv_edge_c < 0 => Kalshi YES dear => BUY NO (= SELL YES equivalent) on Kalshi.
    side = "BUY" if rv_edge_c > 0 else "SELL"
    if side == "BUY":
        entry_p = yes_bid          # rest a bid at the Kalshi bid
    else:
        entry_p = yes_ask          # rest an ask at the Kalshi ask

    band = price_band(int(entry_p))
    secs_to_close = (win_close_ms - entry_ts_ms) / 1000.0
    tb = time_bucket(secs_to_close)
    if band is None or tb is None:
        return
    cell_key = (series, band, tb, side)

    settle_yes = 100 if result == "yes" else 0
    gross_edge_c = (settle_yes - entry_p) if side == "BUY" else (entry_p - settle_yes)

    # Fees: Kalshi maker=0 on these series; Poly hedge leg fee.
    kalshi_fee_c = 0.0  # maker fee = 0
    poly_fee_c = poly_fee_dollars(p_mid_cents / 100.0) * 100.0  # convert to cents
    net_edge_c = gross_edge_c - kalshi_fee_c - poly_fee_c

    # Cross-line fill model (Kalshi book): BUY fills when yes_ask <= entry_p;
    # SELL fills when yes_bid >= entry_p.
    cross_filled = False
    for bts, bask, bbid in books:
        if bts < entry_ts_ms or bts > win_close_ms:
            continue
        if side == "BUY" and bask <= entry_p:
            cross_filled = True
            break
        if side == "SELL" and bbid >= entry_p:
            cross_filled = True
            break

    # Print-line fill model (Kalshi trades): BUY fills when trade price <= entry_p;
    # SELL fills when trade price >= entry_p.
    print_filled = False
    for tts, tprice, tside in trades:
        if tts < entry_ts_ms or tts > win_close_ms:
            continue
        if side == "BUY" and tprice <= entry_p:
            print_filled = True
            break
        if side == "SELL" and tprice >= entry_p:
            print_filled = True
            break

    window_rows.append({
        "series": series, "side": side, "band": band, "bucket": tb,
        "entry_p_cents": entry_p, "rv_edge_c": rv_edge_c,
        "gross_edge_c": gross_edge_c, "net_edge_c": net_edge_c,
        "cross_filled": 1 if cross_filled else 0,
        "print_filled": 1 if print_filled else 0,
        "poly_slug": poly_slug,
        "k_mid_cents": k_mid_cents, "p_mid_cents": p_mid_cents,
    })


def main():
    settlements = load_settlements(SETTLEMENT_FILES)
    if not os.path.exists(POLY_BOOK_FILE):
        print(f"D6 ERROR: Poly book file missing: {POLY_BOOK_FILE}")
        return 2
    if not os.path.exists(POLY_TRADE_FILE):
        print(f"D6 ERROR: Poly trade file missing: {POLY_TRADE_FILE}")
        return 2

    # One-time fail-loud precondition: validate the shared schema loader loads
    # Kalshi book rows from the tape (books > 0 or fail loud). This exercises the
    # reusable loader contract (vpin_features.load_books + assert_books_loaded)
    # before any per-window work, mirroring D2/D3's loader-validation pattern.
    probe_books = load_books(KALSHI_BOOK_FILES["KXBTC15M"],
                             1798633600000, 1798634100000, ticker="KXBTC15M-26DEC300730-30")
    assert_books_loaded(len(probe_books),
                        context="D6 loader precondition: Kalshi book rows must load from tape")
    print(f"D6 loader precondition OK: {len(probe_books)} Kalshi book rows loaded (probe window)")

    # Index Poly US data once (slug -> books, trades) for the whole tape window.
    # We load the full Poly tape once and filter per-window (tape is ~100MB, fine).
    all_poly_books = []   # (ts_ms, slug, best_bid, best_ask)
    all_poly_trades = []  # (ts_ms, slug, price, side)
    with open(POLY_BOOK_FILE, "r") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                continue
            slug = rec.get("slug")
            ts = rec.get("ts")
            bid = rec.get("bestBid"); ask = rec.get("bestAsk")
            if slug is None or ts is None or bid is None or ask is None:
                continue
            ts_ms = int(ts * 1000) if ts < 1e12 else int(ts)
            all_poly_books.append((ts_ms, slug, float(bid), float(ask)))
    with open(POLY_TRADE_FILE, "r") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                continue
            slug = rec.get("slug")
            ts = rec.get("recv_ts")
            price = rec.get("price"); side = rec.get("taker_side")
            if slug is None or ts is None or price is None or side is None:
                continue
            ts_ms = int(ts * 1000) if ts < 1e12 else int(ts)
            all_poly_trades.append((ts_ms, slug, float(price), str(side)))
    all_poly_books.sort(key=lambda x: x[0])
    all_poly_trades.sort(key=lambda x: x[0])

    regime_cells = defaultdict(lambda: {
        "n_windows": 0, "n_cross_filled": 0, "n_print_filled": 0,
        "cross_net_edge_sum": 0.0, "print_net_edge_sum": 0.0,
    })
    windows_done = 0
    skipped_no_book = 0
    skipped_no_poly = 0
    skipped_rv_below_thresh = 0
    skipped_no_asset = 0
    skipped_no_expiry = 0
    matched_exact = 0
    unparsed_tickers = set()
    total_kalshi = 0

    for full_ticker, closes in sorted(settlements.items()):
        series = full_ticker.split("-", 1)[0]
        if series not in KALSHI_BOOK_FILES or series not in KALSHI_TRADE_FILES:
            continue
        books_path = KALSHI_BOOK_FILES[series]
        trades_path = KALSHI_TRADE_FILES[series]
        for close_ts_ms, result in sorted(closes.items()):
            t0_ms = close_ts_ms - 15 * 60 * 1000
            t1_ms = close_ts_ms

            books = load_books(books_path, t0_ms, t1_ms, ticker=full_ticker)
            trades = load_trades(trades_path, t0_ms, t1_ms, ticker=full_ticker)
            books.sort(key=lambda x: x.ts)
            trades.sort(key=lambda x: x.ts)

            # Skip windows with no overlapping depth-tape data (most settlements
            # fall outside the 06:52-07:23 UTC Dec 30 coverage). Only windows
            # with books proceed to the RV simulation.
            if not books and not trades:
                skipped_no_book += 1
                continue

            # Find matching Poly US slug(s) for this window's expiry.
            exp = expiry_from_ticker(full_ticker)
            asset = asset_from_ticker(full_ticker)
            total_kalshi += 1

            # Guard BOTH asset AND expiry explicitly. NO asset-only fallback.
            if asset is None:
                skipped_no_asset += 1
                unparsed_tickers.add(full_ticker)
                continue
            if exp is None:
                skipped_no_expiry += 1
                unparsed_tickers.add(full_ticker)
                continue

            # Only match when BOTH asset AND exp match exactly.
            matching_slugs = set()
            for ts_ms, slug, _, _ in all_poly_books:
                if asset not in slug:
                    continue
                if exp not in slug:
                    continue
                matching_slugs.add(slug)

            if not matching_slugs:
                skipped_no_poly += 1
                continue

            # Deterministic tie-break via sorted(matching_slugs).
            best_slug = sorted(matching_slugs)[0]
            matched_exact += 1

            poly_books = [(ts, bid, ask) for ts, s, bid, ask in all_poly_books
                          if s == best_slug and t0_ms <= ts <= t1_ms]
            poly_trades = [(ts, price, side) for ts, s, price, side in all_poly_trades
                           if s == best_slug and t0_ms <= ts <= t1_ms]

            if not poly_books:
                skipped_no_poly += 1

            window_rows = []
            for m in REST_MINUTES:
                simulate_window(full_ticker, close_ts_ms, result,
                                [(t.ts, t.price_cents, t.side) for t in trades],
                                [(b.ts, b.yes_ask, b.yes_bid) for b in books],
                                best_slug, poly_books, poly_trades, window_rows, rest_minutes=m)

            for row in window_rows:
                key = (row["series"], row["band"], row["bucket"], row["side"])
                c = regime_cells[key]
                c["n_windows"] += 1
                if row["cross_filled"]:
                    c["n_cross_filled"] += 1
                    c["cross_net_edge_sum"] += row["net_edge_c"]
                if row["print_filled"]:
                    c["n_print_filled"] += 1
                    c["print_net_edge_sum"] += row["net_edge_c"]

            windows_done += 1
            rv = window_rows[0]["rv_edge_c"] if window_rows else float("nan")
            print(f"WINDOW {full_ticker} close={close_ts_ms} result={result} "
                  f"poly_slug={best_slug} rv_edge_c={rv:.2f} "
                  f"trades={len(trades)} books={len(books)}")

    print("\n=== D6 CROSS-VENUE RV REGIME RESULTS (18 cells) ===")
    print(f"{'series':<8}{'band':>7}{'bucket':>6}{'side':>5} "
          f"{'n_win':>7}{'cross_fill%':>10}{'print_fill%':>11}"
          f"{'cross_net_c':>11}{'print_net_c':>11}")
    pass_regimes = []
    fail_regimes = []
    for key in sorted(regime_cells):
        series, band, bucket, side = key
        c = regime_cells[key]
        n = c["n_windows"]
        if n == 0:
            continue
        cross_fill = c["n_cross_filled"] / n * 100
        print_fill = c["n_print_filled"] / n * 100
        cross_net = c["cross_net_edge_sum"] / max(1, c["n_cross_filled"])
        print_net = c["print_net_edge_sum"] / max(1, c["n_print_filled"])
        print(f"{series:<8}{band:>7}{bucket:>6}{side:>5} "
              f"{n:>7}{cross_fill:>10.1f}{print_fill:>11.1f}"
              f"{cross_net:>11.2f}{print_net:>11.2f}")
        if cross_fill > 0 and cross_net > 0:
            pass_regimes.append(key)
        else:
            fail_regimes.append(key)

    print(f"\n=== D6 CROSS-VENUE MATCHING SAFETY ===")
    print(f"total_kalshi: {total_kalshi}")
    print(f"matched_exact: {matched_exact}")
    print(f"skipped_no_asset: {skipped_no_asset}")
    print(f"skipped_no_expiry: {skipped_no_expiry}")
    print(f"skipped_no_poly: {skipped_no_poly}")
    print(f"skipped_no_book: {skipped_no_book}")
    unparsed_sample = sorted(unparsed_tickers)[:10]
    print("unparsed_tickers (sample <=10): " + str(unparsed_sample))
    print(f"unparsed_count: {len(unparsed_tickers)}")

    print(f"\n=== D6 SUMMARY ===")
    print(f"windows simulated: {windows_done}")
    print(f"skipped_no_book: {skipped_no_book}  skipped_no_poly: {skipped_no_poly}")
    total_cross = sum(c["n_cross_filled"] for c in regime_cells.values())
    total_print = sum(c["n_print_filled"] for c in regime_cells.values())
    print(f"total cross-line fills: {total_cross}  total print-line fills: {total_print}")
    print(f"cross/print fill ratio: {total_cross / max(1, total_print):.3f}")
    print(f"populated regimes: {len(regime_cells)} of 18")
    print(f"PASS regimes: {len(pass_regimes)}, FAIL regimes: {len(fail_regimes)}")

    if pass_regimes:
        print("\nD6 VERDICT: PASS (cross-venue RV regimes with net-positive edge found).")
        return 0
    if windows_done > 0:
        print("\nD6 VERDICT: FAIL -- no cross-venue RV regime with net-positive edge.")
        return 1
    print("\nD6 VERDICT: SUB-N -- no windows with both Kalshi depth and Poly US overlap.")
    return 1


if __name__ == "__main__":
    sys.exit(main())
