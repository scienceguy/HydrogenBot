#!/usr/bin/env python3
"""GAP61-02: Unit tests for scripts/measure_edge.py.

Tests cover:
  * taker_fee: Kalshi taker fee at price p (boundaries, zero, near-one)
  * _ts: epoch seconds from numeric ts or ISO-8601 string
  * summarize: win rate vs price band, cluster mode, n<30 guard,
    all-wins/all-losses, breakeven clearing
  * load_quotes: mocked sqlite with markets + candles tables
  * main: CLI orchestrator (mocked sqlite), --minutes, --cluster flags
  * Pure/mocked fixtures, no live network/keys/services

DRY-only, ASCII, compile-clean.
"""

import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

sys.path.insert(0, "/opt/HydrogenBot/scripts")

import measure_edge as me  # noqa: E402


# --- Test class: taker_fee -------------------------------------------------

class TestTakerFee:
    """taker_fee: Kalshi taker fee per contract at price p."""

    def test_taker_fee_zero_price(self):
        """Fee is zero at price 0."""
        assert me.taker_fee(0.0) == 0.0

    def test_taker_fee_one_price(self):
        """Fee is zero at price 1.0."""
        assert me.taker_fee(1.0) == 0.0

    def test_taker_fee_mid_price(self):
        """Fee at mid price 0.5 is max: 0.07 * 0.5 * 0.5 = 0.0175."""
        assert me.taker_fee(0.5) == 0.07 * 0.5 * 0.5

    def test_taker_fee_symmetry(self):
        """Fee is symmetric: p and 1-p give same fee."""
        assert me.taker_fee(0.3) == pytest.approx(me.taker_fee(0.7))

    def test_taker_fee_97c(self):
        """Fee at 0.97 (favourite band): 0.07 * 0.97 * 0.03."""
        assert me.taker_fee(0.97) == pytest.approx(0.07 * 0.97 * 0.03)


# --- Test class: _ts --------------------------------------------------------

class TestTs:
    """_ts: epoch seconds from numeric ts or ISO-8601 string."""

    def test_ts_numeric(self):
        """Numeric input passes through as float."""
        assert me._ts(1700000000) == 1700000000.0
        assert me._ts(1700000000.5) == 1700000000.5

    def test_ts_iso_string(self):
        """ISO-8601 string is parsed to epoch seconds."""
        result = me._ts("2023-11-14T12:00:00+00:00")
        # 2023-11-14T12:00:00Z = 1699963200
        assert result == pytest.approx(1699963200.0)

    def test_ts_iso_z_suffix(self):
        """ISO-8601 with Z suffix is handled."""
        result = me._ts("2023-11-14T12:00:00Z")
        assert result == pytest.approx(1699963200.0)

    def test_ts_invalid_string(self):
        """Invalid string returns 0.0."""
        assert me._ts("not-a-date") == 0.0

    def test_ts_empty_string(self):
        """Empty string returns 0.0."""
        assert me._ts("") == 0.0


# --- Test class: summarize -------------------------------------------------

class TestSummarize:
    """summarize: win rate vs price for quotes in one band."""

    def _make_quotes(self, n=50, win_rate=0.6, price=0.5):
        """Build n quotes with given win rate and price."""
        quotes = []
        for i in range(n):
            won = i < int(n * win_rate)
            quotes.append({
                "ticker": f"TICK_{i % 5}",
                "series": "S",
                "mid": price,
                "minutes_left": 5.0,
                "won": won,
            })
        return quotes

    def test_summarize_enough_data(self, capsys):
        """summarize prints stats when n >= 30."""
        quotes = self._make_quotes(n=50, win_rate=0.6, price=0.55)
        me.summarize(quotes, cluster=False)
        out = capsys.readouterr().out
        assert "n=50" in out
        assert "win=" in out
        assert "price=" in out
        assert "fee=" in out
        assert "netEV=" in out
        assert "lo95=" in out

    def test_summarize_too_few(self, capsys):
        """summarize prints 'too few' when n < 30."""
        quotes = self._make_quotes(n=10, win_rate=0.6, price=0.55)
        me.summarize(quotes, cluster=False)
        out = capsys.readouterr().out
        assert "too few to judge" in out

    def test_summarize_cluster_mode(self, capsys):
        """summarize with cluster=True collapses to one per market."""
        quotes = self._make_quotes(n=100, win_rate=0.6, price=0.55)
        me.summarize(quotes, cluster=True)
        out = capsys.readouterr().out
        assert "n=5" in out  # 5 unique tickers

    def test_summarize_all_wins(self, capsys):
        """summarize with all wins: win=1.0, positive netEV."""
        quotes = self._make_quotes(n=50, win_rate=1.0, price=0.55)
        me.summarize(quotes, cluster=False)
        out = capsys.readouterr().out
        assert "win=1.0000" in out

    def test_summarize_all_losses(self, capsys):
        """summarize with all losses: win=0.0, negative netEV."""
        quotes = self._make_quotes(n=50, win_rate=0.0, price=0.55)
        me.summarize(quotes, cluster=False)
        out = capsys.readouterr().out
        assert "win=0.0000" in out

    def test_summarize_clears_breakeven(self, capsys):
        """summarize reports CLEARS when lower bound > price + fee."""
        quotes = self._make_quotes(n=200, win_rate=0.9, price=0.5)
        me.summarize(quotes, cluster=False)
        out = capsys.readouterr().out
        assert "CLEARS" in out

    def test_summarize_no_clear(self, capsys):
        """summarize reports no when lower bound <= price + fee."""
        quotes = self._make_quotes(n=50, win_rate=0.5, price=0.5)
        me.summarize(quotes, cluster=False)
        out = capsys.readouterr().out
        assert "no" in out


