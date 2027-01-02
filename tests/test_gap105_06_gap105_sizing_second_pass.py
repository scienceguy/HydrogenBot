#!/usr/bin/env python3
"""GAP105-06: sizing.py SECOND-PASS edge audit.

Existing suites already pin the primary surface and are NOT duplicated here:
  * test_gap100_06_gap100_sizing.py: dataclass shapes/defaults, shared cap
    fit/exceed, reservations, stale/future/invalid snapshots, asset case/whitespace,
    invalid mode/cap/now/max_age/new inputs, zero portfolio/depth short-circuit
  * test_gap101_07_gap101_sizing.py: _derive_asset branches, _usable_venue_snapshot
    negatives/non-finite/stale/future, shared cap reservations (pending/confirmed),
    kelly/net-ev/impact math, granularity, bootstrap/per-trade caps, regime,
    volatility
  * test_gap102_08_gap102_sizing.py: granularity valid/invalid inputs, calculate_sizing
    basic/zero-portfolio/low-ev/no-clients, regime multipliers
  * test_gap48_14_gap48_v11_sizing.py covers v11_sizing.py (a different module)
  * test_contract_granularity.py / test_parity_sizing.py / test_bootstrap_sizing.py:
    the label end-to-end, parity, bootstrap basics

This file adds ONLY the edges those leave open:

  * calculate_sizing: entry_price_cents=0 (the -inf EV early return and its
    binding), win_prob=1 max-edge admissibility, MAX_TRADE_DOLLARS as the binding
    cap, MAX_TRADE_RISK_DOLLARS fail-closed (nan/inf/bool/0/negative) through the
    config, exposure_ceiling binding with high mark-to-market, bootstrap with zero
    cash but positive exposure (cap 0 but still bootstrap_active), and asset
    whitespace/case selecting the correlated bucket.
  * contract_granularity_block: cap_dollars exactly 0 ("cap is zero", multiples
    None), a negative cap (characterization: also reports "cap is zero" because
    the multiples guard is `cap > 0` - reported, not fixed by this test), a float
    entry price, and the default maker path when series/aggressive_fill are None.
  * shared_exposure_cap_dollars: new_dollars exactly equal to the remaining budget
    (the <= boundary) and one dollar above it, plus malformed reservations that
    pass attribute access but carry bad values (confirmed_at None, non-string
    asset, negative/nan dollars, unknown status) and a boolean snapshot timestamp.
  * _recent_volatility: the 0.5 upper clamp at entry 0/100.
  * volatility_adjusted_kelly_fraction: unusable entry price (0/100) -> 0.0 and
    never above the unadjusted Kelly for a grid of inputs.
  * _sizing_regime: the 30-minute cache refresh boundary (30*60-1 does not
    refresh; exactly 30*60 does).
  * drawdown_safe_cap_dollars: the documented 0.02 bootstrap guard (below returns
    the raw balance, at/above returns the heavily rounded fraction).

Pure/mocked fixtures (dataclasses/dicts/config monkeypatching); no network, keys,
or services. DRY-only, ASCII-only, no production source edits.
"""

import math
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import config  # noqa: E402
import fees  # noqa: E402
import sizing  # noqa: E402


def _kalshi(cash=1000.0, exposure=0.0, total=None):
    if total is None:
        total = cash + exposure
    return sizing.VenueBalance("kalshi", cash, exposure, total, 0.0)


def _inputs(**over):
    base = dict(
        kalshi_balance=_kalshi(),
        polymarket_balance=None,
        win_prob=0.60,
        entry_price_cents=55,
        side="yes",
        series="KXBTC15M",
        ticker="KXBTC15M-26NOV0521",
        depth_at_price=1000.0,
        current_exposure_by_asset={},
        resting_orders_value=0.0,
        paper=True,
        aggressive_fill=True,
        asset="BTC",
    )
    base.update(over)
    return sizing.SizingInputs(**base)


