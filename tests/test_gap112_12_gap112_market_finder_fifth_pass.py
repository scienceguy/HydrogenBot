"""GAP112-12 FIFTH-pass edge audit: market_finder.py (630 lines).

Existing coverage mapped first by grepping every suite that touches this
module: tests/test_gap105_04_gap105_market_finder_second_pass.py (27 tests:
helper basics - _q magnitude dispatch, _price_field invalid-dollars-no-
fallback, _parse_market_prices size-key fallbacks, _build clamps/strike
fallback/orderbook-asks/bid-history, _fetch_orderbook errors,
_fetch_series_markets retries/filters/minutes/hedge/mid, _maker_entry_price
boundaries, _MarketResult, pool singleton, find_active_markets early-skip/
batch-fallback/missing-entries/allow_no_buys/series-cap/max-hedge),
tests/test_gap110_21_gap110_market_finder_fourth_pass.py (~60 tests: dense
helper edges - _settle_yes_cents schema precedence, _parse_api_time string
formats, _dollars_to_cents neg/huge/boundary, _q scientific notation,
_price_field both-missing/both-invalid, _parse_market_prices empty/mixed,
_build strike-fallback-chain/strike_type/orderbook-derive-asks/bid-history,
_fetch_orderbook API+generic errors, _fetch_series_markets status-case/
close-None/minutes 0+15.5/hedge-ya0/dedupe-thread, _maker_entry_price
spread>1/==1/98-99 clamp/string/nan-inf-crossed->None, _MarketResult, and
TestFindActiveMarketsFlow early-skip/batch-fallback/missing-batch-entries/
allow-no-buys), tests/test_market_finder.py TestMarketInfo (mid_yes with
missing bid/ask/no quotes, skew, spread), test_market_finder_gap8.py and
test_market_finder_pace_gap4.py (smoke + read-only), and
tests/test_gap45_01_gap45_market_finder_discovery_criteria.py (criteria).

Checked and already pinned - NOT duplicated here:
- MarketInfo mid_yes/mid_no/skew/spread/compute_mid property edges
  (test_market_finder.py TestMarketInfo: missing bid/ask/no quotes,
  skew, spread).
- _maker_entry_price nan/inf/crossed/out-of-range -> None (gap110_21).
- _fetch_series_markets minutes_left 0/15.5, status case, close_time None,
  hedge ya=0, dedupe thread safety (gap110_21).
- _parse_api_time valid/invalid STRINGS and the falsy-non-string None
  (gap110_21 / gap105_04) - but NOT the truthy non-string crash, see T3.

Filled gaps in this file (all verified by direct execution before writing):
1. Non-finite STRING inputs crash with an uncaught OverflowError: the except
   clauses in _dollars_to_cents/_q/_settle_yes_cents catch only (ValueError,
   TypeError), so "inf"/"Infinity"/"1e400"/"-inf" raise OverflowError
   (int(round(inf)) ), while "nan" is safely 0/None (int(nan) raises
   ValueError, which IS caught) - a real inf/nan asymmetry, and the crash
   reaches _price_field/_parse_market_prices, i.e. a market row with such a
   dollar string would abort the finder cycle (T1/T2).
2. _parse_api_time on a TRUTHY non-string non-empty value (int 123, float
   1.5, list, dict) raises AttributeError ('int' object has no attribute
   'replace') - only ValueError/TypeError are caught. NOTE: the fourth-pass
   test_non_string_returns_none_tripwire asserts None for 123 and is RED
   (it raises); this file pins the true behavior. Falsy non-strings (0/""/
   {}/[]/False) still return None, datetime returns None (positional
   .replace -> TypeError -> caught), valid/invalid strings still behave
   (T3).
3. _build with a non-numeric floor_strike ("abc") raises ValueError from
   float(strike_val) - a str type crash in the strike chain; a valid numeric
   string ("105") works, and floor_strike None falls through to strike
   (T4).
4. _build with a nan price in the ORDERBOOK silently clamps to 100 with NO
   "Clamped" warning: nan comparisons are False so it skips the warning
   list, but the final max(0, min(100, v)) forces 100 (min(100, nan) ==
   100) - a silent clamp, while inf DOES log "yes_bid=inf->100" (T5a/T5b).
5. _build with a nan strike survives without crash (nan strike propagates,
   no float() guard) (T6).
6. _fetch_series_markets: an empty list and None both return ([], [], 0)
   and do NOT increment counters.fetched - the `if not markets` early
   return sits before the increment, so "fetched 0 markets" and "fetch
   failed entirely" are indistinguishable to the funnel counters (T7).

Pure/mocked fixtures: no network, no keys, no live services, no real API
calls (a FakeClient stands in for the series fetch). DRY only. ASCII only.
No production edits.
"""

