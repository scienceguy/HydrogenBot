"""LLM CONSENSUS POWERS (operator-directed, 2026-12-04): PICK, SELL, VETO.

Covers the three things the operator asked to be verifiable:
- PICK re-ranks only inside the already-gate-passed set and never promotes a
  candidate that failed a gate;
- SELL rides the repo's existing exit path and cannot fire in the live path
  (AGENTS.md rule 3 stays intact for live);
- both powers are INERT without a calibrated-accuracy measurement on file;
- the consensus's per-layer values and the realized outcome are both recorded,
  so the calibration can be computed and each power revoked on evidence.

VETO is unchanged: no test here touches its threshold or enforcement.
"""
import json
import sys
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

sys.argv = ["trader.py"]  # trader.py parses argv at import time

import config
import llm_eval
import signals as se
import trader


def _sig(ticker, entry_price=90, side="yes"):
    return SimpleNamespace(market=SimpleNamespace(ticker=ticker),
                           entry_price=entry_price, side=side)


def _write_class_calibration(tmp_path, cls="yes-90c", n=30, win_ratio=0.7):
    """Put `n` settled rows for one candidate class on the calibration ledger."""
    path = tmp_path / "llm_calibration.jsonl"
    with open(path, "w") as f:
        for i in range(n):
            won = i < int(n * win_ratio)
            f.write(json.dumps({"ts": float(i), "ticker": f"T{i}",
                                "llm_prob": 0.9 if won else 0.4,
                                "hold_conf": 0.8, "outcome_won": won,
                                "candidate_class": cls}) + "\n")
    return str(path)


@pytest.fixture(autouse=True)
def _ledger(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "LLM_CALIBRATION_FILE",
                        str(tmp_path / "llm_calibration.jsonl"))
    monkeypatch.setattr(config, "LLM_CALIBRATION_MIN_N", 30)
    monkeypatch.setattr(config, "LLM_PICK_ENABLED", False)
    monkeypatch.setattr(config, "LLM_SELL_ENABLED", False)
    monkeypatch.setattr(config, "LLM_SELL_MAX_PROBABILITY", 0.50)
    yield


# -------------------- RECORD: per-layer values + realized outcome --------------------

def test_consensus_result_carries_per_layer_values(monkeypatch):
    """Acceptance: the verdict keeps every layer's prob/conf, not just the mean."""
    monkeypatch.setattr(config, "LLM_LAYER_BUDGET_SECONDS", 30.0)  # both measured layers fit budget for this aggregation test

    def fake_layer(layer, messages, deadline=None):
        return {"probability_of_net_profit": 0.80,
                "confidence_hold_to_expiry": 0.60,
                "reasoning": "ok", "layer": layer["name"], "model": "fake"}

    with patch.object(llm_eval, "_call_layer", side_effect=fake_layer):
        result = llm_eval.evaluate_trade(
            {"ticker": "KXBTC15M-1", "side": "yes", "entry_price": 90})
    assert result is not None
    assert len(result["layers"]) == config.LLM_CONSENSUS_QUORUM
    assert all(set(l) >= {"layer", "model", "prob", "conf"} for l in result["layers"])


def test_outcome_record_stores_layers_and_candidate_class(tmp_path):
    """Acceptance: the settled row holds per-layer values + class, so the
    per-class calibration (confidence vs correctness) can be computed."""
    layers = [{"layer": "nvidia-bolt", "model": "m1", "prob": 0.9, "conf": 0.8}]
    for i in range(30):
        won = i % 2 == 0
        assert llm_eval.record_outcome(
            f"T{i}", 0.9 if won else 0.4, 0.8, won, ts=float(i),
            layers=layers, candidate_class="yes-90c")
    rows = [json.loads(l) for l in open(config.LLM_CALIBRATION_FILE)]
    assert all(r["candidate_class"] == "yes-90c" and r["layers"] == layers
               for r in rows)
    report = llm_eval.calibration_class_report(min_n=30)
    assert report["yes-90c"]["n"] == 30
    assert report["yes-90c"]["accuracy"] == pytest.approx(0.5, abs=1e-9)


# -------------------- PICK --------------------

def test_pick_cannot_promote_a_gate_failed_candidate():
    """Acceptance: a candidate that failed a gate is dropped by the re-rank,
    even when the consensus liked it best."""
    monkey = pytest.MonkeyPatch()
    monkey.setattr(config, "LLM_PICK_ENABLED", True)
    trader.state.llm_trade_insights.clear()
    # highest consensus prob belongs to the ticker blocked by the veto/gates
    trader.state.llm_trade_insights["KXBTC15M-BAD"] = {
        "probability": 0.99, "hold_confidence": 0.9,
        "candidate_class": "yes-90c", "layers": []}
    trader.state.llm_trade_insights["KXBTC15M-OK"] = {
        "probability": 0.70, "hold_confidence": 0.9,
        "candidate_class": "yes-90c", "layers": []}
    signals = [_sig("KXBTC15M-BAD"), _sig("KXBTC15M-OK")]
    out = trader._llm_pick_rerank(signals, {"KXBTC15M-BAD"})
    monkey.undo()
    assert [s.market.ticker for s in out] == ["KXBTC15M-OK"]


