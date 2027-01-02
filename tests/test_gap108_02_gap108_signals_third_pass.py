#!/usr/bin/env python3
"""GAP108-02 third-pass edge audit of signals.py (read-only, no production edits).

EXISTING COVERAGE (not duplicated here):
  tests/test_gap110_02 (fourth pass): platt_scale (NaN/inf/None/non-numeric,
    non-finite a/b, clamps, identity, a/b params), _calibrate_model_prob
    (buckets/boundaries/outside/negative clamp/delegation), max_contracts_for_cash
    (negative/zero/small/cap/exact/unit), floor_contracts (None/0.01/below lot/
    rounds down/2dp/negative/inf/tiny), rank_signals (empty/all non-tradeable/
    ties by ticker/win_prob ROI/hedge no boost/strength*confidence),
    _regime_entry_threshold + get_regime_threshold (None/unknown/named/fallback),
    _entry_window_ok (start/end/below/above/negative/relaxed),
    _reference_divergence_block (blocked/not blocked), SignalEngine (cash
    defaults/delegation/bid_hist).
  tests/test_gap103_11 (second pass): BidHistory track/eviction/TTL/load/save,
    _compute_momentum (single/two/OLS/lookback/duplicates/stale/future/
    non-finite), record_ws_bbo (bounds/bool/non-numeric/staleness/both-none),
    TradeSignal, aggressive_fill, size helpers.
  tests/test_gap40_07: _stability_ok disabled and fresh-with-FAIL_OPEN;
    _model_volatility fixed/dynamic; _compute_momentum no-history/stale.
  tests/test_signals.py: _model_volatility dynamic/clamp values.
  test_gap43_18 + gap40_07/41_05/43_03: _evaluate_common/_evaluate_hedge/
    _evaluate_taker_favourite/evaluate hot paths, _maker_price, _size,
    _classify_regime, _apply_momentum_boost, _exit_timing_assessment,
    _compute_kl_divergence is only ever STUBBED there (never called for real).

GAPS THIS FILE FILLS (the edges those suites leave open):
  1. _compute_kl_divergence with the cross-venue module unavailable
     (crossvenue is None) -> None, even with the gate enabled.
  2. _compute_kl_divergence with GATES_KL_ENABLED disabled -> None before any
     fetch (no network attempt).
  3. _compute_kl_divergence when the Kalshi ladder is unusable (ok=False) ->
     None, no Polymarket fetch.
  4. _compute_kl_divergence when no slug yields a usable Polymarket ladder
     (US and Gamma both fail for every slug) -> None.
  5. _compute_kl_divergence when every candidate returns empty KL results
     (no overlapping strikes) -> None after trying all slugs.
  6. _compute_kl_divergence strike MATCHING branch: a result within $1 of the
     market strike is returned even when a higher-KL result exists (matching
     wins over the max fallback).
  7. _compute_kl_divergence no-strike branch (strike falsy) -> returns the
     max symmetric_kl result.
  8. _compute_kl_divergence exception path (fetch raises) -> None, not a
     propagated error (error-guessing).
  9. _compute_kl_divergence ticker derivation: "KXBTC15M-26NOV190845-50000"
     -> event_ticker "KXBTC15M-26NOV190845" and asset "BTC" (15M suffix
     stripped); a single-dash ticker is used verbatim as the event ticker.
  10. _stability_ok FAIL_OPEN=false with no history -> (False, reason), the
      mirror of the covered fail-open case.
  11. _stability_ok FAIL_OPEN=false with insufficient coverage (<
      STABILITY_MIN_COVERAGE_MIN) -> (False, reason) naming the coverage.
  12. _stability_ok peak cap off-by-one with a lowered cap: a bid whose
      distance-from-strike EQUALS the cap is allowed, one above is blocked
      (peak = min(bid, 100-bid)).
  13. _stability_ok clean window with sufficient coverage -> (True, "").
  14. _momentum_cents_per_min forwards the lookback and time.time() to
      _compute_momentum (explicit 5.0 and the 2.0 default), including the
      negative-sign pass-through.

PINNED OBSERVATION (not a test assertion): with the default
STABILITY_MAX_YES_BID_CENTS=95 the peak metric min(bid, 100-bid) is at most
50, so the cap can never fire at default config; the off-by-one test (12)
lowers the cap to exercise the boundary that exists in code.

Scope: production read-only (signals.py imported, never edited). Pure/mocked
fixtures (monkeypatched config, stubbed crossvenue/bid history, patched
time.time), no live network/keys/services; DRY only. ASCII only.
"""
from __future__ import annotations

