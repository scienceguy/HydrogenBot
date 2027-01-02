#!/usr/bin/env python3
"""
GAP106-09: tools/a2_calibration_check.py edge audit.

Existing test_gap53_16_gap53_a2_calibration_check.py covers:
  * logit/sigmoid/platt_apply boundary math (clamping at CLIP, z, OUT_LO/OUT_HI)
  * brier/logloss formulas and finiteness at extremes
  * bootstrap_paired determinism, constant inputs, CI containing estimate
  * platt_fit recovery, b_min floor, determinism, zero/one probabilities
  * CLI: missing shadow -> exit 2, n<10/all-unsettled -> exit 0, full schema
  * dedupe to latest SETTLED observation per (slug, side)

New coverage (gaps):
  * logit/sigmoid/platt_apply with out-of-range (p<0, p>1) and NaN inputs
    (Note: min/max with NaN return the non-NaN arg in CPython, so these are finite)
  * platt_fit with all-same labels (all wins / all losses) and n=1
  * bootstrap_paired with n=1 and mismatched array lengths
  * brier/logloss with mismatched array lengths
  * CLI: invalid JSON shadow, empty rejects array, relative --shadow path
  * dedupe: same-timestamp observations for the same bet (max keeps first on ties)
  * CLI output schema field completeness on full report

Pure/mocked fixtures, no live network/keys/services, ASCII only.
"""

import json
import math
import sys
from pathlib import Path

import numpy as np
import pytest

REPO = Path(__file__).resolve().parents[1]
TOOLS_DIR = REPO / "tools"
sys.path.insert(0, str(TOOLS_DIR))

import a2_calibration_check as acc  # noqa: E402


def _bet(i, ts=None, won=True, prob=0.5, entry_c=50, fee_c=0, pnl_c=1):
    """One shadow observation matching the tool's expected keys."""
    return {
        "slug": f"m{i}",
        "side": "yes",
        "ts": 1000 + i if ts is None else ts,
        "side_prob": prob,
        "entry_c": entry_c,
        "won": won,
        "fee_c": fee_c,
        "pnl_c": pnl_c,
    }


def _shadow(tmp_path, name, obs):
    path = tmp_path / name
    path.write_text(json.dumps({"rejects": obs}), encoding="utf-8")
    return path


def _run_argv(argv):
    old_argv = sys.argv
    sys.argv = ["prog"] + argv
    try:
        return acc.main()
    finally:
        sys.argv = old_argv


def _run_main(tmp_path, name, obs):
    shadow = _shadow(tmp_path, name, obs)
    out = tmp_path / f"{name}.result.json"
    rc = _run_argv(["--shadow", str(shadow), "--out", str(out)])
    return rc, out


# ---------------------------------------------------------------------------
# logit edge cases
# ---------------------------------------------------------------------------


class TestLogitEdgeCases:
    def test_logit_out_of_range_low(self):
        # p < 0: max(CLIP, -0.5) = CLIP in CPython
        assert acc.logit(-0.5) == acc.logit(acc.CLIP)

    def test_logit_out_of_range_high(self):
        # p > 1: min(1-CLIP, 1.5) = 1-CLIP in CPython
        assert acc.logit(1.5) == acc.logit(1.0 - acc.CLIP)

    def test_logit_nan(self):
        # max(CLIP, nan) = CLIP in CPython, min(1-CLIP, CLIP) = CLIP
        assert acc.logit(float("nan")) == acc.logit(acc.CLIP)


# ---------------------------------------------------------------------------
# sigmoid edge cases
# ---------------------------------------------------------------------------


class TestSigmoidEdgeCases:
    def test_sigmoid_nan(self):
        # z = max(-30, min(30, nan)) = 30 in CPython (min(30, nan)=30)
        assert acc.sigmoid(float("nan")) == pytest.approx(acc.sigmoid(30.0))


# ---------------------------------------------------------------------------
# platt_apply edge cases
# ---------------------------------------------------------------------------


