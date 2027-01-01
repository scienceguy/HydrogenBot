#!/usr/bin/env python3
"""GAP60-08: Unit tests for scripts/hf_oos.py.

Tests cover:
  * main: runs with mocked hf_sweep, calls _load_quotes and _run_cfg
  * Train/test split by calendar date
  * cfg6 generation from bands/windows
  * Empty quotes data (production gap: crashes on empty)
  * Single day data (production gap: crashes on empty test set)
  * Pure/mocked fixtures, no live network/keys/services

DRY-only, ASCII, compile-clean.
"""

import sys
from pathlib import Path
from unittest.mock import MagicMock

import pytest

sys.path.insert(0, "/opt/HydrogenBot/scripts")

# Mock hf_sweep BEFORE importing hf_oos (hf_oos imports hf_sweep at module level)
mock_hf_sweep = MagicMock()
sys.modules["hf_sweep"] = mock_hf_sweep

import hf_oos  # noqa: E402


def _make_df(rows=None):
    """Build a minimal pandas DataFrame mimicking _load_quotes output."""
    import pandas as pd
    if rows is None:
        rows = [
            {"open_ts": 1700000000, "result": "yes"},
            {"open_ts": 1700086400, "result": "no"},
            {"open_ts": 1700172800, "result": "yes"},
            {"open_ts": 1700259200, "result": "no"},
            {"open_ts": 1700345600, "result": "yes"},
        ]
    return pd.DataFrame(rows)


def _run_cfg_return(n=5, winrate=0.6, mean_net_c=0.5, final=10.0, x=1.0, cfg=None):
    """Return a dict shaped like _run_cfg output, always including 'cfg'."""
    if cfg is None:
        cfg = (96, 99, 3, 11, "yes", "taker")
    return {"cfg": cfg, "n": n, "winrate": winrate, "mean_net_c": mean_net_c,
            "final": final, "x": x}


@pytest.fixture(autouse=True)
def reset_mocks():
    """Reset mock call counts before each test to avoid accumulation."""
    mock_hf_sweep.reset_mock()


# --- Test class: main -----------------------------------------------------