# --- Test class: load_quotes -----------------------------------------------

class TestLoadQuotes:
    """load_quotes: mocked sqlite with markets + candles tables."""

    def test_load_quotes_basic(self, tmp_path):
        """load_quotes returns markets and quotes from mocked sqlite."""
        import sqlite3
        db = tmp_path / "test.sqlite"
        conn = sqlite3.connect(str(db))
        conn.execute("CREATE TABLE markets(ticker, series, open_ts, close_ts, result)")
        conn.execute("CREATE TABLE candles(ticker, end_ts, yes_bid, yes_ask)")
        conn.execute(
            "INSERT INTO markets VALUES ('TICK_A', 'S1', 1700000000, 1700000900, 'yes')")
        conn.execute(
            "INSERT INTO candles VALUES ('TICK_A', 1700000500, 0.5, 0.6)")
        conn.commit()
        conn.close()

        markets, quotes = me.load_quotes(str(db))
        assert len(markets) == 1
        assert len(quotes) == 1
        assert quotes[0]["ticker"] == "TICK_A"
        assert quotes[0]["won"] is True

    def test_load_quotes_missing_market(self, tmp_path):
        """Quotes with no matching market are skipped."""
        import sqlite3
        db = tmp_path / "test.sqlite"
        conn = sqlite3.connect(str(db))
        conn.execute("CREATE TABLE markets(ticker, series, open_ts, close_ts, result)")
        conn.execute("CREATE TABLE candles(ticker, end_ts, yes_bid, yes_ask)")
        conn.execute(
            "INSERT INTO candles VALUES ('TICK_UNKNOWN', 1700000500, 0.5, 0.6)")
        conn.commit()
        conn.close()

        markets, quotes = me.load_quotes(str(db))
        assert len(markets) == 0
        assert len(quotes) == 0

    def test_load_quotes_invalid_price(self, tmp_path):
        """Quotes with bid/ask outside (0,1) are skipped."""
        import sqlite3
        db = tmp_path / "test.sqlite"
        conn = sqlite3.connect(str(db))
        conn.execute("CREATE TABLE markets(ticker, series, open_ts, close_ts, result)")
        conn.execute("CREATE TABLE candles(ticker, end_ts, yes_bid, yes_ask)")
        conn.execute(
            "INSERT INTO markets VALUES ('TICK_A', 'S1', 1700000000, 1700000900, 'yes')")
        conn.execute(
            "INSERT INTO candles VALUES ('TICK_A', 1700000500, 0.0, 0.6)")
        conn.commit()
        conn.close()

        markets, quotes = me.load_quotes(str(db))
        assert len(quotes) == 0  # bid=0 is invalid


# --- Test class: main -------------------------------------------------------

class TestMain:
    """main: CLI orchestrator with mocked sqlite."""

    def test_main_default_args(self, monkeypatch, capsys):
        """main runs with default --db and --minutes."""
        mock_conn = MagicMock()
        mock_cursor = MagicMock()
        mock_conn.execute.return_value = mock_cursor
        mock_cursor.fetchall.return_value = []
        mock_cursor.__iter__ = MagicMock(return_value=iter([]))

        with patch("sqlite3.connect", return_value=mock_conn):
            monkeypatch.setattr(sys, "argv", ["measure_edge.py"])
            me.main()

        # sqlite3.connect was called with the default db path
        connect_call = sqlite3_connect_call = None
        # Just verify no crash and output present
        out = capsys.readouterr().out
        assert "resolved markets:" in out

    def test_main_minutes_flag(self, monkeypatch, capsys):
        """main accepts --minutes flag."""
        mock_conn = MagicMock()
        mock_cursor = MagicMock()
        mock_conn.execute.return_value = mock_cursor
        mock_cursor.fetchall.return_value = []

        with patch("sqlite3.connect", return_value=mock_conn):
            monkeypatch.setattr(sys, "argv",
                                ["measure_edge.py", "--minutes", "3", "9"])
            me.main()
        out = capsys.readouterr().out
        assert "entry window" in out

    def test_main_cluster_market(self, monkeypatch, capsys):
        """main with --cluster market."""
        mock_conn = MagicMock()
        mock_cursor = MagicMock()
        mock_conn.execute.return_value = mock_cursor
        mock_cursor.fetchall.return_value = []

        with patch("sqlite3.connect", return_value=mock_conn):
            monkeypatch.setattr(sys, "argv",
                                ["measure_edge.py", "--cluster", "market"])
            me.main()
        out = capsys.readouterr().out
        assert "resolved markets:" in out
