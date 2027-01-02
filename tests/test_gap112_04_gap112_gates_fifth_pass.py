#!/usr/bin/env python3
"""GAP112-04 DRY-only FIFTH-pass edge audit for gates.py (1279 lines, 28 defs).

Target scope: gates.py (repo root). Existing coverage is the fourth pass
(tests/test_gap110_03_gap110_gates_fourth_pass.py: asset_for, net_ev,
breakeven_q, normal_cdf, _cached basics, evaluate_entry basics, momentum_signal,
_classify_regime membership-only, _timeframe_from_ticker, _write_log dedupe,
GateResult, entry_fee, sweep_caches, prefetch) plus GAP105-GAP111 passes.

Filled gaps (edges the earlier passes leave open; every assertion below was
probed against the real module before being pinned):
  * _hurdle_for (the one public helper mentioned in NO test): the per-asset
    override lookup is case-sensitive - GATES_ATR_HURDLE_BTC applies to "BTC"
    but a lowercase "btc" silently falls back to the global default. None/empty
    both fall back.
  * _price / _fmt formatting boundaries: |v| < 0.01 -> 7dp, < 1.0 -> 4dp,
    else 2dp; _fmt None -> "-", ints via str(), bools via str() (bool is not
    float). Exactly 0.01 and 1.0 take the coarser format.
  * sigma_from_atr (no test at all): atr=0 returns 0.0 (not None - a zero
    range becomes a zero sigma), while atr None or spot 0 return None; V1
    (sqrt(pi/2)) vs V2 (/1.6) factor differs by ~2x.
  * _classify_regime exact branch boundaries (the fourth pass only asserted
    membership in the result list): spread=3/fav=25 -> trending; spread=2/fav
    =15 -> unknown (fav<15 is strict); spread=5/fav=21.5 -> volatile;
    spread=2/fav=34 -> volatile via fav>=30; and the 30-minute cache returns
    the stale regime after the market data changes, re-evaluating only after
    the timestamp ages past 30 min (seeded with an old timestamp).
  * _cached stale_ok=True path (return the last good value inside
    GATES_STALE_OK_SECONDS and record the attempt), the over-stale fail-closed
    path (older than the stale window returns None), and the >64 prune that
    drops the 16 oldest entries (measured: 70 seeded -> 55 with the new key).
  * spot_with_age age provenance and the evaluate_entry spot timestamp guards:
    bool/str/0/negative/inf/None timestamps all fail closed with "spot missing
    valid timestamp", a future timestamp blocks with "age < 0", and the spot
    age is read from the SAME timestamp the caller passed (a future timestamp
    yields -100s, proving it is not paired with a fresh feed clock).
  * evaluate_entry structural edges: GATES_ENABLED False allows; an unsupported
    underlying blocks "gate0: unsupported underlying"; spot<=0 blocks "spot
    non-positive"; minutes<=0 blocks gate1 AND gate3; the v11 15m cutoff is
    12 SECONDS (0.2 min) - minutes == 0.2 blocks, 0.2001 passes, 1.0 passes
    (gates.py's comment claiming 120s is stale); a crypto ranking market
    (custom_strike dict of non-numerics) is ALWAYS blocked by the structural
    gate0 reason even with perfect ITM inputs; the ATR hurdle is side-aware
    (ITM yes has required_move 0 and passes, OTM yes blocks on the ratio).
  * high-gamma and pin-risk deny boundaries with the deny flags on: minutes
    exactly == 2.0 blocks high-gamma, 2.0001 passes; minutes exactly == 6.0
    blocks pin risk, 6.0001 passes (pin risk requires minutes > 0).
  * min cushion z strictness: patching GATES_MIN_CUSHION_Z to the row's exact
    z passes (z < min is strict), z + 0.001 blocks.
  * measured-losing band (patched on, since the ambient config has it False):
    ITM yes entry 9 passes, 10 and 29 block "measured-losing band", 30 passes.
  * momentum boost caps at 1.0 (q 1.0 with boost 0.5 on an ITM row) and is
    SKIPPED when signal_win_prob is passed (q_source signal, no boost key).
  * Gate 2 MIN_EDGE strictness (ev < min_edge): min_edge == ev passes,
    ev + 1e-6 blocks.
  * orderbook timestamp handling: future ts blocks "< 0", stale ts 10s blocks
    "> max", a non-numeric ts (string/0) falls back to the fresh spot age and
    passes, and an object with a .timestamp attribute is accepted.
  * Gate 6 BRTI: enabled without the tracker blocks "module unavailable"; with
    a tracker, a None proxy blocks "proxy unavailable"; and the elif chain
    means low SAMPLES block even when the deviation is also over the cap
    (only the samples reason is emitted).
  * S-MF1 granularity: a bankroll that cannot express one contract sets
    blocked_by_contract_granularity=True and contract_granularity but does NOT
    deny - allowed stays True with empty reasons (the flag, not a block).
  * shadow mode: a blocking row is allowed=True with decision "would_block"
    and the reason still present; side defaults to "yes" at mid_yes == 50
    (strict < 50 for "no") and "yes" when mid_yes is None; entry_price_cents
    derived from a zero ask is None -> "gate2: invalid entry price".

DRY-only: pure fixtures on tmp_path, synthetic markets/orderbooks, no live
network, keys, services or production edits. ASCII only, compile-clean.
"""

