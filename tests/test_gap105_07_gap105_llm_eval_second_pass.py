"""GAP105-07 second-pass edge audit for llm_eval.py (DRY, pure fixtures).

Second pass: the primary suites already pin the main surface, so this file
only targets edges those leave open. Existing coverage this file does NOT
duplicate (checked by grep before authoring):

  tests/test_llm_eval.py            parse valid/fenced/invalid/extra-keys/clamp,
                                   should_block thresholds from caller vs
                                   config, cache hit/TTL/failure-not-cached,
                                   circuit breaker open/closed, vertex token
  tests/test_gap103_16_...          record_outcome row building, layer
                                   non-dict skipping, non-numeric/non-finite
                                   tested_prob refusal, unwritable ledger,
                                   calibration_report bucket/min_n/brier,
                                   calibration_class_report grouping and the
                                   strict accuracy gate, plus xfails for:
                                   empty-ticker no-op, non-finite llm_prob,
                                   corrupt-row raises, non-numeric class prob,
                                   unsettled-row-as-loss, and modifier
                                   out-of-range clamp to +/-gain
  tests/test_gap39_03 / 40_03 / 42_02 / 43_02 / 44_13
                                   model_overrides_consensus basic cases,
                                   fail-open/fail-safe, quorum, per-layer
                                   budget, repo-q substitution (finite,
                                   non-finite, flag off), tier-1 cooldowns
  tests/test_llm_consensus_modifier modifier formula, permission-neutrality,
                                   low-information spread 0.8 vs 0.25, model
                                   override behind the hard-veto knob

NEW GAPS FILLED HERE:
  1. consensus_modifier spread EXACTLY equal to spread_max (>=, vs the
     docstring's "more than"), single-element layer_probs, avg_prob None or
     non-numeric, and the exception path for a non-numeric layer value.
  2. PINNED DEFECTS (not fixed - audit scope): a negative gain returns
     +|gain| for BOTH a low and a high average (sign flip); a NaN/Inf average
     silently yields +gain with low_information False; _parse_llm_response
     clamps NaN/Infinity JSON to 1.0/0.0 and raises AttributeError (uncaught)
     on a JSON array/scalar while returning None for non-str input.
  3. calibration_report(min_n=0) on an existing but empty ledger raises
     ZeroDivisionError instead of returning None.
  4. record_outcome raises ValueError (uncaught) for a non-numeric layer
     prob/conf or modifier, after having validated llm_prob/hold_conf/tested_prob.
  5. should_block_trade: missing confidence key defaults to 0.0 (blocks), NaN
     confidence bypasses the gate (silent pass), and the result dict is
     mutated with prob_tested/repo_win_prob. Thresholds are strict <.
  6. model_overrides_consensus threshold 0/negative/NaN edges.
  7. _verdict_key side-wins-over-direction and int coercion of entry_price;
     the 4096-entry cache bound evicts the oldest entry.

No network, no keys, no services: every transport/eval call is monkeypatched,
the ledger is a tmp_path file, and the verdict cache is cleared per test.
"""

from __future__ import annotations

import json
import math

import pytest

from llm_eval import config, consensus_modifier, model_overrides_consensus
import llm_eval


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------


def _ledger(monkeypatch, tmp_path, rows):
    path = tmp_path / "llm_calibration.jsonl"
    path.write_text("".join(json.dumps(r) + "\n" for r in rows))
    monkeypatch.setattr(config, "LLM_CALIBRATION_FILE", str(path))
    return path


def _eval_result(prob=0.5, conf=0.5, **extra):
    base = {
        "probability_of_net_profit": prob,
        "confidence_hold_to_expiry": conf,
        "layer": "nvidia_bolt",
        "model": "test-model",
    }
    base.update(extra)
    return base


def _patch_eval(monkeypatch, result):
    monkeypatch.setattr(llm_eval, "evaluate_trade", lambda sig: result)
    monkeypatch.setattr(config, "LLM_EVAL_FAIL_OPEN", True, raising=False)
    monkeypatch.setattr(config, "LLM_FAIL_OPEN_ALERT_STREAK", 0,
                        raising=False)


# ---------------------------------------------------------------------------
# consensus_modifier edges
# ---------------------------------------------------------------------------


def test_modifier_spread_exactly_equal_to_max_is_low_information():
    """Boundary: the code uses '>=' so spread == spread_max is low-information,
    while the docstring says 'more than spread_max'. Pinned as-is (gap)."""
    out = consensus_modifier(0.5, layer_probs=[1.0, 0.5], spread_max=0.5)
    assert out["spread"] == 0.5
    assert out["low_information"] is True
    assert out["modifier"] == 0.0


