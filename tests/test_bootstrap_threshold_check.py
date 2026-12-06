"""CALIBRATION ITEM 1's named verification signal must fail when broken.

Item 1 (goal objective, operator-directed 2026-12-05) demands: a check that
warns whenever the portfolio value crosses the bootstrap threshold in EITHER
direction, plus a test that a bankroll ABOVE the threshold does not size in
bootstrap mode and one BELOW it does. The threshold had been hardcoded at 10.00
while the measured bankrolls were $10.34/$12.55/$12.96, so the mode had never
fired once - the silent-disengagement case this pins.
"""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
SCRIPT = REPO / "scripts" / "bootstrap_threshold_check.py"

sys.path.insert(0, str(REPO))
import config  # noqa: E402
import sizing  # noqa: E402


def _run(*extra):
    return subprocess.run(
        [sys.executable, str(SCRIPT)] + list(extra),
        capture_output=True, text=True, timeout=180, cwd=str(REPO))


def test_below_threshold_is_covered_and_bootstraps():
    import sizing as S
    inp = S.SizingInputs(
        kalshi_balance=S.VenueBalance("kalshi", 12.55, 0.0, 12.55, 0.0),
        win_prob=0.95, entry_price_cents=85, series="KXBTC15M",
        depth_at_price=200.0, aggressive_fill=False, paper=True)
    res = S.calculate_sizing(inp)
    assert res.bootstrap_active is True, (
        "a bankroll below the threshold must size in bootstrap mode")
    assert res.size_contracts > 0, "bootstrap mode must still size an entry"


def test_above_threshold_does_not_bootstrap():
    import sizing as S
    inp = S.SizingInputs(
        kalshi_balance=S.VenueBalance("kalshi", 40.0, 0.0, 40.0, 0.0),
        win_prob=0.95, entry_price_cents=85, series="KXBTC15M",
        depth_at_price=200.0, aggressive_fill=False, paper=True)
    res = S.calculate_sizing(inp)
    assert res.bootstrap_active is False, (
        "a bankroll above the threshold must use the percentage caps")


def test_threshold_covers_every_measured_bankroll():
    """The threshold must sit ABOVE each measured bankroll. A threshold at or
    below one of them means the mode silently disengages on that account."""
    measured = [10.34, 12.55, 12.96]
    assert config.BOOTSTRAP_BALANCE_THRESHOLD > max(measured), (
        "threshold $%.2f does not cover the largest measured bankroll $%.2f"
        % (config.BOOTSTRAP_BALANCE_THRESHOLD, max(measured)))


def test_cli_covered_below_threshold():
    out = _run("--balance", "12.55")
    assert out.returncode == 0, out.stderr[-300:]
    payload = json.loads(out.stdout)
    assert payload["status"] == "COVERED"
    assert payload["regime"] == "bootstrap"


def test_cli_not_covered_above_threshold_exits_nonzero():
    """The check MUST fail when the threshold stops covering the account."""
    out = _run("--balance", "40.0")
    assert out.returncode == 2, (
        "the check must fail loudly when the threshold no longer covers the "
        "account, got rc=%d" % out.returncode)
    payload = json.loads(out.stdout)
    assert payload["status"] == "NOT_COVERED"
    assert payload["regime"] == "percentage"
    assert "action" in payload and (
        "Re-pin" in payload["action"] or "re-pin" in payload["action"]
    ), payload.get("action")
EOF_MARKER = None