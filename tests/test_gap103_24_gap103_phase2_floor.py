#!/usr/bin/env python3
"""GAP103-24: tools/phase2_floor.py - extended audit of the named symbols
(wilson_halfwidth_pp, bucket_kalshi, bucket_poly, read_settlement_tape,
read_buckets, net_per_contract_cents).

DRY-only: synthetic rows/files in tmp_path, read-only DB connections, no live
unit DBs, no network, no keys, no production edits.

Genuine gaps vs tests/test_phase2_floor.py, test_order_bucket_gap7.py,
test_order_bucket_gap8.py and test_poly_orders_bucket_gap4.py:

  * wilson_halfwidth_pp: only the happy path and n<=0 are pinned - not n=1,
    not monotonicity in n, not p symmetry, not z=0, not p=0/1, and the
    documented "~+/-4.6pp at the 100-resolved floor" claim is never checked
    against the formula.
  * bucket_kalshi / bucket_poly: None and non-string inputs, an UPPERCASE
    minute unit in a Poly slug (does not match), asset names with digits
    (\\w includes them), and a partial slug with trailing text.
  * read_settlement_tape: a LIST of patterns (the function supports it and
    only strings are ever passed), a DUPLICATE TICKER ACROSS FILES (the
    dedupe set is global, but only within-file duplicates are pinned), a
    non-dict JSON line carrying the word "settlement" (skipped, not counted
    as unparsed - unparsed means JSON-parse failure only), a file with only
    unparsed lines (its unparsed count is invisible in provenance because
    provenance needs rows), a .jsonl.gz file (matches the default *.jsonl*
    glob but is not a recorder segment name, so it is silently not evidence),
    and settlement rows with a falsy ticker or a non-yes/no result.
  * read_buckets: a tape entry missing "yes"/"no" (the .get defaults are
    never exercised).
  * net_per_contract_cents: positive resolved contracts with a zero net (a
    different branch from the resolved_contracts <= 0 guard) and a negative net.
  * main: a THIRD positional argument (silently ignored - only args[0]/args[1]
    are read).
"""
from __future__ import annotations

import json
import math
import os

import pytest

from tools.phase2_floor import (
    RESOLVED_FLOOR, bucket_kalshi, bucket_poly, net_per_contract_cents,
    read_buckets, read_settlement_tape, wilson_halfwidth_pp)


def _tape_file(path, rows):
    with open(path, "w", encoding="utf-8") as fh:
        for r in rows:
            fh.write(json.dumps(r, separators=(",", ":")) + "\n")


def _settlement(ticker, result, recv_ts=1.0):
    return {"recv_ts": recv_ts, "record_type": "settlement",
            "ticker": ticker, "result": result}


# ---------------------------------------------------------------------------
# wilson_halfwidth_pp - tails, monotonicity, symmetry, z=0, p bounds
# ---------------------------------------------------------------------------

def test_wilson_halfwidth_pp_small_n_is_huge_and_decreases_in_n():
    assert wilson_halfwidth_pp(1, 0.8) == pytest.approx(42.850072302032025)
    assert wilson_halfwidth_pp(2, 0.8) < wilson_halfwidth_pp(1, 0.8)
    assert wilson_halfwidth_pp(10, 0.8) > wilson_halfwidth_pp(100, 0.8)
    assert wilson_halfwidth_pp(100, 0.8) > wilson_halfwidth_pp(10000, 0.8)
    # every value is in pp and stays under 50 for n >= 1 at p=0.8
    assert all(0 < wilson_halfwidth_pp(n, 0.8) < 50
               for n in (1, 2, 5, 10, 100, 1000, 100000))


def test_wilson_halfwidth_pp_symmetric_in_p_and_zero_when_z_is_zero():
    assert wilson_halfwidth_pp(500, 0.2) == pytest.approx(
        wilson_halfwidth_pp(500, 0.8))
    assert wilson_halfwidth_pp(300, 0.8, z=0.0) == 0.0
    # p=0 and p=1 are mirror images too (the margin is symmetric)
    assert wilson_halfwidth_pp(100, 1.0) == pytest.approx(
        wilson_halfwidth_pp(100, 0.0))
    # n <= 0 is nan, not a crash and not 0
    assert math.isnan(wilson_halfwidth_pp(0, 0.8))
    assert math.isnan(wilson_halfwidth_pp(-7, 0.8))


