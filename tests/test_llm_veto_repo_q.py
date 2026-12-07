"""Tests for the hb-llmcalib-20261207 VETO quantity substitution,
corrected per review hb-vetorev-20261207 (R1-R4).

WHAT IS MEASURED AND WHAT IS NOT (R4, do not over-read this file):
the 854-row calibration measured the GATES-LOG "q" (ATR-sigma normal_cdf
plus the measured YES-side floor and the momentum boost), which is a
SIBLING of the quantity actually substituted here (TradeSignal.win_prob).
No tape carries win_prob beside an LLM verdict and a settled outcome, so
the magnitude of THIS substitution is unquantified; these tests pin the
MECHANISM (same thresholds, same fail-safe, no new permission, loud
refusal of non-finite evidence, and the tested quantity booked), never a
calibration claim about win_prob.

The substitution must change the INPUT QUANTITY only: same thresholds, same
confidence test, same fail-open/fail-safe, same quorum/deadline/veto paths.
"""

import math
from unittest.mock import patch

import config
import llm_eval


def _eval(prob=0.50, conf=0.80):
    return {"probability_of_net_profit": prob,
            "confidence_hold_to_expiry": conf,
            "layer": "test", "model": "test-model"}


def _call(repo_win_prob, eval_result, min_probability=0.65,
          min_confidence=0.45):
    with patch.object(config, "LLM_EVAL_FAIL_OPEN", True):
        with patch("llm_eval.evaluate_trade", return_value=eval_result):
            return llm_eval.should_block_trade(
                {"ticker": "TEST"}, min_probability=min_probability,
                min_confidence=min_confidence, repo_win_prob=repo_win_prob)


def test_repo_q_substitutes_for_free_text_in_the_probability_test():
    """A repo q above the threshold is NOT blocked on a low free-text value."""
    with patch.object(config, "LLM_VETO_USE_REPO_Q", True):
        should_block, result = _call(0.90, _eval(prob=0.40))
    assert should_block is False
    assert result["probability_of_net_profit"] == 0.40  # free-text preserved
    assert result["repo_win_prob"] == 0.90
    assert result["prob_tested"] == 0.90


def test_repo_q_still_blocks_when_it_is_below_threshold():
    """The substitution must not create a permission the threshold denies."""
    with patch.object(config, "LLM_VETO_USE_REPO_Q", True):
        should_block, _ = _call(0.30, _eval(prob=0.90))
    assert should_block is True


def test_free_text_test_when_no_repo_evidence():
    """repo_win_prob=None restores the free-text behaviour byte for byte."""
    with patch.object(config, "LLM_VETO_USE_REPO_Q", True):
        should_block, result = _call(None, _eval(prob=0.50))
    assert should_block is True
    assert result["repo_win_prob"] is None
    assert result["prob_tested"] == 0.50


def test_free_text_test_when_flag_off():
    """LLM_VETO_USE_REPO_Q=false keeps the original free-text test."""
    with patch.object(config, "LLM_VETO_USE_REPO_Q", False):
        should_block, result = _call(0.90, _eval(prob=0.40))
    assert should_block is True
    assert result["repo_win_prob"] is None
    assert result["prob_tested"] == 0.40


def test_confidence_test_is_unchanged_by_the_substitution():
    """A repo q above threshold still blocks on low confidence."""
    with patch.object(config, "LLM_VETO_USE_REPO_Q", True):
        should_block, _ = _call(0.90, _eval(prob=0.90, conf=0.20),
                                min_confidence=0.45)
    assert should_block is True


def test_eval_failure_still_blocks_fail_safe():
    """An eval FAILURE is not a low verdict and cannot be overruled by q."""
    with patch.object(config, "LLM_EVAL_FAIL_OPEN", False):
        with patch.object(config, "LLM_VETO_USE_REPO_Q", True):
            with patch("llm_eval.evaluate_trade", return_value=None):
                should_block, result = llm_eval.should_block_trade(
                    {"ticker": "TEST"}, min_probability=0.65,
                    repo_win_prob=0.99)
    assert should_block is True
    assert result is None


def test_non_numeric_repo_evidence_falls_back():
    """A malformed repo value falls back to the free-text test, never raises."""
    with patch.object(config, "LLM_VETO_USE_REPO_Q", True):
        should_block, result = _call("not-a-number", _eval(prob=0.90))
    assert should_block is False
    assert result["repo_win_prob"] is None
    assert result["prob_tested"] == 0.90


# --- R2: non-finite repo evidence must be refused loudly (hb-vetorev) ------


def test_non_finite_repo_q_is_refused_not_a_silent_pass():
    """float('nan') succeeds and 'nan < 0.55' is False: without the guard a
    non-finite repo q silently disables the probability test (a pass). With it
    the repo q is dropped and the free-text test runs - which BLOCKS here."""
    with patch.object(config, "LLM_VETO_USE_REPO_Q", True):
        should_block, result = _call(float("nan"), _eval(prob=0.40))
    assert should_block is True           # free-text 0.40 < 0.65 blocks
    assert result["repo_win_prob"] is None
    assert result["prob_tested"] == 0.40  # never the nan


