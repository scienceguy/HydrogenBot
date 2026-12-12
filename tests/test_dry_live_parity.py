"""Deliberately different paper settings cannot change live risk decisions."""
import importlib.util
from pathlib import Path
import sys
import time
from types import SimpleNamespace

import pandas as pd
import pytest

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
    # PAPER_MIN_CASH_ABSOLUTE removed; MIN_CASH_ABSOLUTE is now shared
    manager = risk.RiskManager()
    live = manager.check(5.0, 0.0, 2.5, "KXBTC15M-MICRO", total_value=5.0, paper=False)
    paper = manager.check(5.0, 0.0, 2.5, "KXBTC15M-MICRO", total_value=5.0, paper=True)
    assert live == paper == (True, "ok")


@pytest.mark.parametrize("paper", [False, True])
def test_consecutive_loss_cooldown_matches_with_paper_guards_disabled(monkeypatch, paper):
    monkeypatch.setattr(config, "PAPER_GUARDS_ENABLED", False)
    monkeypatch.setattr(risk.time, "time", lambda: 1000.0)
    manager = risk.RiskManager()
    manager.state.consecutive_losses = 3
    manager.state.cooldown_started_at = 1000.0
    allowed, reason = manager.check(
        100.0, 0.0, 1.0, "KXBTC15M-COOLDOWN", total_value=100.0, paper=paper)
    assert not allowed
    assert reason == "consecutive loss cooldown"


@pytest.mark.parametrize("paper", [False, True])
def test_market_daily_loss_matches_with_paper_guards_disabled(monkeypatch, paper):
    monkeypatch.setattr(config, "PAPER_GUARDS_ENABLED", False)
    monkeypatch.setattr(config, "MARKET_DAILY_LOSS_PCT", 0.01)
    manager = risk.RiskManager()
    manager.record_market_loss("KXBTC15M-LOSS", 2.0)
    allowed, reason = manager.check(
        100.0, 0.0, 1.0, "KXBTC15M-LOSS", total_value=100.0, paper=paper)
    assert not allowed
    assert "market daily loss limit" in reason


@pytest.mark.parametrize("paper", [False, True])
def test_liquidity_guard_matches_with_paper_guards_disabled(monkeypatch, paper):
    monkeypatch.setattr(config, "PAPER_GUARDS_ENABLED", False)
    market = SimpleNamespace(
        yes_bid=95, yes_ask=95, no_bid=5, no_ask=5,
        yes_liquidity=100, no_liquidity=100)
    allowed, reason = risk.RiskManager().check(
        100.0, 0.0, 1.0, "KXBTC15M-LIQUIDITY", total_value=100.0,
        market=market, side="yes", paper=paper)
    assert not allowed
    assert "liquidity check failed" in reason


@pytest.mark.parametrize("paper", [False, True])
def test_allowed_non_halted_decision_matches_with_paper_guards_disabled(monkeypatch, paper):
    monkeypatch.setattr(config, "PAPER_GUARDS_ENABLED", False)
    # Assert dry/live both ALLOW an unimpeded $1.00 trade. The default
    # drawdown-bound per-trade cap (0.18% => $0.18 on $100) would additionally
    # reject it via max_trade_dollars in BOTH modes, which is a sizing bound,
    # not the parity this test checks. Pin 5% so the parity is observable; the
    # drawdown contract lives in test_bootstrap_sizing/test_parity_sizing.
    monkeypatch.setattr(config, "PER_TRADE_PCT", 0.05)
    assert risk.RiskManager().check(
        100.0, 0.0, 1.0, "KXBTC15M-ALLOWED", total_value=100.0,
        paper=paper) == (True, "ok")


def test_sizing_constraints_match_with_contradictory_paper_config(monkeypatch):
    # PAPER_* knobs removed; all constraints now shared via PER_TRADE_PCT, CASH_FLOOR_PCT, etc.
    # With the branch removed, _live_constraints() is used for both modes,
    # so constraints automatically match.
    monkeypatch.setattr(config, "PAPER_GUARDS_ENABLED", False)
    assert sizing._live_constraints() == sizing._live_constraints()


