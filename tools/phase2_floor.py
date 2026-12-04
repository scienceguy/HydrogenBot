"""Phase-2 honest-fill floor tracker (read-only reporter).

The goal's first condition: >=300 fills AND >=100 resolved expiries per
venue/timeframe bucket, from resting-order fills in the LIVE dry traders
(forward capture only - never replayed). This module counts that floor from
the unit DBs; it never writes, never places orders, and never consults any
replay/backfill source.

Row definitions (evidence: local_db.py + trader.py + poly_us_trader.py):

  Kalshi FILL            orders row with status in ('settled','executed',
                         'filled') - the repo's own trade-count convention
                         (trader.py:4886). _record_filled_order inserts with
                         status='executed' (trader.py:1356,4230,4280); the row
                         reads 'executed' until settlement flips it.
  Kalshi RESOLVED EXPIRY orders row with status='settled' and outcome_won IS
                         NOT NULL - set by update_order_settlement
                         (local_db.py:669) once the venue result is known.
  Poly FILL              poly_fills row with action='buy' - written by
                         record_fill (local_db.py:2775) from the fill path
                         (_resolve_order, poly_us_trader.py:1475). Exits
                         (action='sell') are not entry fills and are excluded.
  Poly RESOLVED EXPIRY   poly_settlements row - record_settlement
                         (poly_us_trader.py:1972), carrying payout/pnl/outcome
                         for the settled slug.

Bucket keys: Kalshi = series ticker (fees.series_from_ticker, e.g. KXBTC15M,
KXETH15M, KXXRP15M); Poly US = POLYUS-<ASSET><MINUTES>M parsed from the
cpc-<asset>-updown-<n>m slug family (covers the 5m/15m up/down markets).

P&L: the rows are already fee-inclusive (_settle_pnl books sell_revenue -
buy_cost, buy_cost embedding the taker entry fee; a maker entry pays 0 on
KXBTC15M/KXETH15M, so breakeven there is exactly the entry price). Reported
per contract, with a fee-aware cross-check: (payout - entry)/100 -
fees_dollars/contracts.

Forward-only discipline: a bucket's capture start is the earliest LIVE row
the dry unit wrote for it (first signal ts, else first fill ts). A fill whose
ts precedes its bucket's capture start is NOT forward-captured (replayed or
backfilled); it is counted under non_forward and cannot meet the floor.
"""
import re
import sqlite3
import sys
from collections import defaultdict

FILL_FLOOR = 300
RESOLVED_FLOOR = 100


def wilson_halfwidth_pp(n: int, p: float = 0.8, z: float = 1.959964) -> float:
    """Wilson 95% half-width in PERCENTAGE POINTS for a proportion at n draws.

    The floor's resolution statement (research batch 38): a bucket at n fills
    can only resolve a win-rate effect of at least this size - the minimum
    detectable effect, stated per bucket rather than left implicit. With n=300
    at p=0.8 the resolvable effect is about +/-4.6pp; an edge smaller than
    that is untested by this floor, not refuted (SSRN 7594361's median minimum
    detectable annualised Sharpe of 3.49 is the same discipline).
    """
    if n <= 0:
        return float("nan")
    denom = 1.0 + z * z / n
    centre = p + z * z / (2.0 * n)
    margin = z * ((p * (1.0 - p) / n + z * z / (4.0 * n * n)) ** 0.5)
    return 100.0 * (margin / denom)
KALSHI_FILL_STATUSES = ("settled", "executed", "filled")  # trader.py:4886
DEFAULT_KALSHI_DB = "/var/lib/hydrogenbot/kalshi_local_dry.db"
DEFAULT_POLY_DB = "/var/lib/hydrogenbot/poly_us_local_dry.db"

_POLY_SLUG_RE = re.compile(r"cpc-(\w+)-updown-(\d+)m")


def bucket_kalshi(ticker: str) -> str:
    """Bucket key for a Kalshi ticker: the series (fees.series_from_ticker)."""
    return (ticker or "").split("-", 1)[0].upper()


def bucket_poly(slug: str) -> str:
    """Bucket key for a Poly US slug: POLYUS-<ASSET><MINUTES>M (e.g. 5m/15m)."""
    m = _POLY_SLUG_RE.search(slug or "")
    if m:
        return "POLYUS-%s%sM" % (m.group(1).upper(), m.group(2))
    return "POLYUS-OTHER"