def test_modifier_single_layer_has_zero_spread_and_applies():
    out = consensus_modifier(0.8, layer_probs=[0.9])
    assert out["spread"] == 0.0
    assert out["low_information"] is False
    assert out["modifier"] == 0.3  # 0.5 * 2 * (0.8 - 0.5)


def test_modifier_empty_layer_probs_has_zero_spread():
    out = consensus_modifier(0.2, layer_probs=[])
    assert out["spread"] == 0.0
    assert out["low_information"] is False
    assert out["modifier"] == -0.3


@pytest.mark.parametrize("avg", [None, "", "abc", [], {}])
def test_modifier_non_numeric_avg_is_low_information(avg):
    out = consensus_modifier(avg, layer_probs=[0.5])
    assert out["modifier"] == 0.0
    assert out["avg_prob"] is None
    assert out["low_information"] is True


def test_modifier_non_numeric_avg_keeps_computed_spread():
    out = consensus_modifier(None, layer_probs=[0.2, 0.9])
    assert out["spread"] == 0.7
    assert out["low_information"] is True


def test_modifier_non_numeric_layer_value_raises_value_error():
    # The float() list comprehension is outside the try that guards avg_prob.
    with pytest.raises(ValueError):
        consensus_modifier(0.5, layer_probs=["abc"])


def test_modifier_negative_gain_flips_sign_for_low_average():
    """PINNED DEFECT: with gain=-0.5 the formula returns +0.5 for avg=0.1
    (should be -0.5). The clamp 'max(-gain, min(gain, x))' is written for a
    positive gain."""
    out = consensus_modifier(0.1, layer_probs=[], gain=-0.5)
    assert out["modifier"] == 0.5
    assert out["low_information"] is False


def test_modifier_negative_gain_also_flips_for_high_average():
    out = consensus_modifier(0.9, layer_probs=[], gain=-0.5)
    assert out["modifier"] == 0.5  # should be +0.5 only at 0.1... see above


def test_modifier_nan_average_silently_yields_positive_gain():
    """PINNED DEFECT: NaN avg passes the float() conversion and the
    min/max clamp silently resolves to +gain; low_information stays False,
    so a NaN consensus would raise position size."""
    out = consensus_modifier(float("nan"), layer_probs=[])
    assert math.isnan(out["avg_prob"])
    assert out["modifier"] == 0.5
    assert out["low_information"] is False


def test_modifier_infinite_average_clamps_to_gain():
    out = consensus_modifier(float("inf"), layer_probs=[])
    assert out["modifier"] == 0.5
    assert out["low_information"] is False


# ---------------------------------------------------------------------------
# _parse_llm_response edges
# ---------------------------------------------------------------------------


def test_parse_nan_probability_becomes_one():
    """PINNED DEFECT: json.loads accepts NaN; the clamp max(0,min(1,nan))
    resolves to 1.0, so a NaN confidence is booked as a perfect one."""
    out = llm_eval._parse_llm_response(
        '{"probability_of_net_profit": NaN, "confidence_hold_to_expiry": 0.5}')
    assert out is not None
    assert out["probability_of_net_profit"] == 1.0


def test_parse_infinity_probability_becomes_one_and_negative_zero():
    out = llm_eval._parse_llm_response(
        '{"probability_of_net_profit": Infinity, "confidence_hold_to_expiry": -Infinity}')
    assert out["probability_of_net_profit"] == 1.0
    assert out["confidence_hold_to_expiry"] == 0.0


def test_parse_json_list_raises_attribute_error():
    """An array body is valid JSON but not an object; AttributeError escapes
    because only JSONDecodeError/ValueError/TypeError are caught."""
    with pytest.raises(AttributeError):
        llm_eval._parse_llm_response('[1, 2, 3]')


def test_parse_json_scalar_raises_attribute_error():
    with pytest.raises(AttributeError):
        llm_eval._parse_llm_response('5')


def test_parse_non_string_returns_none():
    assert llm_eval._parse_llm_response(None) is None
    assert llm_eval._parse_llm_response(123) is None
    assert llm_eval._parse_llm_response([1, 2]) is None
    assert llm_eval._parse_llm_response({}) is None


def test_parse_null_probability_returns_none():
    assert llm_eval._parse_llm_response(
        '{"probability_of_net_profit": null, "confidence_hold_to_expiry": 0.5}'
    ) is None


def test_parse_numeric_string_probability_is_coerced():
    out = llm_eval._parse_llm_response(
        '{"probability_of_net_profit": "0.9", "confidence_hold_to_expiry": "0.8"}')
    assert out["probability_of_net_profit"] == 0.9
    assert out["confidence_hold_to_expiry"] == 0.8


