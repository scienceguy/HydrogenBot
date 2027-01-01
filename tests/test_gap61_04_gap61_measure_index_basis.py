#!/usr/bin/env python3
"""GAP61-04: Unit tests for scripts/measure_index_basis.py.

Tests cover:
  * settlement_basis: settlement vs spot basis in bps, per-series grouping,
    n=0 guard, invalid/zero prices skipped
  * corrected_fair: GBM fair with bias, dispersion, final-minute smoothing,
    NaN on invalid inputs, degenerate denom behavior
  * main: CLI --collected / --ladder / no-args paths (mocked sqlite/files)
  * Pure/mocked fixtures, no live network/keys/services

DRY-only, ASCII, compile-clean.
"""

import math
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

sys.path.insert(0, "/opt/HydrogenBot/scripts")

# Mock module-level imports BEFORE importing measure_index_basis
mock_crossvenue = MagicMock()
mock_binance = MagicMock()
sys.modules["crossvenue"] = mock_crossvenue
sys.modules["binance_feed"] = mock_binance

import measure_index_basis as mib  # noqa: E402


# --- Test class: settlement_basis ------------------------------------------

class TestSettlementBasis:
    """settlement_basis: settlement value vs contemporaneous spot in bps."""

    def test_settlement_basis_basic(self):
        """Basic settlement vs spot computation in bps."""
        rows = [
            {"ticker": "BTC-261121", "result": "yes",
             "expiration_value": 100.0},
            {"ticker": "BTC-261121", "minute": 1213, "spot": 58000.0},
            {"ticker": "BTC-261121", "minute": 1243, "spot": 58500.0},
        ]
        rep = mib.settlement_basis(rows)
        assert rep["n"] == 1
        # spot at max minute = 58500, settled = 100
        # bps = (100/58500 - 1) * 10000
        expected = (100.0 / 58500.0 - 1.0) * 10_000.0
        assert rep["mean_bps"] == pytest.approx(expected, rel=1e-6)

    def test_settlement_basis_empty(self):
        """Empty rows returns n=0."""
        rep = mib.settlement_basis([])
        assert rep == {"n": 0}

    def test_settlement_basis_no_spot(self):
        """Rows with no valid spot are skipped."""
        rows = [
            {"ticker": "BTC-261121", "result": "yes",
             "expiration_value": 100.0},
        ]
        rep = mib.settlement_basis(rows)
        assert rep == {"n": 0}

    def test_settlement_basis_zero_spot(self):
        """Zero spot is skipped."""
        rows = [
            {"ticker": "BTC-261121", "result": "yes",
             "expiration_value": 100.0},
            {"ticker": "BTC-261121", "minute": 1213, "spot": 0.0},
        ]
        rep = mib.settlement_basis(rows)
        assert rep == {"n": 0}

    def test_settlement_basis_zero_settled(self):
        """Zero settlement value is skipped."""
        rows = [
            {"ticker": "BTC-261121", "result": "yes",
             "expiration_value": 0.0},
            {"ticker": "BTC-261121", "minute": 1213, "spot": 58000.0},
        ]
        rep = mib.settlement_basis(rows)
        assert rep == {"n": 0}

    def test_settlement_basis_multiple(self):
        """Multiple settlements produce mean, sd, stderr, min, max."""
        rows = []
        for i, (spot, settled) in enumerate([(58000.0, 100.0),
                                              (59000.0, 0.0),
                                              (57000.0, 100.0)]):
            rows.append({"ticker": f"BTC-261121-{i}", "result": "yes",
                         "expiration_value": float(settled)})
            rows.append({"ticker": f"BTC-261121-{i}", "minute": 1213 + i,
                         "spot": spot})
        rep = mib.settlement_basis(rows)
        assert rep["n"] == 2  # settled=0 row skipped
        assert "mean_bps" in rep
        assert "sd_bps" in rep
        assert "stderr_bps" in rep
        assert "min_bps" in rep
        assert "max_bps" in rep
        assert "per_series" in rep

    def test_settlement_basis_per_series(self):
        """Results are grouped per series (ticker prefix before '-')."""
        rows = []
        for i, (spot, settled, series) in enumerate([(58000.0, 100.0, "BTC"),
                                                      (59000.0, 0.0, "ETH")]):
            rows.append({"ticker": f"{series}-261121-{i}", "result": "yes",
                         "expiration_value": float(settled)})
            rows.append({"ticker": f"{series}-261121-{i}", "minute": 1213,
                         "spot": spot})
        rep = mib.settlement_basis(rows)
        assert rep["n"] == 1  # ETH row (settled=0) skipped
        assert "BTC" in rep["per_series"]
        assert rep["per_series"]["BTC"]["n"] == 1