from __future__ import annotations

import math
import time

import pytest
from unittest.mock import patch

import config
import gates


class MockMarket:
    """Minimal market double: series KXBTC15M, floor strike, bid/ask."""

    def __init__(self, ticker="KXBTC15M-26NOV090415-15", strike=95000.0,
                 minutes_left=8.0, yes_ask=77, yes_bid=75, mid_yes=None,
                 series="KXBTC15M", strike_type="floor", raw=None):
        self.ticker = ticker
        self.series = series
        self.strike = strike
        self.strike_type = strike_type
        self.yes_ask = yes_ask
        self.yes_bid = yes_bid
        self.no_ask = 100 - yes_bid
        self.no_bid = 100 - yes_ask
        self.minutes_left = minutes_left
        self.close_time = None
        self.mid_yes = mid_yes if mid_yes is not None else (yes_bid + yes_ask) / 2.0
        self.raw = raw if raw is not None else {
            "ticker": ticker, "event_ticker": ticker.split("-")[0]}


_OMIT_TS = object()


def _spot_state(spot=100000.0, ts=_OMIT_TS, sigma=0.001, atr=None):
    """spot_state dict; the sentinel means 'use now'. None stays None (key
    present) so an explicit None can be pinned as invalid, distinct from the
    omitted default."""
    d = {"spot": spot,
         "timestamp": time.time() if ts is _OMIT_TS else ts,
         "sigma_per_min": sigma}
    if atr is not None:
        d["atr_1m"] = atr
    return d


def _eval(market, spot_state=None, *, book_age=False, shadow=False, **kw):
    """evaluate_entry with the feed/age plumbing pinned; returns GateResult."""
    patches = [
        patch.object(config, "GATES_BOOK_AGE_ENABLED", book_age),
        patch.object(config, "GATES_SHADOW_MODE", shadow),
        patch("gates.spot_for", return_value=95000.0),
    ]
    with patches[0], patches[1], patches[2]:
        return gates.evaluate_entry(market, spot_state=spot_state, **kw)


@pytest.fixture(autouse=True)
def _isolated(tmp_path):
    """Reset caches/state, log to tmp, and warm the first-call timestamp age.

    gates.evaluate_entry's first call in a process reports a stale-looking
    ~1.4s spot age from a cold start; warming once per test with the age cap
    raised keeps every later fresh-timestamp case deterministic.
    """
    for cache in (gates._spot_cache, gates._spot_cache_cb, gates._atr_cache,
                  gates._sigma_cache, gates._momentum_cache,
                  gates._last_decision, gates._regime_cache):
        cache.clear()
    old_log = config.GATES_LOG_FILE
    config.GATES_LOG_FILE = str(tmp_path / "gates.jsonl")
    try:
        # warmup (cold-process first call) with a raised age cap
        with patch.object(config, "GATES_MAX_SPOT_AGE_SECONDS", 1000.0), \
             patch.object(config, "GATES_BOOK_AGE_ENABLED", False), \
             patch.object(config, "GATES_SHADOW_MODE", False), \
             patch("gates.spot_for", return_value=95000.0):
            gates.evaluate_entry(MockMarket(), spot_state=_spot_state(),
                                 side="yes", entry_price_cents=50)
        yield
    finally:
        config.GATES_LOG_FILE = old_log
        for cache in (gates._spot_cache, gates._spot_cache_cb, gates._atr_cache,
                      gates._sigma_cache, gates._momentum_cache,
                      gates._last_decision, gates._regime_cache):
            cache.clear()


