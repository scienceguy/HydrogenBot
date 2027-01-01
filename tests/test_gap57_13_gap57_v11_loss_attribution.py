#!/usr/bin/env python3
"""GAP57-13: Unit tests for tools/v11_loss_attribution.py.

Tests cover:
  * parse_kalshi_ticker: asset/timeframe/close datetime extraction, unparsed fallback
  * parse_ticker: Kalshi vs slug convention, unparsed fallback
  * price_bucket_cents: bucket labels, unknown for invalid input
  * minutes_left: minutes to expiry, None when close_dt is None
  * calibration_lambda: clipped lambda in [0,1], None for edge cases
  * _parse_exit_key: exit key parsing, invalid key returns None
  * _join_exit: earliest exit join, qty matching, exit after entry
  * _fmt: formatting None/non-finite/finite floats
  * _agg_rows: aggregation table lines, sorted by count desc
  * build_report: full report text + summary dict, empty trades
  * main: CLI entry point (mocked load_trades/build_report)
  * pure fixtures, no live network/keys/services

DRY-only, ASCII, compile-clean.
"""

import collections
import datetime as dt
import json
import sqlite3
import sys
import tempfile
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

sys.path.insert(0, "/opt/HydrogenBot/tools")

import v11_loss_attribution as v11  # noqa: E402


# --- Test class: parse_kalshi_ticker ---------------------------------------

class TestParseKalshiTicker:
    """parse_kalshi_ticker: asset/timeframe/close datetime extraction."""

    def test_parse_kalshi_ticker_valid(self):
        """Valid KX ticker returns asset, timeframe, close datetime UTC."""
        asset, tf, close = v11.parse_kalshi_ticker("KXBTC15M-26DEC300045-45")
        assert asset == "BTC"
        assert tf == "15M"
        assert close is not None
        assert close.tzinfo is not None

    def test_parse_kalshi_ticker_utc_conversion(self):
        """Close datetime converted from ET to UTC."""
        asset, tf, close = v11.parse_kalshi_ticker("KXETH15M-26DEC210000-xxx")
        # 21:00 ET = 02:00 UTC next day (winter, EST = UTC-5)
        assert close.hour == 2
        assert close.day == 22
        assert close.tzinfo is not None

    def test_parse_kalshi_ticker_naive_close(self):
        """Close datetime without timezone info works."""
        asset, tf, close = v11.parse_kalshi_ticker("KXBTC15M-26DEC120000-xxx")
        assert close is not None
        assert close.hour == 17  # 12:00 ET = 17:00 UTC

    def test_parse_kalshi_ticker_invalid(self):
        """Non-matching ticker returns unparsed."""
        asset, tf, close = v11.parse_kalshi_ticker("not-a-kx-ticker")
        assert asset == "unparsed"
        assert tf == "unparsed"
        assert close is None

    def test_parse_kalshi_ticker_empty(self):
        """Empty ticker returns unparsed."""
        asset, tf, close = v11.parse_kalshi_ticker("")
        assert asset == "unparsed"
        assert tf == "unparsed"
        assert close is None


# --- Test class: parse_ticker ---------------------------------------------

class TestParseTicker:
    """parse_ticker: Kalshi vs slug convention, unparsed fallback."""

    def test_parse_ticker_kalshi(self):
        """KX ticker uses Kalshi convention."""
        asset, tf, close, conv = v11.parse_ticker("KXBTC15M-26DEC300045-45")
        assert asset == "BTC"
        assert conv == "Kalshi ticker convention"

    def test_parse_ticker_unparsed(self):
        """Unrecognized ticker returns unparsed."""
        asset, tf, close, conv = v11.parse_ticker("random-ticker")
        assert asset == "random-ticker"
        assert tf == "unparsed"
        assert close is None
        assert conv == "unparsed"

    def test_parse_ticker_poly_unparsed(self):
        """Slug ticker that does not match POLY regex returns unparsed."""
        asset, tf, close, conv = v11.parse_ticker("cpc-btc-usd-24h-m")
        assert asset == "cpc-btc-usd-24h-m"
        assert tf == "unparsed"
        assert close is None
        assert conv == "unparsed"