from __future__ import annotations

import logging

import pytest

import market_finder as mf


# ---------------------------------------------------------------------------
# T1/T2: non-finite STRING inputs (inf crashes, nan is safe)
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("bad", ["inf", "Infinity", "1e400", "-inf"])
def test_non_finite_string_dollar_fields_raise_uncaught_overflow_error(bad):
    """The except clauses catch only (ValueError, TypeError), so an infinite
    float from the string -> int(round(inf)) raises OverflowError, uncaught.
    This reaches _price_field/_parse_market_prices, so a market row with such
    a dollar string would abort the finder cycle."""
    with pytest.raises(OverflowError):
        mf._dollars_to_cents(bad)
    with pytest.raises(OverflowError):
        mf._q(bad)
    with pytest.raises(OverflowError):
        mf._settle_yes_cents({"settlement_value_dollars": bad})
    with pytest.raises(OverflowError):
        mf._price_field({"yes_bid_dollars": bad, "yes_bid": 50},
                        "yes_bid_dollars", "yes_bid")
    with pytest.raises(OverflowError):
        mf._parse_market_prices({"yes_bid_dollars": bad})


def test_non_finite_nan_is_safe_zero_asymmetry_vs_inf():
    """'nan' is caught (int(nan) raises ValueError, which the except
    clauses handle) -> 0/None, while 'inf' is NOT caught -> OverflowError.
    The inf/nan asymmetry is pinned, not smoothed over."""
    assert mf._dollars_to_cents("nan") == 0
    assert mf._q("nan") == 0
    assert mf._settle_yes_cents({"settlement_value_dollars": "nan"}) is None


# ---------------------------------------------------------------------------
# T3: _parse_api_time truthy non-string crash (the fourth-pass tripwire is red)
# ---------------------------------------------------------------------------

def test_parse_api_time_truthy_non_string_raises_attribute_error():
    """A truthy non-string non-empty value (int/float/list/dict) has no
    .replace, so AttributeError escapes (only ValueError/TypeError are
    caught). The fourth-pass test_non_string_returns_none_tripwire asserts
    None for 123 and is RED - this pins the true behavior. Falsy non-strings
    still return None, and datetime returns None (positional .replace ->
    TypeError -> caught)."""
    for v in (123, 1.5, ["x"], {"a": 1}):
        with pytest.raises(AttributeError):
            mf._parse_api_time(v)
    for v in (0, "", {}, [], False):
        assert mf._parse_api_time(v) is None
    # datetime is not a string: positional .replace raises TypeError -> None
    assert mf._parse_api_time(__import__("datetime").datetime(2026, 1, 1)) is None
    # string behavior unchanged: invalid -> None, valid parses
    assert mf._parse_api_time("not-a-time") is None
    from datetime import timezone
    parsed = mf._parse_api_time("2026-01-01T00:00:00Z")
    assert parsed is not None and parsed.year == 2026 and parsed.tzinfo is not None


# ---------------------------------------------------------------------------
# T4: _build non-numeric floor_strike ValueError, valid string works
# ---------------------------------------------------------------------------

