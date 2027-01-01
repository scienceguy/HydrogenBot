#!/usr/bin/env python3
"""GAP64-12: scripts/train_ml_hf.py audit (DRY only, pure/mocked fixtures).

Focus: the two named public symbols plus the pure pipeline they sit on.

  feature_matrix(df)     row_to_features over the prepared frame's columns,
                         order/alignment and shape pinned; empty input raises
                         (np.stack([]) -> ValueError; documented, not a contract
                         of a non-empty frame).
  split_train_test(...)  day-based split with the embargo gap EXCLUDED from both
                         sides (leakage guard), index reset, custom day counts,
                         ValueError boundary at exactly test_days+gap_days,
                         input not mutated, gap_days=0 behaviour.
  prepare(...)           row filters (ticker in res, NaNs, minutes/strike/spot
                         > 0), yes_win mapping, kalshi_mid, spread clipped at
                         0, fair via prob_above (monkeypatched), index reset.

No live network/keys/services: only pandas/numpy and monkeypatched prob_above.
"""

from __future__ import annotations

import math
import sys

import numpy as np
import pandas as pd
import pytest

sys.path.insert(0, "/opt/HydrogenBot/scripts")
import train_ml_hf as tml  # noqa: E402


# ---------------------------------------------------------------- feature_matrix
class TestFeatureMatrix:
    def _df(self):
        return pd.DataFrame({
            "strike_price": [100.0, 200.0, 50.0],
            "kalshi_mid": [0.60, 0.35, 0.90],
            "fair": [0.55, 0.40, 0.85],
            "spread": [0.02, 0.0, 0.05],
            "current_price": [110.0, 190.0, 45.0],
            "volatility_per_min": [0.01, 0.02, 0.03],
            "minutes_remaining": [10.0, 5.0, 14.0],
        })

    def test_shape_and_dtype(self):
        X = tml.feature_matrix(self._df())
        assert X.shape == (3, 6)
        assert X.dtype == np.float32

    def test_matches_row_to_features_in_order(self):
        df = self._df()
        X = tml.feature_matrix(df)
        expected = np.stack([
            tml_row(df.iloc[i]) for i in range(len(df))
        ])
        np.testing.assert_array_equal(X, expected)

    def test_column_semantics(self):
        df = self._df()
        X = tml.feature_matrix(df)
        row = df.iloc[0]
        # col 0 = log(spot/strike); col 1 = minutes; col 2 = sigma;
        # col 3 = kalshi MID (not bid/ask); col 4 = spread; col 5 = fair
        np.testing.assert_allclose(X[0, 0], math.log(row.current_price / row.strike_price),
                                  rtol=1e-6)
        assert X[0, 1] == np.float32(row.minutes_remaining)
        assert X[0, 2] == np.float32(row.volatility_per_min)
        assert X[0, 3] == np.float32(row.kalshi_mid)
        assert X[0, 4] == np.float32(row.spread)
        assert X[0, 5] == np.float32(row.fair)

    def test_uses_kalshi_mid_not_bid_or_ask(self):
        df = pd.DataFrame({
            "strike_price": [100.0],
            "kalshi_mid": [0.60],
            "fair": [0.55],
            "spread": [0.02],
            "current_price": [110.0],
            "volatility_per_min": [0.01],
            "minutes_remaining": [10.0],
        })
        X = tml.feature_matrix(df)
        assert X[0, 3] == np.float32(0.60)

    def test_zero_spread_is_kept(self):
        df = self._df()
        assert df.spread.iloc[1] == 0.0
        X = tml.feature_matrix(df)
        assert X[1, 4] == np.float32(0.0)

    def test_single_row_shape(self):
        df = self._df().iloc[[0]].reset_index(drop=True)
        X = tml.feature_matrix(df)
        assert X.shape == (1, 6)

    def test_empty_frame_raises_value_error(self):
        # np.stack([]) has no arrays to stack; production never feeds an empty
        # frame to feature_matrix (train would fail there instead), so this
        # pins the boundary honestly rather than assuming a shape.
        empty = pd.DataFrame({
            "strike_price": [], "kalshi_mid": [], "fair": [], "spread": [],
            "current_price": [], "volatility_per_min": [], "minutes_remaining": [],
        })
        with pytest.raises(ValueError):
            tml.feature_matrix(empty)


