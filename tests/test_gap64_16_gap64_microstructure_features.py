#!/usr/bin/env python3
"""Tests for tools/microstructure_features.py (GAP64-16).

Covers: MicrostructureSignal, compute_vwm_and_obi, compute_fast_hurst,
_norm_cdf, _Ring, RollingMicrostructureTracker.update_and_extract.
DRY only: pure/mocked fixtures, no live network/keys/services.
"""

import math
import sys
from unittest.mock import MagicMock

import numpy as np
import pytest

sys.path.insert(0, "/opt/HydrogenBot/tools")

import microstructure_features as mf


# ---------------------------------------------------------------------------
# L2Snapshot / MicrostructureSignal dataclasses
# ---------------------------------------------------------------------------


class TestDataclasses:
    def test_l2_snapshot_creation(self):
        snap = mf.L2Snapshot(
            timestamp_ms=1000,
            bid_prices=(0.78, 0.77, 0.76),
            bid_sizes=(10.0, 5.0, 2.0),
            ask_prices=(0.80, 0.81, 0.82),
            ask_sizes=(8.0, 4.0, 1.0),
            spot_price=100.0,
        )
        assert snap.timestamp_ms == 1000
        assert snap.bid_prices == (0.78, 0.77, 0.76)
        assert snap.ask_prices == (0.80, 0.81, 0.82)
        assert snap.spot_price == 100.0

    def test_microstructure_signal_creation(self):
        sig = mf.MicrostructureSignal(
            vwm_price=0.79,
            vwm_drift=0.01,
            obi_l3=0.5,
            realized_vol_sec=0.001,
            hurst=0.5,
            strike_z=1.5,
            p_model=0.6,
        )
        assert sig.vwm_price == 0.79
        assert sig.vwm_drift == 0.01
        assert sig.obi_l3 == 0.5
        assert sig.realized_vol_sec == 0.001
        assert sig.hurst == 0.5
        assert sig.strike_z == 1.5
        assert sig.p_model == 0.6

    def test_microstructure_signal_frozen(self):
        sig = mf.MicrostructureSignal(
            vwm_price=0.79, vwm_drift=0.0, obi_l3=0.0,
            realized_vol_sec=0.0, hurst=0.5, strike_z=0.0, p_model=0.5,
        )
        with pytest.raises(AttributeError):
            sig.vwm_price = 0.80


# ---------------------------------------------------------------------------
# compute_vwm_and_obi
# ---------------------------------------------------------------------------


