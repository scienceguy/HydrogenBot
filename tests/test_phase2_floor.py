"""Focused tests for tools/phase2_floor.py.

Fixtures are synthetic DB rows built by this test with the real table shapes
(the live kalshi/poly unit DBs are read only by the reporter, never here).
No recorded market data is used; the counting function is what is pinned.
"""
import sqlite3

from tools.phase2_floor import (
    RESOLVED_FLOOR, bucket_kalshi, bucket_poly, format_report, main,
    net_per_contract_cents, read_buckets, recomputed_per_contract_cents)

KALSHI_SCHEMA = """
CREATE TABLE signals (ts TEXT, ticker TEXT);
CREATE TABLE orders (ts TEXT, ticker TEXT, side TEXT, action TEXT,
    contracts REAL, price_cents INTEGER, order_id TEXT, status TEXT,
    fees_dollars REAL, fill_price_cents INTEGER, outcome_won INTEGER,
    pnl_dollars REAL, settled_at TEXT);
"""
POLY_SCHEMA = """
CREATE TABLE signals (ts TEXT, ticker TEXT);
CREATE TABLE poly_fills (ts TEXT, slug TEXT, side TEXT, action TEXT,
    qty REAL, price REAL, fee REAL, order_id TEXT, mode TEXT);
CREATE TABLE poly_settlements (ts TEXT, slug TEXT, side TEXT, qty REAL,
    payout REAL, pnl REAL, outcome INTEGER, mode TEXT);
"""

CAP = "2026-12-04T09:00:00+00:00"


def kalshi_db(tmp_path, orders=(), signals=(), name="k"):
    p = tmp_path / (name + ".db")
    if p.exists():
        p.unlink()
    conn = sqlite3.connect(p)
    conn.executescript(KALSHI_SCHEMA)
    conn.executemany("INSERT INTO signals (ts, ticker) VALUES (?, ?)", signals)
    conn.executemany(
        "INSERT INTO orders (ts, ticker, side, action, contracts, price_cents,"
        " status, fees_dollars, fill_price_cents, outcome_won, pnl_dollars,"
        " settled_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)", orders)
    conn.commit()
    conn.close()
    return str(p)


def poly_db(tmp_path, fills=(), settlements=(), signals=()):
    p = tmp_path / "p.db"
    conn = sqlite3.connect(p)
    conn.executescript(POLY_SCHEMA)
    conn.executemany("INSERT INTO signals (ts, ticker) VALUES (?, ?)", signals)
    conn.executemany(
        "INSERT INTO poly_fills (ts, slug, side, action, qty, price, fee)"
        " VALUES (?,?,?,?,?,?,?)", fills)
    conn.executemany(
        "INSERT INTO poly_settlements (ts, slug, side, qty, payout, pnl,"
        " outcome) VALUES (?,?,?,?,?,?,?)", settlements)
    conn.commit()
    conn.close()
    return str(p)


def order(ts, ticker, status, contracts=10, entry=60, won=None, pnl=0.0,
          fees=0.0, fill=60):
    return (ts, ticker, "yes", "buy", contracts, entry, status, fees, fill,
            won, pnl, ts if status == "settled" else None)


# ---- bucket key derivation -------------------------------------------------

def test_bucket_kalshi_is_series_ticker():
    assert bucket_kalshi("KXBTC15M-26DEC032300-00") == "KXBTC15M"
    assert bucket_kalshi("KXETH15M-26DEC032230-30") == "KXETH15M"
    assert bucket_kalshi("kxbtc15m-x".upper()) == "KXBTC15M"


def test_bucket_poly_is_slug_family():
    assert bucket_poly("cpc-btc-updown-5m-20261204-0900") == "POLYUS-BTC5M"
    assert bucket_poly("cpc-eth-updown-15m-20261204-0900") == "POLYUS-ETH15M"
    assert bucket_poly("something-else") == "POLYUS-OTHER"


# ---- fill / resolved counting ----------------------------------------------

def test_counts_fills_and_resolved(tmp_path):
    k = kalshi_db(
        tmp_path,
        signals=[(CAP, "KXBTC15M-26DEC040900-00")],
        orders=[
            order("2026-12-04T09:05:00+00:00", "KXBTC15M-26DEC040900-00",
                  "executed", contracts=10, entry=60),
            order("2026-12-04T09:20:00+00:00", "KXBTC15M-26DEC040900-00",
                  "settled", contracts=10, entry=60, won=1, pnl=4.0, fees=0.0),
            order("2026-12-04T09:20:00+00:00", "KXETH15M-26DEC040900-00",
                  "resting", contracts=5, entry=60),  # not a fill: ignored
        ])
    b = read_buckets(k, "")
    assert set(b) == {"KXBTC15M"}  # the resting KXETH row is not a fill
    btc = b["KXBTC15M"]
    assert btc["fills"] == 2
    assert btc["resolved"] == 1
    assert btc["capture_start"] == CAP


def test_zero_state_is_valid(tmp_path):
    b = read_buckets(kalshi_db(tmp_path, signals=[(CAP, "KXBTC15M-x")]), "")
    assert b["KXBTC15M"]["fills"] == 0
    assert b["KXBTC15M"]["resolved"] == 0
    out = format_report(b, "k.db", "")
    assert "0/300" in out and "0/100" in out and CAP in out
    empty = read_buckets(kalshi_db(tmp_path, name="k_empty"), "")
    assert format_report(empty, "k.db", "") .find("no buckets") > 0


