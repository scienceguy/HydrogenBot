"""Deliberately different paper settings cannot change live risk decisions."""
import importlib.util
from pathlib import Path
import sys
from types import SimpleNamespace

import pandas as pd

import config
import risk
import sizing


def test_halt_and_guard_decisions_ignore_paper_relaxation(monkeypatch):
    monkeypatch.setattr(config, "DRY_RUN", True)
    monkeypatch.setattr(config, "PAPER_GUARDS_ENABLED", False)
    monkeypatch.setattr(config, "DRAWDOWN_HALT_PCT", 0.08)
    monkeypatch.setattr(config, "PAPER_DRAWDOWN_HALT_PCT", 0.90)
    paper = risk.RiskManager()
    live = risk.RiskManager()
    paper.initialize(100.0)
    live.initialize(100.0)
    paper.update_balance(91.0, 0.0, mark_to_market_exposure=0.0)
    live.update_balance(91.0, 0.0, mark_to_market_exposure=0.0)
    assert paper.state.halted and live.state.halted
    assert paper.state.halt_reason == live.state.halt_reason
    assert paper.max_trade_dollars(91.0, 0.0, paper=True) == 0.0
    assert live.max_trade_dollars(91.0, 0.0, paper=False) == 0.0
    paper_decision = paper.check(91.0, 0.0, 1.0, "KXBTC15M-PARITY", paper=True)
    live_decision = live.check(91.0, 0.0, 1.0, "KXBTC15M-PARITY", paper=False)
    assert paper_decision == live_decision
    assert paper_decision[0] is False


def test_micro_balance_floor_decision_matches_live(monkeypatch):
    monkeypatch.setattr(config, "PAPER_GUARDS_ENABLED", True)
    monkeypatch.setattr(config, "MIN_CASH_ABSOLUTE", 0.01)
    monkeypatch.setattr(config, "PAPER_MIN_CASH_ABSOLUTE", 4.0)
    manager = risk.RiskManager()
    live = manager.check(5.0, 0.0, 2.5, "KXBTC15M-MICRO", total_value=5.0, paper=False)
    paper = manager.check(5.0, 0.0, 2.5, "KXBTC15M-MICRO", total_value=5.0, paper=True)
    assert live == paper == (True, "ok")


def test_sizing_constraints_match_with_contradictory_paper_config(monkeypatch):
    monkeypatch.setattr(config, "PAPER_CASH_FLOOR_PCT", 0.99)
    monkeypatch.setattr(config, "PAPER_EXPOSURE_CEILING_PCT", 0.99)
    monkeypatch.setattr(config, "PAPER_PER_TRADE_PCT", 0.99)
    monkeypatch.setattr(config, "PAPER_MIN_CASH_ABSOLUTE", 99.0)
    assert sizing._paper_constraints() == sizing._live_constraints()


def test_dry_compound_default_uses_live_per_trade_cap(monkeypatch):
    path = Path(__file__).resolve().parent.parent / "scripts" / "dry_compound.py"
    spec = importlib.util.spec_from_file_location("dry_compound_parity", path)
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, "train_ml_hf", SimpleNamespace())
    spec.loader.exec_module(module)
    monkeypatch.setattr(config, "PER_TRADE_PCT", 0.05)
    monkeypatch.setattr(config, "PAPER_PER_TRADE_PCT", 0.99)
    monkeypatch.setattr(module.T, "load_frames", lambda days: (None, None), raising=False)
    frame = pd.DataFrame({"day": ["2026-01-01"], "ticker": ["TEST"]})
    monkeypatch.setattr(module.T, "prepare", lambda fv, res: frame, raising=False)
    seen = {}

    def fake_run(df, balance, pct, *args):
        seen["pct"] = pct
        return balance, balance, 0, 0, 1, balance

    monkeypatch.setattr(module, "run", fake_run)
    assert module.main(["--days", "1"]) == 0
    assert seen["pct"] == 0.05
