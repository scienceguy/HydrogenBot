#!/usr/bin/env python3
"""GAP107-06 DRY-only edge audit: crossvenue_edge.py (tests/test_gap107_06_gap107_crossvenue_edge_audit.py).

Coverage map BEFORE writing (no duplicates):
- test_gap103_06 (16 tests) pins get_cached_spot, get_spot_with_age,
  get_shm_spot_with_age, extract_asset_and_strike, extract_asset_and_range
  (endDate-root, max_age omitted-vs-None, stale-price tick, etc.).
- tests/test_gap47_01_gap47_crossvenue_edge_basis.py pins get_cached_vol
  (fresh 60s, expired refetch, stale 300s, too-old 700s, clamps 0.20/1.50)
  and kalshi_implied_prob_at_strike (empty, below, above, exact, interpolate,
  duplicate strikes).
- tests/test_crossvenue_edge.py pins the evaluate_* happy paths, sigma_floor
  unification, stale vol / missing vol refusal, cdf outside range.
- _log_resolution_source has ZERO direct references in any test file.

This file adds ONLY the edges those leave open (all new assertions, no duplicate):

  * _log_resolution_source (0 refs): matching source logs INFO and warns NOTHING;
    foreign source warns once per (symbol, source) pair and re-warns for a new
    pair; no source / whitespace-only source / non-dict asset -> no records;
    asset.source wins over terms.resolutionSource; empty symbol still warns.
  * get_cached_vol: the exact 60s fresh-cache TTL boundary (59.9s -> no fetch,
    60.1s -> refetch; gap47_01 only uses 120/300/700s); non-raising
    None/0/negative sigma -> None and not cached; non-finite/malformed sigma
    (nan -> skipped, inf -> clamped 1.50, string -> TypeError swallowed -> None).
  * kalshi_implied_prob_at_strike: single-point CDF (strike == point inclusive,
    just outside -> None); infinite strike -> None (huge/tiny, no extrapolation);
    NaN strike -> probs[0] with NO non-finite validation (recorded GAP).
  * evaluate_crossvenue_edge / evaluate_crossvenue_range_edge /
    evaluate_crossvenue_edge_cdf: expired window (end_dt in the past) -> None
    for all three (the seconds_left <= 0 guard; the None is the failure exit);
    string-JSON outcomePrices equals the equivalent list; single-element
    outcomePrices equals the equivalent two-element list (short = 1-long);
    range edge forwards explicit index_bias_bps/index_dispersion, and None
    falls back to config MODEL_INDEX_BIAS_BPS / MODEL_INDEX_DISPERSION_FRAC.

DRY-only, ASCII, compile-clean. Pure/mocked fixtures, tmp-free stubs, no live
network/keys/services, no production source edits.
"""

from __future__ import annotations

import logging
import math
import time
from unittest.mock import patch

import pytest

import crossvenue_edge
import model


@pytest.fixture(autouse=True)
def _clean_state(monkeypatch):
    """Isolate module caches and the once-per-pair warning set per test."""
    monkeypatch.setattr(crossvenue_edge, "_spot_cache", {})
    monkeypatch.setattr(crossvenue_edge, "_vol_cache", {})
    monkeypatch.setattr(crossvenue_edge, "_resolution_source_warned", set())
    yield


def _market(*, end_dt="2027-06-01T00:00:00Z", symbol="BTC", strike="65000",
            outcomes=("0.40", "0.60"), **terms_extra):
    """One-sided (strike) market; outcomes may be a list, tuple or JSON string."""
    terms = {"asset": {"symbol": symbol}, "strike": {"value": strike},
             "windowEnd": end_dt}
    terms.update(terms_extra)
    return {"slug": "gap107-06-market", "assetPriceTerms": terms,
            "outcomePrices": outcomes}


def _range_market(*, end_dt="2027-06-01T00:00:00Z", symbol="BTC",
                  lower="65000", upper="66000", outcomes=("0.50", "0.50")):
    return {"slug": "gap107-06-range", "assetPriceTerms": {
        "asset": {"symbol": symbol}, "rangeLower": {"value": lower},
        "rangeUpper": {"value": upper}, "windowEnd": end_dt},
        "outcomePrices": list(outcomes)}


