#!/usr/bin/env python3
"""GAP100-02: Unit tests for crossvenue.py.

DRY-only, pure/mocked fixtures - no live network, keys, services, or
production source edits. Tests cover Rung, Ladder, Deviation dataclasses,
parse_kalshi_event, parse_pm_slug, fetch_kalshi_ladder, to_cdf, compare,
compute_kl_divergence, UpDownMatch, parse_kalshi_15m_event,
parse_poly_us_updown_15m_slug, match_updown_15m, and helper functions
(_f, _strike_from_pm, _interp, _et_offset_hours, to_utc, _utc_to_naive_et,
_median_strike).
"""

import json
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

sys.path.insert(0, "/opt/HydrogenBot")

import crossvenue as cv  # noqa: E402


# =====================================================================
# Module constants
# =====================================================================

class TestConstants:
    def test_kalshi_base(self):
        assert cv.KALSHI_BASE == "https://external-api.kalshi.com/trade-api/v2"

    def test_gamma_base(self):
        assert cv.GAMMA_BASE == "https://gamma-api.polymarket.com"

    def test_assets(self):
        assert cv.ASSETS == {"bitcoin": "BTC", "btc": "BTC",
                             "ethereum": "ETH", "eth": "ETH"}

    def test_max_spread(self):
        assert cv.MAX_SPREAD == 0.08

    def test_months(self):
        assert cv._MONTHS["JAN"] == 1
        assert cv._MONTHS["DEC"] == 12


# =====================================================================
# _f
# =====================================================================

class TestF:
    def test_valid_float(self):
        assert cv._f("0.45") == 0.45

    def test_valid_int(self):
        assert cv._f(5) == 5.0

    def test_none_default(self):
        assert cv._f(None) is None

    def test_empty_default(self):
        assert cv._f("") is None

    def test_invalid_default(self):
        assert cv._f("abc") is None

    def test_custom_default(self):
        assert cv._f("abc", default=42.0) == 42.0


# =====================================================================
# Rung
# =====================================================================

class TestRung:
    def test_construction(self):
        r = cv.Rung(strike=100.0, mid=0.5, bid=0.49, ask=0.51,
                    ticker="T", rules="R")
        assert r.strike == 100.0
        assert r.mid == 0.5
        assert r.bid == 0.49
        assert r.ask == 0.51
        assert r.ticker == "T"
        assert r.rules == "R"

    def test_spread(self):
        r = cv.Rung(strike=100.0, mid=0.5, bid=0.49, ask=0.51)
        assert r.spread == pytest.approx(0.02)

    def test_spread_none(self):
        r = cv.Rung(strike=100.0, mid=0.5)
        assert r.spread is None

    def test_defaults(self):
        r = cv.Rung(strike=1.0, mid=0.3)
        assert r.bid is None
        assert r.ask is None
        assert r.ticker == ""
        assert r.rules == ""

    def test_is_dataclass(self):
        from dataclasses import is_dataclass
        assert is_dataclass(cv.Rung)


# =====================================================================
# Ladder
# =====================================================================

