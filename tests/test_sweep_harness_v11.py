"""Focused tests for the v11 tape-sweep surface in tools/sweep_harness.py.

The directive names tools/sweep_harness.py as the sweep surface; --v11-tape
delegates to the honest driver (tools.v11_sweep) instead of duplicating its
logic. These tests use injected trade lists (monkeypatched loaders) - no
database, no network, no repo config mutation.
"""

import importlib
import json
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

sh = importlib.import_module("tools.sweep_harness")


def _trade(price=75, model=0.80, pnl=0.05, won=1, ts="2026-12-01T00:00:00Z",
           venue="kalshi"):
    return {
        "venue": venue,
        "entry_price_cents": price,
        "model_prob": model,
        "market_prob": price / 100.0,
        "realized_pnl_dollars": pnl,
        "market_won": won,
        "order_ts": ts,
    }


def _patch_loaders(monkeypatch, trades, bankroll=100.0):
    import tools.v11_loss_attribution as lat
    import tools.v11_sweep as sweep
    monkeypatch.setattr(lat, "load_trades", lambda: (trades, {"kalshi_orders_total": len(trades)}))
    monkeypatch.setattr(sweep, "load_trades", lambda: (trades, {"kalshi_orders_total": len(trades)}))
    monkeypatch.setattr(sweep, "load_day0_balance", lambda: (bankroll, {"source": "test", "recorded_at": "t"}))


def test_run_v11_tape_sweep_writes_and_reports(tmp_path, monkeypatch):
    """Guards against: the named sweep surface not producing the acceptance
    record (per-horizon grid rows plus v10 baseline) or writing nothing."""
    trades = [_trade(ts=f"2026-12-{d:02d}T00:00:00Z") for d in range(1, 11)]
    _patch_loaders(monkeypatch, trades)
    report = sh.run_v11_tape_sweep(tmp_path)
    assert report["split"]["kalshi_rows"] == 10
    assert len(report["v11_grid"]) == 18
    assert report["bankroll"]["dollars"] == 100.0
    on_disk = json.loads((tmp_path / "v11_sweep_real.json").read_text(encoding="utf-8"))
    assert on_disk["v11_grid"] == report["v11_grid"]
    assert (tmp_path / "v11_sweep_real.md").exists()


def test_run_v11_tape_sweep_separates_venue_and_records_bankroll(tmp_path, monkeypatch):
    """Guards against: pooled venues or a missing bankroll basis flowing into
    the named surface's output (the honest driver's contract)."""
    trades = [_trade(ts="2026-12-01T00:00:00Z"),
              _trade(venue="polymarket_us", pnl=0.02)]
    _patch_loaders(monkeypatch, trades, bankroll=100.0)
    report = sh.run_v11_tape_sweep(tmp_path)
    assert report["split"]["kalshi_rows"] == 1
    assert report["bankroll"]["basis"].startswith("recorded day0_balance")


def test_run_v11_tape_sweep_honest_missing_bases(tmp_path, monkeypatch):
    """Guards against: the named surface fabricating a pass - with no
    bankroll row the percent criteria must fail as missing, never as zero."""
    trades = [_trade(ts=f"2026-12-{d:02d}T00:00:00Z") for d in range(1, 11)]
    _patch_loaders(monkeypatch, trades, bankroll=None)
    report = sh.run_v11_tape_sweep(tmp_path)
    v10 = report["v10"]["oos_metrics"]
    assert v10["pnl_pct"] is None
    assert v10["accepted"] is False
