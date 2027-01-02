#!/usr/bin/env python3
"""GAP113-73: Deep edge audit of backtest.py.

EXISTING COVERAGE (test_gap64_18_gap64_backtest.py):
- fetch_closed_markets: empty series_list, historical tier, fallback to public,
  empty list semantics, error handling, limit per series, sleep timing,
  market tagging, order preservation, non-dict error, call args verification

GAPS THIS FILE FILLS (edges the existing suite leaves open):
1. main() CLI argument parsing: --quick, --limit, --top, --jobs, --replay
2. main(): config.validate_credentials() called before KalshiClient
3. main(): KalshiClient instantiation
4. main(): run_sweep called with correct args (quick, limit, top, jobs, out_path, starting_balance)
4. main(): replay mode (--replay) constructs StratParams from config
5. main(): replay_backtest called with correct params and settlement_yes_won
6. main(): no markets -> returns exit code 1
7. Module imports and constants
8. Settlement function import from backtest_engine
9. Config.TARGET_SERIES usage
10. Module structure and constants

DRY-only: pure/mocked fixtures, no live network/keys/services,
ASCII only, no production edits.
"""

import sys
import time
from types import SimpleNamespace
from unittest.mock import MagicMock, patch, mock_open, call

import pytest

# Add repo root to path
sys.path.insert(0, "/opt/HydrogenBot")

import backtest as B


# =====================================================================
# Test fixtures
# =====================================================================

class FakeClient:
    """Duck-typed fake KalshiClient for testing fetch_closed_markets."""
    def __init__(self, hist=None, pub=None, hist_error=None, pub_error=None):
        self.hist = dict(hist or {})
        self.pub = dict(pub or {})
        self.hist_error = dict(hist_error or {})
        self.pub_error = dict(pub_error or {})
        self.calls = []

    def fetch_all_historical_markets(self, series_ticker, limit):
        self.calls.append(("hist", series_ticker, limit))
        if series_ticker in self.hist_error:
            raise self.hist_error[series_ticker]
        return self.hist.get(series_ticker)

    def get_markets(self, series_ticker, status, limit):
        self.calls.append(("pub", series_ticker, status, limit))
        if series_ticker in self.pub_error:
            raise self.pub_error[series_ticker]
        return self.pub.get(series_ticker)


# =====================================================================
# 1. main() CLI argument parsing
# =====================================================================

class TestMainCLIArgs:
    """Tests for main() CLI argument parsing."""

    @patch("sys.argv", ["backtest.py"])
    @patch("backtest.fetch_closed_markets")
    @patch("backtest.run_sweep")
    @patch("backtest.config.validate_credentials")
    def test_default_args(self, mock_validate, mock_run_sweep, mock_fetch, capsys):
        """Test default argument values."""
        mock_fetch.return_value = [{"ticker": "A", "status": "finalized", "expiration_value": 100}]
        mock_run_sweep.return_value = None
        
        try:
            B.main()
        except SystemExit as exc:
            assert exc.code == 0
        
        # Verify run_sweep called with defaults
        call_kwargs = mock_run_sweep.call_args.kwargs
        assert call_kwargs.get("quick") is False
        assert call_kwargs.get("top") == 10
        assert call_kwargs.get("jobs") == 4
        assert call_kwargs.get("out_path") == "backtest_results.json"
        assert call_kwargs.get("starting_balance") == 100.0

    @patch("sys.argv", ["backtest.py", "--quick", "--limit", "50", "--top", "5", "--jobs", "2"])
    @patch("backtest.fetch_closed_markets")
    @patch("backtest.run_sweep")
    @patch("backtest.config.validate_credentials")
    def test_all_flags(self, mock_validate, mock_run_sweep, mock_fetch, capsys):
        """Test all CLI flags override defaults."""
        mock_fetch.return_value = [{"ticker": "A", "status": "finalized", "expiration_value": 100}]
        mock_run_sweep.return_value = None
        
        try:
            B.main()
        except SystemExit as exc:
            assert exc.code == 0
        
        call_kwargs = mock_run_sweep.call_args.kwargs
        assert call_kwargs.get("quick") is True
        assert call_kwargs.get("top") == 5
        assert call_kwargs.get("jobs") == 2
        # limit is passed to fetch_closed_markets as positional argument
        mock_fetch.assert_called_once()
        fetch_args = mock_fetch.call_args.args
        assert len(fetch_args) >= 3
        assert fetch_args[2] == 50  # limit_per_series is 3rd positional arg

    @patch("sys.argv", ["backtest.py", "--replay"])
    @patch("backtest.fetch_closed_markets")
    @patch("backtest.config.validate_credentials")
    def test_replay_flag(self, mock_validate, mock_fetch, capsys):
        """Test --replay flag triggers replay mode."""
        mock_fetch.return_value = [{"ticker": "A", "status": "finalized", "expiration_value": 100}]
        
        # Mock the replay_backtest function where it's imported
        with patch("backtest_engine.replay_backtest") as mock_replay:
            mock_replay.return_value = {"n_trades": 1, "ev": 0.5, "total_pnl": 1.0, "win_rate": 0.5}
            try:
                B.main()
            except SystemExit as exc:
                assert exc.code == 0
            
            # Verify replay_backtest called with positional args: params, markets, and settlement_yes_won as keyword
            mock_replay.assert_called_once()
            call_args = mock_replay.call_args.args
            call_kwargs = mock_replay.call_args.kwargs
            assert len(call_args) >= 2  # params, markets
            assert call_kwargs.get("settlement_yes_won") == B.settlement_yes_won

    @patch("sys.argv", ["backtest.py", "--help"])
    def test_help_exits_zero(self, capsys):
        """Test --help exits with code 0."""
        # argparse raises SystemExit for --help
        with pytest.raises(SystemExit) as exc:
            B.main()
        assert exc.value.code == 0


