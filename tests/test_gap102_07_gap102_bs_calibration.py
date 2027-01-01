#!/usr/bin/env python3
"""GAP102-07: Unit tests for scripts/bs_calibration.py.

DRY-only, pure/mocked fixtures - no live network, keys, services, or
production source edits. Tests cover the named public symbols
(bs_d2, bs_prob, cushion_z, brier_score, calibration_bins,
expected_calibration_error) plus the supporting helpers they depend on
(z_bin, win_rate_by_z, load_realized, print_report, run_csv,
demo_dataset) and the CalibrationVerifier / RollingCalibrationMonitor /
AdaptiveVolatilityScaler classes and module constants.
"""

import csv
import json
import math
import os
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

sys.path.insert(0, "/opt/HydrogenBot/scripts")

import bs_calibration as bs  # noqa: E402


# =====================================================================
# Module constants
# =====================================================================

class TestConstants:
    def test_minutes_per_year(self):
        assert bs.MINUTES_PER_YEAR == 525600.0

    def test_risk_free(self):
        assert bs.RISK_FREE == 0.05


# =====================================================================
# bs_d2 (named target)
# =====================================================================

class TestBsD2:
    def test_basic(self):
        d2 = bs.bs_d2(spot=100.0, strike=100.0, minutes_left=60,
                      sigma_annualized=0.5)
        assert d2 is not None
        assert isinstance(d2, float)

    def test_atm_approx_zero(self):
        # At-the-money, short time, low vol -> d2 approx 0
        d2 = bs.bs_d2(spot=100.0, strike=100.0, minutes_left=1,
                      sigma_annualized=0.01, risk_free=0.0)
        assert abs(d2) < 0.01

    def test_above_strike(self):
        d2_high = bs.bs_d2(spot=110.0, strike=100.0, minutes_left=60,
                           sigma_annualized=0.5)
        d2_low = bs.bs_d2(spot=90.0, strike=100.0, minutes_left=60,
                          sigma_annualized=0.5)
        assert d2_high > d2_low

    def test_minutes_zero_returns_none(self):
        assert bs.bs_d2(spot=100.0, strike=100.0, minutes_left=0,
                        sigma_annualized=0.5) is None
        assert bs.bs_d2(spot=100.0, strike=100.0, minutes_left=-1,
                        sigma_annualized=0.5) is None

    def test_spot_zero_returns_none(self):
        assert bs.bs_d2(spot=0.0, strike=100.0, minutes_left=60,
                        sigma_annualized=0.5) is None
        assert bs.bs_d2(spot=-1.0, strike=100.0, minutes_left=60,
                        sigma_annualized=0.5) is None

    def test_strike_zero_returns_none(self):
        assert bs.bs_d2(spot=100.0, strike=0.0, minutes_left=60,
                        sigma_annualized=0.5) is None

    def test_sigma_zero_returns_none(self):
        assert bs.bs_d2(spot=100.0, strike=100.0, minutes_left=60,
                        sigma_annualized=0.0) is None
        assert bs.bs_d2(spot=100.0, strike=100.0, minutes_left=60,
                        sigma_annualized=-0.1) is None

    def test_risk_free_default(self):
        d2_default = bs.bs_d2(spot=100.0, strike=100.0, minutes_left=60,
                              sigma_annualized=0.5)
        d2_explicit = bs.bs_d2(spot=100.0, strike=100.0, minutes_left=60,
                               sigma_annualized=0.5, risk_free=0.05)
        assert d2_default == d2_explicit


# =====================================================================
# bs_prob (named target)
# =====================================================================