def test_poly_fills_and_settlements(tmp_path):
    p = poly_db(
        tmp_path,
        signals=[(CAP, "cpc-btc-updown-5m-20261204-0900")],
        fills=[("2026-12-04T09:05:00+00:00", "cpc-btc-updown-5m-20261204-0900",
                "yes", "buy", 8, 0.60, 0.0),
               ("2026-12-04T09:30:00+00:00", "cpc-btc-updown-5m-20261204-0900",
                "yes", "sell", 8, 0.90, 0.0)],  # exit: not an entry fill
        settlements=[("2026-12-04T09:25:00+00:00",
                      "cpc-btc-updown-5m-20261204-0900", "yes", 8, 1.0,
                      3.2, 1)])
    b = read_buckets("", p)
    assert set(b) == {"POLYUS-BTC5M"}
    assert b["POLYUS-BTC5M"]["fills"] == 1
    assert b["POLYUS-BTC5M"]["resolved"] == 1
    assert net_per_contract_cents(b["POLYUS-BTC5M"]) == 40.0  # 3.2/8 in cents


# ---- fee-aware P&L sign ----------------------------------------------------

def test_pnl_is_fee_aware(tmp_path):
    k = kalshi_db(
        tmp_path,
        orders=[
            # maker-style win at 60c, zero fee: +40c/contract
            order("2026-12-04T09:20:00+00:00", "KXBTC15M-a", "settled",
                  contracts=10, entry=60, won=1, pnl=4.0, fees=0.0, fill=100),
            # taker loss at 60c with a 0.10c/contract fee: -60c net
            order("2026-12-04T09:20:00+00:00", "KXBTC15M-a", "settled",
                  contracts=10, entry=60, won=0, pnl=-6.01, fees=0.01,
                  fill=0),
        ])
    b = read_buckets(k, "")["KXBTC15M"]
    # (4.0 - 6.01) over 20 contracts = -10.05c/contract
    assert round(net_per_contract_cents(b), 2) == -10.05
    # cross-check by hand: win +40c, loss (0-60)c/100 - 0.1c = -60.1c
    assert round(recomputed_per_contract_cents(b), 2) == -10.05


# ---- replay distinguishability --------------------------------------------

def test_replayed_fill_is_not_forward(tmp_path):
    k = kalshi_db(
        tmp_path,
        signals=[(CAP, "KXBTC15M-26DEC040900-00")],
        orders=[
            order(CAP, "KXBTC15M-26DEC040900-00", "executed"),
            # backfilled row dated before capture started
            order("2026-12-03T09:00:00+00:00", "KXBTC15M-26DEC040900-00",
                  "settled", contracts=10, entry=50, won=1, pnl=5.0),
        ])
    b = read_buckets(k, "")["KXBTC15M"]
    assert b["fills"] == 2
    assert b["non_forward"] == 1
    assert "non_forward=1" in format_report({"KXBTC15M": b}, "k.db", "")


def test_main_reads_only(tmp_path, capsys):
    k = kalshi_db(tmp_path, signals=[(CAP, "KXBTC15M-a")])
    assert main(["phase2_floor", k, ""]) == 0
    assert "KXBTC15M" in capsys.readouterr().out


assert RESOLVED_FLOOR == 100

def test_a_fill_cannot_define_capture_start(tmp_path):
    """A bucket with no signals anchor must not let its fills stamp their own
    capture start and report clean (ponytail-review must-fix 1: a backfilled
    orders table would otherwise prove itself forward)."""
    k = kalshi_db(
        tmp_path,
        signals=[],  # no signals rows anywhere: the bucket is unanchored
        orders=[
            order(CAP, "KXBTC15M-26DEC040900-00", "executed"),
            order("2026-12-03T09:00:00+00:00", "KXBTC15M-26DEC040900-00",
                  "settled", contracts=10, entry=50, won=1, pnl=5.0),
        ])
    b = read_buckets(k, "")["KXBTC15M"]
    assert b["fills"] == 2
    assert b["unanchored"] is True
    assert b["non_forward"] == 2          # every unanchored fill counts non-forward
    rep = format_report({"KXBTC15M": b}, "k.db", "")
    assert "unanchored" in rep
    assert "clean" not in rep.split("KXBTC15M")[1].splitlines()[0]


def test_unreadable_db_prints_a_message_not_a_traceback(tmp_path, capsys):
    """A missing or root-only unit DB must print one line and continue
    (ponytail-review must-fix 2)."""
    missing = str(tmp_path / "nope.db")
    out = format_report(read_buckets(missing, ""), missing, "")
    assert "kalshi db unreadable" in capsys.readouterr().out
    assert "no buckets observed" in out
    # and main() still exits 0 with both DBs missing (its kalshi and poly
    # lines; the earlier read_buckets line was consumed above)
    assert main(["phase2_floor", missing, str(tmp_path / "also-nope.db")]) == 0
    assert capsys.readouterr().out.count("db unreadable (skipped)") == 2


def test_mde_column_reports_the_resolvable_effect(tmp_path):
    """The floor states its own resolution (research batch 38): at n resolved a
    bucket can only resolve a win-rate effect of at least the Wilson 95pp
    half-width; an edge smaller than that is untested, not refuted."""
    from tools.phase2_floor import wilson_halfwidth_pp
    assert abs(wilson_halfwidth_pp(100) - 8.0) < 0.6      # n=100: about +/-8pp
    assert abs(wilson_halfwidth_pp(300) - 4.6) < 0.4      # n=300: about +/-4.6pp
    assert wilson_halfwidth_pp(0) != wilson_halfwidth_pp(0)  # NaN, not a number
    k = kalshi_db(
        tmp_path,
        signals=[(CAP, "KXBTC15M-26DEC040900-00")],
        orders=[order(CAP, "KXBTC15M-26DEC040900-00", "executed")])
    rep = format_report(read_buckets(k, ""), k, "")
    assert "MDE_pp" in rep and "resolution:" in rep
    # a zero-resolved bucket shows its true resolution (large), not a fake number
    assert "nan" in rep
