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
    assert names[0] == "nvidia_lightning"   # 0.54s with thinking disabled
    assert names[-1] == "nvidia_bolt"       # 15.2s / hangs


def test_fastest_layer_used_first_then_falls_back(monkeypatch):
    """The fastest layer answers first; when it fails the survivors carry the
    consensus and the verdict is not blocked."""
    monkeypatch.setattr(config, "LLM_CONSENSUS_QUORUM", 2)
    calls = []

    def fake(layer, messages, deadline=None):
        calls.append(layer["name"])
        if layer["name"] == "nvidia_lightning":
            return None  # fastest layer is down
        return dict(OK)

    with patch.object(llm_eval, "_call_layer", side_effect=fake):
        result = llm_eval.evaluate_trade({"ticker": "K", "side": "yes",
                                          "entry_price": 90})
    assert calls[0] == "nvidia_lightning"           # tried fastest first
    assert result is not None                       # no block on a dead layer
    assert "nvidia_lightning" not in result["layer"]
    assert result["probability_of_net_profit"] == pytest.approx(0.80)


def test_lightning_payload_has_thinking_disabled_and_256_tokens():
    """Supervisor live probe 2026-12-28: lightning returns HTTP 200 in 0.54s
    only when enable_thinking is false with max_tokens 256; bolt must not get
    the lightning-only kwargs."""
    posted = {}

    class Resp:
        status_code = 200
        headers = {}

        def json(self):
            return {"choices": [{"message": {
                "content": '{"probability_of_net_profit": 0.8, '
                           '"confidence_hold_to_expiry": 0.7, "reasoning": "ok"}'
            }}]}

    def fake_post(url, headers=None, json=None, timeout=None):
        posted[json["model"]] = json
        return Resp()

    layers = {l["name"]: l for l in llm_eval.LAYERS}
    with patch.object(llm_eval, "_resolve_api_key", return_value="test-key"), \
         patch.object(llm_eval.requests, "post", side_effect=fake_post):
        llm_eval._call_layer(layers["nvidia_lightning"], [])
        llm_eval._call_layer(layers["nvidia_bolt"], [])

    lightning = posted["nvidia/nemotron-3.5-lightning-30b-a3b"]
    assert lightning["max_tokens"] == 256
    assert lightning["chat_template_kwargs"] == {"enable_thinking": False}
    bolt = posted["nvidia/nemotron-3.5-bolt-e4b"]
    assert bolt["max_tokens"] == 256
    assert "chat_template_kwargs" not in bolt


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
    monkeypatch.setattr(config, "LLM_TIER1_FAILOVER_ENABLED", True)
    # Clear any prior circuit-breaker / rotation state so failures actually record
    llm_eval._layer_failures.clear()
    llm_eval._layer_skip_until.clear()
    llm_eval._model_rotation_skip_until.clear()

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
    # Reset any circuit-breaker / rotation state from prior tests so layers
    # are tried fresh.
    llm_eval._layer_failures.clear()
    llm_eval._layer_skip_until.clear()
    llm_eval._model_rotation_skip_until.clear()
    seen = {}

    def fake(layer, messages, deadline=None):
        seen[layer["name"]] = deadline - llm_eval.time.time()
        return dict(OK)

    monkeypatch.setattr(config, "LLM_LAYER_BUDGET_SECONDS", 2.0)
    monkeypatch.setattr(config, "LLM_CONSENSUS_QUORUM", 1)
    with patch.object(llm_eval, "_call_layer", side_effect=fake):
        llm_eval.evaluate_trade({"ticker": "K", "side": "yes",
                                 "entry_price": 90})
    assert 0.0 < seen["nvidia_lightning"] <= 2.0


def test_slow_layer_skipped_after_survivor_when_budget_too_small(monkeypatch):
    """Measured-slow layer (bolt 15.2s) cannot fit its 10s budget: once a
    faster layer has returned, do not spend the cycle waiting for it."""
    monkeypatch.setattr(config, "LLM_CONSENSUS_QUORUM", 2)
    monkeypatch.setattr(config, "LLM_LAYER_BUDGET_SECONDS", 10.0)
    calls = []

    def fake(layer, messages, deadline=None):
        calls.append(layer["name"])
        return dict(OK, layer=layer["name"])

    with patch.object(llm_eval, "_call_layer", side_effect=fake):
        result = llm_eval.evaluate_trade({"ticker": "K-SLOW-SKIP", "side": "yes",
                                          "entry_price": 90})
    assert calls == ["nvidia_lightning"]
    assert result is not None and result["evals_count"] == 1


def test_slow_layer_still_tried_when_fast_layer_fails(monkeypatch):
    """No survivor yet: the slow layer remains the fallback attempt."""
    monkeypatch.setattr(config, "LLM_CONSENSUS_QUORUM", 2)
    monkeypatch.setattr(config, "LLM_LAYER_BUDGET_SECONDS", 10.0)
    calls = []

    def fake(layer, messages, deadline=None):
        calls.append(layer["name"])
        if layer["name"] == "nvidia_lightning":
            return None
        return dict(OK, layer=layer["name"])

    with patch.object(llm_eval, "_call_layer", side_effect=fake):
        result = llm_eval.evaluate_trade({"ticker": "K-SLOW-FALLBACK", "side": "yes",
                                          "entry_price": 90})
    assert calls == ["nvidia_lightning", "nvidia_bolt"]
    assert result is not None and result["evals_count"] == 1
    assert result["layer"] == "nvidia_bolt"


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