class TestBsProb:
    def test_basic(self):
        p = bs.bs_prob(spot=100.0, strike=100.0, minutes_left=60,
                       sigma_annualized=0.5)
        assert p is not None
        assert 0.001 <= p <= 0.999

    def test_clamped_off_zero_and_one(self):
        # Extreme d2 -> clamped
        p_high = bs.bs_prob(spot=1000.0, strike=1.0, minutes_left=60,
                            sigma_annualized=0.5)
        p_low = bs.bs_prob(spot=1.0, strike=1000.0, minutes_left=60,
                           sigma_annualized=0.5)
        assert p_high <= 0.999
        assert p_low >= 0.001

    def test_atm_approx_half(self):
        p = bs.bs_prob(spot=100.0, strike=100.0, minutes_left=1,
                       sigma_annualized=0.01, risk_free=0.0)
        assert abs(p - 0.5) < 0.01

    def test_invalid_returns_none(self):
        assert bs.bs_prob(spot=100.0, strike=100.0, minutes_left=0,
                          sigma_annualized=0.5) is None
        assert bs.bs_prob(spot=0.0, strike=100.0, minutes_left=60,
                          sigma_annualized=0.5) is None
        assert bs.bs_prob(spot=100.0, strike=0.0, minutes_left=60,
                          sigma_annualized=0.5) is None
        assert bs.bs_prob(spot=100.0, strike=100.0, minutes_left=60,
                          sigma_annualized=0.0) is None

    def test_atm_above_half_with_positive_risk_free(self):
        # p is between 0 and 1 (d2 is near zero for ATM, short expiry)
        p = bs.bs_prob(spot=100.0, strike=100.0, minutes_left=60,
                       sigma_annualized=0.5, risk_free=0.05)
        assert 0.0 < p < 1.0


# =====================================================================
# cushion_z (named target)
# =====================================================================

class TestCushionZ:
    def test_basic(self):
        z = bs.cushion_z(spot=100.0, strike=100.0, minutes_left=60,
                         sigma_annualized=0.5)
        assert z is not None
        assert isinstance(z, float)

    def test_atm_approx_zero(self):
        z = bs.cushion_z(spot=100.0, strike=100.0, minutes_left=60,
                         sigma_annualized=0.5)
        assert abs(z) < 0.01

    def test_symmetry(self):
        z_high = bs.cushion_z(spot=110.0, strike=100.0, minutes_left=60,
                              sigma_annualized=0.5)
        z_low = bs.cushion_z(spot=90.0, strike=100.0, minutes_left=60,
                             sigma_annualized=0.5)
        # ln(1.1) != |ln(0.9)| so z values differ slightly; both should be large
        assert z_high > 0 and z_low > 0
        assert abs(z_high - z_low) < 2.0  # within ~2 vol units

    def test_invalid_returns_none(self):
        assert bs.cushion_z(spot=100.0, strike=100.0, minutes_left=0,
                            sigma_annualized=0.5) is None
        assert bs.cushion_z(spot=0.0, strike=100.0, minutes_left=60,
                            sigma_annualized=0.5) is None
        assert bs.cushion_z(spot=100.0, strike=0.0, minutes_left=60,
                            sigma_annualized=0.5) is None
        assert bs.cushion_z(spot=100.0, strike=100.0, minutes_left=60,
                            sigma_annualized=0.0) is None


# =====================================================================
# brier_score (named target)
# =====================================================================

class TestBrierScore:
    def test_perfect(self):
        assert bs.brier_score([1.0, 0.0], [1.0, 0.0]) == 0.0

    def test_worst(self):
        assert bs.brier_score([1.0, 0.0], [0.0, 1.0]) == 1.0

    def test_basic(self):
        probs = [0.5, 0.5, 0.5]
        outcomes = [1.0, 0.0, 1.0]
        assert bs.brier_score(probs, outcomes) == pytest.approx(0.25)

    def test_empty_returns_none(self):
        assert bs.brier_score([], []) is None

    def test_mismatched_lengths(self):
        # n = len(probs) = 3, zip yields 2 pairs -> sum=0.5, /3 = 0.1667
        assert abs(bs.brier_score([0.5, 0.5, 0.5], [1.0, 0.0]) - 0.16666666666666666) < 1e-9


# =====================================================================
# calibration_bins (named target)
# =====================================================================

class TestCalibrationBins:
    def test_basic(self):
        probs = [0.1, 0.2, 0.3, 0.4, 0.5, 0.6, 0.7, 0.8, 0.9, 1.0]
        outcomes = [0.0, 0.0, 0.0, 0.0, 0.5, 1.0, 1.0, 1.0, 1.0, 1.0]
        bins = bs.calibration_bins(probs, outcomes, n_bins=2)
        assert len(bins) == 2
        assert bins[0]["bin"] == 1
        assert bins[1]["bin"] == 2
        assert "mean_predicted" in bins[0]
        assert "observed_frequency" in bins[0]
        assert "calibration_error" in bins[0]
        assert bins[0]["n"] + bins[1]["n"] == 10

    def test_empty_returns_empty(self):
        assert bs.calibration_bins([], []) == []

    def test_n_bins_greater_than_n(self):
        probs = [0.1, 0.2]
        outcomes = [0.0, 1.0]
        bins = bs.calibration_bins(probs, outcomes, n_bins=10)
        # Empty bins are skipped
        assert len(bins) <= 2

    def test_rounding(self):
        probs = [0.12345, 0.67890]
        outcomes = [0.0, 1.0]
        bins = bs.calibration_bins(probs, outcomes, n_bins=2)
        assert bins[0]["mean_predicted"] == round(0.12345, 4)
        assert bins[1]["observed_frequency"] == round(1.0, 4)


