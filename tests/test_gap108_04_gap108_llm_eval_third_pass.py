#!/usr/bin/env python3
"""GAP108-04: llm_eval.py third-pass edge audit (record_outcome / calibration
report / should_block_trade / _parse_llm_response / _verdict_key).

DRY-only, pure fixtures: each test points config.LLM_CALIBRATION_FILE at a
tmp_path JSONL and runs no network, keys, services or production edits. The
tool under test (llm_eval.py) is tracked in HEAD and is not modified.

EXISTING COVERAGE (not duplicated): tests/test_llm_eval.py (parse basics,
failover, cache, thresholds), test_gap103_16 (record_outcome refusals, exact
brier/buckets, min_n, corrupt-row xfails), test_gap105_07 (modifier/parse
NaN-inf/A-D-R undercount, verdict_key coercion, repo-q fallbacks),
test_gap39_03 / test_gap40_03 (fail-open, consensus advisory,
calibration_beats_chance), test_gap42_02 / test_gap43_02 / test_gap43_17
(per-layer budget, circuit breaker, quorum, sanitize/fence/extract helpers),
test_gap43_18 (hot path). The xfails there already pin the corrupt-row raises
(malformed JSON, missing outcome_won, llm_prob None/NaN) and the empty-ticker
no-op, so this file does not re-assert those.

EDGES THIS FILE FILLS (all measured first against the real module):
  1. calibration_report with finite but extreme ledger probabilities
     (1e308 / -1e308 / 5e-324) raises OverflowError inside the Brier sum.
     The corrupt-row xfail uses 0.5/None/NaN/inf only, so a finite huge
     probability is a different, unguarded input: record_outcome books it
     verbatim (no range validation) and the report crashes.
  2. record_outcome books out-of-range but finite probabilities verbatim
     (-0.5, 1.5, 5e-324) with no clamp and no refusal.
  3. record_outcome coerces outcome_won by truthiness: None/0/[] -> False,
     "false" -> True. Not covered by any existing test.
  4. should_block_trade with a non-finite min_probability: nan lets the
     probability test through silently (nan < x is False) while inf blocks.
     Not covered (existing tests cover nan/inf confidence and strict/zero
     thresholds, not a nan/inf probability threshold).
  5. should_block_trade repo_win_prob edges when LLM_VETO_USE_REPO_Q is on:
     None falls back to the free-text probability, numeric strings and bools
     coerce, and out-of-range 1.5 / -0.5 are used unclamped. Existing
     second-pass tests cover non-numeric/inf refusals only.
  6. _verdict_key with a non-numeric entry_price raises ValueError from int()
     instead of falling back to 0. Not covered (existing tests cover missing
     fields and int coercion of numeric strings).
  7. _parse_llm_response passes a non-string reasoning through unchanged
     (number/dict/list/None) even though the documented return type is str;
     and a "true"/"yes" probability string returns None while "0.5" coerces.
     Existing tests cover missing keys, null probabilities and numeric strings.
"""

import json

import pytest

import config
import llm_eval


@pytest.fixture
def ledger(tmp_path, monkeypatch):
    path = tmp_path / "llm_calibration.jsonl"
    monkeypatch.setattr(config, "LLM_CALIBRATION_FILE", str(path))
    return path


def _rows(path):
    return [json.loads(line) for line in path.read_text().splitlines()
            if line.strip()]


def _fake_eval(prob=0.99, conf=0.99):
    def _evaluate(signal_info):
        return {"probability_of_net_profit": prob,
                "confidence_hold_to_expiry": conf}
    return _evaluate


# --- 1. extreme but finite probabilities in calibration_report --------------


def test_calibration_report_extreme_probabilities_raise_overflow(ledger):
    """1e308 squared overflows the Brier sum; -1e308 and 5e-324 book fine."""
    assert llm_eval.record_outcome("K1", 1e308, 0.5, True, ts=1) is True
    assert llm_eval.record_outcome("K2", -1e308, 0.5, False, ts=2) is True
    assert llm_eval.record_outcome("K3", 5e-324, 0.5, False, ts=3) is True
    with pytest.raises(OverflowError):
        llm_eval.calibration_report(min_n=1)


# --- 2/3. record_outcome range and outcome_won truthiness ------------------


def test_record_outcome_books_out_of_range_probabilities_without_clamping(
        ledger):
    """No range validation: negative, >1 and subnormal probabilities are
    stored exactly as passed. Measured, not endorsed."""
    assert llm_eval.record_outcome("K1", -0.5, 0.5, True, ts=1) is True
    assert llm_eval.record_outcome("K2", 1.5, 0.5, False, ts=2) is True
    assert llm_eval.record_outcome("K3", 5e-324, 0.5, True, ts=3) is True
    assert [r["llm_prob"] for r in _rows(ledger)] == [-0.5, 1.5, 5e-324]


