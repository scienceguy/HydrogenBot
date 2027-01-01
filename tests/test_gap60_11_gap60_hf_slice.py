"""Tests for scripts/hf_slice.py (GAP60-11).

Verifies hf_slice: slice aggregation by coin/hour, core logic, boundaries,
pure/mocked fixtures.
Target scope: scripts/hf_slice.py.

Pure fixtures, no live network/keys/services.
"""
import sys
from pathlib import Path
from unittest.mock import patch

import pandas as pd
import pytest

sys.path.insert(0, "/opt/HydrogenBot/scripts")

import hf_slice as hs


# ---------------------------------------------------------------------------
# Fixtures: synthetic trades DataFrame
# ---------------------------------------------------------------------------

def _make_trades_df():
    """Build a small trades DataFrame matching hf_slice expectations."""
    return pd.DataFrame({
        "ticker": ["KXBTC15M"] * 3 + ["KXETH15M"] * 2,
        "yes_win": [1.0, 0.0, 1.0, 1.0, 0.0],
        "net": [0.5, -0.4, 0.6, 0.7, -0.3],
        "entry_ts": [1764720000, 1764720060, 1764720120, 1764720180, 1764720240],
    })


def _make_trades_df_with_coin():
    """Trades DataFrame with pre-extracted coin column."""
    df = _make_trades_df()
    df["coin"] = ["BTC"] * 3 + ["ETH"] * 2
    return df


def _make_compound_result(final=105.0, maxdd=0.05):
    return {"final": final, "maxdd": maxdd}


# ---------------------------------------------------------------------------
# Constants tests
# ---------------------------------------------------------------------------

class TestConstants:
    def test_band(self):
        assert hs.BAND == (97, 98)

    def test_win(self):
        assert hs.WIN == (3, 11)

    def test_start(self):
        assert hs.START == 104.48

    def test_frac(self):
        assert hs.FRAC == 0.10


# ---------------------------------------------------------------------------
# _table tests
# ---------------------------------------------------------------------------

class TestTable:
    def test_table_groups_by_coin(self, monkeypatch, capsys):
        df = _make_trades_df_with_coin()
        call_count = [0]
        def fake_compound(g, start, frac):
            call_count[0] += 1
            return _make_compound_result(final=100.0 + 10 * call_count[0], maxdd=0.02)
        monkeypatch.setattr(hs.S, "_compound", fake_compound, raising=False)
        hs._table(df, "coin", "TEST BY COIN")
        captured = capsys.readouterr()
        out = captured.out
        assert "=== TEST BY COIN ===" in out
        assert "BTC" in out
        assert "ETH" in out

    def test_table_groups_by_hour(self, monkeypatch, capsys):
        df = _make_trades_df_with_coin()
        df["hour"] = [1, 1, 2, 2, 3]
        call_count = [0]
        def fake_compound(g, start, frac):
            call_count[0] += 1
            return _make_compound_result(final=101.0, maxdd=0.01)
        monkeypatch.setattr(hs.S, "_compound", fake_compound, raising=False)
        hs._table(df, "hour", "TEST BY HOUR")
        captured = capsys.readouterr()
        out = captured.out
        assert "=== TEST BY HOUR ===" in out

    def test_table_compound_called_per_group(self, monkeypatch, capsys):
        df = _make_trades_df_with_coin()
        calls = []
        def fake_compound(g, start, frac):
            calls.append((start, frac, len(g)))
            return _make_compound_result(final=100.0, maxdd=0.0)
        monkeypatch.setattr(hs.S, "_compound", fake_compound, raising=False)
        hs._table(df, "coin", "TEST")
        assert len(calls) == 2  # two coin groups
        for start, frac, n in calls:
            assert start == hs.START
            assert frac == hs.FRAC

    def test_table_output_format(self, monkeypatch, capsys):
        df = _make_trades_df_with_coin()
        monkeypatch.setattr(hs.S, "_compound",
                            lambda g, start, frac: _make_compound_result(final=100.0, maxdd=0.01),
                            raising=False)
        hs._table(df, "coin", "FORMAT TEST")
        captured = capsys.readouterr()
        out = captured.out
        # Check header columns present
        assert "slice" in out
        assert "n" in out
        assert "win%" in out
        assert "net_c" in out
        assert "final$" in out
        assert "x" in out

    def test_table_empty_df(self, monkeypatch, capsys):
        df = pd.DataFrame({
            "ticker": [], "yes_win": [], "net": [], "entry_ts": [], "coin": [],
        })
        calls = []
        def fake_compound(g, start, frac):
            calls.append(g)
            return _make_compound_result(final=100.0, maxdd=0.0)
        monkeypatch.setattr(hs.S, "_compound", fake_compound, raising=False)
        hs._table(df, "coin", "EMPTY TEST")
        captured = capsys.readouterr()
        # Empty groupby yields no groups
        assert "=== EMPTY TEST ===" in captured.out


# ---------------------------------------------------------------------------
# main tests (mocked dependencies)
# ---------------------------------------------------------------------------

class TestMain:
    def test_main_runs_with_mocked_sweep(self, monkeypatch, capsys):
        trades_df = _make_trades_df()
        trades_df["hour"] = [1, 1, 2, 2, 3]

        def fake_load_quotes():
            return pd.DataFrame({"ticker": ["KXBTC15M"], "entry_ts": [1764720000]})

        def fake_trades(d, lo, hi, w0, w1, side, taker):
            return trades_df

        def fake_compound(g, start, frac):
            return _make_compound_result(final=105.0, maxdd=0.03)

        monkeypatch.setattr(hs.S, "_load_quotes", fake_load_quotes, raising=False)
        monkeypatch.setattr(hs.S, "_trades", fake_trades, raising=False)
        monkeypatch.setattr(hs.S, "_compound", fake_compound, raising=False)

        hs.main()
        captured = capsys.readouterr()
        out = captured.out
        assert "config band 97-98 min 3-11 YES taker" in out
        assert "POOLED:" in out
        assert "=== by coin ===" in out
        assert "=== by hour (UTC) ===" in out

    def test_main_asserts_non_empty(self, monkeypatch, capsys):
        def fake_load_quotes():
            return pd.DataFrame()

        def fake_trades(d, lo, hi, w0, w1, side, taker):
            return pd.DataFrame()

        def fake_compound(g, start, frac):
            return _make_compound_result(final=100.0, maxdd=0.0)

        monkeypatch.setattr(hs.S, "_load_quotes", fake_load_quotes, raising=False)
        monkeypatch.setattr(hs.S, "_trades", fake_trades, raising=False)
        monkeypatch.setattr(hs.S, "_compound", fake_compound, raising=False)

        with pytest.raises(AssertionError, match="no trades for the best config"):
            hs.main()

    def test_main_coin_extract(self, monkeypatch, capsys):
        trades_df = _make_trades_df()
        def fake_load_quotes():
            return pd.DataFrame()
        def fake_trades(d, lo, hi, w0, w1, side, taker):
            return trades_df
        def fake_compound(g, start, frac):
            return _make_compound_result(final=100.0, maxdd=0.0)
        monkeypatch.setattr(hs.S, "_load_quotes", fake_load_quotes, raising=False)
        monkeypatch.setattr(hs.S, "_trades", fake_trades, raising=False)
        monkeypatch.setattr(hs.S, "_compound", fake_compound, raising=False)
        hs.main()
        captured = capsys.readouterr()
        # Coin extraction from ticker "KXBTC15M" → "BTC", "KXETH15M" → "ETH"
        assert "BTC" in captured.out or "ETH" in captured.out


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