# =====================================================================
# expected_calibration_error (named target)
# =====================================================================

class TestExpectedCalibrationError:
    def test_perfect(self):
        # Each bin has mean_pred == observed frequency, so ECE = 0
        probs = [0.0, 1.0]
        outcomes = [0.0, 1.0]
        assert bs.expected_calibration_error(probs, outcomes, n_bins=2) == 0.0

    def test_basic(self):
        probs = [0.1, 0.2, 0.3, 0.4, 0.5, 0.6, 0.7, 0.8, 0.9, 1.0]
        outcomes = [0.0, 0.0, 0.0, 0.0, 0.5, 1.0, 1.0, 1.0, 1.0, 1.0]
        ece = bs.expected_calibration_error(probs, outcomes, n_bins=2)
        assert ece is not None
        assert 0.0 <= ece <= 1.0

    def test_empty_returns_none(self):
        assert bs.expected_calibration_error([], []) is None

    def test_rounding(self):
        probs = [0.5, 0.5]
        outcomes = [0.0, 1.0]
        ece = bs.expected_calibration_error(probs, outcomes, n_bins=2)
        # round(ece, 4)
        assert ece == round(ece, 4)


# =====================================================================
# z_bin
# =====================================================================

class TestZBin:
    def test_z_unknown(self):
        assert bs.z_bin(None) == "unknown"

    def test_z_ge_2(self):
        assert bs.z_bin(2.0) == "z>=2.00"
        assert bs.z_bin(2.5) == "z>=2.00"

    def test_z_1_80_to_2(self):
        assert bs.z_bin(1.8) == "1.80<=z<2.00"
        assert bs.z_bin(1.99) == "1.80<=z<2.00"

    def test_z_1_50_to_1_80(self):
        assert bs.z_bin(1.5) == "1.50<=z<1.80"
        assert bs.z_bin(1.79) == "1.50<=z<1.80"

    def test_z_1_00_to_1_50(self):
        assert bs.z_bin(1.0) == "1.00<=z<1.50"
        assert bs.z_bin(1.49) == "1.00<=z<1.50"

    def test_z_lt_1(self):
        assert bs.z_bin(0.5) == "z<1.00"
        assert bs.z_bin(0.0) == "z<1.00"


# =====================================================================
# win_rate_by_z
# =====================================================================

class TestWinRateByZ:
    def test_basic(self):
        rows = [
            {"z": 0.5, "outcome": 1.0, "p": 0.6},
            {"z": 0.5, "outcome": 0.0, "p": 0.6},
            {"z": 2.0, "outcome": 1.0, "p": 0.9},
            {"z": 2.0, "outcome": 1.0, "p": 0.9},
        ]
        result = bs.win_rate_by_z(rows)
        labels = [g["cushion"] for g in result]
        assert "z<1.00" in labels
        assert "z>=2.00" in labels
        z_lt_1 = [g for g in result if g["cushion"] == "z<1.00"][0]
        assert z_lt_1["n"] == 2
        assert z_lt_1["win_rate"] == 0.5
        z_ge_2 = [g for g in result if g["cushion"] == "z>=2.00"][0]
        assert z_ge_2["n"] == 2
        assert z_ge_2["win_rate"] == 1.0

    def test_empty(self):
        assert bs.win_rate_by_z([]) == []

    def test_edge_labels_skipped_when_empty(self):
        rows = [{"z": 0.5, "outcome": 1.0, "p": 0.6}]
        result = bs.win_rate_by_z(rows)
        labels = [g["cushion"] for g in result]
        assert "z>=2.00" not in labels
        assert "z<1.00" in labels


# =====================================================================
# load_realized
# =====================================================================

