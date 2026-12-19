"""S-MF1: the one-contract floor is LOUD, never a silent qty=0.

At the measured $12.55 tape bankroll PER_TRADE_PCT = BOOTSTRAP_MAX_FRACTION =
0.0018, so the per-trade cap AND the bootstrap size are both $0.0226 - below
one contract at every price except the cheap band. Both paths used to floor to
qty=0 with no reason on the row, which is how a dry run reports zero trades for
a month without anyone knowing why.

These tests pin the distinction the signal exists for:
  "no admissible candidate"                       -> the reasons list, unchanged
  "admissible, but this bankroll cannot express
   a drawdown-safe position at this entry price"  -> blocked_by_contract_granularity
"""

import sys
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

import pytest

import config
import gates
import sizing

TAPE_BANKROLL = 12.55


@dataclass
class MockMarket:
    """A fresh ITM favourite whose gates pass (same shape as tests/test_gates.py)."""
    ticker: str = "KXBTC15M-26DEC061200-15"
    series: str = "KXBTC15M"
    close_time: datetime = None
    strike: float = 95000.0
    strike_type: str = "floor"
    yes_bid: int = 83
    yes_ask: int = 85
    no_bid: int = 15
    no_ask: int = 17
    yes_liquidity: int = 100
    no_liquidity: int = 100
    minutes_left: float = 5.0
    bracket_role: str = "MAIN"
    raw: dict = None

    def __post_init__(self):
        if self.close_time is None:
            self.close_time = datetime.now(timezone.utc)
        if self.raw is None:
            self.raw = {"ticker": self.ticker,
                        "event_ticker": self.ticker.split("-")[0]}


def _sizing(bankroll, entry_price_cents, win_prob=0.95):
    return sizing.calculate_sizing(sizing.SizingInputs(
        kalshi_balance=sizing.VenueBalance("kalshi", bankroll, 0.0, bankroll, 0.0),
        polymarket_balance=None,
        win_prob=win_prob,
        entry_price_cents=entry_price_cents,
        side="yes", series="KXBTC15M", ticker="KXBTC15M-26DEC061200-15",
        depth_at_price=25.0, aggressive_fill=False, paper=True))


def _evaluate(bankroll, entry_price_cents=85, tmp_path=None):
    """Run the gate row the way the trader does, off the real tape."""
    with patch.object(config, "GATES_ENABLED", True), \
         patch.object(config, "GATES_ATR_ENABLED", True), \
         patch.object(config, "GATES_ATR_SIDE_AWARE", True), \
         patch.object(config, "GATES_ATR_HURDLE_BTC", 5.0), \
         patch.object(config, "GATES_SHADOW_MODE", False), \
         patch("gates.atr_1m", return_value=100.0), \
         patch.object(config, "GATES_LOG_FILE", str(tmp_path / "gates.jsonl")):
        spot = 96000.0  # past the strike, so the ATR hurdle passes
        return gates.evaluate_entry(
            MockMarket(),
            spot_state={"spot": spot, "timestamp": time.time()},
            orderbook={"timestamp": time.time()},
            side="yes", entry_price_cents=entry_price_cents,
            bankroll_dollars=bankroll)


# -- the named check itself -----------------------------------------------

def test_check_blocks_below_one_contract_and_names_the_numbers():
    block = sizing.contract_granularity_block(
        TAPE_BANKROLL, 85, series="KXBTC15M", aggressive_fill=False)
    assert block is not None
    assert "granularity" in block["reason"]
    assert block["per_trade_cap_dollars"] == pytest.approx(0.1255, abs=1e-6)
    assert block["one_contract_cost_dollars"] == pytest.approx(0.85, abs=1e-6)
    assert block["cap_shortfall_dollars"] == pytest.approx(0.7245, abs=1e-6)
    assert block["one_contract_pct_of_bankroll"] == pytest.approx(6.77, abs=0.01)
    # one contract is 6.77x the drawdown-safe cap on this bankroll
    assert block["multiples_of_cap"] == pytest.approx(6.77, abs=0.5)


def test_check_is_silent_when_one_contract_fits_the_cap():
    # $0.0226 cap buys a 1c contract; a bankroll whose cap clears one contract
    # is expressible and must not be labelled.
    assert sizing.contract_granularity_block(
        TAPE_BANKROLL, 1, series="KXBTC15M", aggressive_fill=False) is None
    assert sizing.contract_granularity_block(
        1000.0, 85, series="KXBTC15M", aggressive_fill=False) is None


def test_check_refuses_unusable_inputs():
    for bank, price in ((0.0, 85), (-5.0, 85), (12.55, 0), (12.55, 100)):
        assert sizing.contract_granularity_block(bank, price) is None


# -- the sizing decision row (acceptance a and b) -------------------------

