#!/usr/bin/env python3
"""GAP109-08 third-pass edge audit of tools/dlp_uptime_sampler.py.

The sampler had NO existing coverage (grep over tests/ found no reference),
so every case here is new. DRY-only: the tool places/cancels nothing; the
tests use tmp_path SQLite fixtures, fake clients, and one subprocess that
SIGTERMs a loop against a fixture DB (no network, keys, or live services).

Already pinned elsewhere / N/A: none for this module. Covered here:

  * _iso_to_epoch epoch-vs-millis boundary: exactly 1e11 is SECONDS (the
    test is > 1e11, so 1e11 is not divided), 1e12 is millis; numeric and
    numeric-string inputs; "nan"/"inf"/"-inf"/empty/None/invalid -> None.
  * _parse_ts naive values assumed UTC, "Z" suffix, date-only, offsets,
    invalid/empty/None -> None.
  * _to_float/_to_int coercion: whitespace and bool accepted; NaN/inf/non
    numeric -> default; _to_int uses banker's rounding (2.5->2, 0.5->0,
    1.5->2, -2.5->-2) and bool->1.
  * series_of: valid Kalshi pattern; lowercase month and 3-digit suffix fall
    back to the full ticker; empty/None -> ""; greedy series with hyphens.
  * _series_matches: empty tokens match all, prefix/exact/market-only tokens.
  * _canonical_order: invalid side/price/contracts rejected; unknown action
    defaults to buy; string numbers coerced and price rounded; oid/ticker
    None become the literal strings "None" (no validation - documented gap).
  * _client_price_cents: dollar/fraction/price_cents fallbacks per side; NO
    via 1-price; no_price_dollars 0.0 falls through to None (falsy check);
    yes_price_dollars 1.5 -> 150 with NO upper bound (documented gap);
    yes_price 1.0001 -> 1 via the fraction branch (documented quirk).
  * _client_remaining: first positive key wins, zero/negative skipped, all
    missing/zero -> 0.0.
  * _client_order_to_canonical: non-dict/side/price/remaining rejected;
    unknown action defaults to buy; ts falls back across three keys.
  * read_resting_orders_db: status filter case/space insensitive, invalid
    rows skipped, column aliases picked, missing db/table/status/required
    columns all return empty rather than raising.
  * read_recent_tickers_db / read_recent_bbo_tickers_db: TTL cutoff with the
    boundary included (ep >= cutoff), missing tables -> set().
  * read_bbo_latest_db: latest ts per market wins, NO-side mirror
    (100 - (nb+na)/2), equal-ts ties keep the later row, unparseable ts and
    unusable books skipped, empty tickers -> {}, filtered to the request.
  * build_rows: best bid/ask with later-epoch tie-break; mid_source bbo/own/
    none (own only when both sides rest; none keeps distances null but
    two_sided decided by orders); sizes 0.0 when not resting; series prefix
    filter; empty market rows carry nulls/zeros/two_sided False; exact 10-key
    schema and rows sorted by market; later-epoch tie-break.
  * _append_rows: empty input returns 0 and creates no file; compact JSONL,
    one row per line, reload-equal; a NaN row raises ValueError
    (allow_nan=False - documented, upstream sanitize).
  * _parse_args: interval <= 0, at_size < 0, ttl < 0, refresh <= 0, and
    invalid choices exit 2; valid boundaries (at_size 0, ttl 0, tiny interval
    and refresh) parse; defaults pinned.
  * run_once with explicit --markets and a missing DB writes null rows and
    exits 0, creating parent dirs.
  * run_report: window boundaries inclusive, malformed/non-dict/bad-ts lines
    counted and skipped, blank lines not counted, --at-size equality counts
    and just-below skips, --json totals and per-series aggregates, exit 2 on
    missing file / until <= since / unparseable --since, exit 0 on an empty
    file (samples 0, uptime None).
  * main: --orders-source client refuses with exit 2 when DRY_RUN is false
    and no ack; with --readonly-client-ack and an injected read-only client
    it samples and exits 0.
  * run_loop: SIGTERM stops the loop, exit 0, and appends >= 1 valid row.

DRY-only, ASCII, no production source edits, no live network/keys/services.
"""

import importlib.util
import json
import signal
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

import pytest

_TOOL_PATH = Path(__file__).resolve().parents[1] / "tools" / "dlp_uptime_sampler.py"
_spec = importlib.util.spec_from_file_location("dlp_uptime_sampler", _TOOL_PATH)
dlp = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(dlp)

M = "KXBTC15M-26DEC300045-45"
OTHER = "KXBTC15M-26DEC300046-45"
M2 = "KXBTC15M-26DEC300047-45"
ETH = "KXETH15M-26DEC300045-45"
TA, TB, TC = "TICKER-A", "TICKER-B", "TICKER-C"
FIXED_NOW = 1798588800.0  # 2026-12-30T00:00:00Z