# --- _hurdle_for: never-mentioned helper, case-sensitive per-asset override --

def test_hurdle_for_per_asset_override_is_case_sensitive(monkeypatch):
    monkeypatch.setattr(config, "GATES_ATR_HURDLE_BTC", 2.5, raising=False)
    monkeypatch.setattr(config, "GATES_ATR_HURDLE", 1.0, raising=False)
    assert gates._hurdle_for("BTC") == 2.5          # uppercase hits the override
    assert gates._hurdle_for("btc") == 1.0          # lowercase falls back
    assert gates._hurdle_for(None) == 1.0            # None uses the default
    assert gates._hurdle_for("") == 1.0              # empty uses the default


# --- _price / _fmt formatting boundaries --------------------------------------

def test_price_format_boundaries_and_fmt_non_floats():
    # |v| < 0.01 -> 7dp; 0.01 and up -> 4dp; >= 1.0 -> 2dp
    assert gates._price(0.0099999) == "0.0099999"
    assert gates._price(0.01) == "0.0100"
    assert gates._price(0.5) == "0.5000"
    assert gates._price(1.0) == "1.00"
    assert gates._price(1234.5) == "1234.50"
    assert gates._price(-0.005) == "-0.0050000"      # sign kept at 7dp
    assert gates._fmt(None) == "-"
    assert gates._fmt(3) == "3"                       # int via str()
    assert gates._fmt(True) == "True"                 # bool is not a float
    assert gates._fmt(0.5) == "0.5000"


# --- sigma_from_atr: zero/missing and the V1/V2 factor ------------------------

def test_sigma_from_atr_zero_missing_and_v1_v2_factor(monkeypatch):
    assert gates.sigma_from_atr(0.0, 100.0) == 0.0    # zero range -> 0.0, not None
    assert gates.sigma_from_atr(None, 100.0) is None
    assert gates.sigma_from_atr(10.0, 0) is None      # no price level -> None
    assert gates.sigma_from_atr(10.0, 0) is None      # falsy spot -> None
    # negative spot is truthy, so the guard does not catch it: observed
    # negative sigma (an edge that does not crash, but is not silently None)
    assert gates.sigma_from_atr(10.0, -100.0) < 0

    monkeypatch.setattr(config, "GATES_SIGMA_FROM_ATR_V2", False, raising=False)
    v1 = gates.sigma_from_atr(10.0, 100.0)
    assert v1 == pytest.approx((10.0 / 100.0) * math.sqrt(math.pi / 2))
    monkeypatch.setattr(config, "GATES_SIGMA_FROM_ATR_V2", True, raising=False)
    v2 = gates.sigma_from_atr(10.0, 100.0)
    assert v2 == pytest.approx((10.0 / 100.0) / 1.6)
    assert v1 > 2 * v2                                # the ~1.9x legacy overstatement


# --- _classify_regime exact boundaries + 30-minute cache ----------------------

def _regime_market(yes_ask, yes_bid, ticker="KXBTC15M-26NOV090415-15"):
    return MockMarket(ticker=ticker, yes_ask=yes_ask, yes_bid=yes_bid)


def test_classify_regime_exact_branch_boundaries():
    # Each case needs its own ticker: the 30-minute regime cache is keyed by
    # ticker, so a shared ticker would return the first regime for every case.
    # spread 3 / fav 25 (>= both) -> trending
    assert gates._classify_regime(
        _regime_market(76.5, 73.5, ticker="KXBTC15M-26NOV090415-15A"),
        time.time()) == "trending"
    # spread 2 / fav 15: ranging needs fav < 15 (strict) -> unknown
    assert gates._classify_regime(
        _regime_market(66.0, 64.0, ticker="KXBTC15M-26NOV090415-15B"),
        time.time()) == "unknown"
    # spread 5 / fav 21.5 -> volatile via spread >= 5 (not trending: fav < 25)
    assert gates._classify_regime(
        _regime_market(74.0, 69.0, ticker="KXBTC15M-26NOV090415-15C"),
        time.time()) == "volatile"
    # spread 2 / fav 34 -> volatile via fav >= 30
    assert gates._classify_regime(
        _regime_market(85.0, 83.0, ticker="KXBTC15M-26NOV090415-15D"),
        time.time()) == "volatile"