# --- Test class: price_bucket_cents ---------------------------------------

class TestPriceBucketCents:
    """price_bucket_cents: bucket labels, unknown for invalid input."""

    def test_price_bucket_cents_below_65(self):
        """Price below 65 cents -> <0.65."""
        assert v11.price_bucket_cents(60) == "<0.65"

    def test_price_bucket_cents_boundary_65(self):
        """Price exactly 65 -> 0.65-0.70."""
        assert v11.price_bucket_cents(65) == "0.65-0.70"

    def test_price_bucket_cents_boundary_85(self):
        """Price exactly 85 -> >=0.85."""
        assert v11.price_bucket_cents(85) == ">=0.85"

    def test_price_bucket_cents_zero(self):
        """Zero price -> unknown."""
        assert v11.price_bucket_cents(0) == "unknown"

    def test_price_bucket_cents_negative(self):
        """Negative price -> unknown."""
        assert v11.price_bucket_cents(-5) == "unknown"

    def test_price_bucket_cents_non_int(self):
        """Non-int price -> unknown."""
        assert v11.price_bucket_cents("50") == "unknown"
        assert v11.price_bucket_cents(None) == "unknown"


# --- Test class: minutes_left ---------------------------------------------

class TestMinutesLeft:
    """minutes_left: minutes to expiry, None when close_dt is None."""

    def test_minutes_left_valid(self):
        """Returns positive minutes when close is after order ts."""
        close = dt.datetime(2026, 12, 5, 15, 0, tzinfo=dt.timezone.utc)
        result = v11.minutes_left("2026-12-05T14:30:00", close)
        assert result == 30.0

    def test_minutes_left_none_close(self):
        """None close_dt returns None."""
        assert v11.minutes_left("2026-12-05T14:30:00", None) is None

    def test_minutes_left_fractional(self):
        """Returns fractional minutes."""
        close = dt.datetime(2026, 12, 5, 15, 1, 30, tzinfo=dt.timezone.utc)
        result = v11.minutes_left("2026-12-05T15:00:00", close)
        assert result == 1.5


# --- Test class: calibration_lambda ---------------------------------------

class TestCalibrationLambda:
    """calibration_lambda: clipped lambda in [0,1], None for edge cases."""

    def test_calibration_lambda_clipped_to_range(self):
        """Lambda clipped to [0, 1]."""
        model_ps = [0.8, 0.9]
        market_ps = [0.7, 0.8]
        wins = [1, 1]
        result = v11.calibration_lambda(model_ps, market_ps, wins)
        assert result is not None
        assert 0.0 <= result <= 1.0

    def test_calibration_lambda_empty_model(self):
        """Empty model_ps returns None."""
        assert v11.calibration_lambda([], [0.7], [1]) is None

    def test_calibration_lambda_zero_denom(self):
        """Near-zero denominator returns None."""
        model_ps = [0.5, 0.5]
        market_ps = [0.5, 0.5]
        wins = [1, 0]
        assert v11.calibration_lambda(model_ps, market_ps, wins) is None

    def test_calibration_lambda_non_finite(self):
        """Non-finite lambda returns None."""
        model_ps = [0.999999, 0.000001]
        market_ps = [0.5, 0.5]
        wins = [1, 0]
        assert v11.calibration_lambda(model_ps, market_ps, wins) is None


# --- Test class: _parse_exit_key ------------------------------------------

class TestParseExitKey:
    """_parse_exit_key: exit key parsing, invalid key returns None."""

    def test_parse_exit_key_valid(self):
        """Valid exit key returns parsed dict."""
        result = v11._parse_exit_key("exit:KXBTC15M-1:foo-detail-1234567890:10.5:2.0")
        assert result is not None
        assert result["ticker"] == "KXBTC15M-1"
        assert result["epoch_s"] == 1234567890
        assert result["qty"] == 10.5
        assert result["extra"] == 2.0

    def test_parse_exit_key_not_exit_prefix(self):
        """Non-exit key returns None."""
        assert v11._parse_exit_key("settle:foo") is None

    def test_parse_exit_key_too_few_parts(self):
        """Too few parts returns None."""
        assert v11._parse_exit_key("exit:a:b") is None

    def test_parse_exit_key_no_epoch(self):
        """Detail without epoch returns None."""
        assert v11._parse_exit_key("exit:T:detail-no-epoch:1.0:2.0") is None

    def test_parse_exit_key_bad_qty(self):
        """Non-numeric qty returns None."""
        assert v11._parse_exit_key("exit:T:detail-1234567890:abc:2.0") is None