def _snap(ts=1000.0, cash=1000.0, exposure=0.0, btc=0.0, mode="dry"):
    return sizing.VenueExposureSnapshot("kalshi", mode, ts, cash, exposure,
                                       {"BTC": btc})


# --- calculate_sizing edge paths -------------------------------------------


def test_zero_entry_price_uses_minus_inf_ev_and_min_ev_edge_binding():
    # calculate_net_ev returns -inf for a non-positive price; the early return
    # must label that min_ev_edge (not crash, not "min_roi") and size zero.
    r = sizing.calculate_sizing(_inputs(entry_price_cents=0))
    assert r.size_dollars == 0.0
    assert r.size_contracts == 0
    assert r.constraints_binding == ["min_ev_edge"]
    assert any("Net EV" in w for w in r.warnings)


def test_max_edge_is_admissible_and_sizes_at_least_one_contract():
    # win_prob=1 at 1c is the maximum edge; the floor/sizing path must produce a
    # positive notional and a whole-number contract count, not silently zero.
    r = sizing.calculate_sizing(_inputs(win_prob=1.0, entry_price_cents=1,
                                       depth_at_price=100_000.0))
    assert r.size_dollars > 0.0
    assert r.size_contracts >= 1
    assert r.edge_cents > 0.0
    assert r.size_dollars <= r.per_trade_cap_dollars + 1e-9


def test_max_trade_dollars_is_the_binding_cap(monkeypatch):
    monkeypatch.setattr(config, "MAX_TRADE_DOLLARS", 1.0)
    r = sizing.calculate_sizing(_inputs(win_prob=0.90, entry_price_cents=50))
    assert 0.0 < r.size_dollars <= 1.0 + 1e-9
    assert "max_trade_dollars" in r.constraints_binding


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), True, 0.0, -5.0])
def test_max_trade_risk_fail_closed_when_unusable(monkeypatch, bad):
    # The documented fail-closed guard: non-finite, bool, zero or negative
    # MAX_TRADE_RISK_DOLLARS -> 0.0 -> no trade, and the result records 0.0.
    monkeypatch.setattr(config, "MAX_TRADE_RISK_DOLLARS", bad)
    r = sizing.calculate_sizing(_inputs(win_prob=0.90, entry_price_cents=50))
    assert r.max_trade_risk_dollars == 0.0
    assert r.size_dollars == 0.0
    assert "max_trade_risk_dollars" in r.constraints_binding


def test_exposure_ceiling_binding_with_high_mark_to_market():
    # portfolio 1990, ceiling 30% -> 597 room, but 990 already deployed -> 0.
    r = sizing.calculate_sizing(_inputs(kalshi_balance=_kalshi(cash=1000.0,
                                                               exposure=990.0,
                                                               total=1990.0),
                                       current_exposure_by_asset={}))
    assert r.size_dollars == 0.0
    assert "exposure_ceiling" in r.constraints_binding


def test_bootstrap_with_zero_cash_has_zero_cap_but_stays_bootstrap():
    # Portfolio 10 < threshold but all of it is exposure, no cash: the bootstrap
    # cap is 0.0, the size is 0, and the result must still name bootstrap.
    r = sizing.calculate_sizing(_inputs(kalshi_balance=_kalshi(cash=0.0,
                                                               exposure=10.0,
                                                               total=10.0),
                                       current_exposure_by_asset={}))
    assert r.bootstrap_active is True
    assert r.bootstrap_cap_dollars == 0.0
    assert r.size_dollars == 0.0
    assert "bootstrap" in r.constraints_binding
    assert any("Bootstrap sizing" in w for w in r.warnings)


def test_asset_whitespace_and_case_select_the_correlated_bucket():
    # asset is stripped/uppercased before the bucket lookup, so " btc " matches
    # the "BTC" key and the existing exposure is charged against the cap.
    r = sizing.calculate_sizing(_inputs(asset=" btc ",
                                       current_exposure_by_asset={"BTC": 150.0}))
    assert r.correlated_cap_dollars == pytest.approx(200.0 - 150.0)
    r2 = sizing.calculate_sizing(_inputs(asset="ETH",
                                        current_exposure_by_asset={"BTC": 150.0}))
    assert r2.correlated_cap_dollars == pytest.approx(200.0)


