#!/usr/bin/env python3
"""GAP113-24 DRY-only deep edge audit: crossvenue_edge.py
(tests/test_gap113_24_crossvenue_edge_audit.py).

Coverage map BEFORE writing (no duplicates):
- test_gap107_06 (320 lines) pins _log_resolution_source (7 cases: matching,
  foreign warns once per pair, no source, non-dict asset, whitespace source,
  asset-source-wins, empty symbol still warns), get_cached_vol 60s boundary
  just under/over, non-positive/non-finite sigma, kalshi_implied_prob_at_strike
  (empty, below, above, exact, interpolate, duplicate strikes, NaN strike ->
  probs[0] with NO validation), expired window for all three evaluators,
  string JSON / single-element outcomePrices for the plain evaluator, and range
  index_bias_bps/index_dispersion explicit-vs-config.
- test_gap103_06 (361 lines) pins get_cached_spot (stale beyond max age, fresh
  survives failed refresh), get_cached_vol fallbacks, get_spot_with_age
  (shm disabled/none/unknown index/degraded, tick stale, tick falls through),
  extract_asset_and_strike (endDate fallback, priceToBeat, numeric strike,
  bad value keeps symbol) and extract_asset_and_range (zero/negative bounds,
  bad end keeps bounds, missing symbol).
- tests/test_crossvenue_edge.py pins evaluate_crossvenue_edge / _range_edge /
  _cdf happy paths, sigma_floor unification, stale vol / missing vol refusal,
  kalshi_implied_prob_at_strike interpolation, and the plain evaluator's
  edge_source absence in the happy path (not as a shape assertion).

This file adds ONLY the edges those leave open (all new assertions, no
duplicate). Every case is pure/mocked: no network, no keys, no services.

New gaps filled by this re-audit (NOT restating the first GAP113-24 pass):
  1. evaluate_crossvenue_edge: a NaN spot_override passes the
     "spot is None or spot <= 0" guard (NaN <= 0 is False) and returns a full
     result whose cushion_z is NaN instead of None - the NaN leaks into the
     decision dict rather than being treated as "no spot".
  2. evaluate_crossvenue_edge: a negative strike is truthy so it passes the
     `not strike` guard and then raises ValueError (math domain error) from
     cushion_z's math.log(spot/strike) instead of returning None - an
     exception, not a clean no-edge.
  3. evaluate_crossvenue_edge: a NaN market strike also passes the guard and
     returns a result with strike=nan / cushion_z=nan (only strike 0.0 is
     rejected, via the falsy guard).
  4. evaluate_crossvenue_edge: an exact zero-edge tie (edge_long ==
     edge_short) returns best_side "yes" with best_edge_cents 0.0 - a flat
     market is reported as a zero-edge opportunity, so callers must filter on
     best_edge > 0 themselves.
  5. evaluate_crossvenue_edge: the plain result dict has NO "edge_source" key
     while evaluate_crossvenue_range_edge ("crossvenue_gbm_range") and
     evaluate_crossvenue_edge_cdf ("kalshi_cdf") do - inconsistent shape.
  6. evaluate_crossvenue_range_edge: an exact tie at the geometric mean of the
     bounds (lower=100, upper=400, spot=200) picks the LOWER boundary because
     the comparison is `<=`; the returned "strike" is that nearer boundary.
  7. evaluate_crossvenue_range_edge: a single-element JSON-string
     outcomePrices ['0.4'] is expanded to (0.4, 0.6) by _long_short_prices -
     same implication rule as the plain evaluator, in the range path.
  8. evaluate_crossvenue_range_edge: unparseable outcomePrices returns None,
     but a DICT outcomePrices raises KeyError 0 (len(dict)==1 indexes
     outcome_raw[0], a KeyError is not caught) - inconsistent failure mode.
  9. evaluate_crossvenue_edge_cdf: a market strike outside the CDF range
     returns None (no extrapolation) and unparseable outcomePrices returns
     None - both new for the CDF evaluator (prior suites only test the GBM
     evaluator's cdf-outside-range and the function itself).
 10. evaluate_crossvenue_edge_cdf: a NON-NUMERIC probability in the CDF is
     NOT validated - a string prob raises TypeError (str - float) and a NaN
     prob produces a result with ref_prob/best_edge NaN and best_side "no",
     both leaking into the decision dict.
 11. get_cached_spot: the stale-refresh fallback is inclusive at exactly
     _SPOT_MAX_AGE_SECONDS (30.0s is served, 30.001s is dropped) - the exact
     boundary is pinned (prior suites pin "beyond" but not ==).

Every other behavior (missing vol, expired window, sigma_floor, string
outcome JSON, single-element list) is pinned by the suites above and is not
re-tested here.
"""

