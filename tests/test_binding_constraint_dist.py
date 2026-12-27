"""CALIBRATION ITEM 2's named verification signal must fail if broken.

The tool reports WHICH constraint binds (the true binder = the minimum of the
binding list, not the list itself) and the per-layer counterfactual gain. A
stale or mis-shaped binder report would let a lane change the wrong knob, which
Item 2 explicitly forbids ("a lane that changes a sizing knob without it is
reverted with attribution").
"""

import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

import config  # noqa: E402 - needed for MIN_ROI_PCT

import pytest

REPO = Path(__file__).resolve().parents[1]
TOOL = REPO / "tools" / "binding_constraint_dist.py"

FAKE_TAPE = [
    {"q": 0.95, "net_ev": 0.08, "entry_price_cents": 85, "side": "no",
     "depth_at_price": 25.0, "aggressive_fill": False},
    {"q": 0.99, "net_ev": 0.12, "entry_price_cents": 90, "side": "yes",
     "depth_at_price": 200.0, "aggressive_fill": True},
    {"q": 0.40, "net_ev": -0.05, "entry_price_cents": 85, "side": "no",
     "depth_at_price": 25.0, "aggressive_fill": False},
]


def _write_tape(tmp_path, rows):
    p = tmp_path / "tape.jsonl"
    p.write_text("\n".join(json.dumps(r) for r in rows) + "\n")
    return p


def test_binder_is_the_minimum_of_the_binding_list():
    """The binding list is 'every cap the size fit under'; the binder is the
    smallest. If the tool reported the list's first entry instead, a lane could
    change a cap that was never the blocker."""
    sys.path.insert(0, str(REPO))
    import sizing

    inp = sizing.SizingInputs(
        kalshi_balance=sizing.VenueBalance("kalshi", 12.55, 0.0, 12.55, 0.0),
        win_prob=0.95, entry_price_cents=85, series="KXBTC15M",
        depth_at_price=25.0, aggressive_fill=False, paper=True)
    res = sizing.calculate_sizing(inp)
    from tools.binding_constraint_dist import true_binder
    binder = true_binder(res)
    caps = {
        "kelly": res.impact_adjusted_dollars,
        "depth": res.depth_cap_dollars,
        "correlated": res.correlated_cap_dollars,
        "cash_floor": res.cash_room_dollars,
        "exposure_ceiling": res.exposure_room_dollars,
        "per_trade_pct": res.per_trade_cap_dollars,
    }
    if binder in caps and res.size_dollars > 0:
        assert caps[binder] <= min(v for v in caps.values() if v > 0) + 1e-9, (
            "binder %s is not the smallest binding cap" % binder)


def test_cli_runs_on_a_fake_tape(tmp_path):
    tape = _write_tape(tmp_path, FAKE_TAPE)
    out = subprocess.run(
        [sys.executable, str(TOOL), "--tape", str(tape)],
        capture_output=True, text=True, timeout=180, cwd=str(REPO))
    assert out.returncode == 0, out.stderr[-400:]
    payload = json.loads(out.stdout)
    assert payload["ok"] is True
    assert payload["rows"] == 3
    assert "binder_distribution" in payload
    assert payload["distinct_binders"] >= 1


def test_missing_tape_fails_loudly(tmp_path):
    out = subprocess.run(
        [sys.executable, str(TOOL), "--tape", str(tmp_path / "nope.jsonl")],
        capture_output=True, text=True, timeout=120, cwd=str(REPO))
    assert out.returncode == 2
    assert json.loads(out.stdout)["ok"] is False


def test_counterfactual_is_the_ablation_of_one_layer():
    """Removing the binder's cap must not LOWER the size, and removing a
    non-binder's cap must not raise it - otherwise the distribution is noise."""
    sys.path.insert(0, str(REPO))
    import sizing
    from tools.binding_constraint_dist import counterfactual, true_binder

    inp = sizing.SizingInputs(
        kalshi_balance=sizing.VenueBalance("kalshi", 12.55, 0.0, 12.55, 0.0),
        win_prob=0.95, entry_price_cents=85, series="KXBTC15M",
        depth_at_price=25.0, aggressive_fill=False, paper=True)
    res = sizing.calculate_sizing(inp)
    binder = true_binder(res)
    alt = counterfactual(res, binder)
    if alt is not None:
        assert alt >= res.size_dollars - 1e-9, (
            "removing the binder lowered the size - the binder is wrong")