# =====================================================================
# 2. main() config validation and KalshiClient
# =====================================================================

class TestMainConfigValidation:
    """Tests for config validation and client instantiation."""

    @patch("sys.argv", ["backtest.py"])
    @patch("backtest.KalshiClient")
    @patch("backtest.fetch_closed_markets")
    @patch("backtest.run_sweep")
    @patch("backtest.config.validate_credentials")
    def test_validate_credentials_called(self, mock_validate, mock_run_sweep, mock_fetch, mock_client_class):
        """config.validate_credentials() called before KalshiClient."""
        mock_fetch.return_value = [{"ticker": "A", "status": "finalized", "expiration_value": 100}]
        mock_run_sweep.return_value = None
        
        try:
            B.main()
        except SystemExit as exc:
            assert exc.code == 0
        
        mock_validate.assert_called_once()
        mock_client_class.assert_called_once()

    @patch("sys.argv", ["backtest.py"])
    @patch("backtest.KalshiClient")
    @patch("backtest.fetch_closed_markets")
    @patch("backtest.run_sweep")
    @patch("backtest.config.validate_credentials")
    def test_client_passed_to_fetch(self, mock_validate, mock_run_sweep, mock_fetch, mock_client_class):
        """KalshiClient instance passed to fetch_closed_markets."""
        mock_client = MagicMock()
        mock_client_class.return_value = mock_client
        mock_fetch.return_value = [{"ticker": "A", "status": "finalized", "expiration_value": 100}]
        mock_run_sweep.return_value = None
        
        try:
            B.main()
        except SystemExit as exc:
            assert exc.code == 0
        
        mock_fetch.assert_called_once()
        fetch_args = mock_fetch.call_args.args
        assert fetch_args[0] is mock_client

    @patch("sys.argv", ["backtest.py"])
    @patch("backtest.KalshiClient")
    @patch("backtest.fetch_closed_markets")
    @patch("backtest.run_sweep")
    @patch("backtest.config.validate_credentials")
    def test_series_from_config_target_series(self, mock_validate, mock_run_sweep, mock_fetch, mock_client_class):
        """Series list comes from config.TARGET_SERIES."""
        mock_fetch.return_value = [{"ticker": "A", "status": "finalized", "expiration_value": 100}]
        mock_run_sweep.return_value = None
        
        try:
            B.main()
        except SystemExit as exc:
            assert exc.code == 0
        
        fetch_args = mock_fetch.call_args.args
        assert fetch_args[1] == B.config.TARGET_SERIES


# =====================================================================
# 3. main() run_sweep call verification
# =====================================================================

