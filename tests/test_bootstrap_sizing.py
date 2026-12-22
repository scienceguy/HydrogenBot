"""Bootstrap sizing mode - the small-balance path (operator directive 2026-12-05).

Below BOOTSTRAP_BALANCE_THRESHOLD the normal percentage-of-portfolio caps
starve a small account: a 5% per-trade cap on a $12 bankroll is $0.60, which
floors to ZERO contracts, so every gate-passed candidate is silently dropped.
Bootstrap replaces the cash-floor / exposure-ceiling / per-trade caps with a
single fraction of available cash AND reports itself, so a bootstrap-sized
trade is identifiable in the evidence rather than looking like a normal one.
"""

import pytest

import config
import sizing
from sizing import SizingInputs, VenueBalance, calculate_sizing


def _balance(cash, exposure=0.0, venue="kalshi"):
    return VenueBalance(venue=venue, cash=cash, exposure=exposure,
                        total=cash + exposure, timestamp=0.0)


def _inputs(cash, win_prob=0.95, price=85, depth=25.0, **kw):
    """A candidate that PASSES the net-EV gate: 0.95*100 - 85c - taker fee is
    about +8.9c, above the repo's MIN_EV_EDGE_PCT floor, so sizing actually
    runs. (The default 0.80 would be rejected by the edge gate before sizing,
    which is the ordering documented in the last test.)
    """
    return SizingInputs(
        kalshi_balance=_balance(cash),
        win_prob=win_prob,
        entry_price_cents=price,
        side="yes",
        series="KXBTC15M",
        ticker="KXBTC15M-TEST",
        depth_at_price=depth,
        paper=True,
        **kw
    )


def test_below_threshold_bootstrap_sizes_a_trade():
    """The regression this mode exists for: on a ~$12 bankroll a 5% per-trade
    cap buys nothing, bootstrap must produce a non-zero size."""
    cash = 12.55
    result = calculate_sizing(_inputs(cash))
    assert result.bootstrap_active is True, "bootstrap did not engage below the threshold"
    assert result.size_contracts > 0, (
        "bootstrap still produced zero contracts: %.4f dollars, binding=%s"
        % (result.size_dollars, result.constraints_binding))
    assert "bootstrap" in result.constraints_binding


def test_bootstrap_cap_is_the_configured_fraction_of_cash():
    """The cap is BOOTSTRAP_MAX_FRACTION of available cash, rounded to cents."""
    cash = 12.55
    result = calculate_sizing(_inputs(cash))
    expected = round(cash * config.BOOTSTRAP_MAX_FRACTION, 4)
    assert result.bootstrap_cap_dollars == pytest.approx(expected)
    # the size can never exceed the cap it was given
    assert result.size_dollars <= expected + 1e-9


def test_above_threshold_bootstrap_does_not_engage():
    """Above the threshold the normal percentage caps govern; bootstrap must
    not silently resize a healthy account."""
    result = calculate_sizing(_inputs(500.0))
    assert result.bootstrap_active is False
    assert "bootstrap" not in result.constraints_binding
    assert result.bootstrap_cap_dollars == 0.0


def test_bootstrap_warning_names_the_reason():
    """The evidence must say WHY the size is what it is."""
    result = calculate_sizing(_inputs(12.55))
    joined = " ".join(result.warnings)
    assert "Bootstrap sizing" in joined
    assert "%.2f" % config.BOOTSTRAP_BALANCE_THRESHOLD in joined


def test_bootstrap_disabled_falls_back_to_percentage_caps(monkeypatch):
    """BOOTSTRAP_ENABLED=false must restore the pre-bootstrap behaviour: the
    per-trade percentage cap governs and no bootstrap metadata is recorded.

    Measured, not assumed: the 5% per-trade cap on a $12.55 bankroll is $0.6275
    and the 0.01-lot floor buys 0.72 lots of it - the cap no longer floors to
    ZERO since the fractional-lot fix landed. So the difference bootstrap makes
    is not "some trade vs no trade", it is "more contracts per trade" (see
    test_bootstrap_sizes_a_larger_position_than_the_percentage_cap).
    """
    monkeypatch.setattr(config, "BOOTSTRAP_ENABLED", False)
    result = calculate_sizing(_inputs(12.55))
    assert result.bootstrap_active is False
    assert "bootstrap" not in result.constraints_binding
    assert result.bootstrap_cap_dollars == 0.0
    assert result.size_contracts > 0
    assert "per_trade_pct" in result.constraints_binding