def test_build_floor_strike_non_numeric_raises_value_error_valid_string_ok():
    """float(strike_val) on a non-numeric floor_strike ('abc') raises
    ValueError - a str type crash in the strike chain. A valid numeric
    string works, and floor_strike None falls through to strike."""
    ct = __import__("datetime").datetime.now(__import__("datetime").timezone.utc)
    with pytest.raises(ValueError):
        mf._build({"ticker": "T", "floor_strike": "abc"}, "S", ct, 5.0, {}).strike
    assert mf._build({"ticker": "T", "floor_strike": "105"}, "S", ct, 5.0, {}).strike == 105.0
    assert mf._build({"ticker": "T", "floor_strike": None, "strike": "107"},
                     "S", ct, 5.0, {}).strike == 107.0


# ---------------------------------------------------------------------------
# T5a/T5b: orderbook nan silently -> 100 with no warning; inf logs it
# ---------------------------------------------------------------------------

def test_build_orderbook_nan_price_silently_clamped_to_100_no_warning(caplog):
    """A nan orderbook price skips the `clamped` warning list (nan
    comparisons are False) but the final max(0, min(100, nan)) == 100 - a
    silent clamp with no warning log, unlike inf which logs
    'yes_bid=inf->100'."""
    ct = __import__("datetime").datetime.now(__import__("datetime").timezone.utc)
    with caplog.at_level(logging.WARNING, logger="market_finder"):
        caplog.clear()
        info = mf._build({"ticker": "T", "yes_bid_dollars": "0.5",
                          "yes_ask_dollars": "0.5"},
                         "S", ct, 5.0, {"yes": [[float("nan"), 5]], "no": []})
        assert info.yes_bid == 100
        assert not any("Clamped" in r.getMessage() for r in caplog.records)


def test_build_orderbook_inf_price_clamped_to_100_with_warning(caplog):
    """The inf twin: inf > 100 so it IS logged ('yes_bid=inf->100') and
    clamped to 100 - the contrast with the silent nan case (T5a)."""
    ct = __import__("datetime").datetime.now(__import__("datetime").timezone.utc)
    with caplog.at_level(logging.WARNING, logger="market_finder"):
        caplog.clear()
        info = mf._build({"ticker": "T", "yes_bid_dollars": "0.5",
                          "yes_ask_dollars": "0.5"},
                         "S", ct, 5.0, {"yes": [[float("inf"), 5]], "no": []})
        assert info.yes_bid == 100
        assert any("Clamped" in r.getMessage() and "inf" in r.getMessage()
                   for r in caplog.records)


# ---------------------------------------------------------------------------
# T6: _build nan strike survives without crash
# ---------------------------------------------------------------------------

def test_build_nan_strike_survives_without_crash():
    """No float() guard on the strike: a nan strike propagates silently
    (no crash, no warning) - the strike is not validated like prices."""
    ct = __import__("datetime").datetime.now(__import__("datetime").timezone.utc)
    info = mf._build({"ticker": "T", "strike": float("nan")}, "S", ct, 5.0, {})
    assert info.strike != info.strike  # nan, no crash


# ---------------------------------------------------------------------------
# T7: _fetch_series_markets empty list vs None - total 0, fetched NOT incremented
# ---------------------------------------------------------------------------

class _FakeClient:
    def __init__(self, markets):
        self.markets = markets

    def get_markets(self, **kw):
        return self.markets


def test_fetch_series_markets_empty_list_and_none_return_zero_without_counting_fetched():
    """`if not markets: return [], [], 0` sits BEFORE counters.fetched +=
    len(markets), so an empty response and a total failure both give total 0
    with fetched left 0 - the funnel counters cannot distinguish them."""
    import threading
    from datetime import datetime, timezone

    now = datetime.now(timezone.utc)
    for mk in ([], None):
        counters = mf.FinderCounters()
        mains, hedges, total = mf._fetch_series_markets(
            _FakeClient(mk), "S", now, 0, 100, 50, 0, 100,
            set(), threading.Lock(), counters)
        assert mains == [] and hedges == [] and total == 0
        assert counters.fetched == 0  # early return precedes the increment