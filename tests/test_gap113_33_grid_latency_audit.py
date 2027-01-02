#!/usr/bin/env python3
"""GAP113-33: root grid_latency.py deep edge audit (DRY, test-only).

Pins ONLY edges the three prior suites leave open (test_gap46_09, 63_16, 107_16
target the root module; this file does not re-pin their behaviour):

  * the root pm_rungs() parser, which no prior suite exercises (they carry
    their own _pm_rungs helper, test pm_event_markets, or feed dict rows
    straight into parity_rows): groupItemTitle comma/whitespace removal,
    string-encoded outcomePrices JSON, invalid JSON skipping, missing/empty
    prices skipping, string bestBid/bestAsk casting, the ask <= bid fallback
    to prices[0], zero-quote fallback, non-numeric strike/price skips, and
    strike sorting.
  * parity_rows() strict boundaries: exactly break-even with a zero fee is
    inside_fee (not tradeable), ya == 1.0 (no_ask == 0) is one_sided, and the
    3-offset sample-variance threshold separating basis from dispersion.
  * cdf_at() ignoring the "quoted" flag (pinned observed - the gap: unquoted
    pm_rungs rows still feed the fair CDF in scan).
  * scan() passing pm_rungs output straight into parity_rows, so an unquoted
    rung sets the fair value (integration edge, same gap).

No network, no keys, no services: pm_event_markets is monkeypatched and no
clock is asserted. ASCII-only, no production edits, no live orders.
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest  # noqa: F401

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import grid_latency as gl  # noqa: E402


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------
def _p(strike, yes, quoted=True):
    return {"strike": float(strike), "yes": float(yes), "quoted": quoted}


def _k(strike, yes_bid, no_ask, ticker="T"):
    return {"strike": float(strike), "yes_bid": yes_bid, "no_ask": no_ask,
            "yes_ask_size": 7.0, "ticker": ticker}


def _const_fair(fair):
    return lambda _rungs, _x: fair


# ---------------------------------------------------------------------------
# pm_rungs parser (the open edge)
# ---------------------------------------------------------------------------
def test_pm_rungs_parses_comma_title_json_prices_and_sorts(monkeypatch):
    markets = [
        {"groupItemTitle": "120,000", "outcomePrices": "[0.2, 0.8]",
         "bestBid": None, "bestAsk": None},
        {"groupItemTitle": "  100,000  ", "outcomePrices": "[0.7, 0.3]",
         "bestBid": None, "bestAsk": None},
    ]
    monkeypatch.setattr(gl, "pm_event_markets", lambda slug: markets)
    rungs = gl.pm_rungs("SLUG")
    assert [r["strike"] for r in rungs] == [100000.0, 120000.0]
    assert rungs[0] == {"strike": 100000.0, "yes": 0.7, "quoted": False}
    assert rungs[1] == {"strike": 120000.0, "yes": 0.2, "quoted": False}


def test_pm_rungs_skips_invalid_outcome_prices_json(monkeypatch):
    markets = [
        {"groupItemTitle": "100", "outcomePrices": "[0.5, 0.5",
         "bestBid": "0.1", "bestAsk": "0.2"},
        {"groupItemTitle": "110", "outcomePrices": "[0.4, 0.6]",
         "bestBid": None, "bestAsk": None},
    ]
    monkeypatch.setattr(gl, "pm_event_markets", lambda slug: markets)
    rungs = gl.pm_rungs("SLUG")
    assert [r["strike"] for r in rungs] == [110.0]
    assert rungs[0] == {"strike": 110.0, "yes": 0.4, "quoted": False}


def test_pm_rungs_casts_string_prices_and_bids(monkeypatch):
    markets = [{"groupItemTitle": "100", "outcomePrices": "[0.5, 0.5]",
                "bestBid": "0.40", "bestAsk": "0.60"}]
    monkeypatch.setattr(gl, "pm_event_markets", lambda slug: markets)
    assert gl.pm_rungs("SLUG") == [
        {"strike": 100.0, "yes": 0.5, "quoted": True}]


def test_pm_rungs_crossed_book_falls_back_to_first_price_but_stays_quoted(monkeypatch):
    markets = [{"groupItemTitle": "100", "outcomePrices": "[0.45, 0.55]",
                "bestBid": "0.60", "bestAsk": "0.40"}]
    monkeypatch.setattr(gl, "pm_event_markets", lambda slug: markets)
    # ask <= bid: mid falls back to prices[0], but quoted stays True because
    # both legs are non-zero
    assert gl.pm_rungs("SLUG") == [
        {"strike": 100.0, "yes": 0.45, "quoted": True}]


def test_pm_rungs_zero_quotes_fall_back_to_first_price_and_unquote(monkeypatch):
    markets = [{"groupItemTitle": "100", "outcomePrices": "[0.5, 0.5]",
                "bestBid": "0", "bestAsk": "0"}]
    monkeypatch.setattr(gl, "pm_event_markets", lambda slug: markets)
    assert gl.pm_rungs("SLUG") == [
        {"strike": 100.0, "yes": 0.5, "quoted": False}]


def test_pm_rungs_skips_malformed_or_missing_outcome_prices(monkeypatch):
    markets = [
        {"groupItemTitle": "100", "outcomePrices": "['x', 'y']",
         "bestBid": None, "bestAsk": None},
        {"groupItemTitle": "110", "bestBid": None, "bestAsk": None},
        {"groupItemTitle": "120", "outcomePrices": "",
         "bestBid": None, "bestAsk": None},
        {"groupItemTitle": "130", "outcomePrices": "[0.5, 0.5]",
         "bestBid": None, "bestAsk": None},
    ]
    monkeypatch.setattr(gl, "pm_event_markets", lambda slug: markets)
    rungs = gl.pm_rungs("SLUG")
    assert [r["strike"] for r in rungs] == [130.0]
    assert rungs[0] == {"strike": 130.0, "yes": 0.5, "quoted": False}


def test_pm_rungs_skips_non_numeric_or_empty_strike(monkeypatch):
    markets = [
        {"groupItemTitle": "", "outcomePrices": "[0.5, 0.5]"},
        {"groupItemTitle": "abc", "outcomePrices": "[0.5, 0.5]"},
        {"groupItemTitle": "130", "outcomePrices": "[0.5, 0.5]"},
    ]
    monkeypatch.setattr(gl, "pm_event_markets", lambda slug: markets)
    assert [r["strike"] for r in gl.pm_rungs("SLUG")] == [130.0]


def test_pm_rungs_returns_none_when_event_unavailable(monkeypatch):
    monkeypatch.setattr(gl, "pm_event_markets", lambda slug: None)
    assert gl.pm_rungs("SLUG") is None


# ---------------------------------------------------------------------------
# cdf_at / quoted flag (pinned observed gap)
# ---------------------------------------------------------------------------
def test_cdf_at_uses_unquoted_rungs_too_pinned_observed():
    rungs = [
        {"strike": 100.0, "yes": 0.90, "quoted": False},
        {"strike": 110.0, "yes": 0.50, "quoted": True},
        {"strike": 120.0, "yes": 0.10, "quoted": True},
    ]
    assert gl.cdf_at(rungs, 105.0) == pytest.approx(0.70)
    assert gl.cdf_at(rungs, 115.0) == pytest.approx(0.30)


# ---------------------------------------------------------------------------
# parity_rows strict boundaries
# ---------------------------------------------------------------------------
def test_parity_rows_exactly_break_even_is_inside_fee_not_tradeable(monkeypatch):
    monkeypatch.setattr(gl, "taker_fee", lambda price: 0.0)
    monkeypatch.setattr(gl, "cdf_at", _const_fair(0.5))
    k_rungs = [_k(100, 0.4, 0.5), _k(110, 0.4, 0.5), _k(120, 0.4, 0.5)]
    p_rungs = [_p(100, 0.5), _p(110, 0.5), _p(120, 0.5)]
    rows, regime = gl.parity_rows("KXBTCD", k_rungs, p_rungs)
    assert regime == "basis"
    assert all(r["status"] == "inside_fee" for r in rows)
    assert all(r["buy_yes_net_c"] == 0.0 and r["buy_no_net_c"] == 0.0
               for r in rows)


def test_parity_rows_positive_gap_with_zero_fee_is_tradeable(monkeypatch):
    monkeypatch.setattr(gl, "taker_fee", lambda price: 0.0)
    monkeypatch.setattr(gl, "cdf_at", _const_fair(0.6))
    k_rungs = [_k(100, 0.4, 0.5), _k(110, 0.4, 0.5), _k(120, 0.4, 0.5)]
    p_rungs = [_p(100, 0.6), _p(110, 0.6), _p(120, 0.6)]
    rows, regime = gl.parity_rows("KXBTCD", k_rungs, p_rungs)
    assert regime == "basis"
    assert all(r["status"] == "tradeable" for r in rows)
    assert all(r["buy_yes_net_c"] == pytest.approx(10.0) for r in rows)
    assert all(r["buy_no_net_c"] == pytest.approx(10.0) for r in rows)


def test_parity_rows_no_ask_zero_is_one_sided(monkeypatch):
    monkeypatch.setattr(gl, "taker_fee", lambda price: 0.0)
    monkeypatch.setattr(gl, "cdf_at", _const_fair(0.9))
    k_rungs = [_k(100, 0.4, 0.0), _k(110, 0.4, 0.0), _k(120, 0.4, 0.0)]
    p_rungs = [_p(100, 0.9), _p(110, 0.9), _p(120, 0.9)]
    rows, regime = gl.parity_rows("KXBTCD", k_rungs, p_rungs)
    assert regime == "basis"
    assert all(r["two_sided"] is False for r in rows)
    assert all(r["status"] == "one_sided" for r in rows)


def test_parity_rows_three_offsets_above_variance_threshold_is_dispersion(monkeypatch):
    monkeypatch.setattr(gl, "taker_fee", lambda price: 0.0)
    fairs = {100.0: 0.54, 110.0: 0.52, 120.0: 0.50}
    monkeypatch.setattr(gl, "cdf_at",
                        lambda _rungs, x: fairs[float(x)])
    k_rungs = [_k(100, 0.4, 0.5), _k(110, 0.4, 0.5), _k(120, 0.4, 0.5)]
    # p_rungs must stay a valid non-increasing CDF (the patched cdf_at makes
    # this cosmetic, but the real function would clamp it)
    p_rungs = [_p(100, 0.54), _p(110, 0.52), _p(120, 0.50)]
    rows, regime = gl.parity_rows("KXBTCD", k_rungs, p_rungs)
    assert regime == "dispersion"


def test_parity_rows_three_offsets_below_variance_threshold_is_basis(monkeypatch):
    monkeypatch.setattr(gl, "taker_fee", lambda price: 0.0)
    fairs = {100.0: 0.5, 110.0: 0.501, 120.0: 0.502}
    monkeypatch.setattr(gl, "cdf_at",
                        lambda _rungs, x: fairs[float(x)])
    k_rungs = [_k(100, 0.4, 0.5), _k(110, 0.4, 0.5), _k(120, 0.4, 0.5)]
    p_rungs = [_p(100, 0.502), _p(110, 0.501), _p(120, 0.5)]
    rows, regime = gl.parity_rows("KXBTCD", k_rungs, p_rungs)
    assert regime == "basis"


# ---------------------------------------------------------------------------
# scan integration: pm_rungs output feeds the fair CDF unquoted included
# ---------------------------------------------------------------------------
def test_scan_feeds_unquoted_pm_rungs_into_the_fair_cdf_pinned_observed(monkeypatch):
    monkeypatch.setattr(gl, "SERIES", ("KXBTCD",))
    monkeypatch.setattr(gl, "kalshi_rungs",
                        lambda s: [_k(100, 0.4, 0.5, ticker="T1"),
                                  _k(110, 0.4, 0.5, ticker="T2"),
                                  _k(120, 0.4, 0.5, ticker="T3")])
    monkeypatch.setattr(gl, "pm_rungs", lambda slug: [
        {"strike": 100.0, "yes": 0.5, "quoted": False},
        {"strike": 110.0, "yes": 0.5, "quoted": True},
        {"strike": 120.0, "yes": 0.5, "quoted": True},
    ])
    rows, summary = gl.scan()
    parity = [r for r in rows if r["kind"] == "parity"]
    assert len(parity) == 3
    # the unquoted rung at 100 still sets the fair value used for the gap:
    # drop it and cdf_at would have only 2 usable rungs and every row would
    # be fair=none, so a 0.5 fair here is real evidence of the inclusion
    assert all(r["pm_fair"] == 0.5 for r in parity)
    assert all(r["status"] == "inside_fee" for r in parity)
    assert summary["series"]["KXBTCD"]["regime"] == "basis"