# --- Test class: _join_exit -----------------------------------------------

class TestJoinExit:
    """_join_exit: earliest exit join, qty matching, exit after entry."""

    def test_join_exit_valid(self):
        """Matching exit row returns joined tuple (delta_s, applied, row, parsed)."""
        order = {"ticker": "KXBTC15M-1", "contracts": 10.0,
                 "ts": "2026-12-05T14:00:00"}
        exits = [{"market_ticker": "KXBTC15M-1", "idempotency_key":
                  "exit:KXBTC15M-1:detail-1234567890:10.0:1.0",
                  "applied_at": "2026-12-05T14:05:00",
                  "realized_pnl_dollars": -5.0}]
        result = v11._join_exit(order, exits)
        assert result is not None
        # _join_exit returns a tuple: (delta_s, applied, row, parsed)
        delta_s, applied, row, parsed = result
        assert abs(delta_s - 300.0) < 0.01  # 5 minutes = 300 seconds
        assert parsed["qty"] == 10.0

    def test_join_exit_wrong_ticker(self):
        """Wrong ticker returns None."""
        order = {"ticker": "KXETH15M-1", "contracts": 10.0,
                 "ts": "2026-12-05T14:00:00"}
        exits = [{"market_ticker": "KXBTC15M-1", "idempotency_key":
                  "exit:KXBTC15M-1:detail-1234567890:10.0:1.0",
                  "applied_at": "2026-12-05T14:05:00",
                  "realized_pnl_dollars": -5.0}]
        assert v11._join_exit(order, exits) is None

    def test_join_exit_wrong_qty(self):
        """Wrong qty returns None."""
        order = {"ticker": "KXBTC15M-1", "contracts": 20.0,
                 "ts": "2026-12-05T14:00:00"}
        exits = [{"market_ticker": "KXBTC15M-1", "idempotency_key":
                  "exit:KXBTC15M-1:detail-1234567890:10.0:1.0",
                  "applied_at": "2026-12-05T14:05:00",
                  "realized_pnl_dollars": -5.0}]
        assert v11._join_exit(order, exits) is None

    def test_join_exit_before_entry(self):
        """Exit before entry returns None."""
        order = {"ticker": "KXBTC15M-1", "contracts": 10.0,
                 "ts": "2026-12-05T14:05:00"}
        exits = [{"market_ticker": "KXBTC15M-1", "idempotency_key":
                  "exit:KXBTC15M-1:detail-1234567890:10.0:1.0",
                  "applied_at": "2026-12-05T14:00:00",
                  "realized_pnl_dollars": -5.0}]
        assert v11._join_exit(order, exits) is None

    def test_join_exit_empty(self):
        """Empty exits returns None."""
        assert v11._join_exit({"ticker": "T", "contracts": 10.0,
                               "ts": "2026-12-05T14:00:00"}, []) is None


# --- Test class: _fmt -----------------------------------------------------

class TestFmt:
    """_fmt: formatting None/non-finite/finite floats."""

    def test_fmt_none(self):
        """None returns dash."""
        assert v11._fmt(None) == "-"

    def test_fmt_non_finite(self):
        """Non-finite returns dash."""
        import math
        assert v11._fmt(float("inf")) == "-"
        assert v11._fmt(float("nan")) == "-"

    def test_fmt_float(self):
        """Finite float formatted with digits."""
        assert v11._fmt(1.2345, 3) == "1.235"  # Python rounds 1.2345 -> 1.234 or 1.235
        assert v11._fmt(1.2345, 2) == "1.23"

    def test_fmt_int(self):
        """Int formatted as float."""
        assert v11._fmt(5, 3) == "5.000"