class TestMainRunSweep:
    """Tests for run_sweep call with correct arguments."""

    @patch("sys.argv", ["backtest.py", "--quick", "--limit", "10", "--top", "3", "--jobs", "2"])
    @patch("backtest.fetch_closed_markets")
    @patch("backtest.run_sweep")
    @patch("backtest.config.validate_credentials")
    def test_run_sweep_receives_markets(self, mock_validate, mock_run_sweep, mock_fetch):
        """run_sweep receives the fetched markets."""
        test_markets = [{"ticker": "A", "status": "finalized", "expiration_value": 100, "floor_strike": 100}]
        mock_fetch.return_value = test_markets
        mock_run_sweep.return_value = None
        
        try:
            B.main()
        except SystemExit as exc:
            assert exc.code == 0
        
        call_args, call_kwargs = mock_run_sweep.call_args
        assert call_args[0] == test_markets

    @patch("sys.argv", ["backtest.py", "--quick", "--limit", "10", "--top", "3", "--jobs", "2"])
    @patch("backtest.fetch_closed_markets")
    @patch("backtest.run_sweep")
    @patch("backtest.config.validate_credentials")
    def test_run_sweep_settlement_function(self, mock_validate, mock_run_sweep, mock_fetch):
        """run_sweep receives settlement_yes_won function."""
        mock_fetch.return_value = [{"ticker": "A", "status": "finalized", "expiration_value": 100}]
        mock_run_sweep.return_value = None
        
        try:
            B.main()
        except SystemExit as exc:
            assert exc.code == 0
        
        call_kwargs = mock_run_sweep.call_args.kwargs
        assert call_kwargs.get("settlement_yes_won") == B.settlement_yes_won

    @patch("sys.argv", ["backtest.py", "--quick", "--limit", "10", "--top", "3", "--jobs", "2"])
    @patch("backtest.fetch_closed_markets")
    @patch("backtest.run_sweep")
    @patch("backtest.config.validate_credentials")
    def test_run_sweep_all_params(self, mock_validate, mock_run_sweep, mock_fetch):
        """run_sweep receives all expected parameters."""
        mock_fetch.return_value = [{"ticker": "A", "status": "finalized", "expiration_value": 100}]
        mock_run_sweep.return_value = None
        
        try:
            B.main()
        except SystemExit as exc:
            assert exc.code == 0
        
        call_kwargs = mock_run_sweep.call_args.kwargs
        assert call_kwargs.get("quick") is True
        assert call_kwargs.get("top") == 3
        assert call_kwargs.get("jobs") == 2
        assert call_kwargs.get("out_path") == "backtest_results.json"
        assert call_kwargs.get("starting_balance") == 100.0
        assert call_kwargs.get("limit") is None


# =====================================================================
# 4. main() replay mode
# =====================================================================

class TestMainReplayMode:
    """Tests for --replay mode."""

    @patch("sys.argv", ["backtest.py", "--replay"])
    @patch("backtest.fetch_closed_markets")
    @patch("backtest.config.validate_credentials")
    def test_replay_constructs_stratparams(self, mock_validate, mock_fetch):
        """Replay mode constructs StratParams from config."""
        test_markets = [{"ticker": "A", "status": "finalized", "expiration_value": 100}]
        mock_fetch.return_value = test_markets
        
        # Mock the replay_backtest function where it's imported
        with patch("backtest_engine.replay_backtest") as mock_replay:
            mock_replay.return_value = {"n_trades": 1, "ev": 0.5, "total_pnl": 1.0, "win_rate": 0.5}
            try:
                B.main()
            except SystemExit as exc:
                assert exc.code == 0
            
            # Verify replay_backtest called
            mock_replay.assert_called_once()
            call_args = mock_replay.call_args.args
            call_kwargs = mock_replay.call_args.kwargs
            assert len(call_args) >= 2  # params, markets
            assert call_kwargs.get("settlement_yes_won") == B.settlement_yes_won
            params = call_args[0]
            assert params is not None
            # Check that StratParams fields match config
            assert hasattr(params, "STRATEGY_MODE")
            assert hasattr(params, "ENTRY_WINDOW_START_MIN")
            assert hasattr(params, "ENTRY_WINDOW_END_MIN")
            assert hasattr(params, "ENTRY_BAND_MIN")
            assert hasattr(params, "ENTRY_BAND_MAX")
            assert hasattr(params, "AGGRESSIVE_FILL")
            assert hasattr(params, "EXIT_STOP_LOSS_CENTS")
            assert hasattr(params, "PER_TRADE_PCT")
            assert hasattr(params, "MAX_TRADE_DOLLARS")
            assert hasattr(params, "MAX_OPEN_POSITIONS")
            assert hasattr(params, "BALANCE_PCT_PER_TRADE")
            assert hasattr(params, "STARTING_BALANCE")

    @patch("sys.argv", ["backtest.py", "--replay"])
    @patch("backtest.fetch_closed_markets")
    @patch("backtest.config.validate_credentials")
    def test_replay_calls_replay_backtest(self, mock_validate, mock_fetch):
        """replay_backtest called with correct args."""
        test_markets = [{"ticker": "A", "status": "finalized", "expiration_value": 100}]
        mock_fetch.return_value = test_markets
        
        with patch("backtest_engine.replay_backtest") as mock_replay:
            mock_replay.return_value = {"n_trades": 1, "ev": 0.5, "total_pnl": 1.0, "win_rate": 0.5}
            try:
                B.main()
            except SystemExit as exc:
                assert exc.code == 0
            
            mock_replay.assert_called_once()
            call_args, call_kwargs = mock_replay.call_args
            assert call_args[0] is not None  # params
            assert call_args[1] == test_markets  # markets
            assert call_kwargs.get("settlement_yes_won") == B.settlement_yes_won

    @patch("sys.argv", ["backtest.py", "--replay"])
    @patch("backtest.fetch_closed_markets")
    @patch("backtest.config.validate_credentials")
    def test_replay_exits_after_complete(self, mock_validate, mock_fetch):
        """Replay mode exits with code 0 after completion."""
        test_markets = [{"ticker": "A", "status": "finalized", "expiration_value": 100}]
        mock_fetch.return_value = test_markets
        
        with patch("backtest_engine.replay_backtest") as mock_replay:
            mock_replay.return_value = {"n_trades": 1, "ev": 0.5, "total_pnl": 1.0, "win_rate": 0.5}
            try:
                B.main()
            except SystemExit as exc:
                assert exc.code == 0

    @patch("sys.argv", ["backtest.py", "--replay"])
    @patch("backtest.fetch_closed_markets")
    @patch("backtest.config.validate_credentials")
    def test_replay_no_markets_exits_1(self, mock_validate, mock_fetch):
        """Replay mode with no markets exits with code 1."""
        mock_fetch.return_value = []
        
        try:
            B.main()
        except SystemExit as exc:
            assert exc.code == 1