import sys
from types import SimpleNamespace
from unittest.mock import patch

import pytest

sys.path.insert(0, str(__import__("pathlib").Path(__file__).resolve().parents[1]))
import signals as sig  # noqa: E402
import config as config_module  # noqa: E402


def _market(ticker: str = "KXBTC15M-26NOV190845-50000", strike=50000):
    return SimpleNamespace(ticker=ticker, strike=strike)


def _ladder(ok: bool, expiry: str = "2026-11-19T08:45:00Z"):
    return SimpleNamespace(ok=ok, expiry_et=expiry)


def _kl_stub(kalshi_ladder, slugs, poly_by_slug, kl_results, calls=None):
    """Build a stub crossvenue module with recorded calls."""
    state = {"calls": calls if calls is not None else []}

    def fetch_kalshi_ladder(event_ticker):
        state["calls"].append(("kalshi", event_ticker))
        return kalshi_ladder

    def candidate_pm_slugs(asset, expiry_et):
        state["calls"].append(("slugs", asset, expiry_et))
        return slugs

    def fetch_pm_ladder_us(slug):
        state["calls"].append(("pm_us", slug))
        return poly_by_slug.get(slug, _ladder(False))

    def fetch_pm_ladder(slug):
        state["calls"].append(("pm_gamma", slug))
        return poly_by_slug.get(slug, _ladder(False))

    def compute_kl_divergence(kalshi, poly):
        state["calls"].append(("kl", poly))
        return kl_results

    return SimpleNamespace(
        fetch_kalshi_ladder=fetch_kalshi_ladder,
        candidate_pm_slugs=candidate_pm_slugs,
        fetch_pm_ladder_us=fetch_pm_ladder_us,
        fetch_pm_ladder=fetch_pm_ladder,
        compute_kl_divergence=compute_kl_divergence,
    ), state


# --- 1-2: disabled / unavailable cross-venue --------------------------------

def test_kl_divergence_crossvenue_unavailable_returns_none(monkeypatch):
    """crossvenue None -> None before any fetch, gate enabled."""
    monkeypatch.setattr(sig, "crossvenue", None)
    assert sig._compute_kl_divergence(_market()) is None


def test_kl_divergence_gate_disabled_returns_none(monkeypatch):
    """GATES_KL_ENABLED False -> None without touching crossvenue."""
    monkeypatch.setattr(config_module, "GATES_KL_ENABLED", False)
    stub, state = _kl_stub(_ladder(True), ["slug"], {}, [])
    monkeypatch.setattr(sig, "crossvenue", stub)
    assert sig._compute_kl_divergence(_market()) is None
    assert state["calls"] == []   # no fetch attempted at all


# --- 3-5: unusable ladders / empty KL results ------------------------------

def test_kl_divergence_kalshi_ladder_unusable_returns_none(monkeypatch):
    """Kalshi ladder ok=False -> None, no Polymarket fetch."""
    stub, state = _kl_stub(_ladder(False), ["slug"], {}, [])
    monkeypatch.setattr(sig, "crossvenue", stub)
    assert sig._compute_kl_divergence(_market()) is None
    assert [c[0] for c in state["calls"]] == ["kalshi"]