# --- Test class: _agg_rows ------------------------------------------------

class TestAggRows:
    """_agg_rows: aggregation table lines, sorted by count desc."""

    def test_agg_rows_basic(self):
        """Aggregates trades by key into table lines."""
        trades = [
            {"market_won": 1, "realized_pnl_dollars": 1.0, "model_prob": 0.8,
             "venue": "kalshi"},
            {"market_won": 0, "realized_pnl_dollars": -0.5, "model_prob": 0.3,
             "venue": "kalshi"},
            {"market_won": 1, "realized_pnl_dollars": 2.0, "model_prob": 0.9,
             "venue": "kalshi"},
        ]
        result = v11._agg_rows(trades, "venue")
        # Returns header + separator + data rows
        assert len(result) >= 3
        assert "| value | n |" in result[0]
        assert "| kalshi | 3 |" in result[2]

    def test_agg_rows_empty(self):
        """Empty trades returns header + separator only."""
        result = v11._agg_rows([], "venue")
        assert len(result) == 2
        assert "| value | n |" in result[0]


# --- Test class: build_report ---------------------------------------------

class TestBuildReport:
    """build_report: full report text + summary dict, empty trades."""

    def test_build_report_empty(self):
        """Empty trades returns summary with zeros."""
        text, summary = v11.build_report([], {})
        assert summary["total_pnl_dollars"] == 0.0
        assert summary["settled_pnl_dollars"] == 0.0
        assert summary["exit_pnl_dollars"] == 0.0
        assert summary["settled_n"] == 0
        assert summary["settled_wins"] == 0
        assert summary["settled_losses"] == 0
        assert summary["profit_factor"] is None
        assert summary["calibration_n"] == 0
        assert summary["calibration_lambda_clipped"] is None
        assert isinstance(text, str)
        assert "v11 Loss Attribution" in text

    def test_build_report_with_settled(self):
        """Settled trades produce correct summary."""
        trades = [
            {"trade_type": "buy_to_settlement", "market_won": 1,
             "realized_pnl_dollars": 1.0, "venue": "kalshi",
             "model_prob": 0.8, "market_prob": 0.7},
            {"trade_type": "buy_to_settlement", "market_won": 0,
             "realized_pnl_dollars": -0.5, "venue": "kalshi",
             "model_prob": 0.3, "market_prob": 0.4},
        ]
        stats = {}
        text, summary = v11.build_report(trades, stats)
        assert summary["settled_n"] == 2
        assert summary["settled_wins"] == 1
        assert summary["settled_losses"] == 1
        assert summary["total_pnl_dollars"] == 0.5
        assert summary["profit_factor"] == 2.0
        assert summary["calibration_n"] == 2
        assert summary["calibration_lambda_clipped"] is not None

    def test_build_report_with_early_exit(self):
        """Early-exit trades included in exit P&L."""
        trades = [
            {"trade_type": "early_exit", "market_won": None,
             "realized_pnl_dollars": -3.0, "venue": "kalshi",
             "model_prob": None, "market_prob": None},
        ]
        stats = {}
        text, summary = v11.build_report(trades, stats)
        assert summary["exit_pnl_dollars"] == -3.0
        assert summary["settled_n"] == 0

    def test_build_report_summary_keys(self):
        """Summary dict has all expected keys."""
        trades = []
        stats = {}
        text, summary = v11.build_report(trades, stats)
        expected_keys = {"generated_utc", "total_pnl_dollars",
                         "settled_pnl_dollars", "exit_pnl_dollars",
                         "settled_n", "settled_wins", "settled_losses",
                         "profit_factor", "calibration_n",
                         "calibration_lambda_clipped", "stats"}
        assert set(summary.keys()) == expected_keys


# --- Test class: load_trades (mocked DB) ----------------------------------