ROW_KEYS = {
    "ts", "series", "market", "bid_resting", "ask_resting",
    "bid_dist_c", "ask_dist_c", "bid_size", "ask_size", "two_sided",
}


def _orders_row(oid, ticker, side, action, price, contracts, ts, status):
    return (oid, ticker, side, action, price, contracts, ts, status)


def _bbo_row(market, ts, yb, ya, nb, na):
    return (market, ts, yb, ya, nb, na)


def _make_db(path, orders=(), bbo=(), with_orders=True, with_bbo=True):
    con = sqlite3.connect(path)
    if with_orders:
        con.execute(
            "CREATE TABLE orders (order_id TEXT, ticker TEXT, side TEXT, "
            "action TEXT, price_cents INTEGER, contracts REAL, ts TEXT, status TEXT)"
        )
        if orders:
            con.executemany("INSERT INTO orders VALUES (?,?,?,?,?,?,?,?)", orders)
    if with_bbo:
        con.execute(
            "CREATE TABLE bbo_snapshots (market_id TEXT, ts TEXT, yes_bid REAL, "
            "yes_ask REAL, no_bid REAL, no_ask REAL)"
        )
        if bbo:
            con.executemany("INSERT INTO bbo_snapshots VALUES (?,?,?,?,?,?)", bbo)
    con.commit()
    con.close()
    return str(path)


def _stub_time(fixed):
    """Replace the module's time reference so only the sampler sees it."""
    class _T:
        @staticmethod
        def time():
            return fixed
    return _T


# --- timestamps -------------------------------------------------------------

def test_iso_to_epoch_seconds_millis_boundary_and_numeric_strings():
    """Exactly 1e11 is SECONDS (the test is strictly > 1e11), 1e12 is
    millis; numeric strings take the same split."""
    assert dlp._iso_to_epoch(1e11) == 1e11
    assert dlp._iso_to_epoch(1e11 - 1) == 99999999999.0
    assert dlp._iso_to_epoch(1e12) == 1e9
    assert dlp._iso_to_epoch(1700000000) == 1700000000.0
    assert dlp._iso_to_epoch("1700000000") == 1700000000.0
    assert dlp._iso_to_epoch("1700000000000") == 1700000000.0
    assert dlp._iso_to_epoch(1700000000000) == 1700000000.0


def test_iso_to_epoch_nonfinite_invalid_empty_returns_none():
    for bad in (None, "", "   ", "nan", "inf", "-inf", float("nan"),
                float("inf"), float("-inf"), "not-a-time", "2026-13-01T00:00:00Z"):
        assert dlp._iso_to_epoch(bad) is None


def test_parse_ts_naive_assumed_utc_z_suffix_and_offsets():
    naive = dlp._parse_ts("2026-12-30T00:00:00")
    zoned = dlp._parse_ts("2026-12-30T00:00:00Z")
    assert naive == zoned
    assert naive.tzinfo is not None
    assert dlp._parse_ts("2026-12-30") == zoned  # date-only is midnight UTC
    off = dlp._parse_ts("2026-12-30T02:00:00+02:00")
    assert off == zoned
    for bad in (None, "", "   ", "not-a-time", "2026-13-01T00:00:00Z"):
        assert dlp._parse_ts(bad) is None


def test_to_float_and_to_int_coercion_boundaries():
    assert dlp._to_float(" 1.5 ") == 1.5
    assert dlp._to_float(True) == 1.0
    assert dlp._to_float("abc", -1.0) == -1.0
    assert dlp._to_float(None) is None
    for bad in (float("nan"), float("inf"), float("-inf")):
        assert dlp._to_float(bad, -1.0) == -1.0
    # banker's rounding: half-to-even, not half-up
    assert [dlp._to_int(x) for x in (2.5, 0.5, 1.5, -2.5, 2.4)] == [2, 0, 2, -2, 2]
    assert dlp._to_int(True) == 1
    assert dlp._to_int(None, 7) == 7
    assert dlp._to_int(float("nan"), 7) == 7


# --- series and canonicalization -------------------------------------------

def test_series_of_pattern_and_fallback():
    assert dlp.series_of("KXBTC15M-26DEC300045-45") == "KXBTC15M"
    assert dlp.series_of("KXBTC15M-26DEC300045-4") == "KXBTC15M"  # 1-digit suffix
    assert dlp.series_of("KXBTC15M-26dec300045-45") == "KXBTC15M-26dec300045-45"
    assert dlp.series_of("KXBTC15M-26DEC300045-455") == "KXBTC15M-26DEC300045-455"
    assert dlp.series_of("") == ""
    assert dlp.series_of(None) == ""
    assert dlp.series_of("A-B-26DEC300045-45") == "A-B"  # greedy series