def _ro(path: str) -> sqlite3.Connection:
    return sqlite3.connect("file:%s?mode=ro" % path, uri=True)


def _open_ro(path: str):
    """Open read-only, or return (None, reason). A missing or root-only unit
    DB must print a message, not a traceback (ponytail-review finding 2).
    mode=ro connects lazily, so the open is proven with a trivial query
    rather than assumed from a successful connect."""
    conn = None
    try:
        conn = _ro(path)
        conn.execute("SELECT 1").fetchone()
        return conn, None
    except (sqlite3.Error, OSError) as e:
        if conn is not None:
            try:
                conn.close()
            except sqlite3.Error:
                pass
        return None, "%s: %s" % (type(e).__name__, e)


def _has_table(conn: sqlite3.Connection, name: str) -> bool:
    return conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)
    ).fetchone() is not None


def _new_bucket() -> dict:
    return {"fills": 0, "resolved": 0, "contracts": 0.0,
            "resolved_contracts": 0.0, "resolved_net": 0.0,
            "recomputed_net": 0.0, "recomputed_n": 0,
            "capture_start": None, "non_forward": 0, "unanchored": False}


def _stamp_fill(b: dict, ts: str) -> None:
    """Record a forward fill's ts; count it non-forward if it predates capture.

    A fill can never DEFINE a bucket's capture start (ponytail-review finding
    1): a backfilled or replayed orders table would otherwise stamp its own
    start and report clean. A fill arriving with no signals anchor is counted
    non_forward and flags the bucket unanchored, so replay cannot manufacture
    the floor's evidence.
    """
    if b["capture_start"] is None:
        b["unanchored"] = True
        b["non_forward"] += 1
    elif ts and ts < b["capture_start"]:
        b["non_forward"] += 1


def _read_kalshi(path: str, buckets: dict, conn=None) -> None:
    if conn is None:
        conn, err = _open_ro(path)
        if conn is None:
            print("kalshi db unreadable (skipped): %s" % err)
            return
    try:
        if _has_table(conn, "signals"):
            for ts, ticker in conn.execute("SELECT ts, ticker FROM signals"):
                if ts and ticker:
                    b = buckets[bucket_kalshi(ticker)]
                    if b["capture_start"] is None or ts < b["capture_start"]:
                        b["capture_start"] = ts
        if not _has_table(conn, "orders"):
            return
        cols = ("ticker, side, contracts, price_cents, fill_price_cents, "
                "outcome_won, pnl_dollars, fees_dollars, ts, status")
        qs = ",".join("?" * len(KALSHI_FILL_STATUSES))
        for (ticker, side, contracts, entry, fill, won, pnl, fees, ts,
             status) in conn.execute(
                "SELECT %s FROM orders WHERE status IN (%s)" % (cols, qs),
                KALSHI_FILL_STATUSES):
            b = buckets[bucket_kalshi(ticker)]
            b["fills"] += 1
            b["contracts"] += float(contracts or 0)
            _stamp_fill(b, ts)
            if status == "settled" and won is not None:
                b["resolved"] += 1
                b["resolved_contracts"] += float(contracts or 0)
                b["resolved_net"] += float(pnl or 0)
                if fill is not None and contracts:
                    # price_cents is the entry; a settled row's fill_price_cents
                    # is the exit price for our side (update_order_settlement
                    # overwrites it with the settlement/exit price).
                    b["recomputed_net"] += (
                        (int(fill) - int(entry)) / 100.0
                        - float(fees or 0) / float(contracts))
                    b["recomputed_n"] += 1
    finally:
        conn.close()


