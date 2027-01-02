#!/usr/bin/env python3
"""GAP109-06 third-pass edge audit for tools/edge_search/d8_conformal_calibration.py.

EXISTING COVERAGE (not duplicated here):
  tests/test_gap10_4.py (d8 block): REGIMES count 18; _conformal_quantile bad
    alpha (0.0, 1.0) and empty -> 1.0 and single -> score; conformal_bounds
    clamp and width positive; p_low_ablation structure (keys only);
    rolling_oos_brier window<=0 raises, length mismatch raises, window > len
    returns [], window=2 values 0.25; analyze_regimes({}) -> 18 keys with
    n 0 / width None / brier None; RAW_BASELINE_BRIER == 0.2143.
  tests/test_gap11_13.py: _conformal_quantile empty/invalid-alpha/deterministic
    (0.5 at alpha 0.1, 0.3 at alpha 0.5); conformal_bounds([]) == [] and
    clamping.
  tests/test_ratelimit_gap7.py: p_low_ablation keys, bounds lo<hi order,
    rolling_oos_brier decreasing (window=10), regimes count, constants.
  tests/test_d8_full_report.py: help of the sibling d8_full_report and two
    raises (alpha=1.0, window=0) imported from the conformal module.

GAPS THIS FILE FILLS (the edges those suites never touch):
  1. _conformal_quantile finite-sample off-by-one: n=19 alpha 0.1 -> k=18
     (second max, NOT the max) while n=20 -> k=19 (max), pinning
     ceil((n+1)(1-alpha)) capped at n.
  2. _conformal_quantile alpha just inside the open interval (1e-9 and
     1-1e-9) still valid and hit the max/min respectively.
  3. _conformal_quantile non-finite alpha (nan, inf) raises ValueError
     (the suite only uses 0 and 1).
  4. _conformal_quantile infinite score is a valid finite-free input
     (q == inf) - not covered by the determinism test.
  5. conformal_bounds with empty residuals but non-empty predictions: q
     defaults to 1.0, so the interval is the full [0.001, 0.999] width.
  6. conformal_bounds with negative / huge / infinite predictions: current
     code returns INVERTED intervals (lo > hi or hi < 0.001). Pinned as an
     xfail tripwire - the expected clamped lo < hi is NOT asserted as true
     today, so the suite stays green if the gap is fixed upstream (xpass).
  7. p_low_ablation numeric use of the lower bound: with_p_low kelly_f ==
     f * lo and without_p_low == f * p, including the shared-q case.
  8. p_low_ablation length mismatch: current code silently truncates via
     zip. Pinned as an xfail tripwire (ValueError expected), non-blocking.
  9. rolling_oos_brier window == len -> exactly one window value.
  10. rolling_oos_brier rounds to six decimals (4/9 -> 0.444444).
  11. analyze_regimes result schema: every one of the 18 keys has exactly
      the four documented keys (n, conformal_width, latest_rolling_brier,
      vs_baseline) - the empty-data test does not check the key set.
  12. analyze_regimes asymmetric partial data: preds+outs without residuals
      gives width None but a real latest brier and vs_baseline; preds+
      residuals without outcomes gives a width but brier None. The empty
      case covers neither asymmetry.
  13. analyze_regimes single-sample regime (n=1): the width is computable
      from the single residual, but the rolling Brier needs the default
      window=50, so it is None and so is vs_baseline - the suite never
      exercises n < 50 through analyze_regimes.
  14. CLI entrypoint: exit 0, one valid JSON document, regimes 18,
      dry_run True, results keys == REGIMES, and byte-identical stdout
      across two runs (random.seed(42) determinism) - no existing test runs
      this module's main().
  15. REGIMES is the complete 3 markets x 3 z-bands x 2 times-of-day
      cross product with unique names (only the count is covered today).

PINNED GAPS (xfail tripwires, strict=False, non-blocking):
  * conformal_bounds does not clamp predictions to [0.001, 0.999] before
    offsetting, so negative/huge/infinite predictions yield inverted or
    unbounded intervals (test 6).
  * p_low_ablation zips three lists without length validation, so a
    mismatch silently shortens the output (test 8).
  Neither is asserted as correct behaviour; both would xpass if fixed.

Scope: production read-only (module imported / subprocess only, never
edited). Pure/mocked fixtures (tmp lists only; the CLI test uses the
module's own seeded demo), no live network/keys/services; DRY only.
ASCII only.
"""
from __future__ import annotations

import json
import re
import subprocess
import sys
from pathlib import Path

import pytest

import tools.edge_search.d8_conformal_calibration as c

REPO_ROOT = Path(__file__).resolve().parents[1]
CLI = REPO_ROOT / "tools" / "edge_search" / "d8_conformal_calibration.py"


# --- 1-4: _conformal_quantile finite-sample and alpha boundaries --------