def test_wilson_halfwidth_pp_matches_the_documented_floor_resolution():
    # the prose claims ~+/-4.6pp at the resolution floor (p=0.8); the formula
    # gives 7.7731pp at n=100 (RESOLVED_FLOOR) and 4.5136pp at the 300-fill
    # floor - pin the formula, not the prose
    assert wilson_halfwidth_pp(100, 0.8) == pytest.approx(7.773111673355053)
    assert wilson_halfwidth_pp(300, 0.8) == pytest.approx(4.513603275443079)
    assert RESOLVED_FLOOR == 100
    assert wilson_halfwidth_pp(RESOLVED_FLOOR, 0.8) == pytest.approx(
        wilson_halfwidth_pp(100, 0.8))


# ---------------------------------------------------------------------------
# bucket_kalshi / bucket_poly - None, non-strings, uppercase units, digits
# ---------------------------------------------------------------------------

def test_bucket_kalshi_none_and_non_string():
    assert bucket_kalshi(None) == ""
    assert bucket_kalshi("") == ""
    assert bucket_kalshi("  KXBTC15M-1 ") == "  KXBTC15M"  # no strip
    with pytest.raises(AttributeError):
        bucket_kalshi(123)


def test_bucket_poly_none_uppercase_m_and_digit_asset():
    assert bucket_poly(None) == "POLYUS-OTHER"
    # the recorder's slugs are lowercase-m; an uppercase unit is NOT matched
    assert bucket_poly("cpc-btc-updown-5M") == "POLYUS-OTHER"
    # \\w includes digits and underscores in the asset name
    assert bucket_poly("cpc-crypto2-updown-15m-x") == "POLYUS-CRYPTO215M"
    # a slug with trailing text still matches (search, not fullmatch)
    assert bucket_poly("xx cpc-eth-updown-15m tail") == "POLYUS-ETH15M"


# ---------------------------------------------------------------------------
# read_settlement_tape - patterns, cross-file dupes, unparsed semantics, .gz
# ---------------------------------------------------------------------------

def test_read_settlement_tape_accepts_a_list_of_patterns(tmp_path):
    d1 = tmp_path / "a"
    d2 = tmp_path / "b"
    d1.mkdir()
    d2.mkdir()
    _tape_file(d1 / "2026-12-04.jsonl",
               [_settlement("KXBTC15M-26DEC040900-00", "yes")])
    _tape_file(d2 / "2026-12-05.jsonl",
               [_settlement("KXETH15M-26DEC050900-00", "no")])
    markets, prov = read_settlement_tape([str(d1 / "*.jsonl"),
                                        str(d2 / "*.jsonl")])
    assert markets == {"KXBTC15M": {"markets": 1, "yes": 1, "no": 0},
                       "KXETH15M": {"markets": 1, "yes": 0, "no": 1}}
    assert [p["date"] for p in prov] == ["2026-12-04", "2026-12-05"]
    assert [p["rows"] for p in prov] == [1, 1]


def test_read_settlement_tape_cross_file_duplicate_counts_once(tmp_path):
    d = tmp_path / "tape"
    d.mkdir()
    # the same ticker resolved twice across two recorder restarts/files
    _tape_file(d / "2026-12-04.jsonl",
               [_settlement("KXBTC15M-26DEC040900-00", "yes", 1.0)])
    _tape_file(d / "2026-12-05.jsonl",
               [_settlement("KXBTC15M-26DEC040900-00", "yes", 2.0)])
    markets, prov = read_settlement_tape(str(d / "*.jsonl"))
    assert markets == {"KXBTC15M": {"markets": 1, "yes": 1, "no": 0}}
    assert [p["duplicate"] for p in prov] == [0, 1]
    assert [p["rows"] for p in prov] == [1, 1]  # the repeat is still a row


def test_read_settlement_tape_non_dict_json_line_is_not_unparsed(tmp_path):
    d = tmp_path / "tape"
    d.mkdir()
    (d / "2026-12-04.jsonl").write_text(
        '"settlement"\n'                 # valid JSON, but not a dict
        "not json at all settlement\n"   # a JSON parse failure -> unparsed
        "\n")
    markets, prov = read_settlement_tape(str(d / "*.jsonl"))
    assert markets == {}
    # a file with zero valid rows contributes NO provenance entry at all -
    # the unparsed count is invisible (provenance needs >=1 valid row)
    assert prov == []


def test_read_settlement_tape_file_with_only_unparsed_lines_absent_from_provenance(tmp_path):
    d = tmp_path / "tape"
    d.mkdir()
    (d / "2026-12-04.jsonl").write_text("garbage\nmore garbage\n")
    markets, prov = read_settlement_tape(str(d / "*.jsonl"))
    # the unparsed rows are invisible: provenance needs >=1 valid row
    assert markets == {}
    assert prov == []