import math

import pytest

import crossvenue_edge as v

VOL = 0.50
SPOT = 67000.0


def _market(outcomes=("0.30", "0.70"), strike="65000"):
    return {
        "slug": "cpc-btc-gap113_24",
        "assetPriceTerms": {
            "asset": {"symbol": "btc"},
            "strike": {"value": strike},
            "windowEnd": "2027-06-01T00:00:00Z",
        },
        "outcomePrices": list(outcomes),
    }


def _range_market(lower, upper, outcomes=("0.50", "0.50")):
    return {
        "slug": "cpc-btc-gap113_24-range",
        "assetPriceTerms": {
            "asset": {"symbol": "btc"},
            "rangeLower": str(lower),
            "rangeUpper": str(upper),
            "windowEnd": "2027-06-01T00:00:00Z",
        },
        "outcomePrices": list(outcomes),
    }


def _offline(monkeypatch, spot=SPOT, vol=VOL):
    """No network: fixed spot/vol for every evaluator under test."""
    monkeypatch.setattr(v, "get_cached_spot", lambda s: spot)
    monkeypatch.setattr(v, "get_cached_vol", lambda s: vol)


# --- evaluate_crossvenue_edge: NaN spot_override and negative/NaN strike -----


def test_evaluate_crossvenue_edge_nan_spot_override_passes_guard(monkeypatch):
    """GAP: NaN spot_override is not rejected (NaN <= 0 is False), so a full
    result is returned with cushion_z NaN instead of None - the NaN leaks into
    the decision dict rather than being treated as 'no spot'."""
    _offline(monkeypatch)
    r = v.evaluate_crossvenue_edge(_market(), spot_override=float("nan"))
    assert r is not None
    assert math.isnan(r["spot"])
    assert math.isnan(r["cushion_z"])
    # The guard's intent (None or non-positive -> None) does not hold for NaN.
    assert r["cushion_z"] is not None


def test_evaluate_crossvenue_edge_negative_strike_raises_valueerror(monkeypatch):
    """GAP: a negative strike is truthy so it passes `not strike`, then
    math.log(spot/strike) in cushion_z raises ValueError (math domain error)
    instead of returning None - an exception, not a clean no-edge."""
    _offline(monkeypatch)
    with pytest.raises(ValueError):
        v.evaluate_crossvenue_edge(
            _market(strike="-1"), spot_override=SPOT)


def test_evaluate_crossvenue_edge_nan_market_strike_produces_nan_result(monkeypatch):
    """GAP: a NaN market strike is truthy so it passes the guard and returns a
    result with strike=nan / cushion_z=nan; only strike 0.0 is rejected (the
    falsy guard), NaN is not validated."""
    _offline(monkeypatch)
    r = v.evaluate_crossvenue_edge(_market(strike="nan"), spot_override=SPOT)
    assert r is not None
    assert math.isnan(r["strike"])
    assert math.isnan(r["cushion_z"])


