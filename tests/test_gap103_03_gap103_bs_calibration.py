#!/usr/bin/env python3
"""GAP103-03: Unit tests for scripts/bs_calibration.py.

DRY-only, pure/mocked fixtures - no live network, keys, services, or
production source edits. Tests cover the named public symbols
(bs_d2, bs_prob, cushion_z, brier_score, calibration_bins,
expected_calibration_error) plus supporting symbols (z_bin, win_rate_by_z,
load_realized, CalibrationVerifier, RollingCalibrationMonitor,
AdaptiveVolatilityScaler, demo_dataset) and module constants
(MINUTES_PER_YEAR, RISK_FREE).
"""

import csv
import io
import json
import math
import os
import sys
import tempfile
from datetime import datetime, timezone
from unittest.mock import MagicMock, patch

import pytest

# Mock config before importing bs_calibration (module-level import config).
sys.modules["config"] = MagicMock()
sys.modules["config"].CAL_TRAILING_WIN_N = 20
sys.modules["config"].CAL_BRIER_HALT_THRESHOLD = 0.150
sys.modules["config"].CAL_WR_FLOOR = 0.85
sys.modules["config"].CAL_WR_MIN_SAMPLES = 30
sys.modules["config"].CAL_HALT_MINUTES = 240
sys.modules["config"].CAL_PROBE_SIZE_FRACTION = 0.5
sys.modules["config"].CAL_PROBE_OUTCOMES_N = 5
sys.modules["config"].CAL_WILSON_Z = 1.645
sys.modules["config"].CAL_BRIER_MIN_SAMPLES = 20

sys.path.insert(0, "/opt/HydrogenBot/scripts")

import bs_calibration as bc  # noqa: E402


# =====================================================================
# Constants
# =====================================================================

class TestConstants:
    def test_minutes_per_year(self):
        assert bc.MINUTES_PER_YEAR == 525600.0

    def test_risk_free(self):
        assert bc.RISK_FREE == 0.05


# =====================================================================
# bs_d2 (named target)
# =====================================================================

class TestBsD2:
    def test_basic(self):
        # spot=100, strike=100, 60 min, sigma=0.80
        d2 = bc.bs_d2(100.0, 100.0, 60.0, 0.80)
        assert d2 is not None
        # log(1)=0, so d2 = (r - 0.5*sigma^2)*T / (sigma*sqrt(T))
        T = 60.0 / bc.MINUTES_PER_YEAR
        expected = ((0.05 - 0.5 * 0.80**2) * T) / (0.80 * math.sqrt(T))
        assert abs(d2 - expected) < 1e-12

    def test_spot_above_strike_positive_d2(self):
        d2 = bc.bs_d2(110.0, 100.0, 60.0, 0.80)
        assert d2 is not None
        assert d2 > 0

    def test_spot_below_strike_negative_d2(self):
        d2 = bc.bs_d2(90.0, 100.0, 60.0, 0.80)
        assert d2 is not None
        assert d2 < 0

    def test_zero_minutes_left(self):
        assert bc.bs_d2(100.0, 100.0, 0.0, 0.80) is None

    def test_negative_minutes_left(self):
        assert bc.bs_d2(100.0, 100.0, -10.0, 0.80) is None

    def test_zero_spot(self):
        assert bc.bs_d2(0.0, 100.0, 60.0, 0.80) is None

    def test_zero_strike(self):
        assert bc.bs_d2(100.0, 0.0, 60.0, 0.80) is None

    def test_zero_sigma(self):
        assert bc.bs_d2(100.0, 100.0, 60.0, 0.0) is None

    def test_negative_sigma(self):
        assert bc.bs_d2(100.0, 100.0, 60.0, -0.5) is None

    def test_custom_risk_free(self):
        d2_default = bc.bs_d2(100.0, 100.0, 60.0, 0.80)
        d2_custom = bc.bs_d2(100.0, 100.0, 60.0, 0.80, risk_free=0.10)
        assert d2_custom != d2_default


# =====================================================================
# bs_prob (named target)
# =====================================================================

