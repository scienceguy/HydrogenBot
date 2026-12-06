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

The venue-side join (the floor's only non-DB source): the settlement recorder
(scripts/settlement_recorder.py) writes one settlement row per resolved
market to /tmp/opencode/collected/settlement/YYYY-MM-DD.jsonl[.N][.zst]
(DEFAULT_TAPE_GLOB). Those rows are the venue's own resolutions for the same
series/buckets, and they prove what a hold-to-expiry position WOULD settle
against - so the floor can now answer "how many markets in this bucket even
resolved in the captured window" (TAPE_MKT) with per-file provenance. It is
NOT a settled position and never counts toward the >=100 RESOLVED floor: the
floor's resolved count is still a LIVE settled orders row. Before this join
the tape was simply never opened, so a bucket with venue resolutions still
reported RESOLVED 0 for two unrelated reasons and the zero looked like one
number. Pass --tape [GLOB] to read it (default off: reading the tape costs a
full decompress pass, ~23s for the current 9.3M lines).
"""
import glob
import json
import re
import sqlite3
import subprocess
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
DEFAULT_TAPE_GLOB = "/tmp/opencode/collected/settlement/*.jsonl*"
# The series the settlement recorder captures (settlement_recorder.SERIES_COINS):
# a bucket outside this list has no venue-resolution evidence to join, so its
# TAPE_MKT is 0 by the recorder's scope, not by a broken join.
TAPE_SERIES = ("KXBTC15M", "KXETH15M")
# Tape file name: UTC day, recorder roll suffix, optional .zst.
_TAPE_NAME_RE = re.compile(r"(\d{4}-\d{2}-\d{2})\.jsonl(\.\d+)?(\.zst)?$")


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


def _tape_files(pattern):
    """The settlement tape's day segments matching `pattern`, sorted.

    Only the recorder's own file names match: the settlement directory also
    holds non-tape logs (alpha2-*.log, recorder*.log), which must never be
    counted as evidence.
    """
    out = []
    for path in sorted(glob.glob(pattern)):
        if _TAPE_NAME_RE.search(path.rsplit("/", 1)[-1]):
            out.append(path)
    return out


def _tape_date(path):
    """The UTC day a tape segment holds, from its file name ('' if unknown)."""
    m = re.search(r"(\d{4}-\d{2}-\d{2})\.jsonl", path.rsplit("/", 1)[-1])
    return m.group(1) if m else ""


def _iter_tape_lines(path):
    """Yield a tape segment's lines; .zst streams through the zstd CLI.

    The active day file is appended to while the floor reads it, so a torn
    last line is expected and reported as unparsed, never fatal.
    """
    if path.endswith(".zst"):
        z = subprocess.Popen(["zstd", "-dc", path], stdout=subprocess.PIPE,
                             stderr=subprocess.DEVNULL)
        try:
            for line in z.stdout:
                yield line
        finally:
            z.stdout.close()
            z.wait()
    else:
        with open(path, "rb") as f:
            for line in f:
                yield line


def read_settlement_tape(pattern=DEFAULT_TAPE_GLOB):
    """(markets, provenance) from the settlement recorder's tape.

    markets: {bucket: {"markets": n, "yes": n, "no": n}} - one count per
    DISTINCT resolved ticker, joined to its bucket by bucket_kalshi(ticker),
    i.e. the same series key the unit-DB side uses. A ticker counts once even
    when the recorder appends its settlement row again after a restart (235
    rows held 222 tickers on 2026-12-05): a market resolves once.
    Only record_type == "settlement" rows with result in ('yes','no') count -
    a quote or trade row is not a resolution.
    provenance: [{"path","date","rows","distinct","unparsed","duplicate"}] per
    file, so every row the floor counts is traceable to its file and UTC day.
    """
    patterns = [pattern] if isinstance(pattern, str) else list(pattern)
    markets = {}
    provenance = []
    counted = set()
    for path in [p for pat in patterns for p in _tape_files(pat)]:
        stats = {"path": path, "date": _tape_date(path), "rows": 0,
                 "distinct": 0, "unparsed": 0, "duplicate": 0}
        seen = set()
        for line in _iter_tape_lines(path):
            # cheap prefilter: settlement rows are ~235 of 9.3M tape lines
            if b"settlement" not in line:
                continue
            try:
                row = json.loads(line)
            except Exception:
                stats["unparsed"] += 1
                continue
            if not isinstance(row, dict):
                continue
            if row.get("record_type") != "settlement":
                continue
            ticker = row.get("ticker")
            result = row.get("result")
            if not ticker or result not in ("yes", "no"):
                continue
            stats["rows"] += 1
            seen.add(ticker)
            if ticker in counted:
                stats["duplicate"] += 1
                continue
            counted.add(ticker)
            bucket = markets.setdefault(
                bucket_kalshi(ticker), {"markets": 0, "yes": 0, "no": 0})
            bucket["markets"] += 1
            bucket[result] += 1
        stats["distinct"] = len(seen)
        if stats["rows"]:
            provenance.append(stats)
    return markets, provenance


def _new_bucket() -> dict:
    return {"fills": 0, "resolved": 0, "contracts": 0.0,
            "resolved_contracts": 0.0, "resolved_net": 0.0,
            "recomputed_net": 0.0, "recomputed_n": 0,
            "capture_start": None, "non_forward": 0, "unanchored": False,
            # venue-side resolutions from the settlement recorder's tape
            # (read_settlement_tape), joined by series: NOT settled positions
            "tape_markets": 0, "tape_yes": 0, "tape_no": 0}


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


def read_buckets(kalshi_db: str, poly_db: str, tape_markets=None) -> dict:
    """Bucket key -> counters from the two LIVE unit DBs (read-only).

    tape_markets: the {bucket: {"markets","yes","no"}} mapping from
    read_settlement_tape, or None (the default) for the DB-only report. The
    mapping is passed in rather than read here so a caller controls the cost
    of reading the tape and a test can join it without the recorder's files.
    A bucket that exists only in the tape is still reported: the point of the
    join is that a bucket's venue-resolution evidence is visible even before
    the LIVE trader writes a single order row.
    """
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
    for key, m in (tape_markets or {}).items():
        b = buckets[key]
        b["tape_markets"] += m.get("markets", 0)
        b["tape_yes"] += m.get("yes", 0)
        b["tape_no"] += m.get("no", 0)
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


def _tape_gap_note(buckets: dict) -> str:
    """Why a bucket shows 0 TAPE_MKT: no captured segment at all, or none that
    resolved in the window. Both are answers, neither is a silent zero."""
    missing = [k for k in sorted(buckets) if not buckets[k]["tape_markets"]]
    if not missing:
        return ""
    out_of_scope = [k for k in missing if k not in TAPE_SERIES]
    in_scope = [k for k in missing if k in TAPE_SERIES]
    parts = []
    if out_of_scope:
        parts.append("no recorder segment exists for %s (the settlement "
                     "recorder captures %s only)"
                     % (", ".join(out_of_scope), ", ".join(TAPE_SERIES)))
    if in_scope:
        parts.append("captured, but no market resolved in the window: %s"
                     % ", ".join(in_scope))
    return "tape gap: " + "; ".join(parts)


def format_report(buckets: dict, kalshi_db: str, poly_db: str,
                  provenance=None, tape_patterns=None) -> str:
    lines = ["Phase-2 honest-fill floor (forward capture only)",
             "floor: >=%d fills AND >=%d resolved expiries per bucket"
             % (FILL_FLOOR, RESOLVED_FLOOR),
             "kalshi db: %s | poly db: %s" % (kalshi_db, poly_db)]
    if tape_patterns:
        lines.append("tape: %s" % ", ".join(tape_patterns))
    else:
        lines.append("tape: not read (pass --tape [GLOB] to join the "
                     "settlement recorder's venue resolutions)")
    if not buckets:
        lines.append("no buckets observed: no signals in either unit db")
        return "\n".join(lines)
    lines.append("%-14s %9s %9s %9s %9s %9s %10s %s" % (
        "BUCKET", "FILLS", "RESOLVED", "TAPE_MKT", "NET_c/ct", "REPLAY?",
        "MDE_pp", "CAPTURE_START"))
    for key in sorted(buckets):
        b = buckets[key]
        if b["unanchored"]:
            replay = "unanchored"
        elif b["non_forward"]:
            replay = "non_forward=%d" % b["non_forward"]
        else:
            replay = "clean"

        lines.append("%-14s %4d/%-4d %4d/%-4d %9d %9.4f %9s %10s %s" % (
            key, b["fills"], FILL_FLOOR, b["resolved"], RESOLVED_FLOOR,
            b["tape_markets"], net_per_contract_cents(b), replay,
            "%.1f" % wilson_halfwidth_pp(b["resolved"]),
            b["capture_start"] or "-"))
    if not any(k.startswith("POLYUS") for k in buckets):
        lines.append("poly us: no buckets observed (no poly_fills/"
                     "poly_settlements rows yet)")
    lines.append("resolution: MDE_pp is the win-rate effect (Wilson 95pp, p=0.8) "
                 "each bucket's resolved count can resolve; at the %d-resolved floor it is "
                 "+/-%.1fpp - a smaller edge is untested by this floor, not refuted"
                 % (RESOLVED_FLOOR, wilson_halfwidth_pp(RESOLVED_FLOOR)))
    gap = _tape_gap_note(buckets)
    if gap:
        lines.append(gap)
    if provenance:
        total_rows = sum(p["rows"] for p in provenance)
        total_distinct = sum(b["tape_markets"] for b in buckets.values())
        dates = sorted({p["date"] for p in provenance if p["date"]})
        lines.append("tape evidence: %d segment(s) %s, %d settlement rows, %d "
                     "distinct tickers (per segment: date rows distinct)"
                     % (len(provenance), "/".join(dates) or "no date",
                        total_rows, total_distinct))
        for p in provenance:
            lines.append("  %s date=%s rows=%d distinct=%d duplicate=%d "
                         "unparsed=%d" % (p["path"], p["date"], p["rows"],
                                          p["distinct"], p["duplicate"],
                                          p["unparsed"]))
        lines.append("tape_mkt: distinct venue-resolved markets joined by "
                     "series (TAPE_SERIES = the recorder's captured series); "
                     "it is NOT a settled position and never counts toward the "
                     ">=100 RESOLVED floor, which needs settled orders rows")
    return "\n".join(lines)


def main(argv) -> int:
    rest = list(argv[1:])
    patterns = []
    while "--tape" in rest:
        i = rest.index("--tape")
        rest.pop(i)
        if i < len(rest) and not rest[i].startswith("-"):
            patterns.append(rest.pop(i))
        else:
            patterns.append(DEFAULT_TAPE_GLOB)
    args = [a for a in rest if not a.startswith("-")]
    kalshi_db = args[0] if len(args) > 0 else DEFAULT_KALSHI_DB
    poly_db = args[1] if len(args) > 1 else DEFAULT_POLY_DB
    markets, provenance = {}, []
    if patterns:
        markets, provenance = read_settlement_tape(patterns)
    print(format_report(read_buckets(kalshi_db, poly_db, markets),
                        kalshi_db, poly_db, provenance, patterns))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))