"""GAP103-16 extended audit: llm_eval.py calibration ledger and consensus modifier.

Covers edges the existing suite does not pin (test_llm_consensus_modifier,
test_gap39_03, test_gap40_03, test_llm_consensus_powers, test_llm_veto_repo_q,
test_llm_privacy already cover the basics, the invalid-avg path, the single-layer
path, the non-finite tested_prob guard and row omission).

  * record_outcome: minimal-row key set and default ts, non-numeric probability
    guards, non-numeric/non-finite tested_prob, layer sanitising, unwritable
    ledger, and (xfail) the empty-ticker no-op the docstring promises;
  * calibration_report: exact Brier/bucket math, min_n boundary, bucket range
    clamping, and (xfail) corrupt rows that currently raise instead of returning
    None per its docstring;
  * calibration_beats_chance: the brier == max_brier boundary (strict <);
  * calibration_class_report: grouping / min_n omission / skipped rows, and
    (xfail) corrupt rows that raise or count an unsettled row as a loss;
  * calibration_class_ok: strict accuracy > min_accuracy, min_n, empty/unknown;
  * consensus_modifier: clamping for out-of-range avg (the invalid-avg and
    single-layer paths are already pinned by test_gap40_03).

DRY-only: no live network, keys, services or production source edits.
"""

import json
import time

import pytest

import config
import llm_eval


@pytest.fixture(autouse=True)
def _ledger_and_modifier(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "LLM_CALIBRATION_FILE",
                        str(tmp_path / "llm_calibration.jsonl"))
    monkeypatch.setattr(config, "LLM_MODIFIER_GAIN", 0.5)
    monkeypatch.setattr(config, "LLM_MODIFIER_SPREAD_MAX", 0.25)


# --- record_outcome -------------------------------------------------------

def test_record_outcome_minimal_row_has_only_base_keys(tmp_path):
    """A minimal call writes exactly the base keys; optional fields are omitted
    when None, and ts defaults to the current time as a float."""
    path = tmp_path / "llm_calibration.jsonl"
    before = time.time()
    assert llm_eval.record_outcome("T1", 0.5, 0.5, True) is True
    row = json.loads(path.read_text().strip())
    assert set(row) == {"ts", "ticker", "llm_prob", "hold_conf", "outcome_won"}
    assert row["ticker"] == "T1"
    assert row["llm_prob"] == 0.5 and row["hold_conf"] == 0.5
    assert row["outcome_won"] is True
    assert isinstance(row["ts"], float) and before <= row["ts"] <= time.time()


@pytest.mark.parametrize("field,value", [("llm_prob", "abc"), ("hold_conf", "abc")])
def test_record_outcome_refuses_non_numeric_probabilities(tmp_path, field, value):
    """A non-numeric llm_prob/hold_conf is refused, not booked (no row)."""
    path = tmp_path / "llm_calibration.jsonl"
    args = {"llm_prob": 0.5, "hold_conf": 0.5, "outcome_won": True}
    args[field] = value
    assert llm_eval.record_outcome("T1", **args) is False
    assert not path.exists()


@pytest.mark.parametrize("value", ["abc", float("inf")])
def test_record_outcome_refuses_non_numeric_tested_prob(tmp_path, value):
    """A non-numeric or non-finite tested_prob is refused, never booked."""
    path = tmp_path / "llm_calibration.jsonl"
    assert llm_eval.record_outcome("T1", 0.5, 0.5, True, ts=1,
                                   tested_prob=value) is False
    assert not path.exists()


def test_record_outcome_sanitises_layers_and_skips_non_dicts(tmp_path):
    """Non-dict layer entries are dropped, string numbers are coerced, and the
    emitted layer entries have the documented layer/model/prob/conf shape."""
    path = tmp_path / "llm_calibration.jsonl"
    assert llm_eval.record_outcome(
        "T1", 0.5, 0.5, True, ts=1,
        layers=[{"layer": "a", "prob": 0.6, "conf": 0.7}, "junk",
                {"layer": "b", "prob": "0.4", "conf": 0.6}]) is True
    row = json.loads(path.read_text().strip())
    assert row["layers"] == [
        {"layer": "a", "model": "", "prob": 0.6, "conf": 0.7},
        {"layer": "b", "model": "", "prob": 0.4, "conf": 0.6},
    ]


def test_record_outcome_returns_false_when_ledger_unwritable(tmp_path, monkeypatch):
    """An unwritable ledger path returns False instead of raising."""
    monkeypatch.setattr(config, "LLM_CALIBRATION_FILE",
                        str(tmp_path / "missing_dir" / "ledger.jsonl"))
    assert llm_eval.record_outcome("T1", 0.5, 0.5, True, ts=1) is False


# --- calibration_report ----------------------------------------------------