class TestLadder:
    def test_construction(self):
        r = cv.Rung(strike=100.0, mid=0.5)
        l = cv.Ladder(venue="kalshi", asset="BTC",
                      expiry_et=datetime(2026, 11, 5, 21, 0),
                      rungs=[r], label="KXBTCD-26NOV0521")
        assert l.venue == "kalshi"
        assert l.asset == "BTC"
        assert len(l.rungs) == 1
        assert l.label == "KXBTCD-26NOV0521"

    def test_ok_property(self):
        # Less than 3 rungs -> not ok
        l = cv.Ladder(venue="kalshi", asset="BTC",
                      expiry_et=datetime(2026, 11, 5, 21, 0),
                      rungs=[cv.Rung(strike=100.0, mid=0.5),
                             cv.Rung(strike=110.0, mid=0.4)])
        assert l.ok is False

        # 3+ rungs -> ok
        l2 = cv.Ladder(venue="kalshi", asset="BTC",
                       expiry_et=datetime(2026, 11, 5, 21, 0),
                       rungs=[cv.Rung(strike=100.0, mid=0.5),
                              cv.Rung(strike=110.0, mid=0.4),
                              cv.Rung(strike=120.0, mid=0.3)])
        assert l2.ok is True

    def test_sorted_rungs(self):
        l = cv.Ladder(venue="kalshi", asset="BTC",
                      expiry_et=datetime(2026, 11, 5, 21, 0),
                      rungs=[
                          cv.Rung(strike=120.0, mid=0.3),
                          cv.Rung(strike=100.0, mid=0.5),
                          cv.Rung(strike=110.0, mid=0.4),
                      ])
        sr = l.sorted_rungs()
        assert [r.strike for r in sr] == [100.0, 110.0, 120.0]

    def test_sorted_rungs_filters_invalid_mid(self):
        l = cv.Ladder(venue="kalshi", asset="BTC",
                      expiry_et=datetime(2026, 11, 5, 21, 0),
                      rungs=[
                          cv.Rung(strike=100.0, mid=0.0),  # invalid mid
                          cv.Rung(strike=110.0, mid=1.0),  # invalid mid
                          cv.Rung(strike=120.0, mid=0.4),
                          cv.Rung(strike=130.0, mid=0.5),
                          cv.Rung(strike=140.0, mid=0.6),
                      ])
        sr = l.sorted_rungs()
        assert [r.strike for r in sr] == [120.0, 130.0, 140.0]

    def test_sorted_rungs_filters_wide_spread(self):
        l = cv.Ladder(venue="kalshi", asset="BTC",
                      expiry_et=datetime(2026, 11, 5, 21, 0),
                      rungs=[
                          cv.Rung(strike=100.0, mid=0.5, bid=0.49, ask=0.51),
                          cv.Rung(strike=110.0, mid=0.4, bid=0.2, ask=1.0),  # wide spread
                          cv.Rung(strike=120.0, mid=0.3),
                      ])
        sr = l.sorted_rungs(max_spread=0.08)
        assert [r.strike for r in sr] == [100.0, 120.0]

    def test_sorted_rungs_no_max_spread(self):
        l = cv.Ladder(venue="kalshi", asset="BTC",
                      expiry_et=datetime(2026, 11, 5, 21, 0),
                      rungs=[
                          cv.Rung(strike=100.0, mid=0.5, bid=0.49, ask=0.51),
                          cv.Rung(strike=110.0, mid=0.4, bid=0.2, ask=1.0),
                      ])
        sr = l.sorted_rungs(max_spread=None)
        assert [r.strike for r in sr] == [100.0, 110.0]


# =====================================================================
# Deviation
# =====================================================================

class TestDeviation:
    def test_construction(self):
        d = cv.Deviation(strike=100.0, kalshi_mid=0.45, poly_mid=0.50)
        assert d.strike == 100.0
        assert d.kalshi_mid == 0.45
        assert d.poly_mid == 0.50

    def test_cents(self):
        # Kalshi cheaper than Poly -> positive cents
        d = cv.Deviation(strike=100.0, kalshi_mid=0.45, poly_mid=0.50)
        assert d.cents == pytest.approx(5.0)

        # Kalshi more expensive -> negative cents
        d2 = cv.Deviation(strike=100.0, kalshi_mid=0.55, poly_mid=0.50)
        assert d2.cents == pytest.approx(-5.0)

    def test_is_dataclass(self):
        from dataclasses import is_dataclass
        assert is_dataclass(cv.Deviation)


# =====================================================================
# parse_kalshi_event
# =====================================================================