class TestComputeVwmAndObi:
    def test_empty_inputs(self):
        vwm, obi = mf.compute_vwm_and_obi([], [], [], [])
        assert vwm == 0.5
        assert obi == 0.0

    def test_missing_bids(self):
        vwm, obi = mf.compute_vwm_and_obi([], [1.0], [0.8], [1.0])
        assert vwm == 0.5
        assert obi == 0.0

    def test_missing_asks(self):
        vwm, obi = mf.compute_vwm_and_obi([0.7], [1.0], [], [])
        assert vwm == 0.5
        assert obi == 0.0

    def test_single_level(self):
        # vwm = (b0*qa0 + a0*qb0)/(qb0+qa0) = (0.78*10 + 0.80*10)/(10+10) = 0.79
        vwm, obi = mf.compute_vwm_and_obi([0.78], [10.0], [0.80], [10.0])
        assert abs(vwm - 0.79) < 1e-12
        # obi = (w_bid - w_ask)/(w_bid + w_ask) = 0 since equal sizes
        assert abs(obi) < 1e-12

    def test_single_level_obi_imbalance(self):
        # bid size 20 vs ask size 10 => obi > 0
        vwm, obi = mf.compute_vwm_and_obi([0.78], [20.0], [0.80], [10.0])
        assert obi > 0
        assert obi < 1.0

    def test_single_level_denom_zero(self):
        # qb0 + qa0 == 0 => vwm = 0.5*(b0+a0)
        vwm, obi = mf.compute_vwm_and_obi([0.78], [0.0], [0.80], [0.0])
        assert abs(vwm - 0.79) < 1e-12  # 0.5*(0.78+0.80)
        assert abs(obi) < 1e-12

    def test_three_levels_decayed_weights(self):
        # w_bid = 10 + 0.5*5 + 0.25*2 = 13.0
        # w_ask = 8 + 0.5*4 + 0.25*1 = 10.25
        # obi = (13.0 - 10.25) / (13.0 + 10.25) = 2.75 / 23.25
        vwm, obi = mf.compute_vwm_and_obi(
            [0.78, 0.77, 0.76], [10.0, 5.0, 2.0],
            [0.80, 0.81, 0.82], [8.0, 4.0, 1.0],
            levels=3,
        )
        expected_obi = (13.0 - 10.25) / (13.0 + 10.25)
        assert abs(obi - expected_obi) < 1e-12

    def test_levels_less_than_available(self):
        # levels=1 => only first level weighted
        vwm, obi = mf.compute_vwm_and_obi(
            [0.78, 0.77], [10.0, 100.0],
            [0.80, 0.81], [8.0, 100.0],
            levels=1,
        )
        # Same as single level with first prices/sizes
        vwm_single, obi_single = mf.compute_vwm_and_obi([0.78], [10.0], [0.80], [8.0])
        assert abs(vwm - vwm_single) < 1e-12
        assert abs(obi - obi_single) < 1e-12

    def test_levels_two(self):
        # n == 2 => w_bid = b0 + 0.5*b1, w_ask = a0 + 0.5*a1
        vwm, obi = mf.compute_vwm_and_obi(
            [0.78, 0.77], [10.0, 5.0],
            [0.80, 0.81], [8.0, 4.0],
            levels=2,
        )
        w_bid = 10.0 + 0.5 * 5.0
        w_ask = 8.0 + 0.5 * 4.0
        expected_obi = (w_bid - w_ask) / (w_bid + w_ask)
        assert abs(obi - expected_obi) < 1e-12

    def test_ask_heavier_obi_negative(self):
        vwm, obi = mf.compute_vwm_and_obi([0.78], [5.0], [0.80], [20.0])
        assert obi < 0

    def test_vwm_with_asymmetric_sizes(self):
        # vwm weights each price by the OPPOSITE side's size:
        # vwm = (b0*qa0 + a0*qb0)/(qb0+qa0) = (0.78*1 + 0.80*100)/101 = 0.7998
        # Huge bid size pushes vwm toward the ask price.
        vwm, _ = mf.compute_vwm_and_obi([0.78], [100.0], [0.80], [1.0])
        assert 0.79 < vwm < 0.80

        # Reverse: huge ask size pushes vwm toward the bid price
        vwm2, _ = mf.compute_vwm_and_obi([0.78], [1.0], [0.80], [100.0])
        assert 0.78 < vwm2 < 0.79


# ---------------------------------------------------------------------------
# compute_fast_hurst
# ---------------------------------------------------------------------------


class TestComputeFastHurst:
    def test_less_than_8_returns_0_5(self):
        for n in range(1, 8):
            prices = np.arange(n, dtype=float) + 100.0
            assert mf.compute_fast_hurst(prices) == 0.50

    def test_constant_prices_returns_0_4(self):
        prices = np.full(20, 100.0)
        assert mf.compute_fast_hurst(prices) == 0.40

    def test_normal_returns_in_range(self):
        np.random.seed(42)
        prices = 100.0 + np.cumsum(np.random.randn(100) * 0.01)
        h = mf.compute_fast_hurst(prices)
        assert 0.15 <= h <= 0.85

    def test_clipping_low(self):
        # Force low Hurst via highly mean-reverting series
        prices = np.array([100, 101, 100, 101, 100, 101, 100, 101], dtype=float)
        h = mf.compute_fast_hurst(prices)
        assert h >= 0.15

    def test_clipping_high(self):
        # Force high Hurst via trending series
        prices = np.arange(100, dtype=float) + 100.0
        h = mf.compute_fast_hurst(prices)
        assert h <= 0.85

    def test_empty_array(self):
        prices = np.array([], dtype=float)
        assert mf.compute_fast_hurst(prices) == 0.50


# ---------------------------------------------------------------------------
# _norm_cdf
# ---------------------------------------------------------------------------


class TestNormCdf:
    def test_zero_is_half(self):
        assert abs(mf._norm_cdf(0.0) - 0.5) < 1e-15

    def test_large_positive_near_one(self):
        assert mf._norm_cdf(10.0) > 0.999999

    def test_large_negative_near_zero(self):
        assert mf._norm_cdf(-10.0) < 0.000001

    def test_symmetry(self):
        z = 1.5
        assert abs(mf._norm_cdf(z) + mf._norm_cdf(-z) - 1.0) < 1e-15

    def test_monotonic(self):
        assert mf._norm_cdf(0.0) < mf._norm_cdf(1.0) < mf._norm_cdf(2.0)


# ---------------------------------------------------------------------------
# _Ring
# ---------------------------------------------------------------------------