# --- contract_granularity_block extra edges ---------------------------------


def test_granularity_zero_cap_reports_zero_not_infinite():
    res = sizing.contract_granularity_block(1000.0, 50, cap_dollars=0.0,
                                           series="KXBTC15M",
                                           aggressive_fill=True)
    assert res is not None
    assert "cap is zero" in res["reason"]
    assert res["multiples_of_cap"] is None
    one = fees.buy_cash_out(1.0, 0.50, taker=True, series="KXBTC15M")
    assert res["cap_shortfall_dollars"] == pytest.approx(one, abs=1e-9)


def test_granularity_negative_cap_is_misreported_as_zero_cap():
    # Characterization: the multiples guard is `cap > 0`, so a negative cap also
    # yields multiples None and the "cap is zero" message. GAP105-06 finding;
    # not fixed by this test (the assertion pins current behavior only).
    res = sizing.contract_granularity_block(1000.0, 50, cap_dollars=-1.0,
                                           series="KXBTC15M",
                                           aggressive_fill=True)
    assert res is not None
    assert res["multiples_of_cap"] is None
    assert "cap is zero" in res["reason"]


def test_granularity_float_price_and_default_maker_path():
    # A float price is accepted and int()-ed for the label; omitting
    # series/aggressive_fill falls back to the MAKER fee path (bool(None)=False).
    res = sizing.contract_granularity_block(1000.0, 55.0, cap_dollars=0.01,
                                           series=None, aggressive_fill=None)
    assert res is not None
    assert res["entry_price_cents"] == 55
    maker = fees.buy_cash_out(1.0, 0.55, taker=False, series=None)
    assert res["one_contract_cost_dollars"] == pytest.approx(maker, abs=1e-9)


# --- shared_exposure_cap_dollars boundary / malformed reservation -------------


def test_shared_cap_accepts_exactly_the_remaining_budget():
    snaps = {"kalshi": _snap(cash=1000.0, exposure=0.0, btc=0.0)}
    # remaining = 1000 * 0.20 - 0 = 200; the <= boundary must still accept it.
    assert sizing.shared_exposure_cap_dollars(
        "BTC", 200.0, snaps, mode="dry", correlated_cap_pct=0.2,
        now=1000.0) == pytest.approx(200.0)
    # One dollar above must fail closed.
    assert sizing.shared_exposure_cap_dollars(
        "BTC", 200.0001, snaps, mode="dry", correlated_cap_pct=0.2,
        now=1000.0) == 0.0


@pytest.mark.parametrize("reservation", [
    # confirmed but with no confirmed_at -> cannot prove it postdates the snapshot
    sizing.ExposureReservation("kalshi", "dry", "BTC", 100.0, "confirmed"),
    # non-string asset
    sizing.ExposureReservation("kalshi", "dry", None, 100.0, "pending"),
    # negative dollars
    sizing.ExposureReservation("kalshi", "dry", "BTC", -100.0, "pending"),
    # non-finite dollars
    sizing.ExposureReservation("kalshi", "dry", "BTC", float("nan"), "pending"),
    # unknown status
    sizing.ExposureReservation("kalshi", "dry", "BTC", 100.0, "open"),
])
def test_shared_cap_malformed_reservation_fails_closed(reservation):
    snaps = {"kalshi": _snap(cash=1000.0, exposure=0.0, btc=0.0)}
    assert sizing.shared_exposure_cap_dollars(
        "BTC", 100.0, snaps, [reservation], mode="dry",
        correlated_cap_pct=0.2, now=1000.0) == 0.0