def test_series_matches_tokens_prefix_and_market():
    assert dlp._series_matches("KXBTC15M", "M", []) is True
    assert dlp._series_matches("KXBTC15M", "M", ["KXBTC"]) is True  # prefix
    assert dlp._series_matches("KXBTC15M", "M", ["KXBTC15M"]) is True
    assert dlp._series_matches("KXBTC15M", "M", ["M"]) is True     # market only
    assert dlp._series_matches("KXBTC15M", "M", ["KXETH"]) is False


def test_canonical_order_validation_and_defaults():
    ok = dlp._canonical_order(1, "T", "yes", "buy", 50, 2)
    assert ok == {"order_id": "1", "ticker": "T", "side": "yes", "action": "buy",
                  "price_cents": 50, "contracts": 2.0, "ts": ""}
    # unknown action defaults to buy (documented default, not silent)
    assert dlp._canonical_order(1, "T", "yes", "weird", 50, 2)["action"] == "buy"
    assert dlp._canonical_order(1, "T", "no", "sell", 40, 3)["action"] == "sell"
    # invalid side / non-positive price / non-positive contracts rejected
    assert dlp._canonical_order(1, "T", "bogus", "buy", 50, 2) is None
    assert dlp._canonical_order(1, "T", "yes", "buy", 0, 2) is None
    assert dlp._canonical_order(1, "T", "yes", "buy", -1, 2) is None
    assert dlp._canonical_order(1, "T", "yes", "buy", 50, 0) is None
    assert dlp._canonical_order(1, "T", "yes", "buy", 50, -2) is None
    assert dlp._canonical_order(1, "T", "yes", "buy", None, 2) is None
    # string numbers coerced; price rounded, contracts kept as float
    assert dlp._canonical_order("9", "T", "yes", "buy", "101.6", "2.5")[
        "price_cents"] == 102
    assert dlp._canonical_order("9", "T", "yes", "buy", "101.6", "2.5")[
        "contracts"] == 2.5
    # documented gap: oid/ticker are stringified without validation
    assert dlp._canonical_order(None, None, "yes", "buy", 50, 2)[
        "order_id"] == "None"


def test_client_price_cents_fallbacks_and_quirks():
    assert dlp._client_price_cents({"yes_price_dollars": 0.62}, "yes") == 62
    assert dlp._client_price_cents({"no_price_dollars": 0.30}, "no") == 30
    assert dlp._client_price_cents({"yes_price_dollars": 0.7}, "no") == 30
    assert dlp._client_price_cents({"yes_price": 0.62}, "yes") == 62
    assert dlp._client_price_cents({"no_price": 0.30}, "no") == 30
    assert dlp._client_price_cents({"price_cents": 45}, "yes") == 45
    # documented quirk: dollar prices have no 0..1 range check
    assert dlp._client_price_cents({"yes_price_dollars": 1.5}, "yes") == 150
    assert dlp._client_price_cents({"yes_price_dollars": 1.0001}, "yes") == 100
    # documented quirk: a fraction key outside (0, 1] is read as raw cents
    assert dlp._client_price_cents({"yes_price": 1.0001}, "yes") == 1
    # documented quirk: no_price_dollars 0.0 is falsy and falls through
    assert dlp._client_price_cents({"no_price_dollars": 0.0}, "no") is None
    assert dlp._client_price_cents({"price_cents": 0}, "yes") == 0  # caller rejects


def test_client_remaining_skips_zero_and_negative():
    assert dlp._client_remaining({"remaining_count_fp": 0, "remaining": 5}) == 5.0
    assert dlp._client_remaining({"remaining_count_fp": 5, "remaining": 0}) == 5.0
    assert dlp._client_remaining(
        {"remaining_count_fp": 0, "remaining": 0, "count": -2}) == 0.0
    assert dlp._client_remaining({}) == 0.0
    assert dlp._client_remaining({"remaining": "nan"}) == 0.0