def test_sizing_row_carries_the_label_at_the_measured_bankroll(tmp_path):
    res = _sizing(TAPE_BANKROLL, 85)
    assert res.blocked_by_contract_granularity is True
    assert "contract_granularity" in res.constraints_binding
    assert any("granularity" in w for w in res.warnings)
    # the size is still sub-lot, not zero - the point is that it is now NAMED
    assert res.size_contracts == pytest.approx(0.14, abs=1e-9)


def test_sizing_row_sizes_normally_when_one_contract_is_affordable(tmp_path):
    res = _sizing(1000.0, 85)
    assert res.blocked_by_contract_granularity is False
    assert "contract_granularity" not in res.constraints_binding
    assert res.size_contracts >= 1.0
    # when one contract is affordable, the sizing decision uses some cap
    # (per-trade, depth, or impact - whichever binds); size > 0 expresses it
    assert res.size_dollars > 0


# -- the gate decision row (acceptance a, b, and the distinction) ---------

def test_gate_row_carries_blocked_by_contract_granularity(tmp_path):
    result = _evaluate(TAPE_BANKROLL, entry_price_cents=85, tmp_path=tmp_path)
    assert result.allowed is True  # the gates still allow; this is a label, not a block
    assert result.metrics["blocked_by_contract_granularity"] is True
    gran = result.metrics["contract_granularity"]
    assert gran["per_trade_cap_dollars"] == pytest.approx(0.1255, abs=1e-6)
    assert gran["one_contract_cost_dollars"] == pytest.approx(0.85, abs=1e-6)
    # the row is written, so the tape (not just the object) carries it
    rows = [line for line in (tmp_path / "gates.jsonl").read_text().splitlines() if line]
    assert rows, "the gate row must reach the tape"
    import json
    assert json.loads(rows[-1])["blocked_by_contract_granularity"] is True


def test_gate_row_is_silent_when_one_contract_is_affordable(tmp_path):
    result = _evaluate(1000.0, entry_price_cents=85, tmp_path=tmp_path)
    assert result.allowed is True
    assert result.metrics["blocked_by_contract_granularity"] is False
    assert "contract_granularity" not in result.metrics


def test_gate_row_without_a_bankroll_stays_silent(tmp_path):
    """No bankroll supplied (an old caller) must not invent a false label."""
    with patch.object(config, "GATES_LOG_FILE", str(tmp_path / "gates.jsonl")):
        result = gates.evaluate_entry(
            MockMarket(), side="yes", entry_price_cents=85)
    assert result.metrics["blocked_by_contract_granularity"] is False
    assert "contract_granularity" not in result.metrics


def test_a_denied_candidate_is_not_labelled_granularity(tmp_path):
    """The distinction S-MF1 exists for: EV-rejected is NOT a sizing problem."""
    with patch.object(config, "GATES_ENABLED", True), \
         patch.object(config, "GATES_ATR_ENABLED", True), \
         patch.object(config, "GATES_ATR_SIDE_AWARE", True), \
         patch.object(config, "GATES_ATR_HURDLE_BTC", 5.0), \
         patch.object(config, "GATES_SHADOW_MODE", False), \
         patch("gates.atr_1m", return_value=100.0), \
         patch.object(config, "GATES_LOG_FILE", str(tmp_path / "gates.jsonl")):
        # spot far below the strike -> tiny q at an 85c entry -> EV gate blocks
        result = gates.evaluate_entry(
            MockMarket(strike=95000.0, minutes_left=5.0),
            spot_state={"spot": 80000.0, "timestamp": time.time()},
            orderbook={"timestamp": time.time()},
            side="yes", entry_price_cents=85, bankroll_dollars=TAPE_BANKROLL)
    assert result.allowed is False
    assert result.reasons, "the reasons list names the real blocker"
    assert result.metrics["blocked_by_contract_granularity"] is False
    assert "contract_granularity" not in result.metrics


def test_sizing_zero_portfolio_and_ev_reject_stay_unlabelled():
    for entry, win_prob in ((85, 0.10), (85, 0.95)):
        res = _sizing(TAPE_BANKROLL, entry, win_prob=win_prob)
        if res.size_contracts == 0 and "min_ev_edge" in res.constraints_binding:
            assert res.blocked_by_contract_granularity is False


# -- the binder distribution over synthetic rows --------------------------

def test_binder_distribution_reports_the_label_and_funnel():
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
    import binding_constraint_dist as bcd
    # one gate-passed row at the measured bankroll, one EV-rejected row
    rows = [
        {"q": 0.95, "entry_price_cents": 85, "side": "yes", "ticker": "A"},
        {"q": 0.50, "entry_price_cents": 85, "side": "yes", "ticker": "B"},
    ]
    out = bcd.analyse(rows, "synthetic")
    assert out["binder_distribution"]["contract_granularity"] == 1
    assert out["binder_distribution"]["min_ev_edge"] == 1
    funnel = out["binding_funnel"]
    assert funnel["rows"] == 2
    assert funnel["admitted_but_blocked_by_contract_granularity"] == 1
    assert funnel["expressible_at_this_bankroll"] == 0
    assert out["counterfactual_gain_dollars"]["contract_granularity"] > 0