def _seed_vol(symbol="BTC", vol=0.50):
    crossvenue_edge._vol_cache[symbol] = (time.time(), vol)


def _records(caplog, level):
    return [r for r in caplog.records if r.name == "crossvenue_edge"
            and r.levelno == level]


# ---------------------------------------------------------------------------
# _log_resolution_source: source precedence, warn-once-per-pair, absent source
# ---------------------------------------------------------------------------

def test_log_resolution_source_matching_symbol_logs_info_no_warning(caplog):
    """A source that already contains the symbol (case-insensitive) logs INFO
    and emits no WARNING."""
    caplog.set_level(logging.INFO, logger="crossvenue_edge")
    crossvenue_edge._log_resolution_source(
        "BTC", {"asset": {"symbol": "BTC", "source": "BINANCE BTCUSDT FEED"}})
    infos = _records(caplog, logging.INFO)
    warns = _records(caplog, logging.WARNING)
    assert len(infos) == 1
    assert "BINANCE BTCUSDT FEED" in infos[0].getMessage()
    assert warns == []


def test_log_resolution_source_foreign_warns_once_per_pair_then_new_pair(caplog):
    """Foreign source warns once for (symbol, source); an identical repeat is
    deduped; a different source pair warns again."""
    caplog.set_level(logging.INFO, logger="crossvenue_edge")
    terms = {"asset": {"symbol": "BTC"}, "resolutionSource": "COINBASE ETH"}
    crossvenue_edge._log_resolution_source("BTC", terms)
    crossvenue_edge._log_resolution_source("BTC", terms)
    assert len(_records(caplog, logging.WARNING)) == 1
    crossvenue_edge._log_resolution_source(
        "BTC", {"asset": {"symbol": "BTC"}, "resolutionSource": "OTHER EXCHANGE"})
    assert len(_records(caplog, logging.WARNING)) == 2


def test_log_resolution_source_no_source_no_records(caplog):
    """No source key anywhere -> no records at all (not even INFO)."""
    caplog.set_level(logging.INFO, logger="crossvenue_edge")
    crossvenue_edge._log_resolution_source("BTC", {"asset": {"symbol": "BTC"}})
    assert _records(caplog, logging.INFO) == []
    assert _records(caplog, logging.WARNING) == []


def test_log_resolution_source_non_dict_asset_falls_through_without_crash(caplog):
    """A non-dict asset container is skipped; the terms.resolutionSource is
    still found and warns (no exception)."""
    caplog.set_level(logging.INFO, logger="crossvenue_edge")
    crossvenue_edge._log_resolution_source(
        "BTC", {"asset": "BTC", "resolutionSource": "COINBASE ETH"})
    assert len(_records(caplog, logging.WARNING)) == 1


def test_log_resolution_source_whitespace_source_treated_absent(caplog):
    """A whitespace-only source is stripped to empty and treated as absent."""
    caplog.set_level(logging.INFO, logger="crossvenue_edge")
    crossvenue_edge._log_resolution_source(
        "BTC", {"asset": {"symbol": "BTC", "source": "   "}})
    assert _records(caplog, logging.INFO) == []
    assert _records(caplog, logging.WARNING) == []


def test_log_resolution_source_asset_source_wins_over_terms(caplog):
    """asset.source (matching) wins over a foreign terms.resolutionSource."""
    caplog.set_level(logging.INFO, logger="crossvenue_edge")
    crossvenue_edge._log_resolution_source("BTC", {
        "asset": {"symbol": "BTC", "source": "BINANCE BTC"},
        "resolutionSource": "FOREIGN EXCHANGE"})
    assert _records(caplog, logging.WARNING) == []


def test_log_resolution_source_empty_symbol_still_warns(caplog):
    """Empty symbol does not crash and still warns for a foreign source."""
    caplog.set_level(logging.INFO, logger="crossvenue_edge")
    crossvenue_edge._log_resolution_source(
        "", {"asset": {"symbol": ""}, "resolutionSource": "FOREIGN"})
    assert len(_records(caplog, logging.WARNING)) == 1


