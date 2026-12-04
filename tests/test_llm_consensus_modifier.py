"""LLM CONSENSUS AS A CONFIDENCE MODIFIER (operator-directed, 2026-12-04).

One test per required behaviour:
1. layers are ordered fastest-first and the consensus falls back to survivors;
2. a layer that fails / times out / answers HTTP 200 with unparseable content
   is a FAILURE (breaker opens) and does NOT block the consensus;
3. the modifier changes size and rank, never permission;
4. the repo's own model confidence OVERRULES a low consensus, and the old hard
   veto stays available behind LLM_MODEL_OVERRIDE_ENABLED=false;
5. the calibration row records the correctness judgment next to the modifier;
6. dry/live parity is a flag, not a code path.
"""
import json
import sys
from types import SimpleNamespace
from unittest.mock import patch

import pytest

sys.argv = ["trader.py"]  # trader.py parses argv at import time

import config
import llm_eval
import trader

OK = {"probability_of_net_profit": 0.80,
      "confidence_hold_to_expiry": 0.60,
      "reasoning": "ok", "layer": "x", "model": "fake"}


@pytest.fixture(autouse=True)
def _cfg(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "LLM_CALIBRATION_FILE",
                        str(tmp_path / "llm_calibration.jsonl"))
    monkeypatch.setattr(config, "LLM_MODIFIER_ENABLED", True)
    monkeypatch.setattr(config, "LLM_MODIFIER_GAIN", 0.5)
    monkeypatch.setattr(config, "LLM_MODIFIER_SPREAD_MAX", 0.25)
    monkeypatch.setattr(config, "LLM_MODEL_OVERRIDE_ENABLED", True)
    monkeypatch.setattr(config, "LLM_MODEL_OVERRIDE_PROB", 0.90)
    llm_eval._layer_failures.clear()
    llm_eval._layer_skip_until.clear()
    llm_eval._layer_unparseable.clear()
    with llm_eval._verdict_lock:
        llm_eval._verdict_cache.clear()  # a prior test's cached verdict
    yield


# ---------- 1. fastest-first ordering with fallback ----------

def test_layers_ordered_fastest_first():
    names = [l["name"] for l in llm_eval._ordered_layers()]
    measured = [llm_eval.LAYER_MEASURED_SECONDS[n] for n in names]
    assert measured == sorted(measured), names
    assert names[0] == "groq_qwen"          # 0.20s measured
    assert names[-1] == "nvidia_lightning"  # 24.1s measured, not working


def test_fastest_layer_used_first_then_falls_back(monkeypatch):
    """The fastest layer answers first; when it fails the survivors carry the
    consensus and the verdict is not blocked."""
    monkeypatch.setattr(config, "LLM_CONSENSUS_QUORUM", 2)
    calls = []

    def fake(layer, messages, deadline=None):
        calls.append(layer["name"])
        if layer["name"] == "groq_qwen":
            return None  # fastest layer is down
        return dict(OK)

    with patch.object(llm_eval, "_call_layer", side_effect=fake):
        result = llm_eval.evaluate_trade({"ticker": "K", "side": "yes",
                                          "entry_price": 90})
    assert calls[0] == "groq_qwen"                 # tried fastest first
    assert result is not None                       # no block on a dead layer
    assert "groq_qwen" not in result["layer"]
    assert result["probability_of_net_profit"] == pytest.approx(0.80)


# ---------- 2. dead / unparseable layer is a failure, not a block ----------

def test_http200_unparseable_is_a_failure_and_does_not_block():
    class Resp:
        status_code = 200
        headers = {}

        def json(self):
            return {"choices": [{"message": {"content": "not json at all"}}]}

    with patch.object(llm_eval.requests, "post", return_value=Resp()):
        out = llm_eval._call_layer(llm_eval.LAYERS[0], [])  # nvidia_bolt
    assert out is None
    assert llm_eval._layer_unparseable.get("nvidia_bolt", 0) >= 1


def test_unparseable_layer_failure_proceeds_on_survivors(monkeypatch):
    monkeypatch.setattr(config, "LLM_CONSENSUS_QUORUM", 4)  # try every layer

    def fake(layer, messages, deadline=None):
        # the dead Lightning layer: unparseable chain-of-thought, always None
        if layer["name"] == "nvidia_lightning":
            return None
        return dict(OK)

    with patch.object(llm_eval, "_call_layer", side_effect=fake):
        result = llm_eval.evaluate_trade({"ticker": "K", "side": "yes",
                                          "entry_price": 90})
    assert llm_eval._layer_failures.get("nvidia_lightning", 0) >= 1
    assert result is not None                       # consensus not blocked
    assert "nvidia_lightning" not in result["layer"]


def test_per_layer_budget_bounds_one_slow_layer(monkeypatch):
    """A single layer cannot consume the whole deadline: it gets
    min(LLM_LAYER_BUDGET_SECONDS, remaining) as its own deadline."""
    seen = {}

    def fake(layer, messages, deadline=None):
        seen[layer["name"]] = deadline - llm_eval.time.time()
        return dict(OK)

    monkeypatch.setattr(config, "LLM_LAYER_BUDGET_SECONDS", 2.0)
    monkeypatch.setattr(config, "LLM_CONSENSUS_QUORUM", 1)
    with patch.object(llm_eval, "_call_layer", side_effect=fake):
        llm_eval.evaluate_trade({"ticker": "K", "side": "yes",
                                 "entry_price": 90})
    assert 0.0 < seen["groq_qwen"] <= 2.0


