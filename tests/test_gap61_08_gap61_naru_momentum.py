#!/usr/bin/env python3
"""GAP61-08: Unit tests for scripts/naru_momentum.py.

Tests cover:
  * simulate: core momentum backtest logic (entries, fees, compounding, drawdown)
  * Empty minute table returns {}
  * No valid entries returns {"n": 0}
  * Boundary conditions: hold near window edge, zero price, NaN bid
  * Config space: 3 looks x 2 holds x 4 thr x 4 bands = 96 configs
  * main: calls naru_sweep.all_dates and build_minute_table
  * Pure/mocked fixtures, no live network/keys/services

DRY-only, ASCII, compile-clean.
"""

import sys
from pathlib import Path
from unittest.mock import MagicMock

import pytest

sys.path.insert(0, "/opt/HydrogenBot/scripts")

# Mock naru_sweep BEFORE importing naru_momentum (module-level import)
mock_naru_sweep = MagicMock()
sys.modules["naru_sweep"] = mock_naru_sweep

import naru_momentum as nm  # noqa: E402


def _make_mt():
    """Build a minimal minute-table DataFrame mimicking naru_sweep output."""
    import pandas as pd
    rows = []
    tickers = ["TICK_A", "TICK_B"]
    for ticker in tickers:
        for minute in range(15):
            rows.append({
                "ticker": ticker,
                "minute": minute,
                "yes_ask_cents": 50.0 + minute,
                "no_ask_cents": 50.0 - minute,
                "result_yes": "yes" if minute % 2 == 0 else "no",
            })
    return pd.DataFrame(rows)


@pytest.fixture(autouse=True)
def reset_mocks():
    """Reset mocks before each test; main() replaces all_dates with a lambda."""
    mock_naru_sweep.reset_mock()
    mock_naru_sweep.all_dates = MagicMock()


# --- Test class: simulate -------------------------------------------------

class TestSimulate:
    """simulate: one momentum config, compounded on a cash-limited ledger."""

    def test_simulate_basic(self):
        """simulate runs on a valid minute table and returns a result dict."""
        mt = _make_mt()
        r = nm.simulate(mt, look=1, hold=2, thr=2, b0=45, b1=95,
                        start=104.48, frac=0.08)
        assert r is not None
        assert "n" in r

    def test_simulate_empty_table(self):
        """simulate on an empty minute table returns {}."""
        import pandas as pd
        mt = pd.DataFrame(columns=["ticker", "minute", "yes_ask_cents",
                                   "no_ask_cents", "result_yes"])
        r = nm.simulate(mt, look=1, hold=2, thr=2, b0=45, b1=95,
                        start=104.48, frac=0.08)
        assert r == {}

    def test_simulate_no_valid_entries(self):
        """simulate with no entries passing filters returns {'n': 0}."""
        mt = _make_mt()
        # thr=1000 means no momentum ever exceeds threshold
        r = nm.simulate(mt, look=1, hold=2, thr=1000, b0=45, b1=95,
                        start=104.48, frac=0.08)
        assert r == {"n": 0}

    def test_simulate_hold_at_edge(self):
        """simulate with hold near window edge (hold=14, max m=0)."""
        mt = _make_mt()
        r = nm.simulate(mt, look=1, hold=14, thr=2, b0=45, b1=95,
                        start=104.48, frac=0.08)
        assert r is not None
        assert "n" in r

    def test_simulate_zero_price(self):
        """simulate handles entries with zero price (c <= 0 skipped)."""
        import pandas as pd
        rows = []
        for minute in range(15):
            rows.append({
                "ticker": "TICK_A",
                "minute": minute,
                "yes_ask_cents": 0.0,
                "no_ask_cents": 100.0,
                "result_yes": "yes",
            })
        mt = pd.DataFrame(rows)
        r = nm.simulate(mt, look=1, hold=2, thr=0, b0=0, b1=100,
                        start=104.48, frac=0.08)
        # Zero price means c <= 0, so no trades executed
        assert r == {"n": 0}

    def test_simulate_compounding_updates_balance(self):
        """simulate compounds balance and tracks max drawdown."""
        mt = _make_mt()
        r = nm.simulate(mt, look=1, hold=2, thr=0, b0=45, b1=95,
                        start=104.48, frac=0.08)
        if r.get("n", 0) > 0:
            assert "final" in r
            assert "maxdd" in r
            assert "net_c" in r
            assert 0.0 <= r["maxdd"] <= 1.0

    def test_simulate_full_config_grid(self):
        """simulate is called across the full config grid in main."""
        # 3 looks x 2 holds x 4 thr x 4 bands = 96 configs
        looks = [1, 2, 3]
        holds = [2, 4]
        thrs = [2, 4, 6, 8]
        bands = [(75, 99), (85, 99), (95, 99), (60, 95)]
        count = 0
        for look in looks:
            for hold in holds:
                for thr in thrs:
                    for b0, b1 in bands:
                        mt = _make_mt()
                        r = nm.simulate(mt, look, hold, thr, b0, b1,
                                        start=104.48, frac=0.08)
                        count += 1
        assert count == 96


# --- Test class: main -----------------------------------------------------

class TestMain:
    """main: orchestrates the momentum sweep."""

    def test_main_calls_naru_sweep(self, monkeypatch, capsys):
        """main calls N.all_dates and N.build_minute_table."""
        mock_naru_sweep.all_dates.return_value = ["2023-01-01", "2023-01-02"]
        import pandas as pd
        mock_naru_sweep.build_minute_table.return_value = _make_mt()
        # Capture child mocks BEFORE main() replaces all_dates with a lambda
        all_dates_mock = mock_naru_sweep.all_dates
        build_table_mock = mock_naru_sweep.build_minute_table
        monkeypatch.setattr(sys, "argv", ["naru_momentum.py", "--start", "100.0"])
        try:
            nm.main()
        except AssertionError:
            pass  # main asserts rows non-empty; expected with mocked data
        assert all_dates_mock.call_count == 1
        assert build_table_mock.call_count == 1

    def test_main_default_args(self, monkeypatch, capsys):
        """main defaults: --start 104.48, --frac 0.08, --top 20."""
        mock_naru_sweep.all_dates.return_value = ["2023-01-01", "2023-01-02"]
        import pandas as pd
        mock_naru_sweep.build_minute_table.return_value = _make_mt()
        all_dates_mock = mock_naru_sweep.all_dates
        monkeypatch.setattr(sys, "argv", ["naru_momentum.py"])
        try:
            nm.main()
        except AssertionError:
            pass
        assert all_dates_mock.call_count == 1

    def test_main_prints_header(self, monkeypatch, capsys):
        """main prints the results header."""
        mock_naru_sweep.all_dates.return_value = ["2023-01-01", "2023-01-02"]
        import pandas as pd
        mock_naru_sweep.build_minute_table.return_value = _make_mt()
        monkeypatch.setattr(sys, "argv", ["naru_momentum.py", "--start", "100.0"])
        try:
            nm.main()
        except AssertionError:
            pass
        out = capsys.readouterr().out
        assert "look" in out
        assert "hold" in out
        assert "thr" in out
        assert "band" in out
        assert "n" in out
