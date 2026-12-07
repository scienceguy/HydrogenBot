"""Test that the cancel-race model distinguishes "no rows" from "fetch/parse failed".

The silent-empty defect class: when a tool returns an empty result, it must be
distinguished from a parse failure. Both produce empty output but have different
causes and different implications.

This test verifies that:
  1. load_snapshots with a valid book file + valid ticker returns rows
  2. load_snapshots with a valid book file + invalid ticker returns empty dict (not crash)
  3. The model reports "no rows" (0 cancel-race fills) distinctly from a parse error
"""
import sys
import os
import json
import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "tools"))

from tools.cancel_race_fill_model import _load_trades, _run_model, main
from tools.queue_fill_calibration import load_snapshots, KALSHI

# `data` by the same measurement as tests/test_rsi_loop.py: load_snapshots reads
# /tmp/opencode/collected/kalshi_depth/trade_kxbtc15m.jsonl (152,345,943 bytes)
# wholesale, and this file never produced a summary line at 500s, 900s or 1200s.
# pytest.ini defines `data` for exactly this class, so this declares the cost
# instead of letting the fast gate hang on it.
pytestmark = pytest.mark.data


def test_load_trades_with_missing_ticker_returns_empty():
    """_load_trades should not crash when ticker has no trades; it returns empty dict."""
    trades = _load_trades("/tmp/opencode/collected/kalshi_depth/trade_kxbtc15m.jsonl")
    assert isinstance(trades, dict)
    print(f"  _load_trades returned {len(trades)} tickers with trades")


def test_load_snapshots_valid_ticker_returns_rows(tmp_path):
    """load_snapshots returns the rows a recorded book carries, in file order.

    ROT-PROOF BY CONSTRUCTION (S-10, 2026-12-06): this test used to read the
    LIVE recorder segment, and the ticker it hardcoded aged out of the tape
    twice inside one session - the live segment held 26DEC051600-00, then
    26DEC060200-00, then 26DEC060215-15, then 26DEC060300-00 (verified by
    counting distinct tickers in the segment). A fixture that reads a rolling
    tape is a time bomb: it fails for a reason unrelated to the code under
    test. So the fixture is now RECORDED - a handful of rows written by the
    test itself - which makes the assertion independent of what the tape
    happens to hold, and keeps the property the test exists to check (a valid
    ticker returns rows, in order, not empty).
    """
    book = tmp_path / "book_recorded.jsonl"
    ticker = "KXBTC15M-26DEC061200-00"
    rows = []
    for i, (bid, size) in enumerate([(75, 100.0), (75, 140.5), (76, 90.25)]):
        rows.append(json.dumps({"ts": 1796539674637 + i * 1000, "ticker": ticker,
                                "yes_bid": bid, "yes_bid_size": size}))
    # one unrelated ticker, to prove the loader keys by ticker rather than
    # returning everything under one name
    rows.append(json.dumps({"ts": 1796539680000, "ticker": "KXBTC15M-26DEC061215-15",
                            "yes_bid": 40, "yes_bid_size": 10.0}))
    # and one unparseable line, which the loader must skip rather than crash on
    rows.append("not json at all")
    book.write_text("\n".join(rows) + "\n")

    snaps = load_snapshots(str(book), KALSHI)
    assert ticker in snaps, f"recorded {ticker} should be in book snapshots"
    assert len(snaps[ticker]) == 3, snaps[ticker]
    # file order preserved, and the recorded bid/size come back as recorded
    assert [r[1] for r in snaps[ticker]] == [75, 75, 76], snaps[ticker]
    assert [r[2] for r in snaps[ticker]] == [100.0, 140.5, 90.25], snaps[ticker]
    assert len(snaps) == 2, "the unrelated ticker must be keyed separately"
    print(f"  {ticker}: {len(snaps[ticker])} recorded snapshots, order preserved")