def test_kl_divergence_no_usable_poly_ladder_any_slug_returns_none(monkeypatch):
    """Every slug fails on both US and Gamma -> None after all slugs."""
    stub, state = _kl_stub(_ladder(True), ["s1", "s2"],
                           {"s1": _ladder(False), "s2": _ladder(False)}, [])
    monkeypatch.setattr(sig, "crossvenue", stub)
    assert sig._compute_kl_divergence(_market()) is None
    assert [c[0] for c in state["calls"]] == [
        "kalshi", "slugs", "pm_us", "pm_gamma", "pm_us", "pm_gamma"]


def test_kl_divergence_empty_kl_results_all_slugs_returns_none(monkeypatch):
    """Poly ladders ok but no overlapping strikes -> None after all slugs."""
    stub, state = _kl_stub(_ladder(True), ["s1", "s2"],
                          {"s1": _ladder(True), "s2": _ladder(True)}, [])
    monkeypatch.setattr(sig, "crossvenue", stub)
    assert sig._compute_kl_divergence(_market()) is None
    assert [c[0] for c in state["calls"]].count("kl") == 2


# --- 6-8: strike matching / max fallback / exception -------------------------

def test_kl_divergence_strike_match_within_one_dollar_beats_max(monkeypatch):
    """A result within $1 of the strike wins over the higher-KL fallback."""
    kl_results = [
        {"strike": 50002, "symmetric_kl": 0.9},   # farther, higher KL
        {"strike": 50000, "symmetric_kl": 0.1},   # exact strike match
    ]
    stub, _ = _kl_stub(_ladder(True), ["s1"], {"s1": _ladder(True)}, kl_results)
    monkeypatch.setattr(sig, "crossvenue", stub)
    out = sig._compute_kl_divergence(_market(strike=50000))
    assert out == {"strike": 50000, "symmetric_kl": 0.1}


def test_kl_divergence_no_strike_returns_max_kl(monkeypatch):
    """Falsy strike -> max symmetric_kl result (not a KeyError)."""
    kl_results = [
        {"strike": 49000, "symmetric_kl": 0.2},
        {"strike": 51000, "symmetric_kl": 0.7},
    ]
    stub, _ = _kl_stub(_ladder(True), ["s1"], {"s1": _ladder(True)}, kl_results)
    monkeypatch.setattr(sig, "crossvenue", stub)
    out = sig._compute_kl_divergence(_market(strike=0))
    assert out["symmetric_kl"] == 0.7


def test_kl_divergence_fetch_exception_returns_none(monkeypatch):
    """A raising fetch is swallowed -> None, not propagated."""

    def boom(_ticker):
        raise RuntimeError("network down")

    stub = SimpleNamespace(
        fetch_kalshi_ladder=boom,
        candidate_pm_slugs=lambda *a: ["s1"],
        fetch_pm_ladder_us=lambda _s: _ladder(True),
        fetch_pm_ladder=lambda _s: _ladder(True),
        compute_kl_divergence=lambda _k, _p: [],
    )
    monkeypatch.setattr(sig, "crossvenue", stub)
    assert sig._compute_kl_divergence(_market()) is None


# --- 9: ticker / asset derivation -------------------------------------------

def test_kl_divergence_derives_asset_and_event_ticker(monkeypatch):
    """15M suffix stripped for the asset; all-but-last dash segment is the
    event ticker; a single-dash ticker is used verbatim."""
    stub, state = _kl_stub(_ladder(True), ["s1"], {"s1": _ladder(True)},
                          [{"strike": 50000, "symmetric_kl": 0.3}])
    monkeypatch.setattr(sig, "crossvenue", stub)

    sig._compute_kl_divergence(_market("KXBTC15M-26NOV190845-50000"))
    assert ("kalshi", "KXBTC15M-26NOV190845") in state["calls"]
    assert ("slugs", "BTC", "2026-11-19T08:45:00Z") in state["calls"]

    state["calls"].clear()
    sig._compute_kl_divergence(_market("KXBTC15M-26NOV190845"))
    assert ("kalshi", "KXBTC15M-26NOV190845") in state["calls"]


# --- 10-13: _stability_ok fail-closed edges and the cap off-by-one -----------

def _patch_history(monkeypatch, rows):
    monkeypatch.setattr(sig._default_bid_hist, "get_history",
                        lambda _ticker: list(rows))


