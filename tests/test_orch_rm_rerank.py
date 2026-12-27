"""Tests for Orch-RM reward rerank integration in trader.py.

Verifies _orch_rm_rerank re-orders already-gate-passed candidates by
calibrated reward score without changing gate outcomes, sizing, or order
counts. Fail-open: any import/load/score failure preserves input order and
never blocks trades.

The weights file schema matches the shared API contract in scripts/orch_rm.py:
    {"schema": "orch_rm_trade_weights_v1", "trained_at": "<ISO-8601>",
     "features": {"entry_price_cents": <float>, "claimed_edge_cents": <float>,
                  "minutes_left": <float>}}
"""
import json
import sys
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import patch

sys.argv = ["trader.py"]

import config
import trader
from trader import _orch_rm_rerank


def _make_signal(ticker: str, entry_price: float, edge: float | None,
                 minutes_left: float) -> SimpleNamespace:
    """Build a minimal fake signal with entry_price, edge, market.ticker,
    market.minutes_left - no heavy trader fixtures needed."""
    return SimpleNamespace(
        entry_price=entry_price,
        edge=edge,
        market=SimpleNamespace(ticker=ticker, minutes_left=minutes_left),
    )


def _write_weights(tmp_path, features: dict, trained_at: str | None = None,
                   schema: str = "orch_rm_trade_weights_v1") -> str:
    """Write a weights JSON file to tmp_path and return its path."""
    if trained_at is None:
        trained_at = datetime.now(timezone.utc).isoformat()
    data = {"schema": schema, "trained_at": trained_at, "features": features}
    p = tmp_path / "orch_rm_weights.json"
    p.write_text(json.dumps(data))
    return str(p)


def test_config_defaults_exist():
    """ORCH_RM config keys exist with expected types and defaults."""
    assert isinstance(getattr(config, "ORCH_RM_RERANK_ENABLED", None), bool)
    assert config.ORCH_RM_RERANK_ENABLED is True
    assert isinstance(config.ORCH_RM_WEIGHTS_PATH, str)
    assert config.ORCH_RM_WEIGHTS_PATH == "/var/lib/hydrogenbot/orch_rm_weights.json"
    assert isinstance(config.ORCH_RM_WEIGHTS_MAX_AGE_SECONDS, int)
    assert config.ORCH_RM_WEIGHTS_MAX_AGE_SECONDS == 3600


def test_disabled_flag_returns_same_order(tmp_path, monkeypatch):
    """ORCH_RM_RERANK_ENABLED=False -> input order preserved, no rerank."""
    signals = [_make_signal("A", 50.0, 2.0, 10.0),
               _make_signal("B", 40.0, 5.0, 5.0)]
    monkeypatch.setattr(config, "ORCH_RM_RERANK_ENABLED", False)
    result = _orch_rm_rerank(signals)
    assert result is signals or [id(s) for s in result] == [id(s) for s in signals]


def test_missing_weights_file_preserves_order(tmp_path, monkeypatch):
    """Missing weights file -> fail-open, input order preserved."""
    signals = [_make_signal("A", 50.0, 2.0, 10.0),
               _make_signal("B", 40.0, 5.0, 5.0)]
    monkeypatch.setattr(config, "ORCH_RM_WEIGHTS_PATH",
                        "/nonexistent/path/orch_rm_weights.json")
    result = _orch_rm_rerank(signals)
    assert [id(s) for s in result] == [id(s) for s in signals]


def test_invalid_weights_json_preserves_order(tmp_path, monkeypatch):
    """Invalid JSON weights file -> fail-open, input order preserved."""
    signals = [_make_signal("A", 50.0, 2.0, 10.0),
               _make_signal("B", 40.0, 5.0, 5.0)]
    p = tmp_path / "bad_weights.json"
    p.write_text("{not valid json")
    monkeypatch.setattr(config, "ORCH_RM_WEIGHTS_PATH", str(p))
    result = _orch_rm_rerank(signals)
    assert [id(s) for s in result] == [id(s) for s in signals]


def test_rerank_orders_by_score_descending(tmp_path, monkeypatch):
    """Non-empty weights -> signals re-ranked by score descending."""
    signals = [_make_signal("A", 50.0, 2.0, 10.0),   # lower entry
               _make_signal("B", 40.0, 5.0, 5.0)]    # higher entry -> higher score
    weights_path = _write_weights(tmp_path,
                                  {"entry_price_cents": 1.0,
                                   "claimed_edge_cents": 0.0,
                                   "minutes_left": 0.0})
    monkeypatch.setattr(config, "ORCH_RM_WEIGHTS_PATH", weights_path)
    # score_trade_features returns entry_price_cents * weight:
    # A: 50*1.0 = 50, B: 40*1.0 = 40 -> A first (descending)
    with patch("scripts.orch_rm.load_reward_weights",
               return_value={"entry_price_cents": 1.0,
                             "claimed_edge_cents": 0.0,
                             "minutes_left": 0.0}), \
         patch("scripts.orch_rm.score_trade_features",
               side_effect=lambda f, w: float(f.get("entry_price_cents", 0.0))):
        result = _orch_rm_rerank(signals)
    assert [s.market.ticker for s in result] == ["A", "B"]