def test_calibration_report_exact_brier_and_buckets(tmp_path):
    """Brier is the mean squared error; buckets are int(p*10) capped at 9."""
    path = tmp_path / "llm_calibration.jsonl"
    for prob, won in [(0.5, True), (0.5, False), (0.9, True), (0.1, False)]:
        llm_eval.record_outcome("T", prob, 0.5, won, ts=1)
    rep = llm_eval.calibration_report(min_n=4)
    assert rep["n"] == 4
    assert rep["brier"] == pytest.approx(0.13)  # (.25+.25+.01+.01)/4
    assert rep["buckets"]["5"] == {"n": 2, "hit_rate": 0.5}
    assert rep["buckets"]["9"] == {"n": 1, "hit_rate": 1.0}
    assert rep["buckets"]["1"] == {"n": 1, "hit_rate": 0.0}


def test_calibration_report_min_n_boundary(tmp_path):
    """n == min_n reports; n == min_n - 1 returns None."""
    path = tmp_path / "llm_calibration.jsonl"
    llm_eval.record_outcome("T1", 0.6, 0.5, True, ts=1)
    llm_eval.record_outcome("T2", 0.4, 0.5, False, ts=2)
    assert llm_eval.calibration_report(min_n=2)["n"] == 2
    assert llm_eval.calibration_report(min_n=3) is None


def test_calibration_report_bucket_range_clamps_at_nine(tmp_path):
    """p=1.0 and p=0.999 share bucket 9 (min(9, int(p*10))); no bucket 10."""
    path = tmp_path / "llm_calibration.jsonl"
    llm_eval.record_outcome("T1", 1.0, 0.5, True, ts=1)
    llm_eval.record_outcome("T2", 0.999, 0.5, False, ts=2)
    llm_eval.record_outcome("T3", 0.0, 0.5, True, ts=3)
    rep = llm_eval.calibration_report(min_n=3)
    assert rep["buckets"]["9"]["n"] == 2
    assert rep["buckets"]["0"]["n"] == 1
    assert "10" not in rep["buckets"]


# --- calibration_beats_chance ----------------------------------------------

def test_calibration_beats_chance_brier_equal_to_max_is_not_skill(tmp_path):
    """Brier must be strictly below max_brier; equality is not skill."""
    path = tmp_path / "llm_calibration.jsonl"
    for i in range(30):
        llm_eval.record_outcome(f"T{i}", 0.5, 0.5, False, ts=i)  # brier exactly 0.25
    assert llm_eval.calibration_beats_chance(min_n=30, max_brier=0.25) is False


# --- calibration_class_report ----------------------------------------------

def _write_classes(path, rows):
    path.write_text("".join(json.dumps(r) + "\n" for r in rows))


def test_calibration_class_report_groups_omits_small_and_skips_unusable_rows(tmp_path):
    """Groups by candidate_class; classes below min_n omitted; rows with a null
    prob or no candidate_class skipped; exact accuracy/brier per class."""
    path = tmp_path / "llm_calibration.jsonl"
    _write_classes(path, [
        {"candidate_class": "a", "llm_prob": 0.9, "outcome_won": True},
        {"candidate_class": "a", "llm_prob": 0.9, "outcome_won": False},
        {"candidate_class": "b", "llm_prob": 0.9, "outcome_won": True},
        {"candidate_class": "c", "llm_prob": None, "outcome_won": True},  # null prob skipped
        {"llm_prob": 0.9, "outcome_won": True},                           # no class skipped
        {"candidate_class": "e", "llm_prob": 0.9, "outcome_won": True},
        {"candidate_class": "e", "llm_prob": 0.9, "outcome_won": False},
    ])
    assert llm_eval.calibration_class_report(min_n=2) == {
        "a": {"n": 2, "accuracy": 0.5, "brier": 0.41},
        "e": {"n": 2, "accuracy": 0.5, "brier": 0.41},
    }
    rep1 = llm_eval.calibration_class_report(min_n=1)
    assert set(rep1) == {"a", "b", "e"}
    assert rep1["b"] == {"n": 1, "accuracy": 1.0, "brier": 0.01}


def test_calibration_class_report_empty_or_missing_file_returns_empty_dict(
        tmp_path, monkeypatch):
    """No ledger rows -> empty dict (not None), per the docstring."""
    path = tmp_path / "llm_calibration.jsonl"
    path.write_text("")
    assert llm_eval.calibration_class_report(min_n=1) == {}
    monkeypatch.setattr(config, "LLM_CALIBRATION_FILE", str(tmp_path / "nope.jsonl"))
    assert llm_eval.calibration_class_report(min_n=1) == {}


# --- calibration_class_ok --------------------------------------------------

def test_calibration_class_ok_requires_strict_accuracy_above_minimum(tmp_path):
    """accuracy == min_accuracy is NOT enough (strict >); a clear margin passes."""
    path = tmp_path / "llm_calibration.jsonl"
    _write_classes(path, [
        {"candidate_class": "a", "llm_prob": 0.9, "outcome_won": True},
        {"candidate_class": "a", "llm_prob": 0.9, "outcome_won": False},
    ])
    assert llm_eval.calibration_class_ok("a", min_n=2, min_accuracy=0.5) is False
    assert llm_eval.calibration_class_ok("a", min_n=2, min_accuracy=0.4) is True