def test_evaluate_crossvenue_edge_zero_edge_tie_returns_zero_edge(monkeypatch):
    """GAP: an exact zero-edge tie (edge_long == edge_short) returns
    best_side 'yes' (the >= picks YES) with best_edge_cents 0.0 - a flat
    market is reported as a zero-edge opportunity, so callers must filter on
    best_edge > 0 themselves rather than trust a non-None result."""
    _offline(monkeypatch)
    monkeypatch.setattr(v, "gbm_probability_yes_wins", lambda *a, **k: 0.5)
    r = v.evaluate_crossvenue_edge(_market(outcomes=("0.5", "0.5")),
                                  spot_override=SPOT)
    assert r is not None
    assert r["best_side"] == "yes"
    assert r["best_edge_cents"] == 0.0


def test_evaluate_crossvenue_edge_plain_result_has_no_edge_source_key(monkeypatch):
    """GAP (shape): the plain evaluator's result dict has no 'edge_source'
    key, while the range evaluator ('crossvenue_gbm_range') and the CDF
    evaluator ('kalshi_cdf') do - an inconsistent result shape across the
    three evaluators."""
    _offline(monkeypatch)
    r = v.evaluate_crossvenue_edge(_market(), spot_override=SPOT)
    assert r is not None
    assert "edge_source" not in r
    assert v.evaluate_crossvenue_range_edge(
        _range_market(60000.0, 70000.0), spot_override=SPOT)["edge_source"] == \
        "crossvenue_gbm_range"


# --- evaluate_crossvenue_range_edge: tie direction, outcome shapes ------------


def test_evaluate_crossvenue_range_edge_exact_tie_picks_lower_bound(monkeypatch):
    """GAP: at an exact geometric-mean tie (lower=100, upper=400, spot=200)
    the nearer-boundary choice is `<=`, so the LOWER boundary is returned as
    'strike' - the tie direction is pinned."""
    _offline(monkeypatch)
    r = v.evaluate_crossvenue_range_edge(
        _range_market(100.0, 400.0), spot_override=200.0)
    assert r is not None
    assert r["strike"] == 100.0
    assert r["range_lower"] == 100.0
    assert r["range_upper"] == 400.0


def test_evaluate_crossvenue_range_edge_single_element_string_outcomes(monkeypatch):
    """GAP: a single-element JSON-string outcomePrices ['0.4'] is expanded to
    (0.4, 0.6) by _long_short_prices in the range path - the same
    implication rule as the plain evaluator, new here for the range path."""
    _offline(monkeypatch)
    market = _range_market(60000.0, 70000.0)
    market["outcomePrices"] = '["0.4"]'  # JSON STRING, not a list containing it
    r = v.evaluate_crossvenue_range_edge(market, spot_override=SPOT)
    assert r is not None
    assert r["long_price"] == 0.4
    assert r["short_price"] == 0.6


def test_evaluate_crossvenue_range_edge_unparseable_outcomes_returns_none(monkeypatch):
    """GAP: unparseable outcomePrices return None in the range path."""
    _offline(monkeypatch)
    r = v.evaluate_crossvenue_range_edge(
        _range_market(60000.0, 70000.0, outcomes=("notjson",)),
        spot_override=SPOT)
    assert r is None


def test_evaluate_crossvenue_range_edge_dict_outcomes_raises_keyerror(monkeypatch):
    """GAP (inconsistent failure): a DICT outcomePrices raises KeyError 0 -
    _long_short_prices sees len(dict)==1 and indexes outcome_raw[0], and
    KeyError is not caught (only TypeError/ValueError are) - so the range
    path raises instead of returning None, unlike the string-JSON path."""
    _offline(monkeypatch)
    market = _range_market(60000.0, 70000.0, outcomes=("0.5", "0.5"))
    market["outcomePrices"] = {"a": 1}
    with pytest.raises(KeyError):
        v.evaluate_crossvenue_range_edge(market, spot_override=SPOT)


# --- evaluate_crossvenue_edge_cdf: range guards and unvalidated probabilities -


