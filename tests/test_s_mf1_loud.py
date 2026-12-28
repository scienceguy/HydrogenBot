"""S-MF1 lane: the sub-lot qty=0 is LOUD, and loudness is not a relaxation.

Site under test: signals._evaluate_common's n <= 0 branch (signals.py:776-784
at HEAD 618b3ca). A budget that cannot express one 0.01 lot used to return a
PASS row with NO log line, so a bankroll under the granularity floor read
exactly like "the strategy never fired" - the same defect class SSRN 7517378
reports ("two size numbers disagreed ... live was right: buying power was the
real limit") and the venue's "orders smaller than the minimum order size are
rejected".

test_qty_floor_is_loud_not_silent:
    BEFORE the patch: FAILS (zero log records name the floor).
    AFTER  the patch: PASSES (a named QTY FLOOR line carries the numbers).
test_floor_admission_and_caps_unchanged:
    PASSES on both trees. It pins the same-inputs-same-rejection contract that
    stops a future reader from mistaking the loudness for a relaxation: the
    PASS row, its reason, the _size grid, contract_granularity_block's numbers
    and the risk cap rejection are all bit-identical to HEAD 618b3ca.

Run from the worktree root:
  PYTHONPATH=/tmp/opencode/hb_mf1 .venv/bin/python -m pytest \
      /tmp/opencode/hb_mf1_logs/test_s_mf1_loud.py -q
"""

import logging
from datetime import datetime, timezone

import pytest

import config
import signals
import sizing


BUDGET = 0.005  # below one 0.01 lot at any price >= 1c


def _book():
    from signals import MarketInfo
    return MarketInfo(
        ticker="KXBTC15M-MF1", series="KXBTC15M",
        close_time=datetime.now(timezone.utc), strike=90000.0,
        strike_type="greater", yes_bid=94, yes_ask=96,
        no_bid=4, no_ask=6, yes_liquidity=100, no_liquidity=100,
        minutes_left=0.8,
    )


@pytest.fixture
def _mode(monkeypatch):
    # same shape as tests/test_maker_signals_safety.py::_maker_mode: pin the
    # entry band and momentum gates so the row reaches the sizing branch.
    for name, value in (
        ("AGGRESSIVE_FILL", False), ("NO_ONLY", False),
        ("ALLOW_YES_BUYS", True), ("ALLOW_NO_BUYS", True),
        ("ENTRY_WINDOW_START_MIN", 6.0), ("ENTRY_WINDOW_END_MIN", 11.0),
        ("ENTRY_BAND_MIN", 75), ("ENTRY_BAND_MAX", 99),
        ("STABILITY_ENABLED", False), ("MAKER_MOMENTUM_ENABLED", False),
        ("MAKER_TAKER_FALLBACK_ENABLED", False),
        ("MAKER_MIN_SPOT_CUSHION_PCT", 0.0012),
        ("PER_TRADE_PCT", 0.0018),
        ("BOOTSTRAP_MAX_FRACTION", 0.0018),
    ):
        monkeypatch.setattr(config, name, value)


def _emit(caplog):
    with caplog.at_level(logging.WARNING, logger="signals"):
        sig = signals._evaluate_common(
            _book(), BUDGET, 10, True, 75, 99, 8.0,
            "TAKER_FAVOURITE", 45.0, win_prob=0.99)
    return sig


def test_qty_floor_is_loud_not_silent(_mode, caplog):
    sig = _emit(caplog)
    named = [r for r in caplog.records if "QTY FLOOR" in r.getMessage()]
    assert named, (
        "a budget that cannot express one 0.01 lot emitted no log line: the "
        "row is a silent PASS indistinguishable from a strategy rejection")
    msg = named[0].getMessage()
    assert "KXBTC15M-MF1" in msg, "the floor line must name the ticker"
    assert "0.0050" in msg, "the floor line must carry the budget at 4dp"
    assert "0.00 lot(s)" in msg, "the floor line must name the zero quantity"
    assert f"at {int(sig.entry_price)}c" in msg, "the floor line must carry the price"
    assert named[0].levelno == logging.WARNING


def test_floor_admission_and_caps_unchanged(_mode, caplog):
    sig = _emit(caplog)
    # the admission decision itself is untouched: same PASS row, same reason
    assert sig.direction == "PASS"
    assert sig.is_trade is False
    assert sig.contracts == 0.0
    assert sig.dollar_risk == 0.0
    assert sig.reason == f"Budget ${BUDGET:.2f} too low for {sig.entry_price}c entry"
    # the sizing grid is unchanged
    assert signals._size(95, BUDGET) == 0.0
    assert signals._size(95, 0.02) == 0.02
    assert signals._size(96, 0.04) == 0.04
    assert signals.floor_contracts(0.009) == 0.0
    assert signals.floor_contracts(0.01) == 0.01
    # the cap itself is unchanged: same numbers as tests/test_contract_granularity.py
    block = sizing.contract_granularity_block(
        12.55, 85, series="KXBTC15M", aggressive_fill=False)
    assert block["per_trade_cap_dollars"] == pytest.approx(0.0226, abs=1e-6)
    assert block["one_contract_cost_dollars"] == pytest.approx(0.85, abs=1e-6)
    assert block["cap_shortfall_dollars"] == pytest.approx(0.8274, abs=1e-6)
    assert block["multiples_of_cap"] == pytest.approx(37.5, abs=0.5)
    assert sizing.contract_granularity_block(1000.0, 85) is None