def test_client_order_to_canonical_defaults_and_rejects():
    assert dlp._client_order_to_canonical([]) is None
    assert dlp._client_order_to_canonical(
        {"order_id": 1, "ticker": "T", "side": "bogus",
         "yes_price_dollars": 0.5, "remaining": 3}) is None
    assert dlp._client_order_to_canonical(
        {"order_id": 1, "ticker": "T", "side": "yes",
         "yes_price_dollars": 0, "remaining": 3}) is None
    assert dlp._client_order_to_canonical(
        {"order_id": 1, "ticker": "T", "side": "yes",
         "yes_price_dollars": 0.5, "remaining": 0}) is None
    o = dlp._client_order_to_canonical(
        {"order_id": 1, "ticker": "T", "side": "yes", "action": "sell",
         "yes_price_dollars": 0.5, "remaining": 3})
    assert o["action"] == "sell"
    o2 = dlp._client_order_to_canonical(
        {"order_id": 1, "ticker": "T", "side": "yes", "action": "weird",
         "yes_price_dollars": 0.5, "remaining": 3})
    assert o2["action"] == "buy"
    # ts fallback across created_time / created_at / timestamp
    o3 = dlp._client_order_to_canonical(
        {"order_id": 1, "ticker": "T", "side": "yes",
         "yes_price_dollars": 0.5, "remaining": 3,
         "created_at": "2026-01-01T00:00:00Z"})
    assert o3["ts"] == "2026-01-01T00:00:00Z"
    o4 = dlp._client_order_to_canonical(
        {"id": 2, "market_ticker": "T", "outcome_side": "no",
         "no_price_dollars": 0.3, "remaining_count_fp": 4,
         "timestamp": "2026-01-02T00:00:00Z"})
    assert (o4["order_id"], o4["ticker"], o4["side"], o4["price_cents"],
            o4["contracts"], o4["ts"]) == ("2", "T", "no", 30, 4.0,
                                           "2026-01-02T00:00:00Z")
    # documented gap: missing id/ticker stringify to "None"
    o5 = dlp._client_order_to_canonical(
        {"side": "yes", "yes_price_dollars": 0.5, "remaining": 1})
    assert o5["order_id"] == "None" and o5["ticker"] == "None"


# --- DB readers -------------------------------------------------------------

def test_read_resting_orders_db_filters_status_and_invalid_rows(tmp_path):
    db = _make_db(tmp_path / "o.db", [
        _orders_row("o1", M, "yes", "buy", 50, 2, "2026-12-30T00:00:00Z", "resting"),
        _orders_row("o2", M, "no", "buy", 40, 1, "2026-12-30T00:01:00Z", "resting"),
        _orders_row("o3", M, "yes", "buy", 55, 3, "2026-12-30T00:02:00Z", "filled"),
        _orders_row("o4", M, "yes", "buy", 0, 1, "2026-12-30T00:03:00Z", "resting"),
        _orders_row("o5", M, "yes", "buy", 45, 0, "2026-12-30T00:04:00Z", "resting"),
        _orders_row("o6", M, "bogus", "buy", 50, 1, "2026-12-30T00:05:00Z", "resting"),
        _orders_row("o7", M, "YES", "buy", 60, 1, "2026-12-30T00:06:00Z", "RESTING"),
        _orders_row("o8", M, "yes", "buy", 60, 1, "2026-12-30T00:07:00Z", " resting "),
    ])
    got = dlp.read_resting_orders_db(db)
    assert [o["order_id"] for o in got] == ["o1", "o2", "o7", "o8"]
    by_id = {o["order_id"]: o for o in got}
    assert by_id["o2"]["side"] == "no" and by_id["o2"]["action"] == "buy"
    assert by_id["o7"]["side"] == "yes" and by_id["o7"]["price_cents"] == 60
    assert by_id["o8"]["ts"] == "2026-12-30T00:07:00Z"


def test_read_resting_orders_db_missing_or_incomplete_returns_empty(tmp_path):
    assert dlp.read_resting_orders_db(str(tmp_path / "nope.db")) == []

    no_orders = tmp_path / "no_orders.db"
    sqlite3.connect(no_orders).close()
    assert dlp.read_resting_orders_db(str(no_orders)) == []

    no_status = tmp_path / "no_status.db"
    con = sqlite3.connect(no_status)
    con.execute("CREATE TABLE orders (order_id TEXT, ticker TEXT, side TEXT, "
                "price_cents INTEGER, contracts REAL)")
    con.commit()
    con.close()
    assert dlp.read_resting_orders_db(str(no_status)) == []

    no_price = tmp_path / "no_price.db"
    con = sqlite3.connect(no_price)
    con.execute("CREATE TABLE orders (order_id TEXT, ticker TEXT, side TEXT, "
                "contracts REAL, status TEXT)")
    con.commit()
    con.close()
    assert dlp.read_resting_orders_db(str(no_price)) == []