def test_record_outcome_coerces_outcome_won_by_truthiness(ledger):
    """bool(outcome_won): None/0/[] are False, the string 'false' is True."""
    assert llm_eval.record_outcome("T1", 0.5, 0.5, None, ts=1) is True
    assert llm_eval.record_outcome("T2", 0.5, 0.5, 0, ts=2) is True
    assert llm_eval.record_outcome("T3", 0.5, 0.5, [], ts=3) is True
    assert llm_eval.record_outcome("T4", 0.5, 0.5, "false", ts=4) is True
    assert [r["outcome_won"] for r in _rows(ledger)] == [
        False, False, False, True]


# --- 4. should_block_trade non-finite probability threshold -----------------


def test_should_block_nan_min_probability_allows_and_inf_blocks(ledger,
                                                               monkeypatch):
    """nan < x is False, so a nan probability threshold silently disables the
    test; inf blocks everything. The confidence side is not involved."""
    monkeypatch.setattr(llm_eval, "evaluate_trade", _fake_eval())
    monkeypatch.setattr(config, "LLM_VETO_USE_REPO_Q", False)

    allowed, result = llm_eval.should_block_trade(
        {}, min_probability=float("nan"), min_confidence=0.45)
    assert allowed is False
    assert result["prob_tested"] == 0.99

    blocked, _ = llm_eval.should_block_trade(
        {}, min_probability=float("inf"), min_confidence=0.45)
    assert blocked is True

    allowed_conf, _ = llm_eval.should_block_trade(
        {}, min_probability=0.65, min_confidence=float("nan"))
    assert allowed_conf is False


# --- 5. repo_win_prob coercion / unclamped out-of-range values --------------


def test_should_block_repo_q_none_string_bool_and_unclamped_range(ledger,
                                                                 monkeypatch):
    """With the flag on: None falls back to the free-text probability,
    '0.5'/True coerce, and 1.5 / -0.5 are used as-is (no clamping)."""
    monkeypatch.setattr(llm_eval, "evaluate_trade", _fake_eval())
    monkeypatch.setattr(config, "LLM_VETO_USE_REPO_Q", True)

    cases = [
        (None, 0.99, False),
        ("0.5", 0.5, True),
        (True, 1.0, False),
        (1.5, 1.5, False),
        (-0.5, -0.5, True),
    ]
    for repo_q, expected_tested, expected_blocked in cases:
        blocked, result = llm_eval.should_block_trade(
            {}, repo_win_prob=repo_q)
        assert blocked is expected_blocked, repo_q
        assert result["prob_tested"] == expected_tested, repo_q
        # repo_win_prob carries the substituted value, and is None when the
        # free-text probability was used instead (the None case).
        assert result["repo_win_prob"] == (
            None if repo_q is None else expected_tested), repo_q


# --- 6. _verdict_key non-numeric entry_price --------------------------------


def test_verdict_key_non_numeric_entry_price_raises_valueerror():
    """int('abc') is unguarded: a malformed entry_price crashes the key
    instead of defaulting to 0."""
    with pytest.raises(ValueError):
        llm_eval._verdict_key({"ticker": "X", "side": "YES",
                               "entry_price": "abc"})


# --- 7/8. _parse_llm_response reasoning pass-through and bad prob strings ---


@pytest.mark.parametrize("reasoning", [123, {"a": 1}, [1], None])
def test_parse_llm_response_non_string_reasoning_passes_through(reasoning):
    """reasoning is returned unchanged (not coerced to str or sanitised),
    despite the documented str return."""
    parsed = llm_eval._parse_llm_response(
        json.dumps({"probability_of_net_profit": 0.5,
                    "confidence_hold_to_expiry": 0.5,
                    "reasoning": reasoning}))
    assert parsed["reasoning"] == reasoning
    assert parsed["probability_of_net_profit"] == 0.5


@pytest.mark.parametrize("value", ["true", "yes", ""])
def test_parse_llm_response_non_numeric_probability_string_returns_none(
        value):
    """A truthy non-numeric string is not coerced: float('true') raises and
    the whole response returns None, while '0.5' is accepted (existing test)."""
    assert llm_eval._parse_llm_response(
        json.dumps({"probability_of_net_profit": value,
                    "confidence_hold_to_expiry": 0.5})) is None