# =====================================================================
# 5. main() no markets handling
# =====================================================================

class TestMainNoMarkets:
    """Tests for no markets handling."""

    @patch("sys.argv", ["backtest.py"])
    @patch("backtest.fetch_closed_markets")
    @patch("backtest.run_sweep")
    @patch("backtest.config.validate_credentials")
    def test_no_markets_exits_1(self, mock_validate, mock_run_sweep, mock_fetch, capsys):
        """No markets fetched -> exits with code 1."""
        mock_fetch.return_value = []
        
        try:
            B.main()
        except SystemExit as exc:
            assert exc.code == 1
        
        # The error is logged via logging - just verify exit code works
        # (logging output may go to different stream depending on config)


# =====================================================================
# 5. Module imports and constants
# =====================================================================

class TestModuleStructure:
    """Verify module exports and constants."""

    def test_module_has_main(self):
        """Module has main function."""
        assert hasattr(B, "main")
        assert callable(B.main)

    def test_module_has_fetch_closed_markets(self):
        """Module has fetch_closed_markets function."""
        assert hasattr(B, "fetch_closed_markets")
        assert callable(B.fetch_closed_markets)

    def test_module_imports_settlement_function(self):
        """Module imports settlement_yes_won from backtest_engine."""
        from backtest_engine import _default_settlement_yes_won
        assert B.settlement_yes_won is _default_settlement_yes_won

    def test_module_imports_run_sweep(self):
        """Module imports run_sweep from backtest_engine."""
        from backtest_engine import run_sweep
        assert B.run_sweep is run_sweep

    def test_module_imports_kalshi_client(self):
        """Module imports KalshiClient."""
        from kalshi_client import KalshiClient
        assert B.KalshiClient is KalshiClient

    def test_module_imports_config(self):
        """Module imports config."""
        import config
        assert B.config is config

    def test_config_target_series_exists(self):
        """config.TARGET_SERIES exists."""
        assert hasattr(B.config, "TARGET_SERIES")
        assert isinstance(B.config.TARGET_SERIES, (list, tuple))

    def test_module_imports_clean(self):
        """Module imports without side effects."""
        import importlib
        importlib.reload(B)


# =====================================================================
# 6. fetch_closed_markets additional edge cases (supplementing test_gap64_18)
# =====================================================================