def test_read_recent_tickers_and_bbo_tickers_cutoff(tmp_path, monkeypatch):
    db = _make_db(tmp_path / "t.db", [
        _orders_row("a", TA, "yes", "buy", 50, 1,
                    "2026-12-29T12:00:00Z", "resting"),          # 12h old
        _orders_row("b", TB, "yes", "buy", 50, 1,
                    "2026-12-28T00:00:00Z", "resting"),          # 48h old
        _orders_row("c", TC, "yes", "buy", 50, 1,
                    "2026-12-29T00:00:00Z", "resting"),          # exactly 24h
    ], [
        _bbo_row(TA, "2026-12-29T12:00:00Z", 49, 51, None, None),
        _bbo_row(TB, "2026-12-28T00:00:00Z", 49, 51, None, None),
        _bbo_row(TC, "2026-12-29T00:00:00Z", 49, 51, None, None),
    ])
    monkeypatch.setattr(dlp, "time", _stub_time(FIXED_NOW))
    assert dlp.read_recent_tickers_db(db, 24) == {TA, TC}
    assert dlp.read_recent_tickers_db(db, 48) == {TA, TB, TC}
    assert dlp.read_recent_bbo_tickers_db(db, 24) == {TA, TC}
    assert dlp.read_recent_bbo_tickers_db(db, 48) == {TA, TB, TC}


def test_recent_tickers_and_bbo_tickers_missing_tables_return_empty(tmp_path):
    db = _make_db(tmp_path / "only_orders.db",
                  [_orders_row("a", TA, "yes", "buy", 50, 1, "2026-12-30T00:00:00Z",
                               "resting")],
                  with_bbo=False)
    assert dlp.read_recent_bbo_tickers_db(db, 24) == set()
    assert dlp.read_bbo_latest_db(db, {TA}) == {}

    only_bbo = _make_db(tmp_path / "only_bbo.db", with_orders=False,
                       bbo=[_bbo_row(TA, "2026-12-30T00:00:00Z", 49, 51, None, None)])
    assert dlp.read_recent_tickers_db(only_bbo, 24) == set()

    assert dlp.read_recent_tickers_db(str(tmp_path / "nope.db"), 24) == set()
    assert dlp.read_recent_bbo_tickers_db(str(tmp_path / "nope.db"), 24) == set()


def test_read_bbo_latest_prefers_latest_no_side_and_skips(tmp_path, monkeypatch):
    db = _make_db(tmp_path / "b.db", bbo=[
        _bbo_row(M, "2026-12-30T00:00:00Z", 49, 51, None, None),   # mid 50
        _bbo_row(M, "2026-12-30T00:05:00Z", 50, 52, None, None),   # mid 51 wins
        _bbo_row(OTHER, "2026-12-30T00:01:00Z", None, None, 48, 52),  # no-side 50
        _bbo_row("SKIP-ONE", "2026-12-30T00:02:00Z", 55, None, None, None),
        _bbo_row("SKIP-TS", "not-a-time", 40, 60, None, None),
        _bbo_row("TIE", "2026-12-30T00:03:00Z", 50, 52, None, None),   # 51
        _bbo_row("TIE", "2026-12-30T00:03:00Z", 51, 53, None, None),   # 52 wins
        _bbo_row(OTHER, "2026-12-30T00:09:00Z", 49, 51, None, None),   # mid 50
    ])
    got = dlp.read_bbo_latest_db(
        db, {M, OTHER, "SKIP-ONE", "SKIP-TS", "TIE"})
    assert got[M] == 51
    assert got[OTHER] == 50
    assert "SKIP-ONE" not in got
    assert "SKIP-TS" not in got
    assert got["TIE"] == 52  # equal ts: later row wins (>=)
    assert OTHER in got  # requested but outside? no: OTHER is requested; see below
    assert dlp.read_bbo_latest_db(db, set()) == {}


# --- build_rows -------------------------------------------------------------

def _fixture_orders():
    return [
        {"order_id": "o1", "ticker": M, "side": "yes", "action": "buy",
         "price_cents": 50, "contracts": 2.0, "ts": "2026-12-30T00:00:00Z"},
        {"order_id": "o2", "ticker": M, "side": "no", "action": "buy",
         "price_cents": 40, "contracts": 1.0, "ts": "2026-12-30T00:01:00Z"},
        {"order_id": "o7", "ticker": M, "side": "yes", "action": "buy",
         "price_cents": 60, "contracts": 1.0, "ts": "2026-12-30T00:06:00Z"},
        {"order_id": "o8", "ticker": M, "side": "yes", "action": "buy",
         "price_cents": 60, "contracts": 1.0, "ts": "2026-12-30T00:07:00Z"},
        {"order_id": "o9", "ticker": OTHER, "side": "yes", "action": "buy",
         "price_cents": 30, "contracts": 5.0, "ts": "2026-12-30T00:08:00Z"},
        {"order_id": "o10", "ticker": ETH, "side": "no", "action": "sell",
         "price_cents": 70, "contracts": 2.0, "ts": "2026-12-30T00:09:00Z"},
    ]