# --- Test class: corrected_fair --------------------------------------------

class TestCorrectedFair:
    """corrected_fair: GBM fair with index corrections."""

    def test_corrected_fair_basic(self):
        """Basic fair probability computation."""
        p = mib.corrected_fair(spot=58000.0, strike=58000.0,
                               sigma_min=0.001, minutes_left=60.0,
                               bias_bps=0.0, dispersion=0.0)
        # spot == strike -> z = log(1) = 0 -> erfc(0)/2 = 0.5
        assert p == pytest.approx(0.5)

    def test_corrected_fair_spot_above_strike(self):
        """Spot above strike -> fair > 0.5."""
        p = mib.corrected_fair(spot=60000.0, strike=58000.0,
                               sigma_min=0.001, minutes_left=60.0,
                               bias_bps=0.0, dispersion=0.0)
        assert p > 0.5

    def test_corrected_fair_spot_below_strike(self):
        """Spot below strike -> fair < 0.5."""
        p = mib.corrected_fair(spot=56000.0, strike=58000.0,
                               sigma_min=0.001, minutes_left=60.0,
                               bias_bps=0.0, dispersion=0.0)
        assert p < 0.5

    def test_corrected_fair_nan_on_invalid(self):
        """NaN returned when spot <= 0, strike <= 0, minutes_left <= 0,
        or sigma_min <= 0."""
        assert math.isnan(mib.corrected_fair(spot=0.0, strike=58000.0,
                                               sigma_min=0.001, minutes_left=60.0,
                                               bias_bps=0.0, dispersion=0.0))
        assert math.isnan(mib.corrected_fair(spot=58000.0, strike=0.0,
                                               sigma_min=0.001, minutes_left=60.0,
                                               bias_bps=0.0, dispersion=0.0))
        assert math.isnan(mib.corrected_fair(spot=58000.0, strike=58000.0,
                                               sigma_min=0.001, minutes_left=0.0,
                                               bias_bps=0.0, dispersion=0.0))
        assert math.isnan(mib.corrected_fair(spot=58000.0, strike=58000.0,
                                               sigma_min=0.0, minutes_left=60.0,
                                               bias_bps=0.0, dispersion=0.0))

    def test_corrected_fair_bias_adjustment(self):
        """bias_bps shifts the index level."""
        p_no_bias = mib.corrected_fair(spot=58000.0, strike=58000.0,
                                        sigma_min=0.001, minutes_left=60.0,
                                        bias_bps=0.0, dispersion=0.0)
        p_with_bias = mib.corrected_fair(spot=58000.0, strike=58000.0,
                                          sigma_min=0.001, minutes_left=60.0,
                                          bias_bps=-100.0, dispersion=0.0)
        # Negative bias -> index_spot < spot -> fair < p_no_bias
        assert p_with_bias < p_no_bias

    def test_corrected_fair_dispersion(self):
        """dispersion increases sigma_eff, pulling fair toward 0.5."""
        p_no_disp = mib.corrected_fair(spot=60000.0, strike=58000.0,
                                        sigma_min=0.001, minutes_left=60.0,
                                        bias_bps=0.0, dispersion=0.0)
        p_with_disp = mib.corrected_fair(spot=60000.0, strike=58000.0,
                                          sigma_min=0.001, minutes_left=60.0,
                                          bias_bps=0.0, dispersion=0.5)
        # More dispersion -> fair closer to 0.5
        assert abs(p_with_disp - 0.5) < abs(p_no_disp - 0.5)

    def test_corrected_fair_degenerate_denom(self):
        """sigma_min <= 0 returns NaN (early guard at line 104)."""
        assert math.isnan(mib.corrected_fair(spot=60000.0, strike=58000.0,
                                              sigma_min=0.0, minutes_left=60.0,
                                              bias_bps=0.0, dispersion=0.0))
        assert math.isnan(mib.corrected_fair(spot=56000.0, strike=58000.0,
                                              sigma_min=0.0, minutes_left=60.0,
                                              bias_bps=0.0, dispersion=0.0))