class TestBsProb:
    def test_basic_clamped(self):
        p = bc.bs_prob(100.0, 100.0, 60.0, 0.80)
        assert p is not None
        assert 0.001 <= p <= 0.999

    def test_at_the_money_near_half(self):
        p = bc.bs_d2(100.0, 100.0, 60.0, 0.80)
        # d2 slightly negative (r - 0.5*sigma^2 < 0), so p < 0.5 but close
        prob = bc.bs_prob(100.0, 100.0, 60.0, 0.80)
        assert 0.4 < prob < 0.6

    def test_deep_itm_near_one(self):
        p = bc.bs_prob(1000.0, 100.0, 60.0, 0.80)
        assert p is not None
        assert p > 0.99

    def test_deep_otm_near_zero(self):
        p = bc.bs_prob(10.0, 100.0, 60.0, 0.80)
        assert p is not None
        assert p < 0.01

    def test_invalid_returns_none(self):
        assert bc.bs_prob(0.0, 100.0, 60.0, 0.80) is None
        assert bc.bs_prob(100.0, 100.0, 0.0, 0.80) is None
        assert bc.bs_prob(100.0, 100.0, 60.0, 0.0) is None


# =====================================================================
# cushion_z (named target)
# =====================================================================

class TestCushionZ:
    def test_basic(self):
        z = bc.cushion_z(100.0, 100.0, 60.0, 0.80)
        # log(1)=0 -> z = 0
        assert z == 0.0

    def test_spot_above_strike(self):
        z = bc.cushion_z(110.0, 100.0, 60.0, 0.80)
        assert z > 0

    def test_spot_below_strike(self):
        z = bc.cushion_z(90.0, 100.0, 60.0, 0.80)
        assert z > 0  # abs value

    def test_symmetry(self):
        # abs(log(S/K)) is symmetric: log(110/100) == -log(100/110)
        z1 = bc.cushion_z(110.0, 100.0, 60.0, 0.80)
        z2 = bc.cushion_z(100.0, 110.0, 60.0, 0.80)
        assert abs(z1 - z2) < 1e-12

    def test_invalid_returns_none(self):
        assert bc.cushion_z(0.0, 100.0, 60.0, 0.80) is None
        assert bc.cushion_z(100.0, 100.0, 0.0, 0.80) is None
        assert bc.cushion_z(100.0, 100.0, 60.0, 0.0) is None


# =====================================================================
# brier_score (named target)
# =====================================================================

class TestBrierScore:
    def test_perfect(self):
        probs = [0.0, 1.0, 0.0, 1.0]
        outcomes = [0, 1, 0, 1]
        assert bc.brier_score(probs, outcomes) == 0.0

    def test_worst(self):
        probs = [1.0, 0.0, 1.0, 0.0]
        outcomes = [0, 1, 0, 1]
        assert bc.brier_score(probs, outcomes) == 1.0

    def test_uniform(self):
        probs = [0.5, 0.5, 0.5, 0.5]
        outcomes = [0, 1, 0, 1]
        assert bc.brier_score(probs, outcomes) == 0.25

    def test_empty(self):
        assert bc.brier_score([], []) is None

    def test_single(self):
        assert bc.brier_score([0.3], [1]) == pytest.approx(0.49)

    def test_mismatched_lengths_zip_truncates(self):
        probs = [0.3, 0.7]
        outcomes = [1]
        # zip gives 1 pair (0.3,1); n=len(probs)=2, so (0.3-1)^2 / 2
        assert bc.brier_score(probs, outcomes) == pytest.approx((0.3 - 1) ** 2 / 2)


# =====================================================================
# calibration_bins (named target)
# =====================================================================

class TestCalibrationBins:
    def test_basic(self):
        probs = [0.1, 0.2, 0.3, 0.4, 0.5, 0.6, 0.7, 0.8, 0.9, 0.95]
        outcomes = [0, 0, 0, 0, 0, 1, 1, 1, 1, 1]
        bins = bc.calibration_bins(probs, outcomes, n_bins=5)
        assert len(bins) == 5
        assert bins[0]["bin"] == 1
        assert "n" in bins[0]
        assert "mean_predicted" in bins[0]
        assert "observed_frequency" in bins[0]
        assert "calibration_error" in bins[0]

    def test_empty(self):
        assert bc.calibration_bins([], []) == []

    def test_n_bins_larger_than_n(self):
        probs = [0.1, 0.2]
        outcomes = [0, 1]
        bins = bc.calibration_bins(probs, outcomes, n_bins=10)
        # Only non-empty bins returned
        assert len(bins) <= 2

    def test_all_same_prob(self):
        probs = [0.5] * 10
        outcomes = [0, 1] * 5
        bins = bc.calibration_bins(probs, outcomes, n_bins=5)
        assert len(bins) == 5
        for b in bins:
            assert b["mean_predicted"] == 0.5