class TestParseKalshiEvent:
    def test_daily_ticker(self):
        asset, dt = cv.parse_kalshi_event("KXBTCD-26NOV0521")
        assert asset == "BTC"
        assert dt == datetime(2026, 11, 5, 21, 0)

    def test_15m_ticker(self):
        asset, dt = cv.parse_kalshi_event("KXBTC15M-26NOV052245")
        assert asset == "BTC"
        assert dt == datetime(2026, 11, 5, 22, 45)

    def test_eth(self):
        asset, dt = cv.parse_kalshi_event("KXETHD-26DEC2523")
        assert asset == "ETH"
        assert dt == datetime(2026, 12, 25, 23, 0)

    def test_sol(self):
        asset, dt = cv.parse_kalshi_event("KXSOLD-26JAN1500")
        assert asset == "SOL"
        assert dt == datetime(2026, 1, 15, 0, 0)

    def test_invalid(self):
        assert cv.parse_kalshi_event("") is None
        assert cv.parse_kalshi_event("garbage") is None
        assert cv.parse_kalshi_event("KXBAD-26NOV0521") is None

    def test_none(self):
        assert cv.parse_kalshi_event(None) is None


# =====================================================================
# parse_pm_slug
# =====================================================================

class TestParsePmSlug:
    def test_updown_15m(self):
        asset, dt = cv.parse_pm_slug("cpc-btc-updown-15m-2026-11-21-1930z")
        assert asset == "BTC"
        # start 19:30 UTC + 15min = 19:45 UTC -> 14:45 ET (Nov, EST -5)
        assert dt == datetime(2026, 11, 21, 14, 45)

    def test_daily_with_hour(self):
        asset, dt = cv.parse_pm_slug("bitcoin-above-on-november-5-2026-1pm-et")
        assert asset == "BTC"
        assert dt == datetime(2026, 11, 5, 13, 0)

    def test_daily_no_hour(self):
        asset, dt = cv.parse_pm_slug("bitcoin-above-on-november-5-2026")
        assert asset == "BTC"
        assert dt == datetime(2026, 11, 5, 23, 59)

    def test_eth(self):
        asset, dt = cv.parse_pm_slug("ethereum-above-on-december-25-2026-12pm-et")
        assert asset == "ETH"
        assert dt == datetime(2026, 12, 25, 12, 0)

    def test_invalid(self):
        assert cv.parse_pm_slug("") is None
        assert cv.parse_pm_slug("garbage") is None
        assert cv.parse_pm_slug(None) is None


# =====================================================================
# fetch_kalshi_ladder
# =====================================================================

class TestFetchKalshiLadder:
    def test_parse_failure(self):
        assert cv.fetch_kalshi_ladder("garbage") is None

    def test_http_success(self):
        parsed = ("BTC", datetime(2026, 11, 5, 21, 0))
        with patch.object(cv, "parse_kalshi_event", return_value=parsed), \
             patch.object(cv.requests, "get") as mock_get:
            class Resp:
                def raise_for_status(self): pass
                def json(self):
                    return {"markets": [
                        {"strike_type": "greater", "floor_strike": 100000,
                         "yes_bid_dollars": "0.49", "yes_ask_dollars": "0.51",
                         "last_price_dollars": "0.50",
                         "ticker": "KXBTCD-26NOV0521-Y",
                         "rules_primary": "rules text here"},
                    ]}
            mock_get.return_value = Resp()
            ladder = cv.fetch_kalshi_ladder("KXBTCD-26NOV0521")
            assert ladder is not None
            assert ladder.asset == "BTC"
            assert len(ladder.rungs) == 1
            assert ladder.rungs[0].strike == 100000.0
            assert ladder.rungs[0].mid == 0.5

    def test_http_429_retries(self):
        parsed = ("BTC", datetime(2026, 11, 5, 21, 0))
        # Reset module-level fetch budget state
        cv._ladder_window_start = -1
        cv._ladder_fetch_spent = 0.0
        cv._LADDER_CACHE.clear()
        with patch.object(cv, "parse_kalshi_event", return_value=parsed), \
             patch.object(cv.requests, "get") as mock_get, \
             patch.object(cv.time, "sleep"):
            class Resp429:
                status_code = 429
                def raise_for_status(self):
                    raise cv.requests.HTTPError("429", response=self)
            class RespOk:
                def raise_for_status(self): pass
                def json(self):
                    return {"markets": []}
            mock_get.side_effect = [Resp429(), RespOk()]
            ladder = cv.fetch_kalshi_ladder("KXBTCD-26NOV0521")
            assert ladder is not None

    def test_cache_hit(self):
        # First call populates cache, second reuses it
        parsed = ("BTC", datetime(2026, 11, 5, 21, 0))
        ladder = cv.Ladder("kalshi", "BTC", datetime(2026, 11, 5, 21, 0))
        with patch.object(cv, "parse_kalshi_event", return_value=parsed), \
             patch.object(cv, "_fetch_kalshi_ladder_http", return_value=ladder):
            cv._LADDER_CACHE.clear()
            r1 = cv.fetch_kalshi_ladder("KXBTCD-26NOV0521")
            r2 = cv.fetch_kalshi_ladder("KXBTCD-26NOV0521")
            assert r1 is ladder
            assert r2 is ladder
            cv._LADDER_CACHE.clear()