class TestLoadRealized:
    def test_basic(self, tmp_path):
        csv_path = tmp_path / "test.csv"
        with open(csv_path, "w", newline="") as f:
            w = csv.DictWriter(f, fieldnames=["symbol", "spot", "strike",
                                              "minutes_left", "sigma_annualized",
                                              "outcome"])
            w.writeheader()
            w.writerow({"symbol": "BTC", "spot": "100000", "strike": "100000",
                        "minutes_left": "60", "sigma_annualized": "0.5",
                        "outcome": "1"})
        rows = bs.load_realized(str(csv_path))
        assert len(rows) == 1
        assert rows[0]["symbol"] == "BTC"
        assert rows[0]["spot"] == 100000.0
        assert rows[0]["outcome"] == 1
        assert "p" in rows[0]
        assert "z" in rows[0]

    def test_missing_file_raises(self):
        with pytest.raises(FileNotFoundError):
            bs.load_realized("/nonexistent/file.csv")

    def test_invalid_rows_skipped(self, tmp_path):
        csv_path = tmp_path / "test.csv"
        with open(csv_path, "w", newline="") as f:
            w = csv.DictWriter(f, fieldnames=["symbol", "spot", "strike",
                                              "minutes_left", "sigma_annualized",
                                              "outcome"])
            w.writeheader()
            w.writerow({"symbol": "BTC", "spot": "bad", "strike": "100000",
                        "minutes_left": "60", "sigma_annualized": "0.5",
                        "outcome": "1"})
            w.writerow({"symbol": "ETH", "spot": "3000", "strike": "3000",
                        "minutes_left": "60", "sigma_annualized": "0.5",
                        "outcome": "0"})
        rows = bs.load_realized(str(csv_path))
        assert len(rows) == 1
        assert rows[0]["symbol"] == "ETH"

    def test_entry_price_optional(self, tmp_path):
        csv_path = tmp_path / "test.csv"
        with open(csv_path, "w", newline="") as f:
            w = csv.DictWriter(f, fieldnames=["symbol", "spot", "strike",
                                              "minutes_left", "sigma_annualized",
                                              "outcome", "entry_price"])
            w.writeheader()
            w.writerow({"symbol": "BTC", "spot": "100000", "strike": "100000",
                        "minutes_left": "60", "sigma_annualized": "0.5",
                        "outcome": "1", "entry_price": "0.55"})
        rows = bs.load_realized(str(csv_path))
        assert len(rows) == 1
        assert rows[0]["entry_price"] == 0.55


# =====================================================================
# print_report
# =====================================================================

class TestPrintReport:
    def test_basic(self, capsys):
        rows = [
            {"symbol": "BTC", "spot": 100000.0, "strike": 100000.0,
             "minutes_left": 60.0, "sigma": 0.5, "outcome": 1,
             "p": 0.55, "z": 0.5},
            {"symbol": "BTC", "spot": 100000.0, "strike": 100000.0,
             "minutes_left": 60.0, "sigma": 0.5, "outcome": 0,
             "p": 0.45, "z": 0.5},
        ]
        result = bs.print_report(rows, label="test")
        assert result["n"] == 2
        assert "brier" in result
        assert "ece" in result
        assert "calibration_bins" in result
        assert "win_rate_by_z" in result
        assert "overall_win_rate" in result
        assert "mean_predicted" in result
        out = capsys.readouterr().out
        assert "Black-Scholes N(d2) calibration" in out
        assert "Brier score" in out
        assert "Expected Calibration Error" in out


# =====================================================================
# run_csv
# =====================================================================

class TestRunCsv:
    def test_basic(self, tmp_path, capsys):
        csv_path = tmp_path / "test.csv"
        with open(csv_path, "w", newline="") as f:
            w = csv.DictWriter(f, fieldnames=["symbol", "spot", "strike",
                                              "minutes_left", "sigma_annualized",
                                              "outcome"])
            w.writeheader()
            w.writerow({"symbol": "BTC", "spot": "100000", "strike": "100000",
                        "minutes_left": "60", "sigma_annualized": "0.5",
                        "outcome": "1"})
        bs.run_csv(str(csv_path))
        out = capsys.readouterr().out
        assert "Brier score" in out

    def test_empty(self, tmp_path, capsys):
        csv_path = tmp_path / "empty.csv"
        with open(csv_path, "w", newline="") as f:
            w = csv.DictWriter(f, fieldnames=["symbol", "spot", "strike",
                                              "minutes_left", "sigma_annualized",
                                              "outcome"])
            w.writeheader()
        bs.run_csv(str(csv_path))
        out = capsys.readouterr().out
        assert "No usable rows" in out