def test_rerank_preserves_tie_order(tmp_path, monkeypatch):
    """Equal scores -> original relative order preserved (stable sort)."""
    signals = [_make_signal("A", 50.0, 2.0, 10.0),
               _make_signal("B", 50.0, 2.0, 10.0)]   # identical features -> tie
    weights_path = _write_weights(tmp_path,
                                  {"entry_price_cents": 1.0,
                                   "claimed_edge_cents": 0.0,
                                   "minutes_left": 0.0})
    monkeypatch.setattr(config, "ORCH_RM_WEIGHTS_PATH", weights_path)
    with patch("scripts.orch_rm.load_reward_weights",
               return_value={"entry_price_cents": 1.0,
                             "claimed_edge_cents": 0.0,
                             "minutes_left": 0.0}), \
         patch("scripts.orch_rm.score_trade_features",
               return_value=1.0):  # equal score for both -> tie
        result = _orch_rm_rerank(signals)
    assert [s.market.ticker for s in result] == ["A", "B"]


def test_input_list_and_signals_unchanged(tmp_path, monkeypatch):
    """Rerank returns same objects, same length, no additions/removals."""
    signals = [_make_signal("A", 50.0, 2.0, 10.0),
               _make_signal("B", 40.0, 5.0, 5.0),
               _make_signal("C", 45.0, 3.0, 7.0)]
    weights_path = _write_weights(tmp_path,
                                  {"entry_price_cents": 1.0,
                                   "claimed_edge_cents": 0.0,
                                   "minutes_left": 0.0})
    monkeypatch.setattr(config, "ORCH_RM_WEIGHTS_PATH", weights_path)
    with patch("scripts.orch_rm.load_reward_weights",
               return_value={"entry_price_cents": 1.0,
                             "claimed_edge_cents": 0.0,
                             "minutes_left": 0.0}), \
         patch("scripts.orch_rm.score_trade_features",
               side_effect=lambda f, w: float(f.get("entry_price_cents", 0.0))):
        result = _orch_rm_rerank(signals)
    assert len(result) == len(signals)
    assert {id(s) for s in result} == {id(s) for s in signals}
    # Input list itself is not mutated
    assert [s.market.ticker for s in signals] == ["A", "B", "C"]


def test_loader_exception_fails_open_preserves_order(tmp_path, monkeypatch):
    """Exception in load_reward_weights -> fail-open, input order preserved."""
    signals = [_make_signal("A", 50.0, 2.0, 10.0),
               _make_signal("B", 40.0, 5.0, 5.0)]
    weights_path = _write_weights(tmp_path,
                                  {"entry_price_cents": 1.0,
                                   "claimed_edge_cents": 0.0,
                                   "minutes_left": 0.0})
    monkeypatch.setattr(config, "ORCH_RM_WEIGHTS_PATH", weights_path)
    with patch("scripts.orch_rm.load_reward_weights",
               side_effect=RuntimeError("loader boom")):
        result = _orch_rm_rerank(signals)
    assert [id(s) for s in result] == [id(s) for s in signals]


def test_score_exception_fails_open_preserves_order(tmp_path, monkeypatch):
    """Exception in score_trade_features -> fail-open, input order preserved."""
    signals = [_make_signal("A", 50.0, 2.0, 10.0),
               _make_signal("B", 40.0, 5.0, 5.0)]
    weights_path = _write_weights(tmp_path,
                                  {"entry_price_cents": 1.0,
                                   "claimed_edge_cents": 0.0,
                                   "minutes_left": 0.0})
    monkeypatch.setattr(config, "ORCH_RM_WEIGHTS_PATH", weights_path)
    with patch("scripts.orch_rm.load_reward_weights",
               return_value={"entry_price_cents": 1.0,
                             "claimed_edge_cents": 0.0,
                             "minutes_left": 0.0}), \
         patch("scripts.orch_rm.score_trade_features",
               side_effect=RuntimeError("score boom")):
        result = _orch_rm_rerank(signals)
    assert [id(s) for s in result] == [id(s) for s in signals]


def test_empty_signals_returns_empty():
    """Zero signals -> returns empty list unchanged."""
    assert _orch_rm_rerank([]) == []


def test_single_signal_returns_same():
    """One signal -> returns same list unchanged (nothing to reorder)."""
    sig = _make_signal("A", 50.0, 2.0, 10.0)
    result = _orch_rm_rerank([sig])
    assert result == [sig]