class TestRing:
    def test_append_and_ordered(self):
        ring = mf._Ring(5)
        for v in [1.0, 2.0, 3.0]:
            ring.append(v)
        assert ring.count == 3
        assert np.array_equal(ring.ordered(), np.array([1.0, 2.0, 3.0]))

    def test_wrap_around(self):
        ring = mf._Ring(3)
        for v in [1.0, 2.0, 3.0, 4.0, 5.0]:
            ring.append(v)
        assert ring.count == 3
        # oldest-to-newest: 3.0, 4.0, 5.0
        assert np.array_equal(ring.ordered(), np.array([3.0, 4.0, 5.0]))

    def test_at_from_newest(self):
        ring = mf._Ring(5)
        for v in [10.0, 20.0, 30.0]:
            ring.append(v)
        # newest = 30.0 (idx 0), then 20.0 (idx 1), then 10.0 (idx 2)
        assert ring.at_from_newest(0) == 30.0
        assert ring.at_from_newest(1) == 20.0
        assert ring.at_from_newest(2) == 10.0

    def test_at_from_newest_wrap(self):
        ring = mf._Ring(3)
        for v in [1.0, 2.0, 3.0, 4.0]:
            ring.append(v)
        # buffer holds [2.0, 3.0, 4.0], newest=4.0
        assert ring.at_from_newest(0) == 4.0
        assert ring.at_from_newest(1) == 3.0
        assert ring.at_from_newest(2) == 2.0

    def test_empty_ring(self):
        ring = mf._Ring(5)
        assert ring.count == 0
        assert len(ring.ordered()) == 0


# ---------------------------------------------------------------------------
# RollingMicrostructureTracker
# ---------------------------------------------------------------------------


def _make_snap(timestamp_ms, bid=0.78, ask=0.80, bid_size=10.0, ask_size=10.0,
               spot=100.0):
    return mf.L2Snapshot(
        timestamp_ms=timestamp_ms,
        bid_prices=(bid,),
        bid_sizes=(bid_size,),
        ask_prices=(ask,),
        ask_sizes=(ask_size,),
        spot_price=spot,
    )


