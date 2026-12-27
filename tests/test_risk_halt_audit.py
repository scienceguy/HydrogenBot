"""Audit test for the drawdown halt self-clear bug in risk.py.

Covers the audit fix: after a drawdown halt fires, the balance must NOT
self-clear just because cash is back above start_balance with zero exposure,
and session_high (the peak) must not be reset to the current cash.
"""

from risk import RiskManager


def test_halt_stays_and_peak_kept_when_cash_recovers_with_zero_exposure():
    """initialize(1000); update_balance(1300,0,mtm=0) -> peak 1300;
    update_balance(1010,0,mtm=0) -> drawdown -22.3% halts. With zero exposure
    the halt must persist and session_high must remain 1300 (the bug cleared
    the halt and reset session_high=1010).
    """
    r = RiskManager()
    r.initialize(1000.0)
    r.update_balance(1300.0, 0.0, mark_to_market_exposure=0.0)
    assert r.state.session_high == 1300.0
    assert not r.state.halted

    r.update_balance(1010.0, 0.0, mark_to_market_exposure=0.0)
    assert r.state.halted is True, "halt must persist after drawdown breach"
    assert r.state.session_high == 1300.0, "peak must not be reset to cash"