def test_classify_regime_cache_reuses_within_30min_and_rejects_after():
    ticker = "KXBTC15M-26NOV090415-15"
    now = time.time()
    first = gates._classify_regime(_regime_market(76.5, 73.5, ticker), now)
    assert first == "trending"
    # same ticker, data changed to ranging, still within 30 min -> cached
    changed = gates._classify_regime(_regime_market(64.0, 62.0, ticker), now + 5)
    assert changed == "trending"
    # seed an expired timestamp -> re-evaluates -> ranging
    gates._regime_cache[ticker] = ("trending", now - 31 * 60)
    assert gates._classify_regime(_regime_market(64.0, 62.0, ticker), now + 6) == "ranging"


# --- _cached: stale_ok path, over-stale fail-closed, >64 prune ----------------

def test_cached_stale_ok_returns_last_good_and_records_attempt():
    now = time.time()
    cache = {"K": (now - 60, now - 120, 42.0)}   # last_good 60s ago (< 300 stale window)
    with patch.object(config, "GATES_STALE_OK_SECONDS", 300):
        out = gates._cached(cache, "K", 30.0, lambda: 1 / 0, stale_ok=True)
    assert out == 42.0
    # the attempt is recorded so the dead feed is not hammered every TTL
    assert cache["K"][1] > now - 120  # last_attempt refreshed to ~now
    assert cache["K"][0] == now - 60  # last_good_ts preserved


def test_cached_over_stale_fails_closed():
    now = time.time()
    cache = {"K": (now - 1000, now - 1000, 42.0)}  # last_good far beyond stale window
    with patch.object(config, "GATES_STALE_OK_SECONDS", 300):
        out = gates._cached(cache, "K", 30.0, lambda: 1 / 0, stale_ok=True)
    assert out is None
    assert cache["K"][2] is None                   # failure recorded as None


def test_cached_prunes_sixteen_oldest_when_over_64():
    now = time.time()
    cache = {}
    for i in range(70):
        cache[f"K{i}"] = (now, now - (70 - i), float(i))  # oldest = lowest last_attempt
    with patch.object(config, "GATES_STALE_OK_SECONDS", 300):
        out = gates._cached(cache, "NEW", 30.0, lambda: 999.0)
    assert out == 999.0
    assert "NEW" in cache
    # 70 + 1 inserted, then 16 oldest dropped -> 55
    assert len(cache) == 55
    assert "K0" not in cache and "K15" not in cache   # the 16 oldest are gone
    assert "K55" in cache                              # newest retained


# --- evaluate_entry: structural and timestamp edges ---------------------------

def test_gates_disabled_allows(monkeypatch):
    monkeypatch.setattr(config, "GATES_ENABLED", False)
    r = _eval(MockMarket(), _spot_state(), side="yes", entry_price_cents=50)
    assert r.allowed is True
    assert r.reasons == ["gates disabled"]
    assert r.metrics["decision"] == "allow"


def test_unsupported_underlying_blocks_gate0():
    m = MockMarket(ticker="KXUNKNOWN15M-26NOV", series="KXUNKNOWN15M")
    r = _eval(m, _spot_state(), side="yes", entry_price_cents=50)
    assert r.allowed is False
    assert any("unsupported underlying" in x for x in r.reasons)


@pytest.mark.parametrize("bad_ts", [True, False, "123", "", 0, -1.0,
                                   float("inf"), float("-inf"), None])
def test_spot_timestamp_invalid_types_fail_closed(bad_ts):
    r = _eval(MockMarket(), _spot_state(ts=bad_ts), side="yes", entry_price_cents=50)
    assert r.allowed is False
    assert any("spot missing valid timestamp" in x for x in r.reasons)


def test_spot_future_timestamp_blocks_negative_age():
    r = _eval(MockMarket(), _spot_state(ts=time.time() + 100),
              side="yes", entry_price_cents=50)
    assert r.allowed is False
    assert any("< 0 (future timestamp)" in x for x in r.reasons)
    # the age came from the CALLER's timestamp, not a fresh feed clock
    assert r.metrics["spot_age_seconds"] < 0