def test_pick_reranks_within_the_passed_set_when_calibrated(tmp_path):
    """Acceptance: with a class calibration on file, PICK orders the passed set
    by consensus probability (0.70 candidate moves to the front)."""
    _write_class_calibration(tmp_path)
    monkey = pytest.MonkeyPatch()
    monkey.setattr(config, "LLM_PICK_ENABLED", True)
    trader.state.llm_trade_insights.clear()
    trader.state.llm_trade_insights["KXA"] = {"probability": 0.70,
        "hold_confidence": 0.9, "candidate_class": "yes-90c", "layers": []}
    trader.state.llm_trade_insights["KXB"] = {"probability": 0.95,
        "hold_confidence": 0.9, "candidate_class": "yes-90c", "layers": []}
    out = trader._llm_pick_rerank([_sig("KXA"), _sig("KXB")], set())
    monkey.undo()
    assert [s.market.ticker for s in out] == ["KXB", "KXA"]


def test_pick_is_inert_without_calibration():
    """Acceptance: knob on but no class calibration on file -> input order kept."""
    monkey = pytest.MonkeyPatch()
    monkey.setattr(config, "LLM_PICK_ENABLED", True)
    trader.state.llm_trade_insights.clear()
    trader.state.llm_trade_insights["KXA"] = {"probability": 0.70,
        "hold_confidence": 0.9, "candidate_class": "yes-90c", "layers": []}
    trader.state.llm_trade_insights["KXB"] = {"probability": 0.95,
        "hold_confidence": 0.9, "candidate_class": "yes-90c", "layers": []}
    out = trader._llm_pick_rerank([_sig("KXA"), _sig("KXB")], set())
    monkey.undo()
    assert [s.market.ticker for s in out] == ["KXA", "KXB"]
    assert not llm_eval.calibration_class_ok("yes-90c", min_n=30)


# -------------------- PICK is effective (review 2026-12-04) --------------------

def _ranked_sig(ticker, strength):
    return SimpleNamespace(market=SimpleNamespace(ticker=ticker,
                                                  bracket_role=None),
                           strength=strength, confidence=0.9, is_trade=True,
                           entry_price=90, side="yes")


def test_pick_orders_the_result_the_slot_loop_places(tmp_path):
    """Acceptance: PICK's consensus order survives the ranking.

    Called before se.rank_signals, the strength x confidence sort on the next
    line discarded PICK's order, so the power's only live effect was a log
    line. Applied to the ranked result, the placement order is the consensus's.
    """
    _write_class_calibration(tmp_path)
    monkey = pytest.MonkeyPatch()
    monkey.setattr(config, "LLM_PICK_ENABLED", True)
    trader.state.llm_trade_insights.clear()
    trader.state.llm_trade_insights["KXSTRONG"] = {
        "probability": 0.70, "hold_confidence": 0.9,
        "candidate_class": "yes-90c", "layers": []}
    trader.state.llm_trade_insights["KWEAK"] = {
        "probability": 0.95, "hold_confidence": 0.9,
        "candidate_class": "yes-90c", "layers": []}
    ranked = se.rank_signals([_ranked_sig("KXSTRONG", 0.50),
                              _ranked_sig("KWEAK", 0.01)])
    assert [s.market.ticker for s in ranked] == ["KXSTRONG", "KWEAK"]
    # applied to the ranked result (the fix): the consensus's choice leads
    final = trader._llm_pick_rerank(ranked, set())
    assert [s.market.ticker for s in final] == ["KWEAK", "KXSTRONG"]
    monkey.undo()


def test_pick_is_applied_to_the_ranked_result():
    """Acceptance: the call order in cycle(). Before the fix PICK ran first and
    the placement ranking on the next line re-sorted its output away, so the
    power's only live effect was a log line."""
    import inspect
    src = inspect.getsource(trader.cycle)
    # the power is applied to the ranked list, not to the unranked signals
    assert "_llm_pick_rerank(ranked" in src
    # ... and after the last rank_signals call (the placement ranking)
    assert src.rindex("rank_signals(") < src.index("_llm_pick_rerank(")


# -------------------- SELL --------------------

def _exit_env(monkeypatch):
    monkeypatch.setattr(trader.config, "EXIT_ENABLED", True)
    monkeypatch.setattr(trader.config, "EXIT_TAKE_PROFIT_CENTS", 20)
    monkeypatch.setattr(trader.config, "EXIT_STOP_LOSS_CENTS", 10)
    monkeypatch.setattr(trader.config, "EXIT_MIN_MINUTES_LEFT", 1.0)
    monkeypatch.setattr(trader.config, "EXIT_MAKER_TAKE_PROFIT", False)
    monkeypatch.setattr(trader.config, "NO_ONLY", False)


def _pos(entry, side="yes", contracts=2):
    return {"side": side, "entry_price": entry, "contracts": contracts,
            "order_id": "ord-1", "paper": True}