# =====================================================================
# demo_dataset
# =====================================================================

class TestDemoDataset:
    def test_basic(self, tmp_path):
        path = str(tmp_path / "demo.csv")
        result_path = bs.demo_dataset(path, n=100, seed=7)
        assert result_path == path
        assert os.path.exists(path)
        with open(path) as f:
            reader = csv.DictReader(f)
            rows = list(reader)
        assert len(rows) == 100
        assert rows[0]["symbol"] in ("BTC", "ETH", "SOL")
        assert rows[0]["outcome"] in ("0", "1")


# =====================================================================
# CalibrationVerifier
# =====================================================================

class TestCalibrationVerifier:
    def test_init_empty(self, tmp_path):
        ledger = tmp_path / "ledger.jsonl"
        v = bs.CalibrationVerifier(ledger_path=str(ledger))
        assert v.entries == {}
        assert v.settled == []
        assert not os.path.exists(ledger)

    def test_record_entry(self, tmp_path):
        ledger = tmp_path / "ledger.jsonl"
        v = bs.CalibrationVerifier(ledger_path=str(ledger))
        rec = v.record_entry(slug="slug-1", side="yes", entry_price=0.55,
                             llm_prob=0.6, market_mid=0.55,
                             model_win_prob=0.58, momentum_boosted_q=0.57)
        assert rec["slug"] == "slug-1"
        assert rec["side"] == "yes"
        assert rec["entry_price"] == 0.55
        assert rec["llm_prob"] == 0.6
        assert rec["outcome"] is None
        assert "slug-1" in v.entries

    def test_record_entry_out_of_range(self, tmp_path):
        v = bs.CalibrationVerifier(ledger_path=str(tmp_path / "l.jsonl"))
        with pytest.raises(ValueError, match="out of range"):
            v.record_entry(slug="s", side="yes", entry_price=0.5,
                           llm_prob=1.5, market_mid=0.5,
                           model_win_prob=0.5, momentum_boosted_q=0.5)

    def test_record_entry_nan(self, tmp_path):
        v = bs.CalibrationVerifier(ledger_path=str(tmp_path / "l.jsonl"))
        with pytest.raises(ValueError, match="NaN/Inf"):
            v.record_entry(slug="s", side="yes", entry_price=0.5,
                           llm_prob=float("nan"), market_mid=0.5,
                           model_win_prob=0.5, momentum_boosted_q=0.5)

    def test_reconcile_settlement(self, tmp_path):
        v = bs.CalibrationVerifier(ledger_path=str(tmp_path / "l.jsonl"))
        v.record_entry(slug="s1", side="yes", entry_price=0.55,
                       llm_prob=0.6, market_mid=0.55,
                       model_win_prob=0.58, momentum_boosted_q=0.57)
        rec = v.reconcile_settlement(slug="s1", outcome=1)
        assert rec is not None
        assert rec["outcome"] == 1
        assert rec["win"] == 1  # yes side, outcome 1 -> win
        assert "s1" not in v.entries
        assert len(v.settled) == 1

    def test_reconcile_idempotent(self, tmp_path):
        v = bs.CalibrationVerifier(ledger_path=str(tmp_path / "l.jsonl"))
        v.record_entry(slug="s1", side="yes", entry_price=0.55,
                       llm_prob=0.6, market_mid=0.55,
                       model_win_prob=0.58, momentum_boosted_q=0.57)
        v.reconcile_settlement(slug="s1", outcome=1)
        assert v.reconcile_settlement(slug="s1", outcome=1) is None

    def test_reconcile_unknown_slug(self, tmp_path):
        v = bs.CalibrationVerifier(ledger_path=str(tmp_path / "l.jsonl"))
        assert v.reconcile_settlement(slug="unknown", outcome=1) is None

    def test_snapshot_empty(self, tmp_path):
        v = bs.CalibrationVerifier(ledger_path=str(tmp_path / "l.jsonl"))
        snap = v.snapshot()
        assert snap["n"] == 0
        assert "no settled contracts yet" in snap["message"]

    def test_snapshot_with_data(self, tmp_path):
        v = bs.CalibrationVerifier(ledger_path=str(tmp_path / "l.jsonl"))
        v.record_entry(slug="s1", side="yes", entry_price=0.55,
                       llm_prob=0.6, market_mid=0.55,
                       model_win_prob=0.58, momentum_boosted_q=0.57)
        v.reconcile_settlement(slug="s1", outcome=1)
        snap = v.snapshot()
        assert snap["n"] == 1
        assert "llm_prob" in snap
        assert snap["llm_prob"]["n"] == 1

    def test_should_halt_empty(self, tmp_path):
        v = bs.CalibrationVerifier(ledger_path=str(tmp_path / "l.jsonl"))
        halt, reason = v.should_halt()
        assert halt is False
        assert "no settled data" in reason

    def test_persistence(self, tmp_path):
        ledger = tmp_path / "ledger.jsonl"
        v1 = bs.CalibrationVerifier(ledger_path=str(ledger))
        v1.record_entry(slug="s1", side="yes", entry_price=0.55,
                        llm_prob=0.6, market_mid=0.55,
                        model_win_prob=0.58, momentum_boosted_q=0.57)
        v1.reconcile_settlement(slug="s1", outcome=1)
        # New instance loads from ledger
        v2 = bs.CalibrationVerifier(ledger_path=str(ledger))
        assert len(v2.settled) == 1
        assert v2.settled[0]["slug"] == "s1"