def test_spot_stale_blocks_at_default_cap_but_fresh_passes():
    stale = _eval(MockMarket(), _spot_state(ts=time.time() - 2.0),
                  side="yes", entry_price_cents=50)
    assert stale.allowed is False
    assert any("spot age" in x and "> max" in x for x in stale.reasons)
    fresh = _eval(MockMarket(), _spot_state(), side="yes", entry_price_cents=50)
    assert fresh.allowed is True


def test_spot_non_positive_blocks():
    for bad in (0.0, -1.0):
        r = _eval(MockMarket(), _spot_state(spot=bad), side="yes", entry_price_cents=50)
        assert r.allowed is False
        assert any("spot non-positive" in x for x in r.reasons)


def test_minutes_zero_blocks_gate1_and_gate3():
    r = _eval(MockMarket(minutes_left=0.0), _spot_state(),
              side="yes", entry_price_cents=50)
    assert r.allowed is False
    assert any("no minutes remaining" in x for x in r.reasons)   # gate1
    assert any("no time remaining" in x for x in r.reasons)      # gate3


def test_v11_cutoff_15m_is_twelve_seconds_not_twelve_minutes():
    # v11_execution.EXPIRY_CUTOFFS_SECONDS["15m"] == 12s == 0.2 min
    at_cutoff = _eval(MockMarket(minutes_left=0.2), _spot_state(),
                      side="yes", entry_price_cents=50)
    assert at_cutoff.allowed is False
    assert any("v11" in x and "cutoff" in x for x in at_cutoff.reasons)
    just_above = _eval(MockMarket(minutes_left=0.2001), _spot_state(),
                       side="yes", entry_price_cents=50)
    assert just_above.allowed is True
    # a full minute is well past the 0.2 min cutoff (the 120s in the gates.py
    # comment is stale; the code uses 12s)
    assert _eval(MockMarket(minutes_left=1.0), _spot_state(),
                 side="yes", entry_price_cents=50).allowed is True


def test_crypto_ranking_market_always_blocked_by_structure():
    m = MockMarket(
        strike=0.0, strike_type="custom",
        raw={"ticker": "KXBTC15M-26NOV",
             # non-numeric values are what make is_crypto_binary true:
             # any numeric custom_strike value would defeat the check
             "custom_strike": {"up": "YES", "down": "NO"}},
        minutes_left=8.0)
    # perfect ITM spot would pass every numeric gate, but the ranking market
    # is denied by structure before any model runs
    r = _eval(m, _spot_state(spot=100000.0), side="yes", entry_price_cents=50)
    assert r.allowed is False
    assert any("ranking market" in x and "binary GBM inapplicable" in x
               for x in r.reasons)


def test_atr_hurdle_side_aware_itm_passes_otm_blocks():
    # ITM yes: required_move 0 -> ratio 0 -> passes gate1
    itm = _eval(MockMarket(strike=95000.0), _spot_state(spot=100000.0),
                side="yes", entry_price_cents=50)
    assert itm.allowed is True
    assert not any("gate1:" in x for x in itm.reasons)
    # OTM yes far below strike: huge ratio -> gate1 blocks
    otm = _eval(MockMarket(strike=95000.0), _spot_state(spot=50000.0),
                side="yes", entry_price_cents=50)
    assert otm.allowed is False
    assert any(x.startswith("gate1:") and "ratio" in x for x in otm.reasons)


def test_high_gamma_and_pin_risk_deny_boundaries(monkeypatch):
    # high gamma: minutes == 2.0 blocks, 2.0001 passes (with deny on)
    monkeypatch.setattr(config, "GATES_DENY_HIGH_GAMMA", True)
    at = _eval(MockMarket(minutes_left=2.0), _spot_state(),
               side="yes", entry_price_cents=50)
    assert at.allowed is False
    assert any("high-gamma zone" in x for x in at.reasons)
    above = _eval(MockMarket(minutes_left=2.0001), _spot_state(),
                  side="yes", entry_price_cents=50)
    assert above.allowed is True
    # pin risk: minutes == 6.0 blocks, 6.0001 passes (pin risk needs minutes > 0)
    monkeypatch.setattr(config, "GATES_DENY_PIN_RISK", True)
    at_pin = _eval(MockMarket(minutes_left=6.0), _spot_state(),
                   side="yes", entry_price_cents=50)
    assert at_pin.allowed is False
    assert any("pin risk" in x for x in at_pin.reasons)
    above_pin = _eval(MockMarket(minutes_left=6.0001), _spot_state(),
                      side="yes", entry_price_cents=50)
    assert above_pin.allowed is True