# =====================================================================
# to_cdf
# =====================================================================

class TestToCdf:
    def test_basic(self):
        ladder = cv.Ladder(venue="kalshi", asset="BTC",
                           expiry_et=datetime(2026, 11, 5, 21, 0),
                           rungs=[
                               cv.Rung(strike=100.0, mid=0.8),
                               cv.Rung(strike=110.0, mid=0.5),
                               cv.Rung(strike=120.0, mid=0.2),
                           ])
        result = cv.to_cdf(ladder)
        assert result is not None
        assert len(result) == 3
        assert result[0] == (100.0, 0.8)
        assert result[1] == (110.0, 0.5)
        assert result[2] == (120.0, 0.2)

    def test_too_thin(self):
        ladder = cv.Ladder(venue="kalshi", asset="BTC",
                           expiry_et=datetime(2026, 11, 5, 21, 0),
                           rungs=[cv.Rung(strike=100.0, mid=0.5),
                                  cv.Rung(strike=110.0, mid=0.4)])
        assert cv.to_cdf(ladder) is None

    def test_non_increasing_fix(self):
        # mid increases with strike -> should be clamped down
        ladder = cv.Ladder(venue="kalshi", asset="BTC",
                           expiry_et=datetime(2026, 11, 5, 21, 0),
                           rungs=[
                               cv.Rung(strike=100.0, mid=0.2),
                               cv.Rung(strike=110.0, mid=0.8),  # increases - clamp
                               cv.Rung(strike=120.0, mid=0.5),
                           ])
        result = cv.to_cdf(ladder)
        assert result is not None
        assert result[0][1] == 0.2
        assert result[1][1] == 0.2  # clamped to previous
        assert result[2][1] == 0.2

    def test_clipping(self):
        ladder = cv.Ladder(venue="kalshi", asset="BTC",
                           expiry_et=datetime(2026, 11, 5, 21, 0),
                           rungs=[
                               cv.Rung(strike=100.0, mid=0.9999),
                               cv.Rung(strike=110.0, mid=0.5),
                               cv.Rung(strike=120.0, mid=0.0001),
                           ])
        result = cv.to_cdf(ladder)
        assert result is not None
        assert result[0][1] <= 1 - 1e-4
        assert result[2][1] >= 1e-4


# =====================================================================
# _interp
# =====================================================================

