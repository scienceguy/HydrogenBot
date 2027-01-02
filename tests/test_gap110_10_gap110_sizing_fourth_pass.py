#!/usr/bin/env python3
"""GAP110-10 fourth-pass edge audit: sizing.py.

Existing coverage this pass builds on (all already green):
  GAP100-06 shared_exposure_cap_dollars (every reservation/snapshot branch),
  GAP101-07 _derive_asset + helpers + calculate_sizing basics,
  GAP102-08 _derive_asset edges + cap/helper basics,
  GAP104-07 cap/helper/sizing integration + polymarket-only cap,
  GAP105-06 sizing integration edges (zero entry, max-trade binding,
  max-trade-risk fail-closed, exposure-ceiling binding, bootstrap zero cash,
  asset case/whitespace, granularity zero/negative cap, shared-cap exact
  remaining, bool snapshot numbers, recent-vol clamp, vol-adjusted zero for
  unusable price, never-exceeds-unadjusted, regime cache refresh, drawdown
  rounding, zero-win-prob EV),
  GAP108-03 non-finite/bool/threshold/granularity-eps/age edges across the
  helpers and integration.

Gaps this pass FILLS (each test pins current behaviour; where the code has no
validation, the test records that as a gap rather than pretending it is safe):

  G1 negative resting_orders_value inflates cash_room (no sign validation).
  G2 negative current_exposure_by_asset[asset] inflates the correlated cap.
  G3 non-numeric or None current_exposure_by_asset raises TypeError/AttributeError
     instead of failing closed.
  G4 zero caps via config (per-trade pct, exposure ceiling, max trade dollars)
     yield size 0 and bind the cap plus contract_granularity (fail closed, loud).
  G5 nan cap_dollars in contract_granularity_block raises ValueError (uncaught)
     instead of failing closed.
  G6 fetch_venue_balances returns a zero VenueBalance (total 0, not None) when
     the venue has no positions key or no USD balance, so a missing/unusable
     venue is indistinguishable from a real $0 account.
  G7 exact MIN_EV_EDGE_PCT is admissible (no min_ev_edge binding) while a value
     just below it rejects with min_ev_edge (eps/off-by-one boundary).
  G8 calculate_sizing bootstrap boundary: portfolio exactly at the threshold uses
     the normal branch (bootstrap_active False); just below uses bootstrap.

Pure/mocked fixtures, no live network/keys/services, ASCII only, no production
edits. These are characterization tests for known gaps: if a future change makes
any of them fail closed instead of raising/inflating, that test should be
updated to the new safe behavior, not deleted.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))

import config  # noqa: E402
import fees  # noqa: E402
import sizing  # noqa: E402
from sizing import (  # noqa: E402
    SizingInputs,
    VenueBalance,
    calculate_sizing,
    contract_granularity_block,
    fetch_venue_balances,
)


def _base(**kw):
    """A normal admissible candidate: $1000 Kalshi cash, 50c entry, 60% win."""
    data = {
        "kalshi_balance": VenueBalance("kalshi", 1000.0, 0.0, 1000.0, 0.0),
        "win_prob": 0.60,
        "entry_price_cents": 50,
        "series": "KXBTC15M",
        "depth_at_price": 1000.0,
    }
    data.update(kw)
    return SizingInputs(**data)


def _taker_fee_dollars(entry_price_cents=50, series="KXBTC15M"):
    return fees.taker_fee_cents(1.0, entry_price_cents / 100.0, series=series) / 100.0


# --- G1: negative resting orders inflate cash room ---------------------------

def test_negative_resting_orders_inflate_cash_room():
    """Gap: resting_orders_value is subtracted without a sign/validity check, so
    a negative value ADDS to cash room. Pins the missing validation."""
    base = _base()
    resting = 100.0  # small enough that neither side floors at zero
    with_resting = calculate_sizing(_base(resting_orders_value=resting))
    negative = calculate_sizing(_base(resting_orders_value=-resting))

    # A negative resting order value must not raise the usable cash room by
    # 2x the magnitude; current code does exactly that. Both sides stay
    # positive so the max(0, ...) floor does not mask the difference.
    assert negative.cash_room_dollars == pytest.approx(
        with_resting.cash_room_dollars + 2.0 * resting, abs=1e-6
    )
    # And the result still sizes (Kelly binds), so the inflation is visible in
    # cash_room but not in the final cap here - documented, not hidden.
    assert negative.size_dollars >= 0.0


# --- G2: negative existing exposure inflates the correlated cap ---------------

def test_negative_existing_asset_exposure_inflates_correlated_cap():
    """Gap: current_exposure_by_asset[asset] is subtracted with no sign check,
    so a negative exposure increases the correlated cap by its magnitude."""
    zero = calculate_sizing(_base(current_exposure_by_asset={"BTC": 0.0}))
    negative = calculate_sizing(_base(current_exposure_by_asset={"BTC": -500.0}))

    # portfolio 1000, correlated 20% -> 200 with zero exposure; -500 adds 500.
    assert zero.correlated_cap_dollars == pytest.approx(200.0, abs=1e-6)
    assert negative.correlated_cap_dollars == pytest.approx(700.0, abs=1e-6)
    assert negative.correlated_cap_dollars > zero.correlated_cap_dollars


# --- G3: non-numeric / None exposure map crashes instead of failing closed ---

def test_non_numeric_asset_exposure_raises_type_error():
    """Gap: a string exposure raises TypeError at the cap subtraction; there is
    no numeric coercion or fail-closed guard on current_exposure_by_asset."""
    with pytest.raises(TypeError):
        calculate_sizing(_base(current_exposure_by_asset={"BTC": "100"}))


def test_none_current_exposure_map_raises_attribute_error():
    """Gap: current_exposure_by_asset=None raises AttributeError instead of
    failing closed (no None guard on the exposure mapping)."""
    with pytest.raises(AttributeError):
        calculate_sizing(_base(current_exposure_by_asset=None))


# --- G4: zero config caps fail closed, loudly, and bind the cap ---------------

@pytest.mark.parametrize(
    "attr,value,cap_name",
    [
        ("PER_TRADE_PCT", 0.0, "per_trade_pct"),
        ("EXPOSURE_CEILING_PCT", 0.0, "exposure_ceiling"),
        ("MAX_TRADE_DOLLARS", 0.0, "max_trade_dollars"),
    ],
)
def test_zero_config_cap_yields_zero_size_and_binds(monkeypatch, attr, value, cap_name):
    """Gap/boundary: a zeroed sizing cap must produce size 0, name the cap as
    binding, and (because 0 < one contract) the contract-granularity block -
    never a silent non-zero size or a missing reason."""
    monkeypatch.setattr(config, attr, value)

    result = calculate_sizing(_base())

    assert result.size_dollars == 0.0
    assert result.size_contracts == 0.0
    assert cap_name in result.constraints_binding
    assert "contract_granularity" in result.constraints_binding
    assert result.blocked_by_contract_granularity is True
    assert any("contract granularity" in w for w in result.warnings)


# --- G5: nan cap in the granularity helper crashes (uncaught) ------------------

def test_nan_cap_in_granularity_helper_raises_value_error():
    """Gap: cap_dollars=float('nan') reaches int(cap*100) and raises ValueError;
    a finite guard / fail-closed None is missing. Records the crash."""
    with pytest.raises(ValueError):
        contract_granularity_block(1000.0, 50, cap_dollars=float("nan"))


# --- G6: fetcher fabricates a zero venue instead of None ----------------------

def test_fetch_kalshi_missing_positions_key_yields_zero_exposure_venue(monkeypatch):
    """Gap: a Kalshi client without a 'positions' key yields a VenueBalance with
    exposure 0.0 (not None), so a malformed/unavailable venue looks like a real
    zero-exposure account."""
    class KalshiClient:
        def get_balance(self):
            return {"balance": 100000}  # $1000.00

        def get_positions(self):
            return {}  # missing the "positions" key the code expects

    kalshi_bal, poly_bal = fetch_venue_balances(KalshiClient(), None)

    assert kalshi_bal is not None
    assert kalshi_bal.cash == pytest.approx(1000.0)
    assert kalshi_bal.exposure == 0.0
    assert kalshi_bal.total == pytest.approx(1000.0)
    assert poly_bal is None


def test_fetch_polymarket_non_usd_only_yields_zero_cash_venue(monkeypatch):
    """Gap: Polymarket balances with no USD entry yield a VenueBalance with
    cash 0.0 / total 0.0 (not None), so a non-USD-only or empty balances
    response is indistinguishable from a genuine zero balance."""
    import polymarket_us_client as pmc

    monkeypatch.setattr(
        pmc, "get_account_balances",
        lambda: {"balances": [{"currency": "USDC", "currentBalance": 5.0}]},
    )
    monkeypatch.setattr(pmc, "get_portfolio_positions", lambda: {"positions": []})

    kalshi_bal, poly_bal = fetch_venue_balances(None, object())

    assert kalshi_bal is None
    assert poly_bal is not None
    assert poly_bal.cash == 0.0
    assert poly_bal.exposure == 0.0
    assert poly_bal.total == 0.0


# --- G7: exact-min EV is admissible; just below rejects -----------------------

def test_exact_min_ev_is_admissible_not_rejected(monkeypatch):
    """Off-by-one/boundary: net_ev exactly equal to MIN_EV_EDGE_PCT must NOT be
    rejected as min_ev_edge (the check is strict < with an epsilon slack)."""
    monkeypatch.setattr(config, "MIN_EV_EDGE_PCT", 0.0)
    monkeypatch.setattr(config, "MIN_ROI_PCT", 0.0)

    fee = _taker_fee_dollars()
    taker = bool(config.AGGRESSIVE_FILL)
    if not taker:
        fee = fees.maker_fee_dollars(1.0, 0.5, series="KXBTC15M")
    # win_prob that makes net_ev == 0 exactly (entry 0.50, fee included)
    win_prob = 0.50 + fee
    result = calculate_sizing(_base(win_prob=win_prob))

    assert result.edge_cents == pytest.approx(0.0, abs=1e-9)
    assert "min_ev_edge" not in result.constraints_binding
    # It proceeds: either sizes (Kelly positive) or is granularity-blocked at 0,
    # but it is never rejected for being at the edge.
    assert result.size_dollars >= 0.0
    assert result.size_dollars > 0.0 or result.blocked_by_contract_granularity


def test_just_below_min_ev_is_rejected_by_min_ev_edge(monkeypatch):
    """Companion boundary: one thousandth below the edge must reject with the
    min_ev_edge binder and size 0 (the epsilon slack must not hide a real
    sub-edge)."""
    monkeypatch.setattr(config, "MIN_EV_EDGE_PCT", 0.0)
    monkeypatch.setattr(config, "MIN_ROI_PCT", 0.0)

    fee = _taker_fee_dollars()
    if not bool(config.AGGRESSIVE_FILL):
        fee = fees.maker_fee_dollars(1.0, 0.5, series="KXBTC15M")
    win_prob = 0.50 + fee - 1e-3  # clearly below breakeven/edge

    result = calculate_sizing(_base(win_prob=win_prob))

    assert result.constraints_binding == ["min_ev_edge"]
    assert result.size_dollars == 0.0
    assert result.size_contracts == 0.0


# --- G8: calculate_sizing bootstrap threshold boundary ------------------------

def test_bootstrap_boundary_exactly_at_threshold_is_normal(monkeypatch):
    """Off-by-one: portfolio exactly == BOOTSTRAP_BALANCE_THRESHOLD uses the
    normal branch (bootstrap_active False); just below uses bootstrap (True)."""
    monkeypatch.setattr(config, "BOOTSTRAP_BALANCE_THRESHOLD", 1000.0)

    at = calculate_sizing(
        _base(kalshi_balance=VenueBalance("kalshi", 1000.0, 0.0, 1000.0, 0.0))
    )
    below = calculate_sizing(
        _base(kalshi_balance=VenueBalance("kalshi", 999.999, 0.0, 999.999, 0.0))
    )

    assert at.bootstrap_active is False
    assert below.bootstrap_active is True
    assert at.size_dollars > 0.0
    assert below.size_dollars > 0.0