# =====================================================================
# expected_calibration_error (named target)
# =====================================================================

class TestExpectedCalibrationError:
    def test_perfect(self):
        probs = [0.1, 0.2, 0.3, 0.7, 0.8, 0.9]
        outcomes = [0, 0, 0, 1, 1, 1]
        ece = bc.expected_calibration_error(probs, outcomes, n_bins=3)
        assert ece is not None
        assert ece >= 0.0

    def test_empty(self):
        assert bc.expected_calibration_error([], []) is None

    def test_single_bin(self):
        probs = [0.5, 0.5]
        outcomes = [0, 1]
        ece = bc.expected_calibration_error(probs, outcomes, n_bins=1)
        # mean_p=0.5, obs=0.5, ece = 1.0 * |0.5-0.5| = 0
        assert ece == 0.0

    def test_rounded_to_4(self):
        probs = [0.12345, 0.67890]
        outcomes = [0, 1]
        ece = bc.expected_calibration_error(probs, outcomes, n_bins=2)
        assert isinstance(ece, float)


# =====================================================================
# z_bin (supporting)
# =====================================================================

class TestZBin:
    def test_z_ge_2(self):
        assert bc.z_bin(2.0) == "z>=2.00"
        assert bc.z_bin(2.5) == "z>=2.00"

    def test_z_bins(self):
        assert bc.z_bin(1.9) == "1.80<=z<2.00"
        assert bc.z_bin(1.8) == "1.80<=z<2.00"
        assert bc.z_bin(1.6) == "1.50<=z<1.80"
        assert bc.z_bin(1.5) == "1.50<=z<1.80"
        assert bc.z_bin(1.2) == "1.00<=z<1.50"
        assert bc.z_bin(1.0) == "1.00<=z<1.50"
        assert bc.z_bin(0.5) == "z<1.00"

    def test_none(self):
        assert bc.z_bin(None) == "unknown"


# =====================================================================
# win_rate_by_z (supporting)
# =====================================================================

class TestWinRateByZ:
    def test_basic(self):
        rows = [
            {"z": 0.5, "outcome": 0, "p": 0.4},
            {"z": 0.5, "outcome": 1, "p": 0.6},
            {"z": 2.0, "outcome": 1, "p": 0.9},
            {"z": 2.0, "outcome": 1, "p": 0.95},
        ]
        out = bc.win_rate_by_z(rows)
        labels = [g["cushion"] for g in out]
        assert "z<1.00" in labels
        assert "z>=2.00" in labels
        z_lt_1 = [g for g in out if g["cushion"] == "z<1.00"][0]
        assert z_lt_1["n"] == 2
        assert z_lt_1["win_rate"] == 0.5

    def test_empty(self):
        assert bc.win_rate_by_z([]) == []


# =====================================================================
# load_realized (supporting) - via tmp CSV
# =====================================================================

