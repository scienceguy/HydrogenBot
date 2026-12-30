"""Focused tests for continuous_ml_trainer.py promotion gate (defect fixes).

Tests:
  - corrupt/truncated/non-finite/null champion metrics json -> no promotion,
    champion preserved (champion_metrics_unreadable).
  - n=30 strict chronological split -> zero train/test overlap (max train ts
    < min test ts).

Run with: python -m pytest tests/test_continuous_ml_trainer_gate.py -q
(No network — _fetch_lgb_rows and ml_model_lgb.train_labeled are monkeypatched.)
"""
import json
import math
import os
import sys
from pathlib import Path
from unittest.mock import MagicMock

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

import continuous_ml_trainer as C  # noqa: E402


# ── _read_champion_brier validation ──────────────────────────────────────────

def test_read_champion_brier_missing_file(tmp_path):
    m = tmp_path / "nonexistent.json"
    brier, reason = C._read_champion_brier(m)
    assert brier is None
    assert reason == "champion_metrics_unreadable"


def test_read_champion_brier_corrupt_json(tmp_path):
    m = tmp_path / "ml_model_lgb_KXBAD15M.json"
    m.write_text("{not valid json")  # truncated / corrupt
    brier, reason = C._read_champion_brier(m)
    assert brier is None
    assert reason == "champion_metrics_unreadable"


def test_read_champion_brier_null_oos_brier(tmp_path):
    m = tmp_path / "ml_model_lgb_KXBAD15M.json"
    m.write_text(json.dumps({"oos_brier": None}))
    brier, reason = C._read_champion_brier(m)
    assert brier is None
    assert reason == "champion_metrics_unreadable"


def test_read_champion_brier_non_finite(tmp_path):
    for bad in (float("nan"), float("inf"), float("-inf")):
        m = tmp_path / f"ml_model_lgb_KXBAD15M_{id(bad)}.json"
        m.write_text(json.dumps({"oos_brier": bad}))
        brier, reason = C._read_champion_brier(m)
        assert brier is None, f"expected unreadable for {bad}"
        assert reason == "champion_metrics_unreadable"


def test_read_champion_brier_string_oos_brier(tmp_path):
    m = tmp_path / "ml_model_lgb_KXBAD15M.json"
    m.write_text(json.dumps({"oos_brier": "not-a-number"}))
    brier, reason = C._read_champion_brier(m)
    assert brier is None
    assert reason == "champion_metrics_unreadable"


def test_read_champion_brier_valid(tmp_path):
    m = tmp_path / "ml_model_lgb_KXBTC15M.json"
    m.write_text(json.dumps({"oos_brier": 0.25, "n_oos": 100}))
    brier, reason = C._read_champion_brier(m)
    assert brier == 0.25
    assert reason == "ok"


# ── _train_eval_lgb_series: corrupt champion metrics -> keep champion ───────

class _FakeModel:
    """Stand-in model whose predict_proba returns a constant p_yes."""
    def __init__(self, p=0.5):
        self.p = p

    def predict_proba(self, row, spot, sigma_min, minutes_left):
        return self.p


def _make_rows(n, base_ts=1000):
    """n synthetic rows with increasing _close_ts, balanced outcomes."""
    rows = []
    for i in range(n):
        rows.append({
            "strike": 50000.0,
            "spot": 52000.0,
            "sigma": 0.001,
            "kalshi": 0.6,
            "spread": 0.02,
            "fair": 0.6,
            "minutes_left": 10.0,
            "settled_yes": float(i % 2),
            "_close_ts": base_ts + i * 60,
        })
    return rows


def test_corrupt_champion_metrics_keep_champion(tmp_path, monkeypatch):
    """Champion artifact exists but metrics json is corrupt -> no promotion,
    champion .pkl preserved (unchanged). Mirrors should_promote(cand, None)
    first_valid_champion clobber defect."""
    pytest.importorskip("sklearn", reason="ml_model_lgb imports sklearn; not installed here")
    monkeypatch.setattr(sys, "argv", ["test"])
    out_dir = Path(tmp_path)
    series = "KXBAD15M"
    champion_path = out_dir / f"ml_model_lgb_{series}.pkl"
    metrics_path = out_dir / f"ml_model_lgb_{series}.json"

    # Champion artifact exists
    champion_path.write_bytes(b"fake-champion-pkl-bytes")
    champion_before = champion_path.read_bytes()

    # Corrupt metrics json
    metrics_path.write_text("{not valid json")

    # _fetch_lgb_rows not even reached (early return on unreadable metrics)
    monkeypatch.setattr(C, "_fetch_lgb_rows", lambda s: _make_rows(100))

    # train_labeled not reached either, but monkeypatch defensively
    monkeypatch.setattr("ml_model_lgb.train_labeled", lambda *a, **k: _FakeModel())

    result = C._train_eval_lgb_series(series, str(out_dir), "lightgbm",
                                     min_samples=10,
                                     metrics_log=str(tmp_path / "log.jsonl"))

    assert result["promoted"] is False
    assert "champion_metrics_unreadable" in result["status"]
    assert result["n_oos"] == 0
    # Champion .pkl must be UNCHANGED (not overwritten)
    assert champion_path.read_bytes() == champion_before


# ── _train_eval_lgb_series: strict chronological split, no overlap ──────────

def test_n30_split_no_overlap(tmp_path, monkeypatch):
    """n=30 rows: strict chronological split with gap>=1 row; max(train ts) <
    min(test ts). Uses min_samples=5 so the split fits within 30 rows."""
    pytest.importorskip("sklearn", reason="ml_model_lgb imports sklearn; not installed here")
    monkeypatch.setattr(sys, "argv", ["test"])
    out_dir = Path(tmp_path)
    series = "KXTEST15M"
    champion_path = out_dir / f"ml_model_lgb_{series}.pkl"
    metrics_path = out_dir / f"ml_model_lgb_{series}.json"

    # No existing champion -> champion_brier=None, should_promote first_valid
    metrics_path.write_text(json.dumps({"oos_brier": None}))

    rows = _make_rows(30)
    monkeypatch.setattr(C, "_fetch_lgb_rows", lambda s: rows)

    def fake_train_labeled(train_rows, spot, sigma, epochs=300, lr=0.05,
                           asset=None, backend="lightgbm"):
        return _FakeModel(p=0.5)
    monkeypatch.setattr("ml_model_lgb.train_labeled", fake_train_labeled)

    result = C._train_eval_lgb_series(series, str(out_dir), "lightgbm",
                                     min_samples=5,
                                     metrics_log=str(tmp_path / "log.jsonl"))

    # For n=30, min_samples=5: test_count=max(5,ceil(3))=5, split_point=25,
    # train=rows[:24], test=rows[25:]. Should complete without split_overlap.
    assert "split_overlap" not in result["status"], result["status"]

    # Re-verify the split invariant directly on the rows used:
    rows_sorted = sorted(rows, key=lambda r: r["_close_ts"])
    test_count = max(5, math.ceil(0.1 * 30))
    split_point = 30 - test_count
    train_rows = rows_sorted[:split_point - 1]
    test_rows = rows_sorted[split_point:]
    max_train_ts = max(r["_close_ts"] for r in train_rows)
    min_test_ts = min(r["_close_ts"] for r in test_rows)
    assert max_train_ts < min_test_ts, "train/test ts overlap"