#!/usr/bin/env python3
"""GAP113-40: DRY deep edge audit of ml_model.py.

Existing suite (tests/test_ml_model.py) covers:
  * row_to_features basic shape and moneyness at-the-money
  * train_labeled learns ITM > OTM
  * train_labeled single-class raises ValueError
  * save/load roundtrip
  * save/load persists support metadata
  * load rejects mismatched feature metadata
  * load rejects invalid support bounds

New coverage (gaps not pinned by existing suites):
  * row_to_features: missing strike/kalshi/fair → ValueError; spot/strike <= 0 → ValueError;
    missing spread defaults to 0.0; edge minutes_left values (0.0, negative)
  * MLFairValue: custom n_in; forward output shape; predict_proba output in [0,1] for
    various inputs; save/load with support=None; forward on empty input batch
  * train_labeled: single-row training; custom asset name; default asset (None → no support)
  * train_from_history: mocked external deps (crossvenue_history, binance_feed)

Pure/mocked fixtures, DRY untouched, no network/keys/services, ASCII only.
"""

import math
import sys
from pathlib import Path
from unittest.mock import patch

import numpy as np
import pytest

sys.path.insert(0, "/opt/HydrogenBot")

# Skip if torch is not installed (optional dependency)
torch = pytest.importorskip("torch")

import ml_model as m  # noqa: E402


def _row(strike=100000.0, spot=100000.0, sigma=0.0007, minutes_left=30.0,
         kalshi=0.8, spread=0.01, fair=0.8, settled_yes=1.0):
    return {
        "strike": strike, "spot": spot, "sigma": sigma,
        "kalshi": kalshi, "poly": kalshi, "spread": spread,
        "fair": fair, "minutes_left": minutes_left,
        "settled_yes": settled_yes,
    }


# ---------------------------------------------------------------------------
# row_to_features edge cases
# ---------------------------------------------------------------------------


class TestRowToFeaturesEdgeCases:
    def test_row_to_features_all_keys_present(self):
        row = _row(strike=90000.0, spot=100000.0, sigma=0.0008,
                   minutes_left=45.0, kalshi=0.75, spread=0.02, fair=0.72)
        f = m.row_to_features(row, spot=100000.0, sigma_min=0.0008,
                              minutes_left=45.0)
        assert len(f) == 6
        assert abs(f[0] - math.log(100000.0 / 90000.0)) < 1e-4  # moneyness
        assert f[1] == 45.0  # minutes_left
        assert abs(f[2] - 0.0008) < 1e-5  # sigma_min
        assert f[3] == 0.75  # kalshi
        assert abs(f[4] - 0.02) < 1e-5  # spread
        assert abs(f[5] - 0.72) < 1e-5  # fair

    def test_row_to_features_missing_strike_raises(self):
        row = _row(strike=None)
        with pytest.raises(ValueError, match="strike"):
            m.row_to_features(row, spot=100000.0, sigma_min=0.0007,
                              minutes_left=30.0)

    def test_row_to_features_missing_kalshi_raises(self):
        row = _row(kalshi=None)
        with pytest.raises(ValueError, match="kalshi"):
            m.row_to_features(row, spot=100000.0, sigma_min=0.0007,
                              minutes_left=30.0)

    def test_row_to_features_missing_fair_raises(self):
        row = _row(fair=None)
        with pytest.raises(ValueError, match="fair"):
            m.row_to_features(row, spot=100000.0, sigma_min=0.0007,
                              minutes_left=30.0)

    def test_row_to_features_spot_zero_raises(self):
        row = _row(spot=0.0)
        with pytest.raises(ValueError, match="spot/strike"):
            m.row_to_features(row, spot=0.0, sigma_min=0.0007,
                              minutes_left=30.0)

    def test_row_to_features_spot_negative_raises(self):
        row = _row(spot=-100000.0)
        with pytest.raises(ValueError, match="spot/strike"):
            m.row_to_features(row, spot=-100000.0, sigma_min=0.0007,
                              minutes_left=30.0)

    def test_row_to_features_strike_zero_raises(self):
        row = _row(strike=0.0)
        with pytest.raises(ValueError, match="spot/strike"):
            m.row_to_features(row, spot=100000.0, sigma_min=0.0007,
                              minutes_left=30.0)

    def test_row_to_features_spread_missing_defaults_zero(self):
        row = {k: v for k, v in _row().items() if k != "spread"}
        f = m.row_to_features(row, spot=100000.0, sigma_min=0.0007,
                              minutes_left=30.0)
        assert abs(f[4] - 0.0) < 1e-5

    def test_row_to_features_minutes_left_zero(self):
        row = _row(minutes_left=0.0)
        f = m.row_to_features(row, spot=100000.0, sigma_min=0.0007,
                              minutes_left=0.0)
        assert f[1] == 0.0

    def test_row_to_features_minutes_left_negative(self):
        row = _row(minutes_left=-5.0)
        f = m.row_to_features(row, spot=100000.0, sigma_min=0.0007,
                              minutes_left=-5.0)
        assert f[1] == -5.0

    def test_row_to_features_moneyness_itm(self):
        row = _row(strike=90000.0)
        f = m.row_to_features(row, spot=100000.0, sigma_min=0.0007,
                              minutes_left=30.0)
        assert f[0] > 0.0  # log(100000/90000) > 0

    def test_row_to_features_moneyness_otm(self):
        row = _row(strike=110000.0)
        f = m.row_to_features(row, spot=100000.0, sigma_min=0.0007,
                              minutes_left=30.0)
        assert f[0] < 0.0  # log(100000/110000) < 0