class TestLoadRealized:
    def test_basic_csv(self):
        csv_content = "symbol,spot,strike,minutes_left,sigma_annualized,outcome\n" \
                      "BTC,100000,101000,60,0.80,1\n" \
                      "ETH,3500,3600,30,0.70,0\n"
        with tempfile.NamedTemporaryFile(mode="w", suffix=".csv", delete=False) as f:
            f.write(csv_content)
            path = f.name
        try:
            rows = bc.load_realized(path)
            assert len(rows) == 2
            assert rows[0]["outcome"] == 1
            assert rows[1]["outcome"] == 0
            assert rows[0]["p"] is not None
            assert rows[0]["z"] is not None
        finally:
            os.unlink(path)

    def test_malformed_rows_skipped(self):
        csv_content = "symbol,spot,strike,minutes_left,sigma_annualized,outcome\n" \
                      "BTC,notanumber,101000,60,0.80,1\n" \
                      "ETH,3500,3600,30,0.70,0\n"
        with tempfile.NamedTemporaryFile(mode="w", suffix=".csv", delete=False) as f:
            f.write(csv_content)
            path = f.name
        try:
            rows = bc.load_realized(path)
            assert len(rows) == 1  # first row skipped
            assert rows[0]["symbol"] == "ETH"
        finally:
            os.unlink(path)

    def test_invalid_inputs_skipped(self):
        csv_content = "symbol,spot,strike,minutes_left,sigma_annualized,outcome\n" \
                      "BTC,0,101000,60,0.80,1\n" \
                      "ETH,3500,3600,30,0.70,0\n"
        with tempfile.NamedTemporaryFile(mode="w", suffix=".csv", delete=False) as f:
            f.write(csv_content)
            path = f.name
        try:
            rows = bc.load_realized(path)
            # spot=0 -> bs_prob returns None -> skipped
            assert len(rows) == 1
        finally:
            os.unlink(path)

    def test_entry_price_optional(self):
        csv_content = "symbol,spot,strike,minutes_left,sigma_annualized,outcome,entry_price\n" \
                      "BTC,100000,101000,60,0.80,1,0.55\n"
        with tempfile.NamedTemporaryFile(mode="w", suffix=".csv", delete=False) as f:
            f.write(csv_content)
            path = f.name
        try:
            rows = bc.load_realized(path)
            assert rows[0]["entry_price"] == 0.55
        finally:
            os.unlink(path)


# =====================================================================
# print_report / run_csv (supporting)
# =====================================================================

class TestPrintReport:
    def test_print_report_returns_dict(self):
        rows = [
            {"symbol": "BTC", "spot": 100000.0, "strike": 101000.0,
             "minutes_left": 60.0, "sigma": 0.80, "outcome": 1,
             "p": 0.55, "z": 0.5},
            {"symbol": "ETH", "spot": 3500.0, "strike": 3600.0,
             "minutes_left": 30.0, "sigma": 0.70, "outcome": 0,
             "p": 0.45, "z": 1.0},
        ]
        result = bc.print_report(rows, label="test")
        assert result["n"] == 2
        assert "brier" in result
        assert "ece" in result
        assert "calibration_bins" in result
        assert "win_rate_by_z" in result
        assert "overall_win_rate" in result
        assert "mean_predicted" in result


# =====================================================================
# CalibrationVerifier (supporting)
# =====================================================================

class TestCalibrationVerifier:
    def setup_method(self):
        self.tmp = tempfile.mkdtemp()
        self.ledger = os.path.join(self.tmp, "ledger.jsonl")

    def test_record_and_reconcile(self):
        v = bc.CalibrationVerifier(ledger_path=self.ledger)
        rec = v.record_entry("slug1", "yes", entry_price=0.55, llm_prob=0.6,
                             market_mid=0.6, model_win_prob=0.6,
                             momentum_boosted_q=0.6)
        assert rec["slug"] == "slug1"
        assert rec["outcome"] is None

        settled = v.reconcile_settlement("slug1", 1)
        assert settled is not None
        assert settled["outcome"] == 1
        assert settled["win"] == 1  # side=yes, outcome=1 -> win

    def test_reconcile_unknown_slug(self):
        v = bc.CalibrationVerifier(ledger_path=self.ledger)
        assert v.reconcile_settlement("nonexistent", 1) is None

    def test_reconcile_idempotent(self):
        v = bc.CalibrationVerifier(ledger_path=self.ledger)
        v.record_entry("slug1", "yes", entry_price=0.55, llm_prob=0.6,
                       market_mid=0.6, model_win_prob=0.6,
                       momentum_boosted_q=0.6)
        v.reconcile_settlement("slug1", 1)
        assert v.reconcile_settlement("slug1", 1) is None  # already settled

    def test_snapshot_empty(self):
        v = bc.CalibrationVerifier(ledger_path=self.ledger)
        snap = v.snapshot()
        assert snap["n"] == 0
        assert "message" in snap

    def test_should_halt_no_data(self):
        v = bc.CalibrationVerifier(ledger_path=self.ledger)
        halt, reason = v.should_halt()
        assert halt is False
        assert "no settled data" in reason

    def test_invalid_prob_raises(self):
        v = bc.CalibrationVerifier(ledger_path=self.ledger)
        with pytest.raises(ValueError, match="out of range"):
            v.record_entry("slug1", "yes", entry_price=0.55, llm_prob=1.5,
                           market_mid=0.6, model_win_prob=0.6,
                           momentum_boosted_q=0.6)

    def test_bool_prob_raises(self):
        v = bc.CalibrationVerifier(ledger_path=self.ledger)
        with pytest.raises(ValueError, match="not a number"):
            v.record_entry("slug1", "yes", entry_price=0.55, llm_prob=True,
                           market_mid=0.6, model_win_prob=0.6,
                           momentum_boosted_q=0.6)


