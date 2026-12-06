"""Tests for tools/check_fill_asymmetry.py - the published-asymmetry gate.

Runs against real fixture JSON under docs, not invented numbers.
"""
import json
import os
import subprocess
import sys

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TOOL = os.path.join(REPO, "tools", "check_fill_asymmetry.py")
REAL = os.path.join(REPO, "docs", "taker_asymmetry_15102.json")


def _run(path):
    out = subprocess.run(
        [sys.executable, TOOL, "--claim", path],
        capture_output=True,
        text=True,
    )
    return out.returncode, out.stdout + out.stderr


def test_real_measured_taper_passes():
    """The DegenHedge 15,102-window measurement must pass its own gate."""
    rc, msg = _run(REAL)
    assert rc == 0, msg


def test_pnl_claim_without_asymmetry_fails():
    """An EV/P&L number with no win/loss split is refused."""
    claim = {
        "strategy": "maker-favourite",
        "ev_cents": -2.024,
        "per_contract_pnl_cents": -2.024,
        "fill_rate": 0.99,
        "evidence": "9750 backtest windows",
    }
    path = os.path.join(REPO, "docs", "_test_claim_no_asym.json")
    with open(path, "w") as fh:
        json.dump(claim, fh)
    try:
        rc, msg = _run(path)
        assert rc == 3, msg
        assert "MISSING asymmetry" in msg, msg
    finally:
        os.remove(path)


def test_bucket_claiming_significance_below_min_n_fails():
    """n<30 buckets may never be called significant."""
    claim = {
        "ev_cents": -1.5,
        "asymmetry": {
            "funnel": {"rows_in": 60, "resolvable": 50, "in_split": 40},
            "buckets": [
                {"label": "80-89", "n": 25, "wins": 21, "losses": 4, "verdict": "significant"},
                {"label": "90-99", "n": 15, "wins": 14, "losses": 1, "verdict": "significant"},
            ],
        },
    }
    path = os.path.join(REPO, "docs", "_test_claim_small_n.json")
    with open(path, "w") as fh:
        json.dump(claim, fh)
    try:
        rc, msg = _run(path)
        assert rc == 3, msg
        assert "n=25 < 30 but verdict='significant'" in msg, msg
        # also catches the funnel sum (25+15=40 vs in_split 40 ok) so assert only the guard
    finally:
        os.remove(path)


def test_bucket_wins_loss_sum_mismatch_fails():
    claim = {
        "ev_cents": -1.5,
        "asymmetry": {
            "funnel": {"rows_in": 100, "resolvable": 90, "in_split": 90},
            "buckets": [
                {"label": "70-79", "n": 40, "wins": 30, "losses": 5, "verdict": "significant"},
            ],
        },
    }
    path = os.path.join(REPO, "docs", "_test_claim_bad_sum.json")
    with open(path, "w") as fh:
        json.dump(claim, fh)
    try:
        rc, msg = _run(path)
        assert rc == 3, msg
        assert "wins+losses != n" in msg, msg
    finally:
        os.remove(path)


if __name__ == "__main__":
    for fn in (
        test_real_measured_taper_passes,
        test_pnl_claim_without_asymmetry_fails,
        test_bucket_claiming_significance_below_min_n_fails,
        test_bucket_wins_loss_sum_mismatch_fails,
    ):
        fn()
        print("ok", fn.__name__)