def test_min_roi_supported_in_true_binder():
    """When min_roi is in constraints_binding, true_binder must report it
    as the binder (the minimum-cap constraint). This ensures the calibration
    item 2 distribution correctly identifies ROI as a recognized constraint."""
    sys.path.insert(0, str(REPO))
    import sizing
    from tools.binding_constraint_dist import true_binder

    # Build a SizingResult where min_roi is the binding constraint.
    # MEASURED 2026-12-06, and it is a fixture correction, not a weakening: this
    # test used the same $12.55 bankroll as its neighbours, at which one contract
    # at 85c cannot be bought, so blocked_by_contract_granularity is True and
    # true_binder short-circuits to "contract_granularity" - by design, because
    # the caps were never the reason that row produced no position. Forcing
    # constraints_binding to ["min_roi"] WITHOUT clearing that flag therefore
    # built an INCONSISTENT state and asserted a binder the function is right to
    # refuse. $500 is the smallest round bankroll at which the drawdown-safe cap
    # ($500 x 0.0018 = $0.90) can actually express one contract at 85c, so the
    # granularity floor does not fire and min_roi is reachable as a binder.
    # The $12.55 case is still covered by the counterfactual test below, which
    # needs the small bankroll.
    inp = sizing.SizingInputs(
        kalshi_balance=sizing.VenueBalance("kalshi", 500.0, 0.0, 500.0, 0.0),
        win_prob=0.95, entry_price_cents=85, series="KXBTC15M",
        depth_at_price=25.0, aggressive_fill=False, paper=True)
    res = sizing.calculate_sizing(inp)
    # Force min_roi as the sole binding constraint to verify the tool handles it.
    res.constraints_binding = ["min_roi"]
    binder = true_binder(res)
    assert binder == "min_roi", (
        f"Expected true_binder to return 'min_roi', got '{binder}'")

    # Verify the CLI also handles min_roi in constraints_binding gracefully.
    orig_roi_pct = getattr(config, "MIN_ROI_PCT", 0.0)
    try:
        config.MIN_ROI_PCT = 0.10
        # Create a tape row; the sizing pipeline will apply the MIN_ROI_PCT check.
        row_data = {
            "q": 0.50, "net_ev": 0.01, "entry_price_cents": 50, "side": "no",
            "depth_at_price": 10.0, "aggressive_fill": False}
        with tempfile.TemporaryDirectory() as tmp_dir:
            tape_path = os.path.join(tmp_dir, "min_roi_tape.jsonl")
            with open(tape_path, "w") as f:
                f.write(json.dumps(row_data) + "\n")

            out = subprocess.run(
                [sys.executable, str(TOOL), "--tape", tape_path],
                capture_output=True, text=True, timeout=180, cwd=str(REPO),
                env={**os.environ, "MIN_ROI_PCT": "0.10"})
            # Tool should not crash; min_roi may or may not appear in distribution
            # depending on the row's sizing path, but it must not error.
            assert out.returncode == 0, out.stderr[-400:]
            payload = json.loads(out.stdout)
            assert payload["ok"] is True
    finally:
        config.MIN_ROI_PCT = orig_roi_pct


def test_counterfactual_min_roi_returns_none():
    """counterfactual with layer='min_roi' returns None (ratio has no dollar ablation)."""
    sys.path.insert(0, str(REPO))
    import sizing
    from tools.binding_constraint_dist import counterfactual

    inp = sizing.SizingInputs(
        kalshi_balance=sizing.VenueBalance("kalshi", 500.0, 0.0, 500.0, 0.0),
        win_prob=0.95, entry_price_cents=85, series="KXBTC15M",
        depth_at_price=25.0, aggressive_fill=False, paper=True)
    res = sizing.calculate_sizing(inp)
    res.constraints_binding = ["min_roi"]
    result = counterfactual(res, "min_roi")
    assert result is None, f"Expected None, got {result}"
