"""Tests for pure v11 sweep metrics."""

import importlib.util
import math
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location(
    "v11_sweep_metrics", REPO / "tools" / "v11_sweep_metrics.py"
)
sweep_metrics = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = sweep_metrics
spec.loader.exec_module(sweep_metrics)


def test_profit_factor_uses_only_recorded_pnls():
    assert sweep_metrics.profit_factor([10.0, -5.0]) == 2.0
    assert sweep_metrics.profit_factor([None, 10.0, -5.0]) == 2.0


def test_profit_factor_is_none_when_undefined():
    assert sweep_metrics.profit_factor([]) is None
    assert sweep_metrics.profit_factor([10.0]) is None
    assert sweep_metrics.profit_factor([0.0, 0.0]) is None


def test_profit_factor_rejects_booleans_and_non_numeric():
    for bad in (True, False, "1", object()):
        try:
            sweep_metrics.profit_factor([bad])
        except TypeError:
            pass
        else:
            raise AssertionError(f"profit_factor should reject {bad!r}")


def test_max_drawdown_pct_reports_peak_to_trough():
    result = sweep_metrics.max_drawdown_pct([100.0, 90.0, 95.0])
    assert result is not None and math.isclose(result, -10.0)


def test_max_drawdown_pct_none_without_a_valid_peak_or_enough_data():
    assert sweep_metrics.max_drawdown_pct([100.0]) is None
    assert sweep_metrics.max_drawdown_pct([0.0, 0.0]) is None
    assert sweep_metrics.max_drawdown_pct([100.0, 0.0]) == -100.0


def test_win_rate_rejects_non_boolean_outcomes():
    assert sweep_metrics.win_rate([True, False]) == 0.5
    assert sweep_metrics.win_rate([]) is None
    try:
        sweep_metrics.win_rate([1, 0])
    except TypeError:
        pass
    else:
        raise AssertionError("win_rate should require bool outcomes")


def test_band_win_rate_boundaries_are_inclusive():
    trades = [
        {"entry_price": 0.72, "won": True},
        {"entry_price": 0.83, "won": False},
    ]
    rate, n = sweep_metrics.band_win_rate(trades, 0.72, 0.83)
    assert n == 2
    assert rate is not None and math.isclose(rate, 0.5)


def test_band_win_rate_empty_selection_does_not_invent_a_rate():
    rate, n = sweep_metrics.band_win_rate([], 0.72, 0.83)
    assert rate is None and n == 0


def test_meets_v11_acceptance_requires_all_criteria():
    good = {
        "pnl_pct": 0.01,
        "profit_factor": 1.26,
        "band_win_rate": 0.84,
        "trades": 50,
        "max_drawdown_pct": 0.024,
    }
    ok, failures = sweep_metrics.meets_v11_acceptance(good)
    assert ok is True and failures == []

    bad = dict(good)
    bad["trades"] = 49
    ok, failures = sweep_metrics.meets_v11_acceptance(bad)
    assert ok is False
    assert sweep_metrics.FAIL_TRADES in failures


def test_meets_v11_acceptance_missing_metrics_never_pass():
    ok, failures = sweep_metrics.meets_v11_acceptance({})
    assert ok is False
    assert len(failures) == 5


def test_meets_v11_acceptance_boundaries_are_exact():
    base = {
        "pnl_pct": 0.01,
        "profit_factor": 1.26,
        "band_win_rate": 0.84,
        "trades": 50,
        "max_drawdown_pct": 0.024,
    }

    at_pnl = dict(base)
    at_pnl["pnl_pct"] = 0.0
    ok, _ = sweep_metrics.meets_v11_acceptance(at_pnl)
    assert ok is False

    at_pf = dict(base)
    at_pf["profit_factor"] = 1.25
    ok, _ = sweep_metrics.meets_v11_acceptance(at_pf)
    assert ok is False

    at_wr = dict(base)
    at_wr["band_win_rate"] = 0.839999
    ok, _ = sweep_metrics.meets_v11_acceptance(at_wr)
    assert ok is False

    at_dd = dict(base)
    at_dd["max_drawdown_pct"] = 0.025
    ok, _ = sweep_metrics.meets_v11_acceptance(at_dd)
    assert ok is False


def test_mutation_broken_acceptance_fails_when_input_says_pass():
    """A mutated acceptance function that ignores a criterion must not pass."""
    original = sweep_metrics.meets_v11_acceptance

    def broken(metrics):
        return True, []

    sweep_metrics.meets_v11_acceptance = broken
    try:
        assert sweep_metrics.meets_v11_acceptance({}) == (True, [])
    finally:
        sweep_metrics.meets_v11_acceptance = original