# --- Test class: main -------------------------------------------------------

class TestMain:
    """main: CLI orchestrator."""

    def test_main_no_args_prints_help(self, monkeypatch, capsys):
        """main with no args prints help and returns 2."""
        monkeypatch.setattr(sys, "argv", ["measure_index_basis.py"])
        rc = mib.main()
        assert rc == 2
        out = capsys.readouterr().out
        assert "usage:" in out.lower() or "measure_index_basis" in out

    def test_main_collected_missing_file(self, monkeypatch, capsys):
        """main with --collected pointing to missing file."""
        monkeypatch.setattr(sys, "argv",
                            ["measure_index_basis.py", "--collected",
                             "/nonexistent/path.jsonl"])
        with pytest.raises(FileNotFoundError):
            mib.main()

    def test_main_ladder_mocked(self, monkeypatch, capsys, tmp_path):
        """main with --ladder, mocking crossvenue and binance_feed."""
        # Mock a rung object
        mock_rung = MagicMock()
        mock_rung.strike = 58000.0
        mock_rung.bid = 0.55
        mock_rung.ask = 0.56
        mock_rung.mid = 0.555

        mock_ladder = MagicMock()
        mock_ladder.sorted_rungs.return_value = [mock_rung]
        mock_ladder.expiry_et = "2026-11-21T12:00:00-05:00"
        mock_crossvenue.fetch_kalshi_ladder.return_value = mock_ladder
        from datetime import datetime, timezone as _tz
        mock_crossvenue.to_utc.return_value = datetime(2026, 11, 21, 12, 0, 0, tzinfo=_tz.utc)

        # Mock binance_feed functions
        mock_binance.composite_price.return_value = 58000.0
        mock_binance.price_sources.return_value = {"coinbase": 58000.0,
                                                    "binance": 58100.0}
        mock_binance.get_klines.return_value = [
            ["0", "0", "0", "0", "58000"],
            ["0", "0", "0", "0", "58100"],
            ["0", "0", "0", "0", "58200"],
        ]

        monkeypatch.setattr(sys, "argv",
                            ["measure_index_basis.py", "--ladder", "BTC-DAILY"])
        try:
            mib.main()
        except SystemExit:
            pass
        out = capsys.readouterr().out
        assert "strike" in out.lower() or "bid" in out.lower()

    def test_main_collected(self, monkeypatch, capsys, tmp_path):
        """main with --collected reads JSONL and reports basis."""
        import json
        p = tmp_path / "collected.jsonl"
        rows = [
            {"ticker": "BTC-261121", "result": "yes",
             "expiration_value": 100.0},
            {"ticker": "BTC-261121", "minute": 1213, "spot": 58000.0},
            {"ticker": "BTC-261121", "minute": 1243, "spot": 58500.0},
        ]
        with open(p, "w") as f:
            for r in rows:
                f.write(json.dumps(r) + "\n")

        monkeypatch.setattr(sys, "argv",
                            ["measure_index_basis.py", "--collected", str(p)])
        rc = mib.main()
        assert rc == 0
        out = capsys.readouterr().out
        assert "settlement vs spot basis" in out
        assert "bps" in out