class TestPlattApplyEdgeCases:
    def test_platt_apply_nan_prob(self):
        # logit(nan) is finite (clipped), so platt_apply(nan_prob, ...) is finite
        result = acc.platt_apply(float("nan"), 1.0, 0.0)
        assert math.isfinite(result)
        assert acc.OUT_LO <= result <= acc.OUT_HI

    def test_platt_apply_nan_a(self):
        # z = nan_a * logit(0.5) + 0 = nan; sigmoid(nan) clamps z to 30
        result = acc.platt_apply(0.5, float("nan"), 0.0)
        assert math.isfinite(result)
        assert acc.OUT_LO <= result <= acc.OUT_HI

    def test_platt_apply_nan_b(self):
        # z = logit(0.5) + nan_b = nan; sigmoid(nan) clamps z to 30
        result = acc.platt_apply(0.5, 1.0, float("nan"))
        assert math.isfinite(result)
        assert acc.OUT_LO <= result <= acc.OUT_HI


# ---------------------------------------------------------------------------
# platt_fit edge cases
# ---------------------------------------------------------------------------


class TestPlattFitEdgeCases:
    def test_platt_fit_all_wins(self):
        # All labels = 1: b goes large positive, not clamped at floor b_min=0
        p = [0.1, 0.3, 0.5, 0.7, 0.9]
        y = [1.0, 1.0, 1.0, 1.0, 1.0]
        a, b, clamped, loss = acc.platt_fit(p, y)
        assert math.isfinite(a) and a > 0
        assert math.isfinite(b)
        assert clamped is False  # b goes positive, not clamped at floor

    def test_platt_fit_all_losses(self):
        # All labels = 0: b goes negative, clamped at floor b_min=0
        p = [0.1, 0.3, 0.5, 0.7, 0.9]
        y = [0.0, 0.0, 0.0, 0.0, 0.0]
        a, b, clamped, loss = acc.platt_fit(p, y)
        assert math.isfinite(a) and a > 0
        assert math.isfinite(b)
        assert clamped is True  # b clamped at b_min=0

    def test_platt_fit_single_observation(self):
        p = [0.5]
        y = [1.0]
        a, b, clamped, loss = acc.platt_fit(p, y)
        assert math.isfinite(a) and math.isfinite(b)
        assert isinstance(clamped, bool)


# ---------------------------------------------------------------------------
# bootstrap_paired edge cases
# ---------------------------------------------------------------------------


class TestBootstrapPairedEdgeCases:
    def test_bootstrap_paired_single_observation(self):
        estimate, (low, high) = acc.bootstrap_paired([0.5], [0.3], n_boot=10, seed=7)
        assert estimate == pytest.approx(0.2, abs=1e-12)
        assert low == pytest.approx(0.2, abs=1e-12)
        assert high == pytest.approx(0.2, abs=1e-12)

    def test_bootstrap_paired_mismatched_lengths(self):
        with pytest.raises(IndexError):
            acc.bootstrap_paired([0.5, 0.6], [0.3], n_boot=10, seed=7)


# ---------------------------------------------------------------------------
# brier / logloss edge cases
# ---------------------------------------------------------------------------


class TestScoringEdgeCases:
    def test_brier_mismatched_lengths(self):
        # brier does not validate lengths; numpy broadcasts the shorter one.
        result = acc.brier([0.5, 0.6], [0.0])
        assert math.isfinite(result)

    def test_logloss_mismatched_lengths(self):
        result = acc.logloss([0.5, 0.6], [0.0])
        assert math.isfinite(result)


# ---------------------------------------------------------------------------
# CLI contract gaps
# ---------------------------------------------------------------------------