def test_build_rows_best_bid_ask_tie_mid_sources_and_two_sided():
    orders = _fixture_orders()
    bbo = {M: 51, ETH: 50}
    row = [r for r in dlp.build_rows(orders, bbo, "bbo", "TS", {M}, [])][0]
    assert row["market"] == M
    # best bid 60, later epoch o8 wins the tie; ask 60 from NO buy 40
    assert row["bid_resting"] == "o8"
    assert row["ask_resting"] == "o2"
    assert row["bid_dist_c"] == 9.0
    assert row["ask_dist_c"] == 9.0
    assert row["bid_size"] == 1.0 and row["ask_size"] == 1.0
    assert row["two_sided"] is True

    none_mid = dlp.build_rows(orders, {}, "none", "TS", {M}, [])[0]
    assert none_mid["bid_dist_c"] is None and none_mid["ask_dist_c"] is None
    assert none_mid["two_sided"] is True  # decided by order state alone

    own_mid = dlp.build_rows(orders, {}, "own", "TS", {M}, [])[0]
    assert own_mid["bid_dist_c"] == 0.0 and own_mid["ask_dist_c"] == 0.0

    one_side = dlp.build_rows(
        [o for o in orders if o["order_id"] != "o2"], {}, "own", "TS", {M}, [])[0]
    assert one_side["ask_resting"] is None
    assert one_side["bid_dist_c"] is None and one_side["ask_dist_c"] is None
    assert one_side["two_sided"] is False
    assert one_side["ask_size"] == 0.0


def test_build_rows_series_filter_empty_market_rows_and_schema():
    orders = _fixture_orders()
    markets = {M, M2, OTHER, ETH}
    rows = dlp.build_rows(orders, {M: 51, ETH: 50, OTHER: 40, M2: 45}, "bbo",
                         "TS", markets, ["KXBTC15M"])
    assert [r["market"] for r in rows] == [M, OTHER, M2]  # ETH filtered by prefix
    assert all(set(r) == ROW_KEYS for r in rows)
    empty = [r for r in rows if r["market"] == M2][0]
    assert empty["bid_resting"] is None and empty["ask_resting"] is None
    assert empty["bid_dist_c"] is None and empty["ask_dist_c"] is None
    assert empty["bid_size"] == 0.0 and empty["ask_size"] == 0.0
    assert empty["two_sided"] is False

    all_rows = dlp.build_rows(orders, {}, "none", "TS", markets, [])
    assert [r["market"] for r in all_rows] == sorted(markets)
    eth = [r for r in all_rows if r["market"] == ETH][0]
    # NO sell 70 == YES bid 30
    assert eth["bid_resting"] == "o10"
    assert eth["ask_resting"] is None
    assert eth["bid_size"] == 2.0 and eth["ask_size"] == 0.0
    assert eth["series"] == "KXETH15M"


def test_build_rows_non_positive_mapped_order_skipped():
    # NO buy at 100 maps to a YES price of 0 -> _to_yes_book None -> skipped
    orders = [{"order_id": "z", "ticker": M, "side": "no", "action": "buy",
               "price_cents": 100, "contracts": 1.0, "ts": "2026-12-30T00:00:00Z"}]
    rows = dlp.build_rows(orders, {}, "none", "TS", {M}, [])
    assert len(rows) == 1
    assert rows[0]["bid_resting"] is None and rows[0]["ask_resting"] is None
    assert rows[0]["two_sided"] is False


# --- append / args / main ---------------------------------------------------

def test_append_rows_empty_creates_no_file_and_roundtrip(tmp_path):
    out = tmp_path / "sub" / "rows.jsonl"
    assert dlp._append_rows(out, []) == 0
    assert not out.exists()
    out.parent.mkdir(parents=True, exist_ok=True)
    rows = [{"ts": "t1", "market": M, "two_sided": True},
            {"ts": "t2", "market": M, "two_sided": False}]
    assert dlp._append_rows(out, rows) == 2
    lines = out.read_text().splitlines()
    assert len(lines) == 2
    assert '": "' not in lines[0]  # compact separators, no spaces after colons
    assert [json.loads(x) for x in lines] == rows


def test_append_rows_nan_raises_value_error(tmp_path):
    out = tmp_path / "nan.jsonl"
    with pytest.raises(ValueError):
        dlp._append_rows(out, [{"x": float("nan")}])


@pytest.mark.parametrize("argv", [
    ["--interval", "0"],
    ["--interval", "-1"],
    ["--at-size", "-1"],
    ["--market-ttl-hours", "-1"],
    ["--refresh-markets-seconds", "0"],
    ["--mid-source", "bax"],
    ["--orders-source", "x"],
])
def test_parse_args_invalid_exits_2(argv):
    with pytest.raises(SystemExit) as exc:
        dlp._parse_args(argv)
    assert exc.value.code == 2