def test_calibration_class_ok_requires_min_n_rows(tmp_path):
    """A class with fewer than min_n settled rows is not usable."""
    path = tmp_path / "llm_calibration.jsonl"
    _write_classes(path, [{"candidate_class": "b", "llm_prob": 0.9,
                          "outcome_won": True}])
    assert llm_eval.calibration_class_ok("b", min_n=2) is False
    assert llm_eval.calibration_class_ok("b", min_n=1) is True


@pytest.mark.parametrize("candidate_class", ["", "zzz"])
def test_calibration_class_ok_empty_or_unknown_class_is_false(tmp_path,
                                                             candidate_class):
    path = tmp_path / "llm_calibration.jsonl"
    _write_classes(path, [{"candidate_class": "a", "llm_prob": 0.9,
                          "outcome_won": True}])
    assert llm_eval.calibration_class_ok(candidate_class, min_n=1) is False


# --- consensus_modifier ----------------------------------------------------

def test_consensus_modifier_clamps_out_of_range_avg_to_gain(tmp_path):
    """avg outside [0,1] still clamps the modifier to +/-gain (the formula)."""
    assert llm_eval.consensus_modifier(1.5, layer_probs=[])["modifier"] == 0.5
    assert llm_eval.consensus_modifier(-0.5, layer_probs=[])["modifier"] == -0.5
    out = llm_eval.consensus_modifier(1.5, layer_probs=[])
    assert out["avg_prob"] == 1.5
    assert out["low_information"] is False


# --- xfail: real contract gaps (current behavior fails) ---------------------

@pytest.mark.xfail(strict=True,
                   reason="docstring says 'a no-op on empty tickers' but "
                          "record_outcome writes a row with ticker=''")
def test_record_outcome_empty_ticker_is_noop(tmp_path):
    """Expected: no row written. Current: writes a row with an empty ticker."""
    path = tmp_path / "llm_calibration.jsonl"
    llm_eval.record_outcome("", 0.5, 0.5, True, ts=1)
    rows = [json.loads(l) for l in path.read_text().splitlines() if l.strip()] \
        if path.exists() else []
    assert rows == []


@pytest.mark.xfail(strict=True,
                   reason="record_outcome refuses non-finite tested_prob but "
                          "not llm_prob/hold_conf; a NaN/inf llm_prob is "
                          "booked and poisons calibration_report")
@pytest.mark.parametrize("value", [float("nan"), float("inf")])
def test_record_outcome_refuses_non_finite_llm_prob(tmp_path, value):
    path = tmp_path / "llm_calibration.jsonl"
    assert llm_eval.record_outcome("T1", value, 0.5, True, ts=1) is False
    assert not path.exists()


@pytest.mark.xfail(strict=True,
                   reason="calibration_report raises JSONDecodeError/KeyError/"
                          "TypeError on a corrupt row instead of returning "
                          "None per its docstring")
@pytest.mark.parametrize("payload", [
    [json.dumps({"llm_prob": 0.5, "outcome_won": True}), "not json"],
    [json.dumps({"llm_prob": 0.5, "outcome_won": True}),
     json.dumps({"llm_prob": 0.5})],
    [json.dumps({"llm_prob": 0.5, "outcome_won": True}),
     json.dumps({"llm_prob": None, "outcome_won": True})],
    [json.dumps({"llm_prob": 0.5, "outcome_won": True}),
     json.dumps({"llm_prob": float("nan"), "outcome_won": True})],
])
def test_calibration_report_tolerates_corrupt_rows(tmp_path, payload):
    """Expected: no raise, None or a valid report. Current: raises."""
    path = tmp_path / "llm_calibration.jsonl"
    path.write_text("\n".join(payload) + "\n")
    result = llm_eval.calibration_report(min_n=1)
    assert result is None or (isinstance(result, dict) and "brier" in result)


@pytest.mark.xfail(strict=True,
                   reason="calibration_class_report raises ValueError on a "
                          "non-numeric prob instead of omitting that row")
def test_calibration_class_report_omits_non_numeric_prob(tmp_path):
    path = tmp_path / "llm_calibration.jsonl"
    _write_classes(path, [{"candidate_class": "x", "llm_prob": "abc",
                           "outcome_won": True}])
    rep = llm_eval.calibration_class_report(min_n=1)
    assert "x" not in rep


@pytest.mark.xfail(strict=True,
                   reason="calibration_class_report counts a row missing "
                          "outcome_won as a loss instead of skipping it as "
                          "unsettled")
def test_calibration_class_report_does_not_count_unsettled_row_as_loss(tmp_path):
    path = tmp_path / "llm_calibration.jsonl"
    _write_classes(path, [
        {"candidate_class": "e", "llm_prob": 0.9, "outcome_won": True},
        {"candidate_class": "e", "llm_prob": 0.9},
    ])
    rep = llm_eval.calibration_class_report(min_n=1)
    assert rep["e"]["accuracy"] == 1.0  # the unsettled row must not count as a loss