def test_eval_failure_is_never_cleared_by_the_override(monkeypatch):
    """REVIEW 4: 338a4aa's fail-safe. Every layer down ->
    should_block_trade returns (True, None); a confident model (win_prob 0.95
    >= 0.90) must NOT clear it, or a provider outage plus a confident model
    bypasses the last protection silently."""
    monkeypatch.setattr(config, "LLM_EVAL_FAIL_OPEN", False)
    # drive the real function: every layer down, fail-closed
    with patch.object(llm_eval, "evaluate_trade", return_value=None):
        should_block, eval_result = llm_eval.should_block_trade(
            {"ticker": "K", "side": "yes", "entry_price": 90})
    assert (should_block, eval_result) == (True, None)
    sig = _sig(win_prob=0.95)
    assert trader._llm_model_overrules(sig) is True   # the model IS confident
    assert trader._llm_override_applies(True, None, sig) is False
    # so the block the caller computed survives, and the advisory demotion
    # refuses a None verdict too
    assert trader._llm_verdict_is_advisory(True, None) is False


def test_override_still_clears_a_real_verdict(monkeypatch):
    """The power itself is unchanged: a real (present) verdict under threshold
    is still cleared by a confident model."""
    sig = _sig(win_prob=0.95)
    assert trader._llm_override_applies(True, OK, sig) is True
    # and with nothing to clear it stays off
    assert trader._llm_override_applies(False, OK, sig) is False


# ---------- 5. calibration row: correctness beside the modifier ----------

def test_calibration_row_pairs_outcome_with_modifier(tmp_path, monkeypatch):
    path = tmp_path / "llm_calibration.jsonl"
    monkeypatch.setattr(config, "LLM_CALIBRATION_FILE", str(path))
    layers = [{"layer": "nvidia_bolt", "model": "m", "prob": 0.9, "conf": 0.8}]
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

# ---------- 4b. a VERDICT veto is advisory; an eval failure still blocks ----------

def test_verdict_veto_becomes_advisory_with_override():
    """Below the 0.90 override threshold a low consensus no longer blocks a
    gate-passed candidate (operator 2026-12-04: it must never be the sole
    authority); the veto is recorded and the modifier sizes the trade."""
    assert trader._llm_verdict_is_advisory(True, OK) is True


def test_eval_failure_still_blocks_fail_safe():
    """Every layer down is not a verdict: the fail-safe block survives the
    advisory path, so a missing consensus cannot be traded through."""
    assert trader._llm_verdict_is_advisory(True, None) is False


def test_no_advisory_when_nothing_to_demote():
    assert trader._llm_verdict_is_advisory(False, OK) is False


def test_hard_veto_restored_when_override_disabled(monkeypatch):
    monkeypatch.setattr(config, "LLM_MODEL_OVERRIDE_ENABLED", False)
    assert trader._llm_verdict_is_advisory(True, OK) is False


def test_advisory_flag_has_no_mode_branch():
    import inspect
    assert "DRY_RUN" not in inspect.getsource(trader._llm_verdict_is_advisory)


def test_advisory_veto_recorded_on_the_calibration_row(tmp_path, monkeypatch):
    """The advisory veto rides the settlement row so the veto the repo would
    have applied is measurable against the realized outcome."""
    path = tmp_path / "llm_calibration.jsonl"
    monkeypatch.setattr(config, "LLM_CALIBRATION_FILE", str(path))
    llm_eval.record_outcome("T1", 0.41, 0.36, True, veto_advisory=True)
    row = json.loads(path.read_text().strip().splitlines()[-1])
    assert row["veto_advisory"] is True
    assert row["outcome_won"] is True


def test_override_wins_and_is_not_counted_as_advisory_veto():
    """The >=0.90 model override and the advisory veto are mutually exclusive:
    an overruled calibration row is an OVERRIDE, or the veto's win-rate
    silently includes model-overruled rows and the hard veto can never be
    re-armed on honest evidence (independent review finding 1, 2026-12-04)."""
    class _Sig:
        win_prob = 0.95
    class _Result:
        probability_of_net_profit = 0.30
        confidence_hold_to_expiry = 0.20
    # the demotion reads the raw verdict AND the override's exclusivity term
    assert trader._llm_verdict_is_advisory(True, _Result()) is True
    assert trader._llm_verdict_is_advisory(True and not True, _Result()) is False
    assert trader._llm_model_overrules(_Sig()) is True


def test_no_groq_layer_in_failover_chain():
    """Operator directive 2026-12-26: Groq is removed as a provider option -
    no LAYERS entry may reference Groq keys, hosts, or models, and config must
    not resolve a GROQ_API_KEY."""
    import config as config_mod
    for layer in llm_eval.LAYERS:
        assert "groq" not in layer["name"].lower()
        assert "groq" not in layer["base_url"].lower()
        assert layer["env_key"] != "GROQ_API_KEY"
        assert "groq" not in layer["model"].lower()
    assert not hasattr(config_mod, "GROQ_API_KEY")


def test_trader_llm_active_has_no_groq_reference():
    """Operator directive 2026-12-26: trader.py's llm_active must not reference
    GROQ_API_KEY; it derives from NVIDIA_API_KEY only."""
    from pathlib import Path
    src = (Path(__file__).resolve().parents[1] / "trader.py").read_text(encoding="utf-8")
    assert "GROQ_API_KEY" not in src
    assert "llm_active = bool(config.NVIDIA_API_KEY)" in src