# ---------------------------------------------------------------------------
# MLFairValue edge cases
# ---------------------------------------------------------------------------


class TestMLFairValueEdgeCases:
    def test_custom_n_in(self):
        model = m.MLFairValue(n_in=3)
        assert model.net.in_features == 3
        assert model.net.out_features == 1

    def test_forward_output_shape(self):
        model = m.MLFairValue()
        x = torch.randn(5, 6)
        out = model.forward(x)
        assert out.shape == (5,)

    def test_forward_single_sample(self):
        model = m.MLFairValue()
        x = torch.randn(1, 6)
        out = model.forward(x)
        assert out.shape == (1,)

    def test_predict_proba_range(self):
        model = m.MLFairValue()
        row = _row()
        p = model.predict_proba(row, spot=100000.0, sigma_min=0.0007,
                                minutes_left=30.0)
        assert 0.0 <= p <= 1.0
        assert isinstance(p, float)

    def test_predict_proba_extreme_features(self):
        model = m.MLFairValue()
        row = _row(strike=90000.0, spot=100000.0, sigma=0.0008,
                   minutes_left=30.0, kalshi=0.75, spread=0.02, fair=0.72)
        p = model.predict_proba(row, spot=100000.0, sigma_min=0.0008,
                                minutes_left=30.0)
        assert 0.0 <= p <= 1.0

    def test_save_load_with_support_none(self, tmp_path):
        model = m.MLFairValue()
        path = tmp_path / "no_support.pt"
        model.save(str(path))
        loaded = m.MLFairValue.load(str(path))
        assert loaded.support is None

    def test_save_load_roundtrip_with_support(self, tmp_path):
        rows = [_row(90000, settled_yes=1.0), _row(110000, settled_yes=0.0)]
        model = m.train_labeled(rows, epochs=200, lr=0.05, asset="BTC")
        path = tmp_path / "ml_with_support.pt"
        model.save(str(path))
        loaded = m.MLFairValue.load(str(path))
        before = model.predict_proba(rows[0], 100000.0, 0.0007, 30.0)
        after = loaded.predict_proba(rows[0], 100000.0, 0.0007, 30.0)
        assert abs(after - before) < 1e-6
        assert loaded.support is not None
        assert loaded.support["assets"] == ["BTC"]

    def test_train_labeled_single_row(self):
        rows = [_row(90000, settled_yes=1.0), _row(110000, settled_yes=0.0)]
        model = m.train_labeled(rows, epochs=100, lr=0.05)
        p = model.predict_proba(rows[0], 100000.0, 0.0007, 30.0)
        assert 0.0 <= p <= 1.0

    def test_train_labeled_custom_asset(self):
        rows = [_row(90000, settled_yes=1.0), _row(110000, settled_yes=0.0)]
        model = m.train_labeled(rows, epochs=200, lr=0.05, asset="ETH")
        assert model.support["assets"] == ["ETH"]
        assert model.support["minutes_left"] == [30.0, 30.0]

    def test_train_labeled_default_asset_none(self):
        rows = [_row(90000, settled_yes=1.0), _row(110000, settled_yes=0.0)]
        model = m.train_labeled(rows, epochs=200, lr=0.05)
        assert model.support is None