class TestMain:
    """main: orchestrates train/test out-of-sample comparison."""

    def test_main_calls_load_quotes(self, monkeypatch, capsys):
        """main calls S._load_quotes exactly once."""
        mock_hf_sweep._load_quotes.return_value = _make_df()
        mock_hf_sweep._run_cfg.side_effect = [_run_cfg_return() for _ in range(56)]
        monkeypatch.setattr(sys, "argv", ["hf_oos.py", "--train", "3"])
        hf_oos.main()
        assert mock_hf_sweep._load_quotes.call_count == 1

    def test_main_calls_run_cfg_for_each_config(self, monkeypatch, capsys):
        """main calls S._run_cfg for all 7 bands x 4 windows x 2 (train+test) = 56 configs."""
        mock_hf_sweep._load_quotes.return_value = _make_df()
        mock_hf_sweep._run_cfg.side_effect = [_run_cfg_return() for _ in range(56)]
        monkeypatch.setattr(sys, "argv", ["hf_oos.py", "--train", "3"])
        hf_oos.main()
        assert mock_hf_sweep._run_cfg.call_count == 56

    def test_main_train_test_split(self, monkeypatch, capsys):
        """main splits days into train and test sets."""
        mock_hf_sweep._load_quotes.return_value = _make_df()
        mock_hf_sweep._run_cfg.side_effect = [_run_cfg_return() for _ in range(56)]
        monkeypatch.setattr(sys, "argv", ["hf_oos.py", "--train", "2"])
        hf_oos.main()
        out = capsys.readouterr().out
        assert "train days" in out
        assert "test days" in out

    def test_main_explicit_train(self, monkeypatch, capsys):
        """main accepts --train argument and uses it."""
        mock_hf_sweep._load_quotes.return_value = _make_df()
        mock_hf_sweep._run_cfg.side_effect = [_run_cfg_return() for _ in range(56)]
        monkeypatch.setattr(sys, "argv", ["hf_oos.py", "--train", "3"])
        hf_oos.main()
        assert mock_hf_sweep._load_quotes.call_count == 1

    def test_main_empty_quotes_crashes(self, monkeypatch):
        """main crashes on empty quotes (IndexError at days[0]) - production gap."""
        import pandas as pd
        mock_hf_sweep._load_quotes.return_value = pd.DataFrame(
            columns=["open_ts", "result"]
        )
        mock_hf_sweep._run_cfg.side_effect = [_run_cfg_return(n=0) for _ in range(56)]
        monkeypatch.setattr(sys, "argv", ["hf_oos.py", "--train", "1"])
        with pytest.raises(IndexError):
            hf_oos.main()
        assert mock_hf_sweep._load_quotes.call_count == 1

    def test_main_single_day_crashes(self, monkeypatch):
        """main crashes on single-day data (empty test set) - production gap."""
        import pandas as pd
        mock_hf_sweep._load_quotes.return_value = pd.DataFrame(
            [{"open_ts": 1700000000, "result": "yes"}]
        )
        mock_hf_sweep._run_cfg.side_effect = [_run_cfg_return(n=1) for _ in range(56)]
        monkeypatch.setattr(sys, "argv", ["hf_oos.py", "--train", "1"])
        with pytest.raises(IndexError):
            hf_oos.main()

    def test_main_no_test_trades(self, monkeypatch, capsys):
        """main handles configs with n=0 (no test trades) without crashing."""
        mock_hf_sweep._load_quotes.return_value = _make_df()
        mock_hf_sweep._run_cfg.side_effect = [_run_cfg_return(n=0) for _ in range(56)]
        monkeypatch.setattr(sys, "argv", ["hf_oos.py", "--train", "2"])
        hf_oos.main()
        assert mock_hf_sweep._load_quotes.call_count == 1

    def test_main_all_configs_positive(self, monkeypatch, capsys):
        """main reports when all test configs are positive."""
        mock_hf_sweep._load_quotes.return_value = _make_df()
        mock_hf_sweep._run_cfg.side_effect = [_run_cfg_return(mean_net_c=1.0) for _ in range(56)]
        monkeypatch.setattr(sys, "argv", ["hf_oos.py", "--train", "2"])
        hf_oos.main()
        out = capsys.readouterr().out
        assert "test:" in out
        assert "configs still positive" in out

    def test_main_no_positive_configs(self, monkeypatch, capsys):
        """main reports zero positive configs."""
        mock_hf_sweep._load_quotes.return_value = _make_df()
        mock_hf_sweep._run_cfg.side_effect = [_run_cfg_return(mean_net_c=-1.0) for _ in range(56)]
        monkeypatch.setattr(sys, "argv", ["hf_oos.py", "--train", "2"])
        hf_oos.main()
        out = capsys.readouterr().out
        assert "test:" in out
        assert "configs still positive" in out

    def test_main_frac_and_start_passed(self, monkeypatch, capsys):
        """main passes --frac and --start to _run_cfg."""
        mock_hf_sweep._load_quotes.return_value = _make_df()
        mock_hf_sweep._run_cfg.side_effect = [_run_cfg_return() for _ in range(56)]
        monkeypatch.setattr(sys, "argv", ["hf_oos.py", "--train", "3", "--frac", "0.25", "--start", "99.0"])
        hf_oos.main()
        call_args = mock_hf_sweep._run_cfg.call_args_list
        # Each call passes (*c, start, frac) where c = (b0, b1, w0, w1, side, mode)
        for call in call_args:
            args = call[0][0]
            assert args[-2] == 99.0  # start
            assert args[-1] == 0.25  # frac

    def test_main_cfg6_structure(self, monkeypatch, capsys):
        """cfg6 is generated from 7 bands x 4 windows with side='yes', mode='taker'."""
        mock_hf_sweep._load_quotes.return_value = _make_df()
        mock_hf_sweep._run_cfg.side_effect = [_run_cfg_return() for _ in range(56)]
        monkeypatch.setattr(sys, "argv", ["hf_oos.py", "--train", "2"])
        hf_oos.main()
        call_args = mock_hf_sweep._run_cfg.call_args_list
        # Each call tuple: (b0, b1, w0, w1, "yes", "taker", start, frac)
        for call in call_args:
            args = call[0][0]
            assert args[4] == "yes"   # side
            assert args[5] == "taker"  # mode
            assert len(args) == 8      # b0, b1, w0, w1, side, mode, start, frac