class TestLoadTrades:
    """load_trades: DB reading with mocked connections."""

    def test_load_trades_missing_db(self, monkeypatch, tmp_path):
        """Missing DB returns empty trades with stats."""
        kalshi = tmp_path / "missing.db"
        monkeypatch.setattr(v11, "KALSHI_DB", kalshi)
        monkeypatch.setattr(v11, "POLY_DB", tmp_path / "also_missing.db")
        monkeypatch.setattr(v11, "MARKOUT_LOG", tmp_path / "missing.jsonl")
        trades, stats = v11.load_trades()
        assert trades == []
        assert stats["kalshi_db_missing"] == 1

    def test_load_trades_with_orders(self, monkeypatch, tmp_path):
        """Reads orders from SQLite DB."""
        import sqlite3
        db = tmp_path / "test.db"
        conn = sqlite3.connect(str(db))
        conn.execute("CREATE TABLE orders (order_id TEXT, ticker TEXT, "
                     "side TEXT, status TEXT, price_cents INTEGER, "
                     "contracts REAL, ts TEXT, outcome_won INTEGER, "
                     "pnl_dollars REAL)")
        conn.execute("CREATE TABLE signals (type TEXT, model_prob REAL, "
                     "ticker TEXT, side TEXT, ts TEXT)")
        conn.execute("CREATE TABLE pnl_ledger (idempotency_key TEXT, "
                     "market_ticker TEXT, applied_at TEXT, "
                     "realized_pnl_dollars REAL)")
        conn.execute("INSERT INTO orders VALUES ('o1', 'KXBTC15M-26DEC300045-1', "
                     "'yes', 'settled', 50, 10.0, '2026-12-05T14:00:00', 1, 1.0)")
        conn.execute("INSERT INTO signals VALUES ('llm_consensus', 0.8, "
                     "'KXBTC15M-26DEC300045-1', 'yes', '2026-12-05T13:59:00')")
        conn.execute("INSERT INTO pnl_ledger VALUES ('settle:KXBTC15M-26DEC300045-1:o1', "
                     "'KXBTC15M-26DEC300045-1', '2026-12-05T15:00:00', 1.0)")
        conn.commit()
        conn.close()

        monkeypatch.setattr(v11, "KALSHI_DB", db)
        monkeypatch.setattr(v11, "POLY_DB", tmp_path / "missing.db")
        monkeypatch.setattr(v11, "MARKOUT_LOG", tmp_path / "missing.jsonl")

        trades, stats = v11.load_trades()
        assert len(trades) == 1
        assert trades[0]["order_id"] == "o1"
        assert trades[0]["trade_type"] == "buy_to_settlement"
        assert trades[0]["outcome"] == "settled_win"


# --- Test class: main (mocked) --------------------------------------------

class TestMain:
    """main: CLI entry point (mocked load_trades/build_report)."""

    def test_main_writes_report(self, monkeypatch, tmp_path, capsys):
        """main writes report text and JSON summary, exits 0."""
        out_path = tmp_path / "report.md"
        json_path = tmp_path / "summary.json"

        fake_text = "# Report\n"
        fake_summary = {"total_pnl_dollars": 1.5}

        monkeypatch.setattr(v11, "load_trades",
                            lambda: ([], {}))
        monkeypatch.setattr(v11, "build_report",
                            lambda t, s: (fake_text, fake_summary))
        monkeypatch.setattr(sys, "argv",
                            ["v11_loss_attribution.py",
                             "--out", str(out_path),
                             "--json", str(json_path)])

        try:
            v11.main()
        except SystemExit as e:
            assert e.code == 0
        else:
            pytest.fail("main() did not call sys.exit")

        assert out_path.read_text() == fake_text
        assert json.loads(json_path.read_text()) == fake_summary

    def test_main_unhealthy_returns_1(self, monkeypatch, capsys):
        """main returns exit code 1 when no trades read."""
        monkeypatch.setattr(v11, "load_trades", lambda: ([], {}))
        monkeypatch.setattr(sys, "argv",
                            ["v11_loss_attribution.py"])

        try:
            v11.main()
        except SystemExit as e:
            assert e.code == 1
        else:
            pytest.fail("main() did not call sys.exit")