class TestInterp:
    def test_exact(self):
        assert cv._interp(5.0, [1.0, 5.0, 10.0], [10.0, 50.0, 100.0]) == 50.0

    def test_interpolate(self):
        assert cv._interp(5.5, [1.0, 10.0], [0.0, 1.0]) == pytest.approx(0.5)

    def test_below_range(self):
        assert cv._interp(0.0, [1.0, 10.0], [0.0, 1.0]) == 0.0

    def test_above_range(self):
        assert cv._interp(20.0, [1.0, 10.0], [0.0, 1.0]) == 1.0

    def test_same_x(self):
        assert cv._interp(5.0, [5.0, 5.0], [0.0, 1.0]) == 0.0


# =====================================================================
# compare
# =====================================================================

class TestCompare:
    def test_basic(self):
        k = cv.Ladder(venue="kalshi", asset="BTC",
                      expiry_et=datetime(2026, 11, 5, 21, 0),
                      rungs=[cv.Rung(strike=100.0, mid=0.5),
                             cv.Rung(strike=110.0, mid=0.4),
                             cv.Rung(strike=120.0, mid=0.3)])
        p = cv.Ladder(venue="polymarket", asset="BTC",
                      expiry_et=datetime(2026, 11, 5, 21, 0),
                      rungs=[cv.Rung(strike=100.0, mid=0.45),
                             cv.Rung(strike=110.0, mid=0.35),
                             cv.Rung(strike=120.0, mid=0.25)])
        result = cv.compare(k, p)
        assert len(result) == 3
        assert all(isinstance(d, cv.Deviation) for d in result)
        assert result[0].strike == 100.0
        assert result[0].cents == pytest.approx(-5.0)  # (0.45 - 0.50) * 100 = -5

    def test_no_overlap(self):
        k = cv.Ladder(venue="kalshi", asset="BTC",
                      expiry_et=datetime(2026, 11, 5, 21, 0),
                      rungs=[cv.Rung(strike=1000.0, mid=0.5),
                             cv.Rung(strike=1100.0, mid=0.4),
                             cv.Rung(strike=1200.0, mid=0.3)])
        p = cv.Ladder(venue="polymarket", asset="BTC",
                      expiry_et=datetime(2026, 11, 5, 21, 0),
                      rungs=[cv.Rung(strike=100.0, mid=0.5),
                             cv.Rung(strike=110.0, mid=0.4),
                             cv.Rung(strike=120.0, mid=0.3)])
        assert cv.compare(k, p) == []


# =====================================================================
# _strike_from_pm
# =====================================================================

class TestStrikeFromPm:
    def test_group_item_title(self):
        m = {"groupItemTitle": "78,400"}
        assert cv._strike_from_pm(m) == 78400.0

    def test_group_item_title_with_arrows(self):
        m = {"groupItemTitle": "↑ 88,000"}
        assert cv._strike_from_pm(m) == 88000.0

    def test_question_text(self):
        m = {"groupItemTitle": "", "question": "Will BTC be > $50,000?"}
        assert cv._strike_from_pm(m) == 50000.0

    def test_none(self):
        assert cv._strike_from_pm({}) is None
        assert cv._strike_from_pm({"groupItemTitle": "abc"}) is None


# =====================================================================
# _et_offset_hours / to_utc / _utc_to_naive_et
# =====================================================================

class TestTimeUtils:
    def test_et_offset_summer(self):
        # July is EDT (-4)
        assert cv._et_offset_hours(datetime(2026, 7, 15, 12, 0)) == -4

    def test_et_offset_winter(self):
        # January is EST (-5)
        assert cv._et_offset_hours(datetime(2026, 1, 15, 12, 0)) == -5

    def test_to_utc(self):
        utc = cv.to_utc(datetime(2026, 11, 5, 21, 0))  # EST (-5)
        assert utc == datetime(2026, 11, 6, 2, 0, tzinfo=timezone.utc)

    def test_utc_to_naive_et(self):
        utc = datetime(2026, 11, 6, 2, 0, tzinfo=timezone.utc)
        et = cv._utc_to_naive_et(utc)
        assert et == datetime(2026, 11, 5, 21, 0)

    def test_round_trip(self):
        original = datetime(2026, 7, 15, 14, 30)
        utc = cv.to_utc(original)
        back = cv._utc_to_naive_et(utc)
        assert back == original