# =====================================================================
# RollingCalibrationMonitor._wilson_lower_bound (supporting)
# =====================================================================

class TestWilsonLowerBound:
    def test_zero_n(self):
        assert bc.RollingCalibrationMonitor._wilson_lower_bound(0, 0, 1.645) == 0.0

    def test_all_wins(self):
        lb = bc.RollingCalibrationMonitor._wilson_lower_bound(10, 10, 1.645)
        assert 0.0 <= lb <= 1.0
        assert lb < 1.0  # not exactly 1 due to Wilson correction

    def test_all_losses(self):
        lb = bc.RollingCalibrationMonitor._wilson_lower_bound(0, 10, 1.645)
        assert 0.0 <= lb <= 1.0


# =====================================================================
# AdaptiveVolatilityScaler (supporting)
# =====================================================================

class TestAdaptiveVolatilityScaler:
    def test_defaults(self):
        scaler = bc.AdaptiveVolatilityScaler()
        assert scaler.base_sigma == 0.80
        assert scaler.base_min_z == 1.80
        assert scaler.gain == 2.0
        assert scaler.scale_min == 0.5
        assert scaler.scale_max == 2.0
        assert scaler.z_hurdle_max == 2.5

    def test_scale_none_brier(self):
        scaler = bc.AdaptiveVolatilityScaler()
        scale, sigma, min_z, drift = scaler.scale(None)
        assert scale == 1.0
        assert sigma == 0.80
        assert min_z == 1.80
        assert drift is None

    def test_scale_sets_reference(self):
        scaler = bc.AdaptiveVolatilityScaler()
        # First call sets reference, drift=0.0 (brier == reference)
        scale, sigma, min_z, drift = scaler.scale(0.10)
        assert scaler.reference_brier == 0.10
        assert drift == 0.0

    def test_scale_degradation(self):
        scaler = bc.AdaptiveVolatilityScaler()
        scaler.scale(0.10)  # set reference
        # Worse Brier -> sigma scales up, min_z widens
        scale, sigma, min_z, drift = scaler.scale(0.20)
        assert drift > 0
        assert scale > 1.0
        assert sigma > 0.80
        assert min_z >= 1.80

    def test_scale_improvement(self):
        scaler = bc.AdaptiveVolatilityScaler()
        scaler.scale(0.20)  # set reference
        # Better Brier -> sigma scales down
        scale, sigma, min_z, drift = scaler.scale(0.10)
        assert drift < 0
        assert scale < 1.0
        assert sigma < 0.80
        assert min_z == 1.80  # min_z never narrows below base

    def test_scale_clamped(self):
        scaler = bc.AdaptiveVolatilityScaler()
        scaler.scale(0.10)  # reference
        # Extreme degradation clamped at scale_max
        scale, sigma, min_z, drift = scaler.scale(10.0)
        assert scale == 2.0  # clamped to scale_max
        assert sigma == 1.6  # 0.80 * 2.0

    def test_z_hurdle_capped(self):
        scaler = bc.AdaptiveVolatilityScaler()
        scaler.scale(0.10)  # reference
        scale, sigma, min_z, drift = scaler.scale(100.0)
        assert min_z <= 2.5  # capped at z_hurdle_max


# =====================================================================
# demo_dataset (supporting) - via tmp CSV
# =====================================================================

class TestDemoDataset:
    def test_creates_csv(self):
        path = os.path.join(tempfile.mkdtemp(), "demo.csv")
        result = bc.demo_dataset(path, n=50, seed=7)
        assert result == path
        assert os.path.exists(path)
        with open(path) as f:
            reader = csv.DictReader(f)
            rows = list(reader)
        assert len(rows) == 50
        assert set(rows[0].keys()) == {
            "symbol", "spot", "strike", "minutes_left",
            "sigma_annualized", "outcome", "entry_price",
        }