def _read_poly(path: str, buckets: dict, conn=None) -> None:
    if conn is None:
        conn, err = _open_ro(path)
        if conn is None:
            print("poly db unreadable (skipped): %s" % err)
            return
    try:
        if _has_table(conn, "signals"):
            for ts, ticker in conn.execute("SELECT ts, ticker FROM signals"):
                if ts and ticker:
                    b = buckets[bucket_poly(ticker)]
                    if b["capture_start"] is None or ts < b["capture_start"]:
                        b["capture_start"] = ts
        if _has_table(conn, "poly_fills"):
            for ts, slug, qty in conn.execute(
                    "SELECT ts, slug, qty FROM poly_fills WHERE action='buy'"):
                b = buckets[bucket_poly(slug)]
                b["fills"] += 1
                b["contracts"] += float(qty or 0)
                _stamp_fill(b, ts)
        if _has_table(conn, "poly_settlements"):
            for ts, slug, qty, pnl in conn.execute(
                    "SELECT ts, slug, qty, pnl FROM poly_settlements"):
                b = buckets[bucket_poly(slug)]
                b["resolved"] += 1
                b["resolved_contracts"] += float(qty or 0)
                b["resolved_net"] += float(pnl or 0)
    finally:
        conn.close()


def read_buckets(kalshi_db: str, poly_db: str) -> dict:
    """Bucket key -> counters from the two LIVE unit DBs (read-only)."""
    buckets = defaultdict(_new_bucket)
    if kalshi_db:
        conn, err = _open_ro(kalshi_db)
        if conn is None:
            print("kalshi db unreadable (skipped): %s" % err)
        else:
            _read_kalshi(kalshi_db, buckets, conn)
    if poly_db:
        conn, err = _open_ro(poly_db)
        if conn is None:
            print("poly db unreadable (skipped): %s" % err)
        else:
            _read_poly(poly_db, buckets, conn)
    return dict(buckets)


def net_per_contract_cents(b: dict) -> float:
    """Fee-inclusive settled P&L per contract, in cents."""
    if b["resolved_contracts"] <= 0:
        return 0.0
    return 100.0 * b["resolved_net"] / b["resolved_contracts"]


def recomputed_per_contract_cents(b: dict) -> float:
    """Cross-check: (payout - entry)/100 - fees/contract per contract, cents."""
    if b["recomputed_n"] <= 0:
        return 0.0
    return 100.0 * b["recomputed_net"] / b["recomputed_n"]


def format_report(buckets: dict, kalshi_db: str, poly_db: str) -> str:
    lines = ["Phase-2 honest-fill floor (forward capture only)",
             "floor: >=%d fills AND >=%d resolved expiries per bucket"
             % (FILL_FLOOR, RESOLVED_FLOOR),
             "kalshi db: %s | poly db: %s" % (kalshi_db, poly_db)]
    if not buckets:
        lines.append("no buckets observed: no signals in either unit db")
        return "\n".join(lines)
    lines.append("%-14s %9s %9s %9s %9s %10s %s" % (
        "BUCKET", "FILLS", "RESOLVED", "NET_c/ct", "REPLAY?",
        "MDE_pp", "CAPTURE_START"))
    for key in sorted(buckets):
        b = buckets[key]
        if b["unanchored"]:
            replay = "unanchored"
        elif b["non_forward"]:
            replay = "non_forward=%d" % b["non_forward"]
        else:
            replay = "clean"

        lines.append("%-14s %4d/%-4d %4d/%-4d %9.4f %9s %10s %s" % (
            key, b["fills"], FILL_FLOOR, b["resolved"], RESOLVED_FLOOR,
            net_per_contract_cents(b), replay,
            "%.1f" % wilson_halfwidth_pp(b["resolved"]),
            b["capture_start"] or "-"))
    if not any(k.startswith("POLYUS") for k in buckets):
        lines.append("poly us: no buckets observed (no poly_fills/"
                     "poly_settlements rows yet)")
    lines.append("resolution: MDE_pp is the win-rate effect (Wilson 95pp, p=0.8) "
                 "each bucket's resolved count can resolve; at the %d-resolved floor it is "
                 "+/-%.1fpp - a smaller edge is untested by this floor, not refuted"
                 % (RESOLVED_FLOOR, wilson_halfwidth_pp(RESOLVED_FLOOR)))
    return "\n".join(lines)


def main(argv) -> int:
    args = [a for a in argv[1:] if not a.startswith("-")]
    kalshi_db = args[0] if len(args) > 0 else DEFAULT_KALSHI_DB
    poly_db = args[1] if len(args) > 1 else DEFAULT_POLY_DB
    print(format_report(read_buckets(kalshi_db, poly_db), kalshi_db, poly_db))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))