def test_conformal_quantile_finite_sample_off_by_one_n19_vs_n20():
    """n=19 alpha 0.1 -> k=18 (second max); n=20 -> k=19 (max)."""
    scores19 = [float(i) for i in range(1, 20)]  # 1..19
    scores20 = [float(i) for i in range(1, 21)]  # 1..20
    # (19+1)*0.9 = 18.0 -> k=18 -> sorted[17] == 18 (not the max 19)
    assert c._conformal_quantile(scores19, alpha=0.1) == 18.0
    # (20+1)*0.9 = 18.9 -> ceil 19 -> sorted[18] == 19 (the max)
    assert c._conformal_quantile(scores20, alpha=0.1) == 19.0


def test_conformal_quantile_alpha_just_inside_open_interval():
    """alpha=1e-9 and 1-1e-9 are valid and pick max/min respectively."""
    scores = [float(i) / 100.0 for i in range(100)]  # 0.00 .. 0.99
    assert c._conformal_quantile(scores, alpha=1e-9) == 0.99   # k capped at n
    assert c._conformal_quantile(scores, alpha=1 - 1e-9) == 0.00  # k == 1


@pytest.mark.parametrize("bad_alpha", [float("nan"), float("inf"), float("-inf")])
def test_conformal_quantile_non_finite_alpha_raises(bad_alpha):
    """nan/inf alpha fail the (0, 1) check with ValueError (not TypeError)."""
    with pytest.raises(ValueError):
        c._conformal_quantile([0.1, 0.2, 0.3], alpha=bad_alpha)


def test_conformal_quantile_infinite_score_is_valid():
    """An infinite residual is a legitimate input: q == inf (no crash)."""
    assert c._conformal_quantile([0.1, 0.2, float("inf")], alpha=0.1) == float("inf")


# --- 5-6: conformal_bounds edges and the inverted-bound pin ---------------

def test_conformal_bounds_empty_residuals_full_width():
    """Empty residuals -> q 1.0 -> the interval is the full [0.001, 0.999]."""
    bounds = c.conformal_bounds([0.5], [], alpha=0.1)
    assert bounds == [(0.001, 0.999)]


@pytest.mark.parametrize("p", [float("inf"), -5.0, 1e9])
@pytest.mark.xfail(
    strict=False,
    reason="GAP: conformal_bounds does not clamp the prediction to "
           "[0.001, 0.999] before offsetting, so negative/huge/infinite "
           "predictions produce inverted or unbounded intervals "
           "(lo > hi or hi < 0.001). Expected clamped lo < hi; pinned "
           "tripwire, not asserted as correct today.")
def test_conformal_bounds_non_finite_or_negative_prediction_should_clamp(p):
    """Expected: a clamped interval with lo < hi inside [0.001, 0.999]."""
    lo, hi = c.conformal_bounds([p], [0.2])[0]
    assert 0.001 <= lo < hi <= 0.999


# --- 7-8: p_low_ablation numeric and the truncation pin -------------------

def test_p_low_ablation_uses_lower_bound_numeric():
    """with_p_low kelly_f == f * lo (shared q), without_p_low == f * p.

    Production computes lo as p - q in float (0.9 - 0.3 ==
    0.6000000000000001, not the literal 0.6), so the float fields are
    compared with pytest.approx; the p values and the semantic (shared q,
    lower bound used) are exact.
    """
    preds = [0.9, 0.4]
    resids = [0.1, 0.3]
    kelly = [2.0, 0.5]
    # q = sorted(resids)[ceil(3*0.9)-1] = sorted[2] = 0.3
    # bounds[0] = (0.9 - 0.3, 0.999); bounds[1] = (0.4 - 0.3, 0.7)
    result = c.p_low_ablation(preds, resids, kelly)
    q = 0.3
    assert [e["p"] for e in result["with_p_low"]] == preds
    assert [e["p_low"] for e in result["with_p_low"]] == pytest.approx(
        [0.9 - q, 0.4 - q])
    assert [e["kelly_f"] for e in result["with_p_low"]] == pytest.approx(
        [2.0 * (0.9 - q), 0.5 * (0.4 - q)])
    assert [e["p"] for e in result["without_p_low"]] == preds
    assert [e["kelly_f"] for e in result["without_p_low"]] == pytest.approx(
        [2.0 * 0.9, 0.5 * 0.4])


def test_p_low_ablation_single_pair_bounds():
    """Single element: q is that residual and lo is p - q when positive.

    lo is computed as p - q in float (0.8 - 0.2 == 0.6000000000000001), so
    the float fields are compared with pytest.approx.
    """
    result = c.p_low_ablation([0.8], [0.2], [1.0])
    assert result["with_p_low"][0]["p"] == 0.8
    assert result["with_p_low"][0]["p_low"] == pytest.approx(0.8 - 0.2)
    assert (result["with_p_low"][0]["kelly_f"]
            == pytest.approx(1.0 * (0.8 - 0.2)))
    assert result["without_p_low"][0]["p"] == 0.8
    assert result["without_p_low"][0]["kelly_f"] == pytest.approx(1.0 * 0.8)


@pytest.mark.xfail(
    strict=False,
    reason="GAP: p_low_ablation zips predictions/bounds/kelly_fractions with "
           "no length validation, so unequal lengths silently truncate the "
           "output. Expected ValueError; pinned tripwire, not asserted as "
           "correct today.")