# ---------- 3. modifier changes size/rank, never permission ----------

def _sig(contracts=10, confidence=0.9, dollar_risk=9.0, ticker="K",
         win_prob=0.9):
    return SimpleNamespace(market=SimpleNamespace(ticker=ticker),
                           contracts=contracts, confidence=confidence,
                           dollar_risk=dollar_risk, entry_price=90,
                           side="yes", win_prob=win_prob, is_trade=True)


def test_modifier_raises_and_lowers_size_and_rank():
    up = _insight(0.9)
    sig_up = _sig()
    trader._llm_apply_consensus_modifier(sig_up, up)
    assert sig_up.contracts > 10 and sig_up.confidence > 0.9
    assert up["modifier"] > 0

    down = _insight(0.1)
    sig_dn = _sig()
    trader._llm_apply_consensus_modifier(sig_dn, down)
    assert sig_dn.contracts < 10 and sig_dn.confidence < 0.9
    assert down["modifier"] < 0

    sig0 = _sig(contracts=1)
    trader._llm_apply_consensus_modifier(sig0, _insight(0.1))
    assert sig0.contracts == 1  # floor: never sizes a gate-passed trade to zero


def _insight(prob, layer_probs=None):
    layer_probs = layer_probs if layer_probs is not None else [prob, prob]
    return {"probability": prob, "layers": [{"prob": p} for p in layer_probs]}


def test_modifier_does_not_change_permission():
    for prob, wp in ((0.9, 0.9), (0.1, 0.9)):
        sig = _sig()
        before = sig.is_trade
        trader._llm_apply_consensus_modifier(sig, _insight(prob))
        assert sig.is_trade == before  # a modifier never gates


def test_low_information_spread_applies_no_modifier():
    insight = _insight(0.5, layer_probs=[0.1, 0.9])  # spread 0.8 >= 0.25
    sig = _sig()
    trader._llm_apply_consensus_modifier(sig, insight)
    assert insight["low_information"] is True
    assert insight["modifier"] == 0.0
    assert sig.contracts == 10 and sig.confidence == 0.9  # unchanged


# ---------- 4. model-side override, with the old veto behind a knob ----------

def test_model_confident_trade_survives_low_consensus(monkeypatch):
    monkeypatch.setattr(config, "LLM_MODEL_OVERRIDE_ENABLED", True)
    sig = _sig(win_prob=0.95)
    assert trader._llm_model_overrules(sig) is True
    assert llm_eval.model_overrides_consensus(0.95, 0.90) is True


def test_old_hard_veto_behind_knob(monkeypatch):
    monkeypatch.setattr(config, "LLM_MODEL_OVERRIDE_ENABLED", False)
    sig = _sig(win_prob=0.99)
    assert trader._llm_model_overrules(sig) is False  # reversible to the hard veto


def test_no_override_when_model_not_confident(monkeypatch):
    sig = _sig(win_prob=0.60)
    assert trader._llm_model_overrules(sig) is False


# ---------- 5. calibration row: correctness beside the modifier ----------

def test_calibration_row_pairs_outcome_with_modifier(tmp_path, monkeypatch):
    path = tmp_path / "llm_calibration.jsonl"
    monkeypatch.setattr(config, "LLM_CALIBRATION_FILE", str(path))
    layers = [{"layer": "groq_qwen", "model": "m", "prob": 0.9, "conf": 0.8}]
    assert llm_eval.record_outcome("KXBTC15M-1", 0.9, 0.8, True,
                                   layers=layers, candidate_class="yes-90c",
                                   modifier=0.3, spread=0.1,
                                   override_taken=True)
    row = json.loads(path.read_text().strip())
    assert row["outcome_won"] is True        # the correctness judgment
    assert row["modifier"] == 0.3            # the modifier that was applied
    assert row["spread"] == 0.1              # the layer disagreement
    assert row["override_taken"] is True     # whether the model overruled
    assert row["layers"][0]["prob"] == 0.9   # per-layer values


def test_calibration_computable_from_rows(tmp_path, monkeypatch):
    path = tmp_path / "llm_calibration.jsonl"
    monkeypatch.setattr(config, "LLM_CALIBRATION_FILE", str(path))
    for i in range(30):
        won = i % 3 != 0  # 20/30 = 0.667 accuracy: above chance, revocable
        llm_eval.record_outcome(f"T{i}", 0.9 if won else 0.1, 0.8, won,
                                candidate_class="yes-90c", modifier=0.3,
                                spread=0.1, override_taken=False)
    rep = llm_eval.calibration_class_report(min_n=30)
    assert rep["yes-90c"]["n"] == 30
    # a power can be revoked on evidence: the class must beat chance
    assert llm_eval.calibration_class_ok("yes-90c", min_n=30) is True


# ---------- 6. dry/live parity is a flag, not a code path ----------

def test_modifier_and_override_have_no_mode_branch():
    import inspect
    for fn in (trader._llm_apply_consensus_modifier, trader._llm_model_overrules):
        assert "DRY_RUN" not in inspect.getsource(fn)
    # the behaviour is a config knob that exists in every mode
    assert hasattr(config, "LLM_MODIFIER_ENABLED")
    assert hasattr(config, "LLM_MODEL_OVERRIDE_ENABLED")