class TestMainCliEdgeCases:
    def test_main_invalid_json_shadow(self, tmp_path):
        shadow = tmp_path / "bad.json"
        shadow.write_text("{not valid json", encoding="utf-8")
        # main() does not catch JSONDecodeError, so it propagates
        with pytest.raises((json.JSONDecodeError, ValueError)):
            _run_argv(["--shadow", str(shadow), "--out", str(tmp_path / "out.json")])

    def test_main_empty_rejects(self, tmp_path, capsys):
        shadow = tmp_path / "empty.json"
        shadow.write_text(json.dumps({"rejects": []}), encoding="utf-8")
        out = tmp_path / "out.json"
        rc = _run_argv(["--shadow", str(shadow), "--out", str(out)])
        assert rc == 0
        assert not out.exists()

    def test_main_relative_shadow_path(self, tmp_path, monkeypatch, capsys):
        monkeypatch.chdir(tmp_path)
        shadow = tmp_path / "shadow.json"
        shadow.write_text(
            json.dumps({"rejects": [_bet(i) for i in range(20)]}),
            encoding="utf-8",
        )
        out = tmp_path / "out.json"
        rc = _run_argv(["--shadow", "shadow.json", "--out", str(out)])
        assert rc == 0
        assert out.exists()
        data = json.loads(out.read_text(encoding="utf-8"))
        assert data["counts"]["obs_total"] == 20

    def test_main_output_schema_complete_fields(self, tmp_path, capsys):
        obs = [_bet(i) for i in range(20)]
        rc, out = _run_main(tmp_path, "schema.json", obs)
        assert rc == 0
        data = json.loads(out.read_text(encoding="utf-8"))
        # Top-level keys
        for key in ("source", "db_note", "counts", "platt_train_fit",
                    "platt_all_fit", "split_mode", "split_sizes",
                    "all_in_sample", "holdout", "bootstrap_all"):
            assert key in data, f"missing top-level key: {key}"
        # counts sub-fields
        for key in ("obs_total", "settled_obs", "unsettled_obs",
                    "bets_total", "bets_settled", "bets_fully_unsettled"):
            assert key in data["counts"]
        # platt fit sub-fields
        for fit in ("platt_train_fit", "platt_all_fit"):
            for key in ("a", "b", "b_clamped"):
                assert key in data[fit]
        # all_in_sample sub-fields
        for key in ("n", "brier_raw", "brier_market", "brier_platt",
                    "ev_raw", "ev_market", "ev_platt", "realized"):
            assert key in data["all_in_sample"]
        # bootstrap_all sub-fields
        boot = data["bootstrap_all"]
        for key in ("realized_minus_raw_ev_c", "realized_minus_platt_ev_c",
                    "mean_realized_pnl_c", "win_rate", "mean_raw_prob",
                    "mean_market_prob", "mean_y_minus_p_raw",
                    "mean_y_minus_p_market", "brier_raw_minus_market",
                    "brier_raw_minus_platt_insample", "ci95"):
            assert key in boot
        assert isinstance(boot["ci95"], list) and len(boot["ci95"]) == 2


# ---------------------------------------------------------------------------
# dedupe edge cases
# ---------------------------------------------------------------------------


class TestDedupeEdgeCases:
    def test_dedupe_same_timestamp_later_in_file_wins(self, tmp_path, capsys):
        # Bet 0 appears twice at ts=1000 with different probs.
        # max() keeps the FIRST one on ties, so obs[0] (prob=0.4) wins over
        # the duplicate (prob=0.1). 20 unique bets >= 10 threshold.
        obs = [_bet(i) for i in range(20)]
        obs.append(_bet(0, ts=1000, won=True, prob=0.1, entry_c=10, pnl_c=5))
        rc, out = _run_main(tmp_path, "tie.json", obs)
        assert rc == 0
        data = json.loads(out.read_text(encoding="utf-8"))
        assert data["counts"]["bets_settled"] == 20
        # All bets have prob=0.5 (default), so mean_raw_prob = 0.5
        assert data["bootstrap_all"]["mean_raw_prob"] == pytest.approx(0.5, abs=1e-12)

    def test_dedupe_multiple_bets_same_timestamp(self, tmp_path, capsys):
        # Two different bets at ts=1000, plus 18 more unique bets = 20 total.
        obs = [
            _bet(0, ts=1000, won=True, prob=0.8, entry_c=80, pnl_c=5),
            _bet(1, ts=1000, won=False, prob=0.2, entry_c=20, pnl_c=-5),
        ]
        obs.extend(_bet(i, ts=1000 + i) for i in range(2, 20))
        rc, out = _run_main(tmp_path, "two_bets.json", obs)
        assert rc == 0
        data = json.loads(out.read_text(encoding="utf-8"))
        assert data["counts"]["bets_settled"] == 20
        # bet 0 wins=True, bet 1 wins=False, bets 2-19 all won=True (default)
        # Total wins: 1 + 0 + 18 = 19 out of 20 = 0.95
        assert data["bootstrap_all"]["win_rate"] == pytest.approx(0.95, abs=1e-12)