"""Tests for tools/projection_bound_check.py - S-13's named check.

Each case is a claim dict, so no file I/O and no sim run: the check is about what
a projection's OUTPUT must carry, not about the sim's internals.
"""

import sys
from pathlib import Path

import pytest

TOOL = Path(__file__).resolve().parents[1] / "tools" / "projection_bound_check.py"
sys.path.insert(0, str(TOOL.parent))

import projection_bound_check as pbc  # noqa: E402


@pytest.fixture(autouse=True)
def _production_bound(monkeypatch):
    """Tests below pin the production bound (0.0018); isolate from .env."""
    import config
    monkeypatch.setattr(config, "PER_TRADE_PCT", 0.0018)


def test_production_bound_is_publishable_with_nothing_extra():
    ok, reasons = pbc.fails({"per_trade_pct": 0.0018})
    assert ok, reasons


def test_relaxed_bound_without_a_ratio_is_refused():
    ok, reasons = pbc.fails({"per_trade_pct": 0.05})
    assert not ok
    assert any("MISSING bound_ratio" in r and "27.7" in r for r in reasons), reasons


def test_no_bound_at_all_is_refused():
    """An unbounded projection is as unpublishable as an asymmetry-less P&L."""
    ok, reasons = pbc.fails({"net_pnl": 3250000})
    assert not ok
    assert "MISSING per_trade_pct" in reasons[0]


def test_ratio_that_recomputes_and_is_flagged_is_publishable():
    ok, reasons = pbc.fails({"per_trade_pct": 0.05, "bound_ratio": 0.05 / 0.0018,
                             "non_production_bound": True})
    assert ok, reasons


def test_a_ratio_that_does_not_recompute_is_refused():
    """Worse than a missing ratio: it looks checked."""
    ok, reasons = pbc.fails({"per_trade_pct": 0.05, "bound_ratio": 5.0,
                             "non_production_bound": True})
    assert not ok
    assert any("WRONG bound_ratio" in r and "looks checked" in r for r in reasons), reasons


def test_a_correct_ratio_without_the_flag_is_refused():
    """The ratio recomputes but nothing says this run is NOT production - which
    is how a relaxed projection gets read as the real one."""
    ok, reasons = pbc.fails({"per_trade_pct": 0.05, "bound_ratio": 0.05 / 0.0018})
    assert not ok
    assert any("MISSING non_production_bound" in r for r in reasons), reasons


def test_the_effective_bound_is_read_from_config_not_hardcoded():
    import config
    assert pbc._effective_per_trade_pct() == float(config.PER_TRADE_PCT)


def test_cli_refuses_with_exit_3(tmp_path):
    import json
    import subprocess
    p = tmp_path / "claim.json"
    p.write_text(json.dumps({"per_trade_pct": 0.05}))
    r = subprocess.run([sys.executable, str(TOOL), "--claim", str(p)],
                       capture_output=True, text=True)
    assert r.returncode == 3, r.stdout + r.stderr
    assert "NOT publishable" in r.stdout