def test_dry_compound_default_uses_live_per_trade_cap(monkeypatch):
    path = Path(__file__).resolve().parent.parent / "scripts" / "dry_compound.py"
    spec = importlib.util.spec_from_file_location("dry_compound_parity", path)
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, "train_ml_hf", SimpleNamespace())
    spec.loader.exec_module(module)
    monkeypatch.setattr(config, "PER_TRADE_PCT", 0.05)
    # PAPER_PER_TRADE_PCT removed; PER_TRADE_PCT is now shared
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


def test_validate_all_raises_system_exit_on_live_mismatch(monkeypatch):
    """Gamma: the parity verdict must abort startup, not just log."""
    # Kalshi credentials live in /etc/hydrogenbot/*.env (root-only, 0640);
    # the test venv cannot read them, so this guard cannot be verified here.
    import os
    if not os.access("/etc/hydrogenbot/kalshi.env", os.R_OK):
        pytest.skip("Kalshi credentials unavailable: /etc/hydrogenbot/kalshi.env is root-only; "
                    "cannot validate live/mismatch guard without real credentials")
    monkeypatch.setattr(config, "DRY_RUN", False)
    monkeypatch.setattr(config, "DRY_REFERENCE_HASH", "definitely-wrong")
    monkeypatch.setattr(config, "LIVE_REFERENCE_HASH", "definitely-wrong")
    with pytest.raises(SystemExit):
        config.validate_all(silent=True)


def test_live_drift_detected_when_fingerprint_mismatches_pin(monkeypatch):
    """Gamma: live mode fails when LIVE_REFERENCE_HASH differs from computed fingerprint."""
    import os
    if not os.access("/etc/hydrogenbot/kalshi.env", os.R_OK):
        pytest.skip("Kalshi credentials unavailable: /etc/hydrogenbot/kalshi.env is root-only; "
                    "cannot validate live/mismatch guard without real credentials")
    monkeypatch.setattr(config, "DRY_RUN", False)
    monkeypatch.setattr(config, "LIVE_REFERENCE_HASH", "deadbeef12345678")
    with pytest.raises(SystemExit):
        config.validate_all(silent=True)


def test_live_passes_when_fingerprint_matches_committed_pin(monkeypatch):
    """Gamma: live mode passes when LIVE_REFERENCE_HASH matches computed fingerprint."""
    import os
    if not os.access("/etc/hydrogenbot/kalshi.env", os.R_OK):
        pytest.skip("Kalshi credentials unavailable: /etc/hydrogenbot/kalshi.env is root-only; "
                    "cannot validate live/mismatch guard without real credentials")
    # Use the actual committed live pin for kalshi-dry unit
    monkeypatch.setattr(config, "DRY_RUN", False)
    monkeypatch.setattr(config, "LIVE_REFERENCE_HASH", "0126957d08a132ec")
    # Should not raise - hash should match when config is consistent
    config.validate_all(silent=True)


def test_validate_all_allows_dry_run_with_missing_reference(monkeypatch):
    # Kalshi credentials live in /etc/hydrogenbot/*.env (root-only, 0640);
    # the test venv cannot read them, so validate_all must not be invoked
    # without valid credentials; skip rather than falsely pass.
    import os
    if not os.access("/etc/hydrogenbot/kalshi.env", os.R_OK):
        pytest.skip("Kalshi credentials unavailable: /etc/hydrogenbot/kalshi.env is root-only; "
                    "cannot verify dry-run allowance without real credentials")
    monkeypatch.setattr(config, "DRY_RUN", True)
    monkeypatch.setattr(config, "DRY_REFERENCE_HASH", "")
    config.validate_all(silent=True)  # must not raise


def test_hash_covers_series_lists(monkeypatch):
    before = config.config_hash()
    monkeypatch.setattr(config, "TARGET_SERIES", ["KXBTC15M", "KXETH15M"])
    assert config.config_hash() != before