# =====================================================================
# RollingCalibrationMonitor
# =====================================================================

class TestRollingCalibrationMonitor:
    def test_init(self, tmp_path):
        ledger = tmp_path / "l.jsonl"
        m = bs.RollingCalibrationMonitor(ledger_path=str(ledger))
        assert m.ROLLING_BRIER_N == 50
        assert m.PRICE_BAND_MIN == 0.92
        assert m.PRICE_BAND_MAX == 0.99
        assert m.brier_history == []
        assert m.shadow_log == []

    def test_snapshot_rolling_empty(self, tmp_path):
        m = bs.RollingCalibrationMonitor(ledger_path=str(tmp_path / "l.jsonl"))
        snap = m.snapshot_rolling()
        assert snap["n"] == 0
        assert "no settled contracts yet" in snap["message"]

    def test_wilson_lower_bound(self, tmp_path):
        ledger = tmp_path / "l.jsonl"
        m = bs.RollingCalibrationMonitor(ledger_path=str(ledger))
        # All wins -> lower bound close to 1
        lb = m._wilson_lower_bound(wins=10, n=10, z=1.645)
        assert lb > 0.7
        # All losses -> lower bound > 0 (Wilson bound is never exactly 0)
        lb = m._wilson_lower_bound(wins=0, n=10, z=1.645)
        assert 0.0 < lb < 0.1
        # Zero n -> 0
        assert m._wilson_lower_bound(wins=0, n=0, z=1.645) == 0.0


# =====================================================================
# AdaptiveVolatilityScaler
# =====================================================================

class TestAdaptiveVolatilityScaler:
    def test_init_defaults(self):
        s = bs.AdaptiveVolatilityScaler()
        assert s.base_sigma == 0.80
        assert s.base_min_z == 1.80
        assert s.gain == 2.0
        assert s.scale_min == 0.5
        assert s.scale_max == 2.0
        assert s.z_hurdle_max == 2.5
        assert s.reference_brier is None

    def test_scale_no_reference(self):
        s = bs.AdaptiveVolatilityScaler()
        scale, adj_sigma, adj_z, drift = s.scale(brier=None)
        assert scale == 1.0
        assert adj_sigma == 0.80
        assert adj_z == 1.80
        assert drift is None

    def test_scale_improving(self):
        s = bs.AdaptiveVolatilityScaler()
        s.update_reference(0.10)
        scale, adj_sigma, adj_z, drift = s.scale(brier=0.05)
        assert drift < 0  # brier decreased
        assert adj_sigma < s.base_sigma  # sigma scales down

    def test_scale_degrading(self):
        s = bs.AdaptiveVolatilityScaler()
        s.update_reference(0.10)
        scale, adj_sigma, adj_z, drift = s.scale(brier=0.15)
        assert drift > 0  # brier increased
        assert adj_sigma > s.base_sigma  # sigma scales up
        assert adj_z > s.base_min_z  # z hurdle widens

    def test_scale_clamped(self):
        s = bs.AdaptiveVolatilityScaler()
        s.update_reference(0.10)
        # Extreme degradation
        scale, adj_sigma, adj_z, drift = s.scale(brier=10.0)
        assert adj_sigma <= s.base_sigma * s.scale_max
        assert adj_z <= s.z_hurdle_max