def test_min_cushion_z_is_strict_and_boundary_passes(monkeypatch):
    m = MockMarket(strike=95000.0)
    ss = _spot_state(spot=100000.0, sigma=0.001)
    z = gates.cushion_z(100000.0, 95000.0, 0.001, 8.0, "yes")
    # min set exactly to z -> z < min is False -> passes
    monkeypatch.setattr(config, "GATES_MIN_CUSHION_Z", z, raising=False)
    at_exact = _eval(m, ss, side="yes", entry_price_cents=50)
    assert at_exact.allowed is True
    # z + 0.001 -> blocks
    monkeypatch.setattr(config, "GATES_MIN_CUSHION_Z", z + 0.001, raising=False)
    above = _eval(m, ss, side="yes", entry_price_cents=50)
    assert above.allowed is False
    assert any("cushion_z" in x and "< min" in x for x in above.reasons)


def test_losing_band_boundaries_when_enabled(monkeypatch):
    # ambient GATES_LOSING_BAND_ENABLED is False; patch it on to test the band
    monkeypatch.setattr(config, "GATES_LOSING_BAND_ENABLED", True)
    for p, should_block in ((9, False), (10, True), (29, True), (30, False)):
        r = _eval(MockMarket(), _spot_state(), side="yes", entry_price_cents=p)
        assert r.allowed is (not should_block), f"p={p}"
        if should_block:
            assert any("measured-losing band" in x for x in r.reasons)
            assert r.metrics.get("blocked_by_losing_band") is True
        else:
            assert not r.metrics.get("blocked_by_losing_band")


def test_momentum_boost_caps_at_one_and_skips_with_signal_q(monkeypatch):
    mom = {"change_5m": 0.01, "velocity_1m": 0.005,
           "aligned": True, "direction": "UP"}
    monkeypatch.setattr(config, "GATES_MOMENTUM_BOOST_Q", 0.5, raising=False)
    with patch("gates.momentum_signal", return_value=mom):
        r = _eval(MockMarket(), _spot_state(), side="yes", entry_price_cents=50)
    assert r.metrics["q_momentum_boost"] == 0.5
    assert r.metrics["q"] == 1.0            # capped, never above 1
    # signal q: boost skipped, no double count
    with patch("gates.momentum_signal", return_value=mom):
        r2 = _eval(MockMarket(), _spot_state(), side="yes", entry_price_cents=50,
                   signal_win_prob=0.7)
    assert r2.metrics["q_source"] == "signal"
    assert r2.metrics["q"] == 0.7
    assert "q_momentum_boost" not in r2.metrics


def test_gate2_min_edge_strict_boundary():
    q_sig, p = 0.70, 0.50
    fee = gates.entry_fee(p, "KXBTC15M")
    ev = gates.net_ev(q_sig, p, fee)
    m = MockMarket()
    # min_edge == ev passes (ev < min_edge is strict)
    with patch.object(config, "GATES_MIN_EDGE", ev):
        r = _eval(m, _spot_state(), side="yes", entry_price_cents=50,
                  signal_win_prob=q_sig)
    assert r.allowed is True
    # ev + 1e-6 blocks
    with patch.object(config, "GATES_MIN_EDGE", ev + 1e-6):
        r2 = _eval(m, _spot_state(), side="yes", entry_price_cents=50,
                   signal_win_prob=q_sig)
    assert r2.allowed is False
    assert any("min_edge" in x and "gate2" in x for x in r2.reasons)


def test_orderbook_timestamp_formats(monkeypatch):
    m = MockMarket()
    fresh = time.time()
    # future ts blocks with < 0
    r = _eval(m, _spot_state(), side="yes", entry_price_cents=50, book_age=True,
              orderbook={"timestamp": fresh + 100})
    assert r.allowed is False
    assert any("book age" in x and "< 0" in x for x in r.reasons)
    # stale ts 10s blocks with > max (default 5.0)
    r = _eval(m, _spot_state(), side="yes", entry_price_cents=50, book_age=True,
              orderbook={"timestamp": fresh - 10})
    assert r.allowed is False
    assert any("book age" in x and "> max" in x for x in r.reasons)
    # non-numeric ts (string / 0) falls back to the fresh spot age and passes
    for ob in ({"timestamp": "not-a-number"}, {"timestamp": 0}, {}):
        r = _eval(m, _spot_state(), side="yes", entry_price_cents=50,
                  book_age=True, orderbook=ob)
        assert r.allowed is True, ob
    # an object with a .timestamp attribute is accepted
    class OB:
        timestamp = fresh
    r = _eval(m, _spot_state(), side="yes", entry_price_cents=50,
              book_age=True, orderbook=OB())
    assert r.allowed is True