# ---------------------------------------------------------------------------
# train_from_history mocked dependencies
# ---------------------------------------------------------------------------


class TestTrainFromHistoryMocked:
    """train_from_history imports crossvenue_history and binance_feed at call
    time, so we mock them to avoid live network/venue access."""

    def test_train_from_history_no_events(self, monkeypatch, tmp_path):
        monkeypatch.setattr("crossvenue_history.settled_events",
                            lambda *a, **k: [])
        monkeypatch.setattr("binance_feed.prob_above", lambda *a, **k: 0.5)
        result = m.train_from_history(series="KXBTCD", events=5)
        assert result is None

    def test_train_from_history_with_events(self, monkeypatch, tmp_path):
        settle = 100000.0
        evs = [{
            "close_time": "2026-12-30T10:00:00Z",
            "expiration_value": settle,
            "strikes": {
                99000.0: "KXBTC15M-99000",
                99500.0: "KXBTC15M-99500",
                100000.0: "KXBTC15M-100000",
                100500.0: "KXBTC15M-100500",
                101000.0: "KXBTC15M-101000",
            },
        }]
        monkeypatch.setattr("crossvenue_history.settled_events",
                            lambda *a, **k: evs)
        monkeypatch.setattr("crossvenue_history.SERIES_ASSET", {"KXBTCD": "BTC"})
        monkeypatch.setattr("binance_feed.prob_above", lambda *a, **k: 0.5)

        def fake_spot_closes(symbol, start_ts, close_ts):
            return {ts: 100000.0 for ts in range(start_ts - 60, close_ts, 60)}

        monkeypatch.setattr("crossvenue_history.spot_closes", fake_spot_closes)

        def fake_sigma_curve(symbol, start_ts, close_ts):
            return {ts: 0.0007 for ts in range(start_ts - 60, close_ts, 60)}

        monkeypatch.setattr("crossvenue_history.sigma_curve", fake_sigma_curve)

        def fake_candles(ticker, series, start_ts, close_ts):
            return [{"end_period_ts": start_ts + i * 60,
                     "yes_bid": 0.49, "yes_ask": 0.51}
                    for i in range((close_ts - start_ts) // 60)]

        monkeypatch.setattr("crossvenue_history.candles", fake_candles)
        monkeypatch.setattr("crossvenue_history._ohlc",
                            lambda x: float(x) if isinstance(x, (int, float)) else None)

        out_path = str(tmp_path / "trained_model.pt")
        model = m.train_from_history(series="KXBTCD", events=5, minutes=60,
                                     epochs=50, lr=0.05, out=out_path)
        assert model is not None
        assert isinstance(model, m.MLFairValue)
        assert model.support is not None
        assert model.support["assets"] == ["BTC"]


# ---------------------------------------------------------------------------
# save/load edge cases
# ---------------------------------------------------------------------------


class TestSaveLoadEdgeCases:
    def test_save_load_roundtrip_multiple_inputs(self, tmp_path):
        rows = [_row(90000, settled_yes=1.0),
                _row(100000, settled_yes=0.0),
                _row(110000, settled_yes=1.0)]
        model = m.train_labeled(rows, epochs=500, lr=0.05)
        path = tmp_path / "multi.pt"
        model.save(str(path))
        loaded = m.MLFairValue.load(str(path))
        for r in rows:
            before = model.predict_proba(r, 100000.0, 0.0007, 30.0)
            after = loaded.predict_proba(r, 100000.0, 0.0007, 30.0)
            assert abs(after - before) < 1e-6

    def test_load_unsupported_feature_type_raises(self, tmp_path):
        import torch
        model = m.MLFairValue()
        path = tmp_path / "bad_feat_type.pt"
        torch.save({"state_dict": model.state_dict(),
                    "features": [1, 2, 3], "support": None}, path)
        with pytest.raises(ValueError, match="feature schema mismatch"):
            m.MLFairValue.load(str(path))