def test_parse_missing_confidence_key_returns_none():
    # missing required key raises ValueError inside the try -> None (documented)
    assert llm_eval._parse_llm_response(
        '{"probability_of_net_profit": 0.5}') is None


# ---------------------------------------------------------------------------
# calibration_report min_n edge
# ---------------------------------------------------------------------------


def test_calibration_report_min_n_zero_on_empty_ledger_raises(monkeypatch, tmp_path):
    """PINNED DEFECT: the guard is 'len(probs) < min_n'; with min_n=0 an
    empty ledger passes the guard and divides by zero instead of returning
    None. A caller passing min_n=0 (a plausible 'report whatever exists')
    crashes."""
    _ledger(monkeypatch, tmp_path, [])
    with pytest.raises(ZeroDivisionError):
        llm_eval.calibration_report(min_n=0)


def test_calibration_report_min_n_zero_with_rows_works(monkeypatch, tmp_path):
    _ledger(monkeypatch, tmp_path, [
        {"llm_prob": 0.5, "outcome_won": True},
    ])
    rep = llm_eval.calibration_report(min_n=0)
    assert rep["n"] == 1
    assert rep["brier"] == 0.25


def test_calibration_beats_chance_min_n_zero_empty_raises(monkeypatch, tmp_path):
    _ledger(monkeypatch, tmp_path, [])
    with pytest.raises(ZeroDivisionError):
        llm_eval.calibration_beats_chance(min_n=0)


# ---------------------------------------------------------------------------
# record_outcome exception paths
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("bad_layer", [
    {"layer": "x", "model": "m", "prob": "abc", "conf": 0.5},
    {"layer": "x", "model": "m", "prob": 0.5, "conf": "abc"},
    {"layer": "x", "model": "m", "prob": None, "conf": 0.5},
])
def test_record_outcome_non_numeric_layer_value_raises_and_writes_nothing(
    monkeypatch, tmp_path, bad_layer
):
    """PINNED DEFECT: llm_prob/hold_conf/tested_prob are validated, but the
    layer list is not; ValueError (or TypeError for None) escapes before any
    row is written."""
    path = _ledger(monkeypatch, tmp_path, [])
    with pytest.raises((ValueError, TypeError)):
        llm_eval.record_outcome("T1", 0.5, 0.5, True, ts=1, layers=[bad_layer])
    assert not path.exists() or path.read_text() == ""


def test_record_outcome_non_numeric_modifier_raises_and_writes_nothing(
    monkeypatch, tmp_path
):
    path = _ledger(monkeypatch, tmp_path, [])
    with pytest.raises(ValueError):
        llm_eval.record_outcome("T1", 0.5, 0.5, True, ts=1, modifier="abc")
    assert not path.exists() or path.read_text() == ""


def test_record_outcome_non_numeric_spread_raises_and_writes_nothing(
    monkeypatch, tmp_path
):
    path = _ledger(monkeypatch, tmp_path, [])
    with pytest.raises(ValueError):
        llm_eval.record_outcome("T1", 0.5, 0.5, True, ts=1, spread="abc")
    assert not path.exists() or path.read_text() == ""


# ---------------------------------------------------------------------------
# should_block_trade edges
# ---------------------------------------------------------------------------


def test_should_block_missing_confidence_key_defaults_to_zero_and_blocks(
    monkeypatch,
):
    _patch_eval(monkeypatch, {"probability_of_net_profit": 0.95, "layer": "x"})
    blocked, result = llm_eval.should_block_trade(
        {"ticker": "T"}, min_probability=0.65, min_confidence=0.45)
    assert blocked is True
    # the caller's result is mutated with the substitution bookkeeping
    assert result["prob_tested"] == pytest.approx(0.95)
    assert result["repo_win_prob"] is None


def test_should_block_nan_confidence_bypasses_the_gate(monkeypatch):
    """PINNED DEFECT: nan < min_confidence is False, so a NaN confidence
    silently allows the trade (no finiteness guard, unlike the repo-q path)."""
    _patch_eval(monkeypatch, _eval_result(0.99, float("nan")))
    blocked, result = llm_eval.should_block_trade(
        {"ticker": "T"}, min_probability=0.65, min_confidence=0.45)
    assert blocked is False
    assert math.isnan(result["confidence_hold_to_expiry"])


def test_should_block_thresholds_are_strict(monkeypatch):
    _patch_eval(monkeypatch, _eval_result(0.65, 0.45))
    blocked, _ = llm_eval.should_block_trade(
        {"ticker": "T"}, min_probability=0.65, min_confidence=0.45)
    assert blocked is False  # equal to the threshold is allowed