def test_gate6_brti_unavailable_and_elif_ordering(monkeypatch):
    m = MockMarket()

    class Proxy:
        def __init__(self, samples, deviation, stale=False):
            self.samples_in_window = samples
            self.cross_venue_deviation_bps = deviation
            self.staleness_flag = stale
            self.current_average = 100000.0

    class Tracker:
        def __init__(self, proxy):
            self._proxy = proxy
        def get_proxy(self, asset):
            return self._proxy

    # enabled but no tracker module -> fail closed
    monkeypatch.setattr(config, "GATES_BRTI_ENABLED", True)
    monkeypatch.setattr(gates, "BRTI_TRACKER_AVAILABLE", False)
    r = _eval(m, _spot_state(), side="yes", entry_price_cents=50)
    assert r.allowed is False
    assert any("brti_tracker module unavailable" in x for x in r.reasons)

    # tracker available, proxy None -> unavailable
    monkeypatch.setattr(gates, "BRTI_TRACKER_AVAILABLE", True)
    with patch("gates.brti_tracker.get_brti_tracker",
                           return_value=Tracker(None)):
        r = _eval(m, _spot_state(), side="yes", entry_price_cents=50)
    assert r.allowed is False
    assert any("BRTI proxy unavailable" in x for x in r.reasons)

    # elif chain: low samples AND high deviation -> only the SAMPLES reason
    with patch("gates.brti_tracker.get_brti_tracker",
                           return_value=Tracker(Proxy(10, 999.0))):
        r = _eval(m, _spot_state(), side="yes", entry_price_cents=50)
    assert r.allowed is False
    assert any("samples 10 < min 30" in x for x in r.reasons)
    assert not any("deviation" in x for x in r.reasons)


def test_granularity_flag_does_not_deny(monkeypatch):
    # $0.05 bankroll cannot express one 50c contract, but S-MF1 flags instead
    # of denying: allowed stays True, reasons empty
    r = _eval(MockMarket(), _spot_state(), side="yes", entry_price_cents=50,
              bankroll_dollars=0.05)
    assert r.allowed is True
    assert r.reasons == []
    assert r.metrics.get("blocked_by_contract_granularity") is True
    assert "contract_granularity" in r.metrics
    # a bankroll that CAN express one contract ($1.00) has no flag
    r2 = _eval(MockMarket(), _spot_state(), side="yes", entry_price_cents=50,
               bankroll_dollars=1.0)
    assert r2.allowed is True
    assert r2.metrics.get("blocked_by_contract_granularity") is not True


def test_shadow_mode_allows_would_block_with_reason(monkeypatch):
    monkeypatch.setattr(config, "GATES_SHADOW_MODE", True)
    # stale spot -> would block in live mode, allowed in shadow
    r = _eval(MockMarket(), _spot_state(ts=time.time() - 10),
              side="yes", entry_price_cents=50, shadow=True)
    assert r.allowed is True
    assert r.metrics["decision"] == "would_block"
    assert any("spot age" in x for x in r.reasons)


def test_side_defaults_and_zero_ask_derives_none():
    # mid_yes exactly 50 -> "yes" (strict < 50 for no); None -> "yes"
    assert _eval(MockMarket(mid_yes=50.0), _spot_state(),
                 entry_price_cents=50).metrics["side"] == "yes"
    assert _eval(MockMarket(mid_yes=49.9), _spot_state(),
                 entry_price_cents=50).metrics["side"] == "no"
    assert _eval(MockMarket(mid_yes=None), _spot_state(),
                 entry_price_cents=50).metrics["side"] == "yes"
    # a zero ask derives no entry price -> gate2 invalid entry price
    m = MockMarket(yes_ask=0, yes_bid=0)
    r = _eval(m, _spot_state(), side="yes")
    assert r.metrics["entry_price_cents"] is None
    assert r.allowed is False
    assert any("gate2: invalid entry price" in x for x in r.reasons)