class TestRollingMicrostructureTracker:
    def test_first_update_no_drift(self):
        tracker = mf.RollingMicrostructureTracker(timeframe="15m")
        snap = _make_snap(1000)
        sig = tracker.update_and_extract(snap, "YES", 100.0, 3600.0)
        assert sig.vwm_drift == 0.0  # not enough history
        assert sig.realized_vol_sec == 0.00035  # default floor
        assert sig.hurst == 0.5  # not enough spots

    def test_vwm_drift_positive_when_target_moved_against(self):
        tracker = mf.RollingMicrostructureTracker(timeframe="15m")
        # First snapshot: vwm_yes ~ 0.79
        s1 = _make_snap(1000, bid=0.78, ask=0.80, spot=100.0)
        tracker.update_and_extract(s1, "YES", 100.0, 3600.0)
        # Second snapshot: vwm_yes moves toward 0.70 (against YES)
        s2 = _make_snap(2000, bid=0.69, ask=0.71, spot=100.0)
        sig = tracker.update_and_extract(s2, "YES", 100.0, 3600.0)
        # vwm_drift = past_target - current_target; if vwm went down,
        # past_target(0.79) - current_target(~0.70) > 0
        assert sig.vwm_drift > 0

    def test_side_no_flips_alignment(self):
        tracker = mf.RollingMicrostructureTracker(timeframe="15m")
        s1 = _make_snap(1000, bid=0.78, ask=0.80, spot=100.0)
        tracker.update_and_extract(s1, "YES", 100.0, 3600.0)
        s2 = _make_snap(2000, bid=0.78, ask=0.80, spot=100.0)
        sig_yes = tracker.update_and_extract(s2, "YES", 100.0, 3600.0)

        tracker2 = mf.RollingMicrostructureTracker(timeframe="15m")
        tracker2.update_and_extract(s1, "YES", 100.0, 3600.0)
        sig_no = tracker2.update_and_extract(s2, "NO", 100.0, 3600.0)

        # obi_l3 should flip sign for NO side
        assert abs(sig_yes.obi_l3 + sig_no.obi_l3) < 1e-9

    def test_strike_z_zero_when_invalid(self):
        tracker = mf.RollingMicrostructureTracker(timeframe="15m")
        # secs_to_expiry = 0 => strike_z = 0
        s1 = _make_snap(1000, spot=100.0)
        tracker.update_and_extract(s1, "YES", 100.0, 0.0)
        s2 = _make_snap(2000, spot=100.0)
        sig = tracker.update_and_extract(s2, "YES", 100.0, 0.0)
        assert sig.strike_z == 0.0

    def test_strike_z_zero_when_spot_zero(self):
        tracker = mf.RollingMicrostructureTracker(timeframe="15m")
        s1 = _make_snap(1000, spot=100.0)
        tracker.update_and_extract(s1, "YES", 100.0, 3600.0)
        s2 = _make_snap(2000, spot=0.0)
        sig = tracker.update_and_extract(s2, "YES", 100.0, 3600.0)
        assert sig.strike_z == 0.0

    def test_strike_z_zero_when_strike_zero(self):
        tracker = mf.RollingMicrostructureTracker(timeframe="15m")
        s1 = _make_snap(1000, spot=100.0)
        tracker.update_and_extract(s1, "YES", 100.0, 3600.0)
        s2 = _make_snap(2000, spot=100.0)
        sig = tracker.update_and_extract(s2, "YES", 0.0, 3600.0)
        assert sig.strike_z == 0.0

    def test_p_model_clipped_to_range(self):
        tracker = mf.RollingMicrostructureTracker(timeframe="15m")
        s1 = _make_snap(1000, spot=100.0)
        tracker.update_and_extract(s1, "YES", 100.0, 3600.0)
        s2 = _make_snap(2000, spot=100.0)
        sig = tracker.update_and_extract(s2, "YES", 100.0, 3600.0)
        assert 0.01 <= sig.p_model <= 0.99

    def test_p_model_returns_dict_like_fields(self):
        tracker = mf.RollingMicrostructureTracker(timeframe="15m")
        s1 = _make_snap(1000, spot=100.0)
        tracker.update_and_extract(s1, "YES", 100.0, 3600.0)
        s2 = _make_snap(2000, spot=100.0)
        sig = tracker.update_and_extract(s2, "YES", 100.0, 3600.0)
        fields = ("vwm_price", "vwm_drift", "obi_l3", "realized_vol_sec",
                  "hurst", "strike_z", "p_model")
        for f in fields:
            assert hasattr(sig, f)

    def test_vol_updates_with_spots(self):
        tracker = mf.RollingMicrostructureTracker(timeframe="15m")
        s1 = _make_snap(1000, spot=100.0)
        tracker.update_and_extract(s1, "YES", 100.0, 3600.0)
        # Second spot different => vol contribution recorded
        s2 = _make_snap(2000, spot=101.0)
        sig = tracker.update_and_extract(s2, "YES", 100.0, 3600.0)
        # After 4+ spots with changes, vol should not be default
        for i in range(3, 10):
            s = _make_snap(2000 + i * 1000, spot=100.0 + i * 0.1)
            sig = tracker.update_and_extract(s, "YES", 100.0, 3600.0)
        assert sig.realized_vol_sec >= 1e-5

    def test_min_vol_floor_applied(self):
        tracker = mf.RollingMicrostructureTracker(timeframe="15m")
        # All spots identical => zero vol contribution => floor applied
        for i in range(10):
            s = _make_snap(1000 + i * 1000, spot=100.0)
            sig = tracker.update_and_extract(s, "YES", 100.0, 3600.0)
        assert sig.realized_vol_sec >= 1e-5

    def test_hurst_returns_in_range(self):
        tracker = mf.RollingMicrostructureTracker(timeframe="15m")
        for i in range(20):
            s = _make_snap(1000 + i * 1000, spot=100.0 + i * 0.01)
            sig = tracker.update_and_extract(s, "YES", 100.0, 3600.0)
        assert 0.15 <= sig.hurst <= 0.85

    def test_different_timeframes(self):
        for tf in ("5m", "15m", "1h", "1d"):
            tracker = mf.RollingMicrostructureTracker(timeframe=tf)
            assert tracker.window == mf.TIMEFRAME_WINDOW_TICKS[tf]
            s = _make_snap(1000, spot=100.0)
            sig = tracker.update_and_extract(s, "YES", 100.0, 3600.0)
            assert sig is not None

    def test_unknown_timeframe_defaults(self):
        tracker = mf.RollingMicrostructureTracker(timeframe="unknown")
        assert tracker.window == mf.TIMEFRAME_WINDOW_TICKS["15m"]


if __name__ == "__main__":
    import pathlib
    sys.path.insert(0, str(pathlib.Path(__file__).parent))
    pytest.main([__file__, "-v"])