def test_sell_cannot_fire_in_the_live_path(monkeypatch, tmp_path):
    """Acceptance: rule 3 for LIVE. Even with the knob on, a calibrated class
    and a low consensus probability, live mode never produces a sell."""
    _write_class_calibration(tmp_path)
    monkeypatch.setattr(trader.config, "DRY_RUN", False)
    monkeypatch.setattr(trader.config, "LLM_SELL_ENABLED", True)
    trader.state.llm_trade_insights.clear()
    trader.state.llm_trade_insights["KXBTC15M-1"] = {
        "probability": 0.20, "hold_confidence": 0.3,
        "candidate_class": "yes-90c", "layers": []}
    assert llm_eval.calibration_class_ok("yes-90c", min_n=30)  # calibrated
    assert trader._llm_sell_recommendation("KXBTC15M-1", _pos(90)) is None


def test_sell_cannot_fire_in_the_live_path_manage_exits(monkeypatch, tmp_path):
    """Acceptance: the same guarantee through the cycle's exit manager."""
    _write_class_calibration(tmp_path)
    monkeypatch.setattr(trader.config, "DRY_RUN", False)
    _exit_env(monkeypatch)
    monkeypatch.setattr(trader.config, "LLM_SELL_ENABLED", True)
    saved = dict(trader.state.positions)
    trader.state.positions.clear()
    trader.state.llm_trade_insights.clear()
    trader.state.llm_trade_insights["KXBTC15M-1"] = {
        "probability": 0.20, "hold_confidence": 0.3,
        "candidate_class": "yes-90c", "layers": []}
    try:
        trader.state.positions["KXBTC15M-1"] = _pos(90)
        client = MagicMock()
        client.sell_position.return_value = {"order_id": "exit-1",
                                             "status": "executed"}
        monkeypatch.setattr(trader, "_exit_quote", lambda c, t: (90, 9, 5.0))
        trader._manage_exits(client)
        client.sell_position.assert_not_called()
        assert "KXBTC15M-1" in trader.state.positions
    finally:
        trader.state.positions.clear()
        trader.state.positions.update(saved)


def test_sell_is_inert_without_calibration(monkeypatch):
    """Acceptance: knob on, dry run, low consensus prob, no class calibration
    on file -> no recommendation."""
    monkeypatch.setattr(trader.config, "DRY_RUN", True)
    monkeypatch.setattr(trader.config, "LLM_SELL_ENABLED", True)
    trader.state.llm_trade_insights.clear()
    trader.state.llm_trade_insights["KXBTC15M-1"] = {
        "probability": 0.20, "hold_confidence": 0.3,
        "candidate_class": "yes-90c", "layers": []}
    assert trader._llm_sell_recommendation("KXBTC15M-1", _pos(90)) is None


def test_sell_rides_the_existing_exit_path_and_records_evidence(tmp_path, monkeypatch):
    """Acceptance: with a calibrated class, the recommendation books through the
    same exit path as take profit, and its realized P&L vs both hold-to-expiry
    branches is written to the sell ledger."""
    _write_class_calibration(tmp_path)
    monkeypatch.setattr(trader.config, "DRY_RUN", True)
    monkeypatch.setattr(trader.config, "LLM_SELL_ENABLED", True)
    monkeypatch.setattr(trader.config, "LLM_SELL_LOG_FILE",
                        str(tmp_path / "llm_sell_log.jsonl"))
    monkeypatch.setattr(trader.config, "AGGRESSIVE_FILL", False)
    _exit_env(monkeypatch)
    saved = dict(trader.state.positions)
    trader.state.positions.clear()
    trader.state.llm_trade_insights.clear()
    trader.state.llm_trade_insights["KXBTC15M-1"] = {
        "probability": 0.20, "hold_confidence": 0.3,
        "candidate_class": "yes-90c", "layers": []}
    try:
        trader.state.positions["KXBTC15M-1"] = _pos(90)
        client = MagicMock()
        client.sell_position.return_value = {"order_id": "exit-1",
                                             "status": "executed"}
        monkeypatch.setattr(trader, "_exit_quote", lambda c, t: (90, 9, 5.0))
        client.get_market.return_value = None
        booked = []
        monkeypatch.setattr(trader, "_book_exit",
                            lambda *a, **k: booked.append(a))
        trader._manage_exits(client)
        assert client.sell_position.call_count == 1
        assert len(booked) == 1
        assert "llm consensus sell" in booked[0][5]
        # the position carries the flag that makes _book_exit record it
        assert booked[0][2].get("llm_sell_reason") == booked[0][5]
    finally:
        trader.state.positions.clear()
        trader.state.positions.update(saved)
    # the SELL ledger row: recommendation, realized exit P&L, and both
    # hold-to-expiry payoff branches from the repo's own settlement math.
    trader._llm_record_sell("KXBTC15M-1", _pos(90),
                             "llm consensus sell: prob 0.20 < 0.50 (class yes-90c)",
                             90, -0.55, 0.0)
    rows = [json.loads(l) for l in open(tmp_path / "llm_sell_log.jsonl")]
    assert rows and rows[0]["reason"].startswith("llm consensus sell")
    assert "hold_pnl_win_dollars" in rows[0] and "hold_pnl_lose_dollars" in rows[0]
    assert "exit_realized_pnl_dollars" in rows[0]