def tml_row(row):
    return tml.row_to_features(
        {"strike": row.strike_price, "kalshi": row.kalshi_mid, "fair": row.fair,
         "spread": row.spread},
        row.current_price, row.volatility_per_min, row.minutes_remaining,
    )


# ---------------------------------------------------------------- split_train_test
def _days(n: int) -> list[str]:
    return [f"2026-01-{d:02d}" for d in range(1, n + 1)]


def _frame(days: list[str], per_day: int = 2) -> pd.DataFrame:
    rows = []
    for d in days:
        for i in range(per_day):
            rows.append({"day": d, "ticker": f"KXBTC15M-{d}-{i}",
                         "yes_win": float(i % 2)})
    return pd.DataFrame(rows)


class TestSplitTrainTest:
    def test_defaults_ten_days(self):
        df = _frame(_days(10))
        tr, te = tml.split_train_test(df)
        days = sorted(df.day.unique())
        assert tr.day.nunique() == 6
        assert te.day.nunique() == 3
        assert tr.day.drop_duplicates().tolist() == sorted(set(tr.day))
        assert set(tr.day) == set(days[:6])
        assert set(te.day) == set(days[-3:])
        # the embargo day (index 6) is in neither side
        assert days[6] not in set(tr.day) and days[6] not in set(te.day)
        assert len(tr) == 12 and len(te) == 6
        assert len(tr) + len(te) == len(df) - 2  # 2 rows on the gap day

    def test_gap_day_excluded_from_both(self):
        df = _frame(_days(10))
        tr, te = tml.split_train_test(df, test_days=3, gap_days=2)
        days = sorted(df.day.unique())
        gap = set(days[-5:-3])
        assert gap.isdisjoint(set(tr.day))
        assert gap.isdisjoint(set(te.day))
        assert set(tr.day) == set(days[:-5])
        assert set(te.day) == set(days[-3:])

    def test_custom_counts(self):
        df = _frame(_days(8))
        tr, te = tml.split_train_test(df, test_days=2, gap_days=2)
        days = sorted(df.day.unique())
        assert set(tr.day) == set(days[:4])
        assert set(te.day) == set(days[-2:])
        assert len(tr) == 8 and len(te) == 4

    def test_gap_days_zero(self):
        df = _frame(_days(7))
        tr, te = tml.split_train_test(df, test_days=3, gap_days=0)
        days = sorted(df.day.unique())
        assert set(tr.day) == set(days[:-3])
        assert set(te.day) == set(days[-3:])
        assert len(tr) + len(te) == len(df)

    def test_index_reset(self):
        df = _frame(_days(10))
        tr, te = tml.split_train_test(df)
        assert tr.index.tolist() == list(range(len(tr)))
        assert te.index.tolist() == list(range(len(te)))

    def test_row_order_does_not_change_split(self):
        df = _frame(_days(10))
        shuffled = df.sample(frac=1.0, random_state=0).reset_index(drop=True)
        tr_a, te_a = tml.split_train_test(df)
        tr_b, te_b = tml.split_train_test(shuffled)
        assert set(tr_a.day) == set(tr_b.day)
        assert set(te_a.day) == set(te_b.day)
        assert len(tr_a) == len(tr_b) and len(te_a) == len(te_b)

    def test_input_not_mutated(self):
        df = _frame(_days(10))
        before = df.copy(deep=True)
        tml.split_train_test(df)
        pd.testing.assert_frame_equal(df, before)

    def test_exact_boundary_raises(self):
        df = _frame(_days(4))
        with pytest.raises(ValueError) as exc:
            tml.split_train_test(df, test_days=3, gap_days=1)
        assert str(exc.value) == "need more than 4 days, have 4"

    def test_below_boundary_raises(self):
        df = _frame(_days(3))
        with pytest.raises(ValueError) as exc:
            tml.split_train_test(df)
        assert str(exc.value) == "need more than 4 days, have 3"

    def test_single_day_raises(self):
        df = _frame(["2026-02-01"], per_day=5)
        with pytest.raises(ValueError, match="need more than 4 days, have 1"):
            tml.split_train_test(df)