# =====================================================================
# UpDownMatch
# =====================================================================

class TestUpDownMatch:
    def test_construction(self):
        m = cv.UpDownMatch(
            kalshi_event="KXBTC15M-26NOV210730",
            kalshi_yes_mid=0.55,
            kalshi_no_mid=0.45,
            polymarket_slug="cpc-btc-updown-15m-2026-11-21-0730z",
            poly_up_mid=0.52,
            poly_down_mid=0.48,
            asset="BTC",
            window_start_et=datetime(2026, 11, 21, 7, 15),
            window_end_et=datetime(2026, 11, 21, 7, 30),
            minutes_left=15.0,
            deviation_cents=3.0,
            basis_risk_bps=5.0,
            tie_rule_risk=True,
        )
        assert m.kalshi_event == "KXBTC15M-26NOV210730"
        assert m.deviation_cents == 3.0
        assert m.asset == "BTC"

    def test_is_dataclass(self):
        from dataclasses import is_dataclass
        assert is_dataclass(cv.UpDownMatch)


# =====================================================================
# parse_kalshi_15m_event
# =====================================================================

class TestParseKalshi15mEvent:
    def test_basic(self):
        asset, start, end = cv.parse_kalshi_15m_event("KXBTC15M-26NOV210730")
        assert asset == "BTC"
        assert start == datetime(2026, 11, 21, 7, 15)
        assert end == datetime(2026, 11, 21, 7, 30)

    def test_invalid(self):
        assert cv.parse_kalshi_15m_event("garbage") is None
        assert cv.parse_kalshi_15m_event(None) is None

    def test_none_minutes(self):
        # HHMM with only hour (no minutes) -> minute = 0
        asset, start, end = cv.parse_kalshi_15m_event("KXBTC15M-26NOV210700")
        assert asset == "BTC"
        assert end == datetime(2026, 11, 21, 7, 0)  # window_end = HHMM time
        assert start == datetime(2026, 11, 21, 6, 45)  # window_start = end - 15min


# =====================================================================
# parse_poly_us_updown_15m_slug
# =====================================================================

class TestParsePolyUsUpdown15mSlug:
    def test_basic(self):
        asset, start, end = cv.parse_poly_us_updown_15m_slug(
            "cpc-btc-updown-15m-2026-11-20-1530z")
        assert asset == "BTC"
        # 15:30 UTC - 5h = 10:30 ET (Nov = EST)
        assert start == datetime(2026, 11, 20, 10, 30)
        assert end == datetime(2026, 11, 20, 10, 45)

    def test_invalid(self):
        assert cv.parse_poly_us_updown_15m_slug("garbage") is None
        assert cv.parse_poly_us_updown_15m_slug(None) is None


# =====================================================================
# median_strike
# =====================================================================

class TestMedianStrike:
    def test_basic(self):
        rows = [
            {"strike": 100.0, "kalshi": 0.9},
            {"strike": 110.0, "kalshi": 0.4},
        ]
        # p0=0.9 >= 0.5 >= 0.4=p1, interpolate: 100 + (0.9-0.5)/(0.9-0.4) * 10 = 108
        assert cv._median_strike(rows, "kalshi") == 108.0

    def test_nan(self):
        rows = [{"strike": 100.0, "kalshi": 0.4}]
        result = cv._median_strike(rows, "kalshi")
        assert result != result  # NaN


# =====================================================================
# compute_kl_divergence
# =====================================================================

class TestComputeKlDivergence:
    def test_unavailable(self):
        # kl_tools not available -> returns []
        assert cv.compute_kl_divergence(cv.Ladder("k", "BTC", datetime(2026, 1, 1)),
                                        cv.Ladder("p", "BTC", datetime(2026, 1, 1))) == []