# ---------------------------------------------------------------------------
# get_cached_vol: exact 60s TTL boundary, non-raising and non-finite sigma
# ---------------------------------------------------------------------------

def test_get_cached_vol_fresh_boundary_just_under_60s_no_fetch():
    """At 59.9s the fresh window (< 60.0) still returns the cache without
    calling the feed. gap47_01 only exercises 120s+."""
    crossvenue_edge._vol_cache["BTC"] = (time.time() - 59.9, 0.60)
    with patch.object(crossvenue_edge.binance_feed, "composite_sigma",
                      return_value=0.001) as sigma:
        assert crossvenue_edge.get_cached_vol("BTC") == 0.60
    assert sigma.call_count == 0


def test_get_cached_vol_boundary_just_over_60s_refetches():
    """At 60.1s the fresh window expired: the feed is consulted and the result
    is cached (0.001 * sqrt(525600) ~ 0.725). Off-by-one boundary pinned."""
    crossvenue_edge._vol_cache["BTC"] = (time.time() - 60.1, 0.60)
    expected = 0.001 * math.sqrt(525600.0)
    with patch.object(crossvenue_edge.binance_feed, "composite_sigma",
                      return_value=0.001) as sigma:
        assert crossvenue_edge.get_cached_vol("BTC") == pytest.approx(expected)
    assert sigma.call_count == 1
    assert crossvenue_edge._vol_cache["BTC"][1] == pytest.approx(expected)


@pytest.mark.parametrize("bad", [None, 0.0, -0.5])
def test_get_cached_vol_non_positive_sigma_returns_none_not_cached(bad):
    """A None/zero/negative sigma is not usable: None and nothing cached."""
    with patch.object(crossvenue_edge.binance_feed, "composite_sigma",
                      return_value=bad):
        assert crossvenue_edge.get_cached_vol("BTC") is None
    assert crossvenue_edge._vol_cache == {}


def test_get_cached_vol_non_finite_and_string_sigma():
    """nan is skipped (nan > 0 is False) -> None; inf clamps to 1.50; a string
    raises TypeError inside the guard and is swallowed -> None, nothing cached."""
    with patch.object(crossvenue_edge.binance_feed, "composite_sigma",
                      return_value=float("nan")):
        assert crossvenue_edge.get_cached_vol("BTC") is None
    assert crossvenue_edge._vol_cache == {}

    with patch.object(crossvenue_edge.binance_feed, "composite_sigma",
                      return_value=float("inf")):
        assert crossvenue_edge.get_cached_vol("BTC") == pytest.approx(1.50)
    crossvenue_edge._vol_cache.clear()

    with patch.object(crossvenue_edge.binance_feed, "composite_sigma",
                      return_value="0.5"):
        assert crossvenue_edge.get_cached_vol("BTC") is None
    assert crossvenue_edge._vol_cache == {}


# ---------------------------------------------------------------------------
# kalshi_implied_prob_at_strike: single point, infinite/NaN strikes
# ---------------------------------------------------------------------------

def test_kalshi_cdf_single_point_inclusive():
    """A one-point CDF answers exactly at that strike (inclusive boundary)."""
    assert crossvenue_edge.kalshi_implied_prob_at_strike([(100.0, 0.42)], 100.0) == 0.42


@pytest.mark.parametrize("strike", [101.0, 99.0])
def test_kalshi_cdf_single_point_out_of_range(strike):
    """Just outside a one-point CDF is None - no extrapolation (off-by-one)."""
    assert crossvenue_edge.kalshi_implied_prob_at_strike([(100.0, 0.42)], strike) is None


@pytest.mark.parametrize("strike", [float("inf"), float("-inf")])
def test_kalshi_cdf_infinite_strike_none(strike):
    """Huge/tiny strikes outside the sampled range are None, never extrapolated."""
    cdf = [(45000.0, 0.95), (55000.0, 0.05)]
    assert crossvenue_edge.kalshi_implied_prob_at_strike(cdf, strike) is None