def test_evaluate_crossvenue_edge_cdf_strike_outside_cdf_range_returns_none(monkeypatch):
    """GAP: a market strike outside the CDF range returns None (no
    extrapolation) for the CDF evaluator - prior suites pin the GBM
    evaluator's outside-range and the function itself, not this path."""
    _offline(monkeypatch)
    r = v.evaluate_crossvenue_edge_cdf(_market(), [(100.0, 0.5), (200.0, 0.5)])
    assert r is None


def test_evaluate_crossvenue_edge_cdf_unparseable_outcomes_returns_none(monkeypatch):
    """GAP: unparseable outcomePrices return None in the CDF evaluator."""
    _offline(monkeypatch)
    market = _market()
    market["outcomePrices"] = "notjson"
    r = v.evaluate_crossvenue_edge_cdf(
        market, [(60000.0, 0.99), (70000.0, 0.1)])
    assert r is None


def test_evaluate_crossvenue_edge_cdf_string_probability_raises_typeerror(monkeypatch):
    """GAP: a NON-NUMERIC probability in the CDF is not validated - a string
    prob raises TypeError (str - float) inside the edge computation, instead
    of returning None."""
    _offline(monkeypatch)
    cdf = [(60000.0, 0.99), (70000.0, "bad")]
    with pytest.raises(TypeError):
        v.evaluate_crossvenue_edge_cdf(_market(strike="70000"), cdf)


def test_evaluate_crossvenue_edge_cdf_nan_probability_yields_nan_result(monkeypatch):
    """GAP: a NaN probability in the CDF is not validated - the CDF evaluator
    returns a result with ref_prob/best_edge NaN and best_side 'no' (NaN
    comparison is False), leaking NaN into the decision dict."""
    _offline(monkeypatch)
    cdf = [(60000.0, 0.99), (70000.0, float("nan"))]
    r = v.evaluate_crossvenue_edge_cdf(_market(strike="70000"), cdf)
    assert r is not None
    assert math.isnan(r["ref_prob"])
    assert math.isnan(r["best_edge_cents"])


# --- get_cached_spot: exact stale-refresh boundary ------------------------------


def test_get_cached_spot_exact_max_age_boundary_accepted_30_001_rejected(monkeypatch):
    """GAP: the stale-refresh fallback is inclusive at exactly
    _SPOT_MAX_AGE_SECONDS (30.0s is served from cache, 30.001s is dropped) -
    the exact boundary is pinned; prior suites pin 'beyond' but not ==."""
    monkeypatch.setattr(v.binance_feed, "spot_price",
                        lambda symbol: (_ for _ in ()).throw(RuntimeError("down")))
    monkeypatch.setitem(v._spot_cache, "BTC", (1000.0, SPOT))
    monkeypatch.setattr(v.time, "time", lambda: 1030.0)
    assert v.get_cached_spot("BTC") == SPOT  # age exactly 30.0 -> served
    monkeypatch.setattr(v.time, "time", lambda: 1030.001)
    assert v.get_cached_spot("BTC") is None  # 30.001 -> dropped

def test_evaluate_crossvenue_edge_cdf_non_monotone_cdf_not_validated(monkeypatch):
    """GAP (research-backed): Kalshi's 'greater than X' ladder is a cumulative
    distribution but monotonicity violations are a known arbitrage class, so
    the CDF is not guaranteed monotone. kalshi_implied_prob_at_strike consumes
    it with NO monotonicity validation: a non-monotone CDF yields an implied
    prob that violates the CDF ordering (P(S>75000)=0.65 > P(S>70000)=0.5)
    and the evaluator returns it as ref_prob - the ordering violation is
    silent."""
    _offline(monkeypatch)
    cdf = [(60000.0, 0.99), (70000.0, 0.5), (80000.0, 0.8)]
    r = v.evaluate_crossvenue_edge_cdf(_market(strike="75000"), cdf)
    assert r is not None
    # Interpolation between the 70000 and 80000 rungs gives 0.65, which is
    # GREATER than the implied P(S>70000)=0.5: a non-monotone CDF leak.
    assert r["ref_prob"] == pytest.approx(0.65)
    assert r["ref_prob"] > 0.5