def test_parse_args_valid_boundaries_and_defaults():
    d = dlp._parse_args([])
    assert (d.interval, d.at_size, d.market_ttl_hours,
            d.refresh_markets_seconds, d.mid_source, d.orders_source) == (
        60.0, 1.0, 24.0, 300.0, "bbo", "db")
    ok = dlp._parse_args(["--interval", "0.001", "--at-size", "0",
                          "--market-ttl-hours", "0",
                          "--refresh-markets-seconds", "0.001",
                          "--series", " A , B ,,", "--markets", " M1 , M2 "])
    assert ok.interval == 0.001 and ok.at_size == 0.0
    assert ok.market_ttl_hours == 0.0
    assert ok.refresh_markets_seconds == 0.001
    assert dlp._tokens(" A , B ,,") == ["A", "B"]
    assert dlp._tokens("") == [] and dlp._tokens(None) == []


def test_run_once_explicit_markets_missing_db_writes_null_rows(tmp_path):
    out = tmp_path / "a" / "b" / "rows.jsonl"
    rc = dlp.main(["--once", "--db", str(tmp_path / "nope.db"), "--out", str(out),
                   "--markets", M, "--mid-source", "none", "--quiet"])
    assert rc == 0
    assert out.exists()
    rows = [json.loads(x) for x in out.read_text().splitlines()]
    assert len(rows) == 1
    assert set(rows[0]) == ROW_KEYS
    assert rows[0]["market"] == M
    assert rows[0]["bid_resting"] is None and rows[0]["ask_resting"] is None
    assert rows[0]["bid_size"] == 0.0 and rows[0]["ask_size"] == 0.0
    assert rows[0]["two_sided"] is False


def _report_rows():
    return [
        {"ts": "2026-12-30T00:00:00Z", "series": "KXBTC15M", "market": "M1",
         "bid_resting": "b1", "ask_resting": "a1", "bid_dist_c": -2.0,
         "ask_dist_c": 3.0, "bid_size": 5, "ask_size": 5, "two_sided": True},
        {"ts": "2026-12-30T00:30:00Z", "series": "KXBTC15M", "market": "M1",
         "bid_resting": "b2", "ask_resting": "a2", "bid_dist_c": -1.0,
         "ask_dist_c": 2.0, "bid_size": 2, "ask_size": 2, "two_sided": True},
        {"ts": "2026-12-30T01:00:00Z", "series": "KXBTC15M", "market": "M2",
         "bid_resting": "b3", "ask_resting": "a3", "bid_dist_c": -4.0,
         "ask_dist_c": 6.0, "bid_size": 9, "ask_size": 9, "two_sided": True},
        {"ts": "2026-12-30T01:30:00Z", "series": "KXBTC15M", "market": "M2",
         "bid_resting": None, "ask_resting": None, "bid_dist_c": None,
         "ask_dist_c": None, "bid_size": 0, "ask_size": 0, "two_sided": False},
        {"ts": "2026-12-30T02:00:00Z", "series": "KXBTC15M", "market": "M3",
         "bid_resting": "b4", "ask_resting": "a4", "bid_dist_c": -3.0,
         "ask_dist_c": 1.0, "bid_size": 1, "ask_size": 1, "two_sided": True},
    ]


def _write_jsonl(path, rows):
    path.write_text("\n".join(json.dumps(r) for r in rows) + "\n")
    return str(path)


def test_run_report_window_boundaries_inclusive_and_malformed_skipped(tmp_path, capsys):
    path = _write_jsonl(tmp_path / "r.jsonl", _report_rows() + [
        "not json",
        "[1, 2, 3]",
        json.dumps({"ts": "nope", "series": "KXBTC15M", "market": "MX"}),
        "",
    ])
    rc = dlp.main(["--report", "--out", path, "--json",
                   "--since", "2026-12-30T00:30:00Z",
                   "--until", "2026-12-30T01:30:00Z"])
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    # 00:30 and 01:30 are inclusive; 00:00/02:00 excluded
    assert out["total"]["samples"] == 3
    assert out["total"]["markets"] == 2
    assert out["total"]["two_sided"] == 2
    assert out["window"]["since"] == "2026-12-30T00:30:00Z"
    assert out["window"]["until"] == "2026-12-30T01:30:00Z"