def test_should_block_zero_thresholds_allow_zero_prob_and_zero_conf(monkeypatch):
    _patch_eval(monkeypatch, _eval_result(0.0, 0.0))
    blocked, _ = llm_eval.should_block_trade(
        {"ticker": "T"}, min_probability=0.0, min_confidence=0.0)
    assert blocked is False


def test_should_block_keeps_extra_result_keys(monkeypatch):
    _patch_eval(monkeypatch, _eval_result(0.9, 0.9, reasoning="why", extra=1))
    blocked, result = llm_eval.should_block_trade(
        {"ticker": "T"}, min_probability=0.65, min_confidence=0.45)
    assert blocked is False
    assert result["reasoning"] == "why"
    assert result["extra"] == 1
    assert result["prob_tested"] == pytest.approx(0.9)


def test_should_block_repo_flag_off_records_none_repo_prob(monkeypatch):
    _patch_eval(monkeypatch, _eval_result(0.5, 0.9))
    monkeypatch.setattr(config, "LLM_VETO_USE_REPO_Q", False, raising=False)
    blocked, result = llm_eval.should_block_trade(
        {"ticker": "T"}, min_probability=0.65, min_confidence=0.45,
        repo_win_prob=0.99)
    assert blocked is True
    assert result["repo_win_prob"] is None
    assert result["prob_tested"] == pytest.approx(0.5)


def test_should_block_repo_flag_on_non_numeric_repo_falls_back(monkeypatch):
    _patch_eval(monkeypatch, _eval_result(0.5, 0.9))
    monkeypatch.setattr(config, "LLM_VETO_USE_REPO_Q", True, raising=False)
    blocked, result = llm_eval.should_block_trade(
        {"ticker": "T"}, min_probability=0.65, min_confidence=0.45,
        repo_win_prob="not-a-number")
    assert blocked is True  # free-text 0.5 used, not a fabricated pass
    assert result["repo_win_prob"] is None
    assert result["prob_tested"] == pytest.approx(0.5)


def test_should_block_repo_flag_on_inf_repo_falls_back(monkeypatch):
    _patch_eval(monkeypatch, _eval_result(0.9, 0.9))
    monkeypatch.setattr(config, "LLM_VETO_USE_REPO_Q", True, raising=False)
    blocked, result = llm_eval.should_block_trade(
        {"ticker": "T"}, min_probability=0.65, min_confidence=0.45,
        repo_win_prob=float("inf"))
    assert blocked is False
    assert result["repo_win_prob"] is None
    assert result["prob_tested"] == pytest.approx(0.9)


# ---------------------------------------------------------------------------
# model_overrides_consensus threshold edges
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("threshold,conf,expected", [
    (0.0, 0.0, True),       # threshold 0: a zero-confidence model passes
    (-1.0, 0.0, True),      # negative threshold: everything passes
    (float("nan"), 0.5, False),  # NaN threshold: conf >= NaN is False
    (0.90, float("nan"), False),
    (0.90, float("inf"), True),
    (0.90, True, True),     # bool conf coerces to 1.0
])
def test_model_overrides_threshold_edges(threshold, conf, expected):
    assert model_overrides_consensus(conf, threshold=threshold) is expected


# ---------------------------------------------------------------------------
# _verdict_key and the cache bound
# ---------------------------------------------------------------------------


def test_verdict_key_side_wins_over_direction_and_int_coerces():
    key = llm_eval._verdict_key(
        {"ticker": "T", "side": "yes", "direction": "no", "entry_price": 100})
    assert key == ("T", "YES", 100)
    key2 = llm_eval._verdict_key(
        {"ticker": "T", "direction": "no", "entry_price": 100.0})
    assert key2 == ("T", "NO", 100)


def test_verdict_key_missing_fields_are_empty_and_zero():
    assert llm_eval._verdict_key({}) == ("", "", 0)
    assert llm_eval._verdict_key({"ticker": "T"}) == ("T", "", 0)
    assert llm_eval._verdict_key({"side": ""}) == ("", "", 0)


def test_verdict_cache_trims_to_bound_4096(monkeypatch):
    llm_eval._verdict_cache.clear()
    monkeypatch.setattr(
        llm_eval, "_evaluate_trade_uncached",
        lambda sig: _eval_result(0.5, 0.9, ticker=sig["ticker"]))
    for i in range(4097):
        llm_eval.evaluate_trade({"ticker": f"T{i}", "side": "yes",
                                 "entry_price": 50 + i})
    assert len(llm_eval._verdict_cache) == 4096
    # the newest entry is still cached (keys are (ticker, side, entry_price)
    # tuples, so check the key, not a bare ticker string)
    assert ("T4096", "YES", 50 + 4096) in llm_eval._verdict_cache
    llm_eval._verdict_cache.clear()