def test_stability_fail_closed_no_history_returns_false(monkeypatch):
    """FAIL_OPEN=false with no history -> (False, reason)."""
    monkeypatch.setattr(config_module, "STABILITY_FAIL_OPEN", False)
    _patch_history(monkeypatch, [])
    ok, reason = sig._stability_ok("KXBTC15M-26DEC31-50000", 1000000.0)
    assert ok is False
    assert "fresh start" in reason


def test_stability_fail_closed_insufficient_coverage_returns_false(monkeypatch):
    """FAIL_OPEN=false with coverage below the minimum -> (False, reason)."""
    monkeypatch.setattr(config_module, "STABILITY_FAIL_OPEN", False)
    now = 1000000.0
    _patch_history(monkeypatch, [(now - 60.0, 50)])   # 1.0 min < 2.5 min
    ok, reason = sig._stability_ok("KXBTC15M-26DEC31-50000", now)
    assert ok is False
    assert "insufficient coverage" in reason and "1.0min" in reason


def test_stability_peak_cap_off_by_one_equal_allowed_above_blocked(monkeypatch):
    """Distance == cap allowed; distance == cap + 1 blocked (peak is
    min(bid, 100-bid), so bid 40 -> 40 and bid 41 -> 41)."""
    monkeypatch.setattr(config_module, "STABILITY_MAX_YES_BID_CENTS", 40)
    now = 1000000.0
    # inside the 3-min lookback; coverage 160s == 2.67min (not < 2.5); distances
    # min(35,65)=35 and min(40,60)=40 -> peak == cap -> allowed
    _patch_history(monkeypatch, [(now - 160.0, 35), (now - 30.0, 40)])
    ok, reason = sig._stability_ok("KXBTC15M-26DEC31-50000", now)
    assert ok is True and reason == ""

    # distance 41 > cap 40 -> blocked (and the reason names both numbers)
    _patch_history(monkeypatch, [(now - 160.0, 35), (now - 30.0, 41)])
    ok, reason = sig._stability_ok("KXBTC15M-26DEC31-50000", now)
    assert ok is False
    assert "within 41c" in reason and "cap 40c" in reason


def test_stability_clean_window_allowed(monkeypatch):
    """Sufficient coverage and small distances -> (True, "")."""
    monkeypatch.setattr(config_module, "STABILITY_FAIL_OPEN", True)
    # explicit cap: the peak here is 49c (bids 52/51), so the default 95 is
    # what makes this window clean; a lowered cap from another test must not leak in
    monkeypatch.setattr(config_module, "STABILITY_MAX_YES_BID_CENTS", 95)
    now = 1000000.0
    # 170s earliest (2.83min coverage, inside the 3-min lookback), small distances
    _patch_history(monkeypatch, [(now - 170.0, 52), (now - 30.0, 51)])
    ok, reason = sig._stability_ok("KXBTC15M-26DEC31-50000", now)
    assert ok is True and reason == ""


# --- 14: _momentum_cents_per_min pass-through --------------------------------

def test_momentum_cents_per_min_forwards_lookback_and_time(monkeypatch):
    """Delegates to _compute_momentum with time.time() and the lookback
    (explicit 5.0 and the 2.0 default), sign preserved."""
    seen = {}

    def fake_compute(ticker, now, lookback_min=2.0):
        seen["args"] = (ticker, now, lookback_min)
        return -3.5

    monkeypatch.setattr(sig.time, "time", lambda: 12345.0)
    monkeypatch.setattr(sig, "_compute_momentum", fake_compute)
    market = _market("KXBTC15M-26NOV190845-50000")

    assert sig._momentum_cents_per_min(market, lookback_min=5.0) == -3.5
    assert seen["args"] == ("KXBTC15M-26NOV190845-50000", 12345.0, 5.0)

    seen.clear()
    assert sig._momentum_cents_per_min(market) == -3.5
    assert seen["args"] == ("KXBTC15M-26NOV190845-50000", 12345.0, 2.0)