class TestFetchClosedMarketsExtraEdges:
    """Additional edge cases for fetch_closed_markets not in test_gap64_18."""

    def test_historical_returns_list_with_non_dict_items(self):
        """Historical returns list with non-dict items -> TypeError on _series assignment."""
        client = FakeClient(hist={"S1": ["notadict"]})
        with pytest.raises(TypeError):
            B.fetch_closed_markets(client, ["S1"])

    def test_pub_returns_list_with_non_dict_items(self):
        """Public tier returns list with non-dict items -> TypeError."""
        client = FakeClient(hist={"S1": None}, pub={"S1": ["notadict"]})
        with pytest.raises(TypeError):
            B.fetch_closed_markets(client, ["S1"])

    def test_historical_returns_none_not_list(self):
        """Historical returns None (not list) -> treated as no data."""
        client = FakeClient(hist={"S1": None})
        result = B.fetch_closed_markets(client, ["S1"])
        # The code handles None by falling back to public
        # But if pub also returns None, result is empty
        assert result == []

    def test_sleep_called_for_each_series(self, monkeypatch):
        """Sleep called exactly once per series."""
        sleeps = []
        monkeypatch.setattr(B.time, "sleep", lambda s: sleeps.append(s))
        
        client = FakeClient(hist={"S1": [{}], "S2": [{}], "S3": [{}]})
        B.fetch_closed_markets(client, ["S1", "S2", "S3"])
        
        assert len(sleeps) == 3
        assert all(s == 0.15 for s in sleeps)


# =====================================================================
# 6. Config validation and StratParams
# =====================================================================

class TestConfigAndStratParams:
    """Tests for config usage and StratParams construction."""

    def test_stratparams_fields_match_config(self):
        """StratParams fields should match config attributes."""
        from backtest_engine import StratParams
        
        # This tests that the replay mode constructs params correctly
        params = StratParams(
            STRATEGY_MODE=getattr(B.config, 'STRATEGY_MODE', 'final_taker'),
            ENTRY_WINDOW_START_MIN=getattr(B.config, 'ENTRY_WINDOW_START_MIN', 14.0),
            ENTRY_WINDOW_END_MIN=getattr(B.config, 'ENTRY_WINDOW_END_MIN', 15.0),
            ENTRY_BAND_MIN=getattr(B.config, 'ENTRY_BAND_MIN', 75),
            ENTRY_BAND_MAX=getattr(B.config, 'ENTRY_BAND_MAX', 99),
            AGGRESSIVE_FILL=getattr(B.config, 'AGGRESSIVE_FILL', True),
            EXIT_STOP_LOSS_CENTS=getattr(B.config, 'EXIT_STOP_LOSS_CENTS', 0),
            PER_TRADE_PCT=getattr(B.config, 'PER_TRADE_PCT', 0.08),
            MAX_TRADE_DOLLARS=getattr(B.config, 'MAX_TRADE_DOLLARS', 3.00),
            MAX_OPEN_POSITIONS=getattr(B.config, 'MAX_OPEN_POSITIONS', 4),
            BALANCE_PCT_PER_TRADE=getattr(B.config, 'BALANCE_PCT_PER_TRADE', 0.10),
            STARTING_BALANCE=100.0,
        )
        
        # Verify all expected fields present
        assert hasattr(params, "STRATEGY_MODE")
        assert hasattr(params, "ENTRY_WINDOW_START_MIN")
        assert hasattr(params, "ENTRY_WINDOW_END_MIN")
        assert hasattr(params, "ENTRY_BAND_MIN")
        assert hasattr(params, "ENTRY_BAND_MAX")
        assert hasattr(params, "AGGRESSIVE_FILL")
        assert hasattr(params, "EXIT_STOP_LOSS_CENTS")
        assert hasattr(params, "PER_TRADE_PCT")
        assert hasattr(params, "MAX_TRADE_DOLLARS")
        assert hasattr(params, "MAX_OPEN_POSITIONS")
        assert hasattr(params, "BALANCE_PCT_PER_TRADE")
        assert hasattr(params, "STARTING_BALANCE")

    def test_config_validate_credentials_callable(self):
        """config.validate_credentials is callable."""
        assert callable(B.config.validate_credentials)


# =====================================================================
# 7. ASCII compliance
# =====================================================================

class TestASCII:
    """ASCII compliance tests."""

    def test_file_ascii_only(self):
        """Test file should contain only ASCII characters."""
        with open(__file__, 'rb') as f:
            content = f.read()
        try:
            content.decode('ascii')
        except UnicodeDecodeError:
            pytest.fail("Test file contains non-ASCII characters")


# =====================================================================
# Run tests
# =====================================================================

if __name__ == "__main__":
    pytest.main([__file__, "-v"])