def test_non_finite_repo_q_never_passes_when_free_text_would_pass():
    """A non-finite repo q with a passing free-text value is NOT a block: the
    guard removes the repo evidence, it does not invent a verdict."""
    with patch.object(config, "LLM_VETO_USE_REPO_Q", True):
        should_block, result = _call(float("inf"), _eval(prob=0.90, conf=0.80))
    assert should_block is False
    assert not math.isnan(result["prob_tested"])
    assert result["prob_tested"] == 0.90


def test_non_finite_repo_q_is_logged(caplog):
    """The refusal is loud, not silent (R2)."""
    import logging
    with caplog.at_level(logging.ERROR, logger="llm_eval"):
        with patch.object(config, "LLM_VETO_USE_REPO_Q", True):
            _call(float("-inf"), _eval(prob=0.40))
    assert any("non-finite" in r.message for r in caplog.records)


# --- R3: the three measured shapes of "absent" (hb-vetorev) ---------------


def test_absent_shape_A_tradesignal_default_blocks_not_falls_back():
    """Case A, measured: TradeSignal.win_prob DEFAULTS to 0.5 (signals.py:54),
    so getattr never returns None for a TradeSignal built by signals.py. An
    evidence-free candidate is BLOCKED at 0.5 < threshold, NOT fell back to
    the free-text value. Pinned so nobody 'fixes' this into a fallback."""
    from signals import TradeSignal
    from datetime import datetime, timezone

    class _M:
        ticker = "T"; mid_yes = 50; skew = 0.0; minutes_left = 1.0

    sig = TradeSignal(direction="NO", side="no", entry_price=15, contracts=1,
                      dollar_risk=0.1, reason="r", market=_M(), strength=1,
                      confidence=0.5)
    assert sig.win_prob == 0.5
    with patch.object(config, "LLM_VETO_USE_REPO_Q", True):
        should_block, result = _call(getattr(sig, "win_prob", None),
                                     _eval(prob=0.90))
    assert should_block is True
    assert result["prob_tested"] == 0.5


def test_absent_shape_B_object_without_attribute_falls_back():
    """Case B, measured: an object with no win_prob attribute at all is the
    ONLY shape that falls back to the free-text test exactly."""
    class _NoProb:
        pass

    obj = _NoProb()
    assert getattr(obj, "win_prob", None) is None
    with patch.object(config, "LLM_VETO_USE_REPO_Q", True):
        should_block, result = _call(getattr(obj, "win_prob", None),
                                     _eval(prob=0.40))
    assert should_block is True
    assert result["prob_tested"] == 0.40
    assert result["repo_win_prob"] is None


def test_absent_shape_C_nan_is_refused_not_a_silent_pass():
    """Case C, measured: win_prob=nan is R2, not a fallback and not a pass."""
    with patch.object(config, "LLM_VETO_USE_REPO_Q", True):
        should_block, result = _call(float("nan"), _eval(prob=0.90, conf=0.80))
    assert should_block is False          # free-text passes, no invented block
    assert result["repo_win_prob"] is None
    assert result["prob_tested"] == 0.90


# --- R1: the booked value must BE the tested value -------------------------


def test_record_outcome_books_the_tested_quantity(tmp_path):
    """R1: a repo-q decision books tested_prob beside llm_prob, so the veto's
    calibration population names the quantity its own decision used."""
    path = tmp_path / "cal.jsonl"
    with patch.object(config, "LLM_CALIBRATION_FILE", str(path)):
        assert llm_eval.record_outcome("T1", 0.40, 0.80, True,
                                       tested_prob=0.90) is True
    row = path.read_text().strip().splitlines()[-1]
    import json
    d = json.loads(row)
    assert d["llm_prob"] == 0.40       # free-text value preserved
    assert d["tested_prob"] == 0.90    # the tested value booked
    assert d["outcome_won"] is True


def test_record_outcome_omits_tested_prob_when_absent(tmp_path):
    """A pre-patch caller (tested_prob=None) writes exactly the old row."""
    path = tmp_path / "cal.jsonl"
    with patch.object(config, "LLM_CALIBRATION_FILE", str(path)):
        assert llm_eval.record_outcome("T1", 0.40, 0.80, True) is True
    import json
    d = json.loads(path.read_text().strip())
    assert "tested_prob" not in d
    assert d["llm_prob"] == 0.40


def test_record_outcome_refuses_non_finite_tested_prob(tmp_path):
    """A non-finite tested_prob is refused, never booked (R2 by construction)."""
    path = tmp_path / "cal.jsonl"
    with patch.object(config, "LLM_CALIBRATION_FILE", str(path)):
        assert llm_eval.record_outcome("T1", 0.40, 0.80, True,
                                       tested_prob=float("nan")) is False
    assert not path.exists() or path.read_text().strip() == ""