def test_venue_snapshot_rejects_boolean_numbers():
    # bool is a subclass of int in Python, but the snapshot validator rejects it
    # so a truthy/falsy timestamp or cash cannot silently pass as a number.
    snaps = {"kalshi": sizing.VenueExposureSnapshot(
        "kalshi", "dry", True, 1000.0, 0.0, {"BTC": 0.0})}
    assert sizing.shared_exposure_cap_dollars(
        "BTC", 100.0, snaps, mode="dry", correlated_cap_pct=0.2,
        now=1000.0) == 0.0


# --- volatility / regime edges ----------------------------------------------


def test_recent_volatility_upper_clamp_at_extremes():
    # dist_from_mid 50 -> 0.5, which is the clamp ceiling (not 0.5+something).
    assert sizing._recent_volatility(0, 0.5) == pytest.approx(0.5)
    assert sizing._recent_volatility(100, 0.5) == pytest.approx(0.5)
    assert sizing._recent_volatility(0, 0.5) > sizing._recent_volatility(90, 0.5)
    assert sizing._recent_volatility(90, 0.5) == pytest.approx(0.4)


@pytest.mark.parametrize("price", [0, 100])
def test_volatility_adjusted_kelly_zero_for_unusable_price(price):
    # The base Kelly is 0.0 for a non-positive/non-one-hundred price, so the
    # adjusted value must be 0.0 regardless of regime/volatility.
    assert sizing.volatility_adjusted_kelly_fraction(0.6, price) == 0.0
    assert sizing.volatility_adjusted_kelly_fraction(
        1.0, price, regime="volatile") == 0.0


def test_volatility_adjusted_never_exceeds_unadjusted():
    for price in (1, 25, 50, 75, 99):
        for p in (0.01, 0.5, 0.99):
            adj = sizing.volatility_adjusted_kelly_fraction(p, price)
            base = sizing.calculate_kelly_fraction(p, price)
            assert 0.0 <= adj <= base + 1e-12


def test_sizing_regime_cache_refresh_boundary(monkeypatch):
    # The documented 30-minute refresh: 30*60-1 is still cached, exactly
    # 30*60 refreshes the stored timestamp.
    monkeypatch.setattr(sizing, "_sizing_regime_cache", {})
    t0 = 1_000_000.0
    assert sizing._sizing_regime("BTC", t0) == "unknown"
    assert sizing._sizing_regime_cache["BTC"] == ("unknown", t0)
    assert sizing._sizing_regime("BTC", t0 + 30 * 60 - 1) == "unknown"
    assert sizing._sizing_regime_cache["BTC"] == ("unknown", t0)
    assert sizing._sizing_regime("BTC", t0 + 30 * 60) == "unknown"
    assert sizing._sizing_regime_cache["BTC"] == ("unknown", t0 + 30 * 60)


# --- drawdown_safe_cap_dollars 0.02 bootstrap guard --------------------------


def test_drawdown_safe_cap_bootstrap_rounding_boundary(monkeypatch):
    monkeypatch.setattr(config, "BOOTSTRAP_ENABLED", True)
    frac = config.BOOTSTRAP_MAX_FRACTION
    # Just below the documented 0.02 guard: the raw balance comes back
    # unfractionated (this is why the guard exists).
    assert sizing.drawdown_safe_cap_dollars(0.019) == pytest.approx(0.019)
    # At/above 0.02: the heavily rounded fraction is used instead (0.000036
    # rounds to 0.0000 at 4dp, i.e. the boundary is real, not cosmetic).
    assert sizing.drawdown_safe_cap_dollars(0.02) == pytest.approx(
        round(0.02 * frac, 4))


# --- calculate_net_ev zero-win_prob boundary --------------------------------


def test_net_ev_zero_win_prob_is_full_loss_minus_fee():
    # p=0.5, win_prob=0: EV = 0 - 1*0.5 - fee, a full loss minus the fee.
    expected = -0.50 - fees.taker_fee_cents(1.0, 0.50, series=None) / 100.0
    assert sizing.calculate_net_ev(0.0, 50) == pytest.approx(expected, abs=1e-12)