def test_bootstrap_and_percentage_cap_agree_on_the_measured_bound(monkeypatch):
    """After the 2026-12-05 calibration the pair is deliberate: PER_TRADE_PCT
    and BOOTSTRAP_MAX_FRACTION are BOTH the measured 0.18% drawdown bound, so
    bootstrap must NOT buy a larger position than the percentage cap - it must
    agree. Bootstrap's remaining job is to size from AVAILABLE CASH rather than
    TOTAL CASH, which differs when exposure is outstanding (the next test).
    """
    enabled = calculate_sizing(_inputs(12.55))
    assert enabled.bootstrap_active is True
    monkeypatch.setattr(config, "BOOTSTRAP_ENABLED", False)
    plain = calculate_sizing(_inputs(12.55))
    assert plain.size_contracts > 0
    assert abs(enabled.size_contracts - plain.size_contracts) < 0.02, (
        "bootstrap %.2f lots diverged from the percentage cap's %.2f lots; the "
        "measured pair must agree or the drawdown bound is broken"
        % (enabled.size_contracts, plain.size_contracts))


def test_bootstrap_overrides_the_cash_floor_that_starves_a_small_account():
    """The starvation bootstrap actually solves, measured: with exposure
    outstanding the normal cash floor (portfolio x CASH_FLOOR_PCT) can exceed
    available cash entirely, so the percentage path books ZERO. Bootstrap
    replaces that floor and books a trade at the measured bound instead."""
    inputs = _inputs(cash=6.0)
    inputs.kalshi_balance = _balance(6.0, exposure=6.55)  # $12.55 portfolio
    enabled = calculate_sizing(inputs)
    assert enabled.bootstrap_active is True
    assert enabled.size_contracts > 0, (
        "bootstrap did not override the starving cash floor: %s"
        % enabled.constraints_binding)
    import config as _cfg
    monkeypatch_free = _cfg
    monkeypatch_free.BOOTSTRAP_ENABLED = False
    try:
        plain = calculate_sizing(inputs)
    finally:
        monkeypatch_free.BOOTSTRAP_ENABLED = True
    assert plain.size_contracts == 0, (
        "expected the cash floor to starve the percentage path, got %.2f lots"
        % plain.size_contracts)
    assert "cash_floor" in plain.constraints_binding


def test_bootstrap_never_exceeds_available_cash():
    """A fraction of cash cannot exceed cash, even with a degenerate config."""
    result = calculate_sizing(_inputs(3.0))
    assert result.size_dollars <= 3.0 + 1e-9
    assert result.bootstrap_active is True


def test_zero_portfolio_is_not_a_bootstrap_size():
    """An empty account is a zero-portfolio failure, never a bootstrap trade."""
    result = calculate_sizing(_inputs(0.0))
    assert result.bootstrap_active is False
    assert result.size_contracts == 0
    assert "zero_portfolio" in result.constraints_binding


def test_config_defaults_are_the_measured_pair():
    """The defaults are the MEASURED calibration pair (2026-12-05), not the old
    arbitrary ones: the threshold above every measured bankroll, and both
    fractions at the measured drawdown bound so they cannot diverge silently.
    BOOTSTRAP_MAX_FRACTION==PER_TRADE_PCT==0.50 (Tier-1 approved 2026-12-21)
    so the dry $9.82 bankroll can buy one contract (~$0.70-0.90)."""
    assert config.BOOTSTRAP_BALANCE_THRESHOLD == 25.0
    assert config.BOOTSTRAP_MAX_FRACTION == 0.50
    assert config.PER_TRADE_PCT == 0.50
    assert config.BOOTSTRAP_ENABLED is True


def test_bootstrap_cannot_rescue_a_candidate_the_edge_gate_rejected():
    """The honest ordering, recorded so nobody mistakes sizing for the blocker:
    a candidate whose net EV is below MIN_EV_EDGE_PCT never reaches the sizing
    stage at all, so bootstrap sizing produces no trade for it. Bootstrap fixes
    the SIZING starvation, not the EDGE starvation - those are two different
    constraints and the log must still show which one bound."""
    result = calculate_sizing(_inputs(12.55, win_prob=0.80))
    assert result.bootstrap_active is False
    assert result.size_contracts == 0
    assert "min_ev_edge" in result.constraints_binding
    assert any("min edge" in w for w in result.warnings)