def test_p_low_ablation_length_mismatch_should_raise():
    """Equal-length inputs only; a mismatch should raise, not truncate."""
    with pytest.raises(ValueError):
        c.p_low_ablation([0.5, 0.6], [0.1], [1.0, 1.0])


# --- 9-10: rolling_oos_brier window == len and six-decimal rounding -------

def test_rolling_oos_brier_window_equals_len_single_value():
    """window == len produces exactly one window value."""
    briers = c.rolling_oos_brier([0.5, 0.5], [1, 0], window=2)
    assert briers == [0.25]


def test_rolling_oos_brier_rounds_to_six_decimals():
    """4/9 is rounded to 0.444444 (the helper rounds every window)."""
    briers = c.rolling_oos_brier([1 / 3, 2 / 3], [1, 0], window=2)
    assert briers == [round(4 / 9, 6)]
    assert briers == [0.444444]


# --- 11-13: analyze_regimes schema, asymmetry, single sample ---------------

def test_analyze_regimes_result_schema_all_keys():
    """Every regime entry has exactly the four documented keys."""
    results = c.analyze_regimes({})
    assert len(results) == 18
    for regime, entry in results.items():
        assert set(entry) == {"n", "conformal_width",
                             "latest_rolling_brier", "vs_baseline"}, regime


def test_analyze_regimes_partial_asymmetry():
    """preds+outs without residuals -> width None but a real brier;
    preds+residuals without outcomes -> width but brier None."""
    p60 = [0.7] * 60
    o60 = [1, 0] * 30
    regime_data = {
        c.REGIMES[0]: {"predictions": p60, "outcomes": o60},  # no residuals
        c.REGIMES[1]: {"predictions": [0.5, 0.7, 0.9],
                       "residuals": [0.1, 0.2, 0.3]},           # no outcomes
    }
    results = c.analyze_regimes(regime_data)

    # REGIMES[0]: q unknown (no residuals) -> no bounds -> width None,
    # but the last rolling window (last 50 of 60) is computed.
    expected_brier = sum((p - o) ** 2
                        for p, o in zip(p60[-50:], o60[-50:])) / 50
    expected_brier = round(expected_brier, 6)
    assert results[c.REGIMES[0]]["n"] == 60
    assert results[c.REGIMES[0]]["conformal_width"] is None
    assert results[c.REGIMES[0]]["latest_rolling_brier"] == expected_brier
    assert results[c.REGIMES[0]]["vs_baseline"] == round(
        expected_brier - c.RAW_BASELINE_BRIER, 4)

    # REGIMES[1]: q = sorted(resids)[ceil(4*0.9)-1] = sorted[2] = 0.3;
    # bounds[0] = (0.2, 0.8) -> width 0.6; no outcomes -> brier None.
    assert results[c.REGIMES[1]]["n"] == 3
    assert results[c.REGIMES[1]]["conformal_width"] == 0.6
    assert results[c.REGIMES[1]]["latest_rolling_brier"] is None


def test_analyze_regimes_single_sample():
    """A one-sample regime: width from the single residual, but the rolling
    Brier needs the default window=50, so it (and vs_baseline) is None."""
    results = c.analyze_regimes({c.REGIMES[2]: {
        "predictions": [0.8], "residuals": [0.15], "outcomes": [1]}})
    entry = results[c.REGIMES[2]]
    assert entry["n"] == 1
    assert entry["conformal_width"] == 0.3      # (0.95 - 0.65) rounded 4
    assert entry["latest_rolling_brier"] is None   # window 50 > n=1
    assert entry["vs_baseline"] is None


# --- 14-15: CLI entrypoint and REGIMES cross product -----------------------

def test_cli_exit0_deterministic_full_json():
    """main() exits 0, prints one valid JSON doc, and is byte-identical
    across runs (random.seed(42)) with all 18 regimes present."""
    runs = []
    for _ in range(2):
        r = subprocess.run([sys.executable, str(CLI)],
                           capture_output=True, text=True, timeout=60)
        assert r.returncode == 0
        assert r.stderr == ""
        runs.append(r.stdout)
    assert runs[0] == runs[1]
    data = json.loads(runs[0])
    assert data["regimes"] == 18
    assert data["raw_baseline_brier"] == 0.2143
    assert data["dry_run"] is True
    assert set(data["results"]) == set(c.REGIMES)
    n0 = data["results"][c.REGIMES[0]]["n"]
    assert 20 <= n0 <= 60


def test_regimes_complete_cross_product_unique():
    """REGIMES is exactly 3 markets x 3 z-bands x 2 times, unique names."""
    expected = {f"{m}_{z}_{t}"
                for m in ("BTC", "ETH", "SOL")
                for z in ("z<1.5", "1.5<=z<2.0", "z>=2.0")
                for t in ("morning", "evening")}
    assert len(c.REGIMES) == 18
    assert set(c.REGIMES) == expected
    assert len(set(c.REGIMES)) == 18
    pattern = re.compile(r"^(BTC|ETH|SOL)_(z<1\.5|1\.5<=z<2\.0|z>=2\.0)_"
                        r"(morning|evening)$")
    assert all(pattern.match(r) for r in c.REGIMES)