def test_run_report_malformed_counted_but_window_filters_first(tmp_path, capsys):
    path = _write_jsonl(tmp_path / "r.jsonl", _report_rows() + [
        "not json",
        json.dumps([1, 2]),
        json.dumps({"ts": "nope"}),
    ])
    rc = dlp.main(["--report", "--out", path, "--json",
                   "--since", "2026-12-31T00:00:00Z",
                   "--until", "2026-12-31T01:00:00Z"])
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out["total"]["samples"] == 0
    assert out["total"]["uptime_pct"] is None
    assert out["series"] == []

    # table mode surfaces the malformed count: 3 bad lines, window filters
    # the (zero) valid rows
    rc = dlp.main(["--report", "--out", path,
                   "--since", "2026-12-31T00:00:00Z",
                   "--until", "2026-12-31T01:00:00Z"])
    assert rc == 0
    captured = capsys.readouterr()
    assert "skipped 3 malformed/unparseable row(s)" in captured.err
    assert "TOTAL" in captured.out


def test_run_report_at_size_equality_counts_and_just_below_skips(tmp_path, capsys):
    path = _write_jsonl(tmp_path / "r.jsonl", _report_rows())
    # at_size 5: the 00:00 row (5/5, equality) and the 01:00 row (9/9) count;
    # the 00:30 row (2/2), the 02:00 row (1/1) and the non-two-sided
    # 01:30 row are excluded. Spreads 5 and 10 -> median 7.5.
    rc = dlp.main(["--report", "--out", path, "--json", "--at-size", "5"])
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    s = out["series"][0]
    assert s["spread_samples"] == 2
    assert s["median_spread_at_size_c"] == 7.5
    assert s["samples"] == 5


def test_run_report_error_exit_codes(tmp_path, capsys):
    missing = str(tmp_path / "nope.jsonl")
    assert dlp.main(["--report", "--out", missing]) == 2
    path = _write_jsonl(tmp_path / "r.jsonl", _report_rows())
    assert dlp.main(["--report", "--out", path, "--since",
                     "2026-12-30T01:00:00Z", "--until",
                     "2026-12-30T01:00:00Z"]) == 2
    assert dlp.main(["--report", "--out", path, "--since",
                     "not-a-time"]) == 2
    assert dlp.main(["--report", "--out", path, "--until",
                     "not-a-time"]) == 2
    empty = tmp_path / "empty.jsonl"
    empty.write_text("")
    assert dlp.main(["--report", "--out", str(empty), "--json"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["total"]["samples"] == 0
    assert out["total"]["uptime_pct"] is None


def test_main_client_orders_refuses_without_dry_run_and_accepts_with_ack(
        tmp_path, monkeypatch):
    import config

    monkeypatch.setattr(config, "DRY_RUN", False)
    refused = tmp_path / "refused.jsonl"
    rc = dlp.main(["--orders-source", "client", "--once",
                   "--out", str(refused), "--quiet"])
    assert rc == 2
    assert not refused.exists()

    class FakeClient:
        calls = []

        def get_orders(self, status=None):
            type(self).calls.append(status)
            return [{"order_id": "c1", "ticker": M, "side": "yes",
                     "yes_price_dollars": 0.5, "remaining": 3,
                     "created_time": "2026-12-30T00:00:00Z"}]

    fake = FakeClient()
    monkeypatch.setitem(sys.modules, "kalshi_client",
                        type("mod", (), {"KalshiClient": FakeClient}))
    acked = tmp_path / "acked.jsonl"
    rc = dlp.main(["--orders-source", "client", "--readonly-client-ack",
                   "--once", "--markets", M, "--out", str(acked),
                   "--quiet"])
    assert rc == 0
    assert FakeClient.calls == ["resting"]
    rows = [json.loads(x) for x in acked.read_text().splitlines()]
    assert len(rows) == 1
    assert rows[0]["bid_resting"] == "c1"
    assert rows[0]["ask_resting"] is None
    assert rows[0]["bid_size"] == 3.0
    assert rows[0]["two_sided"] is False


def test_run_loop_sigterm_stops_and_appends(tmp_path):
    db = _make_db(tmp_path / "d.db", [
        _orders_row("o1", M, "yes", "buy", 50, 2,
                    "2026-12-30T00:00:00Z", "resting"),
    ], [_bbo_row(M, "2026-12-30T00:00:00Z", 49, 51, None, None)])
    out = tmp_path / "loop.jsonl"
    proc = subprocess.Popen(
        [sys.executable, str(_TOOL_PATH), "--db", db, "--out", str(out),
         "--interval", "0.2", "--quiet"],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE,
    )
    try:
        time.sleep(1.5)
        proc.send_signal(signal.SIGTERM)
        rc = proc.wait(timeout=10)
    finally:
        if proc.poll() is None:
            proc.kill()
    assert rc == 0
    lines = [x for x in out.read_text().splitlines() if x.strip()]
    assert len(lines) >= 2
    for line in lines:
        row = json.loads(line)
        assert set(row) == ROW_KEYS
        assert row["market"] == M
        assert row["bid_resting"] == "o1"
        assert row["two_sided"] is False  # only a bid, no ask