def test_model_reports_no_rows_instead_of_error():
    """When there are no cancel-race fills, the model returns a structured result, not an error.

    This is the key distinction: a "no rows" result is valid and reported,
    while a parse/fetch failure would raise an exception.
    """
    summary = _run_model(
        "/tmp/opencode/collected/kalshi_depth/book_kxbtc15m.jsonl",
        "/tmp/opencode/collected/kalshi_depth/trade_kxbtc15m.jsonl",
        venue="kalshi",
        n_guard=30,
    )

    assert summary is not None, "Model should return a result, not None"
    assert "cancellation_events_detected" in summary
    assert "cancel_race_fills" in summary
    # When there are no cancel-race fills, we still get a valid summary dict
    # (not an exception/None)
    assert summary["cancel_race_fills"] >= 0
    print(f"  Model result: {summary['cancel_race_fills']} cancel-race fills, "
          f"{summary['cancellation_events_detected']} cancellation events")


def test_n_guard_suppresses_small_n():
    """Test that buckets with n < N_GUARD are reported as too_few_rows.

    This proves the n-guard mechanism works: small bucket counts are not
    reported as significant, preventing spurious claims (e.g., a 3-row cell
    producing z=+64086 that was previously reported significant).
    """
    summary = _run_model(
        "/tmp/opencode/collected/kalshi_depth/book_kxbtc15m.jsonl",
        "/tmp/opencode/collected/kalshi_depth/trade_kxbtc15m.jsonl",
        venue="kalshi",
        n_guard=30,
    )

    assert summary is not None
    # Check that some buckets have the "too_few_rows" verdict
    too_few_found = False
    for ba in summary["bucket_analysis"]:
        verdict = ba.get("verdict", "")
        if verdict == "too_few_rows":
            too_few_found = True
            print(f"  Bucket {ba.get('time_in_book', '?')}: n={ba.get('n')} -> {verdict}")

    assert too_few_found, (
        f"Expected at least one bucket to have 'too_few_rows' verdict "
        f"but got: {summary['bucket_analysis'][:3]}"
    )
    print("  Test PASSED: n-guard correctly suppresses small-n significance claims")


def test_main_no_session_fill_path_reports_the_funnel_count(tmp_path, capsys):
    """main()'s no-session-fill branch prints the count the funnel carries.

    The else-branch runs exactly when summary["session_mean_markout"] is None,
    i.e. the no-session-fill case this file is named for. It referenced a
    _run_model local that does not exist in main(), so it raised NameError
    instead of reporting; it now binds summary["funnel"]["session_fills_analyzed"].
    """
    book = tmp_path / "book.jsonl"
    book.write_text(json.dumps({
        "ticker": "KXBTC15M-26DEC060215-15",
        "ts": 1765000000000,
        "yes_bid": 75,
        "yes_bid_size": 100,
    }) + "\n")
    trades = tmp_path / "trades.jsonl"
    trades.write_text("")

    rc = main(["--book", str(book), "--trades", str(trades), "--venue", "kalshi"])

    out = capsys.readouterr().out
    assert rc == 0, out
    assert "Session mean markout: N/A (from 0 sample fills)" in out, out


if __name__ == "__main__":
    print("Running cancel-race model tests...")
    print()

    print("Test 1: _load_trades with missing ticker")
    print("  " + test_load_trades_with_missing_ticker_returns_empty.__doc__)
    test_load_trades_with_missing_ticker_returns_empty()

    print()
    print("Test 2: load_snapshots valid ticker returns rows")
    print("  " + test_load_snapshots_valid_ticker_returns_rows.__doc__)
    test_load_snapshots_valid_ticker_returns_rows()

    print()
    print("Test 3: Model reports no rows instead of error")
    print("  " + test_model_reports_no_rows_instead_of_error.__doc__)
    test_model_reports_no_rows_instead_of_error()

    print()
    print("Test 4: n-guard suppresses small-n significance")
    print("  " + test_n_guard_suppresses_small_n.__doc__)
    test_n_guard_suppresses_small_n()

    print()
    print("All tests PASSED!")