def test_read_settlement_tape_gz_is_not_a_tape_segment(tmp_path):
    d = tmp_path / "tape"
    d.mkdir()
    _tape_file(d / "2026-12-04.jsonl.gz",
               [_settlement("KXBTC15M-26DEC040900-00", "yes")])
    # matches the default *.jsonl* glob but the recorder never names it .gz,
    # and _TAPE_NAME_RE rejects it - so it is silently not evidence
    assert read_settlement_tape(str(d / "*.jsonl*")) == ({}, [])


def test_read_settlement_tape_invalid_result_or_falsy_ticker_not_counted(tmp_path):
    d = tmp_path / "tape"
    d.mkdir()
    _tape_file(d / "2026-12-04.jsonl", [
        _settlement("KXBTC15M-26DEC040900-00", "yes"),
        _settlement("KXBTC15M-26DEC040915-15", "no"),
        _settlement("KXBTC15M-26DEC041000-00", "YES"),      # case-sensitive
        _settlement("KXBTC15M-26DEC041015-15", None),       # not yes/no
        _settlement("", "yes"),                             # falsy ticker
        {"recv_ts": 9.0, "record_type": "settlement", "result": "yes"},
    ])
    markets, prov = read_settlement_tape(str(d / "*.jsonl"))
    assert markets == {"KXBTC15M": {"markets": 2, "yes": 1, "no": 1}}
    # invalid rows are not resolutions and not even counted in "rows"
    assert prov[0]["rows"] == 2
    assert prov[0]["distinct"] == 2


# ---------------------------------------------------------------------------
# read_buckets / net_per_contract_cents - partial tape keys, zero/negative net
# ---------------------------------------------------------------------------

def test_read_buckets_tape_entry_with_partial_keys_defaults_zero():
    k = "/nonexistent/kalshi.db"
    b = read_buckets(k, "", {"KXBTC15M": {"markets": 2}})
    assert b["KXBTC15M"]["tape_markets"] == 2
    assert b["KXBTC15M"]["tape_yes"] == 0
    assert b["KXBTC15M"]["tape_no"] == 0
    assert b["KXBTC15M"]["fills"] == 0
    assert b["KXBTC15M"]["resolved"] == 0


def test_net_per_contract_cents_zero_and_negative_with_contracts():
    # resolved_net is in DOLLARS; the function returns cents per contract
    # (100 * dollars / contracts), so -250.0 dollars over 10 contracts is
    # -2500.0 cents, not -25.0
    base = {"resolved_contracts": 10.0, "resolved_net": 0.0}
    assert net_per_contract_cents(base) == 0.0
    assert net_per_contract_cents(
        {"resolved_contracts": 10.0, "resolved_net": -250.0}) == -2500.0
    # the guard is on contracts, not on the net
    assert net_per_contract_cents(
        {"resolved_contracts": 0.0, "resolved_net": 999.0}) == 0.0


def test_main_ignores_a_third_positional_argument(tmp_path, capsys):
    from tools.phase2_floor import main as main_fn
    k = tmp_path / "k.db"
    import sqlite3
    conn = sqlite3.connect(k)
    conn.executescript("CREATE TABLE signals (ts TEXT, ticker TEXT);"
                       "CREATE TABLE orders (ts TEXT, ticker TEXT, side TEXT,"
                       " action TEXT, contracts REAL, price_cents INTEGER,"
                       " order_id TEXT, status TEXT, fees_dollars REAL,"
                       " fill_price_cents INTEGER, outcome_won INTEGER,"
                       " pnl_dollars REAL, settled_at TEXT);")
    conn.execute("INSERT INTO signals VALUES (?,?)",
                 ("2026-12-04T09:00:00+00:00", "KXBTC15M-26DEC040900-00"))
    conn.commit()
    conn.close()
    poly = tmp_path / "p.db"
    conn = sqlite3.connect(poly)
    conn.executescript("CREATE TABLE signals (ts TEXT, ticker TEXT);"
                       "CREATE TABLE poly_fills (ts TEXT, slug TEXT, side TEXT,"
                       " action TEXT, qty REAL, price REAL, fee REAL,"
                       " order_id TEXT, mode TEXT);"
                       "CREATE TABLE poly_settlements (ts TEXT, slug TEXT,"
                       " side TEXT, qty REAL, payout REAL, pnl REAL,"
                       " outcome INTEGER, mode TEXT);")
    conn.commit()
    conn.close()
    assert main_fn(["phase2_floor", str(k), str(poly),
                   "/nonexistent/third.db"]) == 0
    out = capsys.readouterr().out
    assert str(k) in out and str(poly) in out
    assert "third.db" not in out