def test_kalshi_cdf_nan_strike_gap_no_validation():
    """GAP (recorded, no production change): a NaN strike is NOT rejected.
    bisect_left treats NaN as incomparable and returns 0, so the function
    returns probs[0] instead of None. A caller passing NaN silently gets a
    wrong number; a validation guard would be the fix."""
    cdf = [(45000.0, 0.95), (55000.0, 0.05)]
    assert crossvenue_edge.kalshi_implied_prob_at_strike(cdf, float("nan")) == 0.95


# ---------------------------------------------------------------------------
# evaluate_crossvenue_edge / _range_edge / _cdf: expired window, outcome price
# shapes, range index kwargs
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("kind", ["edge", "range_edge", "cdf"])
def test_expired_window_returns_none_all_three(kind):
    """end_dt in the past -> None for all three evaluators (the None is the
    failure exit; the seconds_left <= 0 guard fires before any fetch)."""
    past = "2020-01-01T00:00:00Z"
    if kind == "edge":
        assert crossvenue_edge.evaluate_crossvenue_edge(_market(end_dt=past)) is None
    elif kind == "range_edge":
        assert crossvenue_edge.evaluate_crossvenue_range_edge(
            _range_market(end_dt=past)) is None
    else:
        assert crossvenue_edge.evaluate_crossvenue_edge_cdf(
            _market(end_dt=past), [(100.0, 0.5)]) is None


def test_evaluate_string_json_outcome_prices_matches_list():
    """A JSON-string outcomePrices parses to the same decision as the list."""
    _seed_vol("BTC", 0.50)
    keys = ("symbol", "strike", "long_price", "short_price", "edge_long_cents",
            "edge_short_cents", "best_side", "best_price", "best_edge_cents")
    as_list = crossvenue_edge.evaluate_crossvenue_edge(
        _market(outcomes=["0.30", "0.70"]), spot_override=67000.0)
    as_str = crossvenue_edge.evaluate_crossvenue_edge(
        _market(outcomes='["0.30","0.70"]'), spot_override=67000.0)
    assert as_list is not None and as_str is not None
    assert {k: as_list[k] for k in keys} == {k: as_str[k] for k in keys}


def test_evaluate_single_element_outcome_prices_matches_two():
    """A single-element outcomePrices implies short = round(1 - long, 4), equal
    to the equivalent two-element list."""
    _seed_vol("BTC", 0.50)
    keys = ("symbol", "strike", "long_price", "short_price", "edge_long_cents",
            "edge_short_cents", "best_side", "best_price", "best_edge_cents")
    one = crossvenue_edge.evaluate_crossvenue_edge(
        _market(outcomes=["0.25"]), spot_override=67000.0)
    two = crossvenue_edge.evaluate_crossvenue_edge(
        _market(outcomes=["0.25", "0.75"]), spot_override=67000.0)
    assert one is not None and two is not None
    assert {k: one[k] for k in keys} == {k: two[k] for k in keys}


def test_range_edge_index_bias_dispersion_explicit_vs_config(monkeypatch):
    """Explicit index_bias_bps/index_dispersion are forwarded; None falls back
    to config MODEL_INDEX_BIAS_BPS / MODEL_INDEX_DISPERSION_FRAC."""
    market = _range_market()
    _seed_vol("BTC", 0.50)
    captured = {}

    def fake_range_prob(spot, lower, upper, minutes_left, vol, **kwargs):
        captured.update(kwargs)
        return 0.50

    monkeypatch.setattr(model, "gbm_probability_range_yes_wins", fake_range_prob)

    r1 = crossvenue_edge.evaluate_crossvenue_range_edge(
        market, spot_override=67000.0, index_bias_bps=12.5, index_dispersion=0.25)
    assert r1 is not None
    assert captured["index_bias_bps"] == 12.5
    assert captured["index_dispersion"] == 0.25

    captured.clear()
    monkeypatch.setattr(crossvenue_edge.config, "MODEL_INDEX_BIAS_BPS", 7.0)
    monkeypatch.setattr(crossvenue_edge.config, "MODEL_INDEX_DISPERSION_FRAC", 0.1)
    r2 = crossvenue_edge.evaluate_crossvenue_range_edge(
        market, spot_override=67000.0)
    assert r2 is not None
    assert captured["index_bias_bps"] == 7.0
    assert captured["index_dispersion"] == 0.1