# ---------------------------------------------------------------- prepare
class TestPrepare:
    def _fv(self):
        return pd.DataFrame({
            "ticker": ["KXBTC15M-A", "KXBTC15M-B", "KXBTC15M-C", "KXBTC15M-D",
                       "KXBTC15M-E", "KXBTC15M-F", "KXBTC15M-G", "KXBTC15M-H"],
            "kalshi_yes_bid": [0.50, 0.50, 0.50, 0.50, 0.50, 0.50, 0.50, 0.50],
            "kalshi_yes_ask": [0.52, 0.52, 0.52, 0.52, 0.52, 0.52, 0.52, 0.52],
            "current_price": [110.0, np.nan, 110.0, 110.0, 110.0, 110.0, 110.0, 0.0],
            "strike_price": [100.0, 100.0, 100.0, 0.0, 100.0, 100.0, 100.0, 100.0],
            "minutes_remaining": [10.0, 10.0, 0.0, 10.0, 10.0, 10.0, 10.0, 10.0],
            "volatility_per_min": [0.01] * 8,
        })

    def test_filters_and_derived_columns(self, monkeypatch):
        monkeypatch.setattr(tml, "prob_above",
                            lambda s, k, v, m: 0.5)
        fv = self._fv()
        res = {"KXBTC15M-A": "yes", "KXBTC15M-B": "no", "KXBTC15M-C": "yes",
               "KXBTC15M-E": "no", "KXBTC15M-F": "yes", "KXBTC15M-G": "yes",
               "KXBTC15M-H": "yes"}  # D excluded from res and has strike 0
        df = tml.prepare(fv, res)
        # kept: A, E, F, G (B dropped by NaN current, C by minutes 0, D by
        # strike 0 + not in res, H by spot 0)
        assert set(df.ticker) == {"KXBTC15M-A", "KXBTC15M-E", "KXBTC15M-F", "KXBTC15M-G"}
        assert df.yes_win.tolist() == [1.0, 0.0, 1.0, 1.0]
        np.testing.assert_allclose(df.kalshi_mid, 0.51)
        np.testing.assert_allclose(df.spread, 0.02)
        np.testing.assert_allclose(df.fair, 0.5)
        assert df.index.tolist() == list(range(len(df)))

    def test_spread_clipped_at_zero(self, monkeypatch):
        monkeypatch.setattr(tml, "prob_above", lambda s, k, v, m: 0.5)
        fv = pd.DataFrame({
            "ticker": ["KXBTC15M-X"],
            "kalshi_yes_bid": [0.60], "kalshi_yes_ask": [0.55],
            "current_price": [110.0], "strike_price": [100.0],
            "minutes_remaining": [10.0], "volatility_per_min": [0.01],
        })
        df = tml.prepare(fv, {"KXBTC15M-X": "yes"})
        assert df.spread.iloc[0] == 0.0
        assert df.kalshi_mid.iloc[0] == pytest.approx(0.575)

    def test_all_rows_dropped_returns_empty(self, monkeypatch):
        monkeypatch.setattr(tml, "prob_above", lambda s, k, v, m: 0.5)
        fv = pd.DataFrame({
            "ticker": ["KXBTC15M-Z"],
            "kalshi_yes_bid": [0.50], "kalshi_yes_ask": [0.52],
            "current_price": [np.nan], "strike_price": [100.0],
            "minutes_remaining": [10.0], "volatility_per_min": [0.01],
        })
        df = tml.prepare(fv, {"KXBTC15M-Z": "yes"})
        assert df.empty
        assert "yes_win" in df.columns  # derived columns exist but zero rows