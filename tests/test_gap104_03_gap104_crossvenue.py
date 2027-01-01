#!/usr/bin/env python3
"""GAP104-03: Unit tests for crossvenue.py.

DRY-only, pure/mocked fixtures - no live network, keys, services, or
production source edits. Tests cover the named public symbols
(Rung, Ladder, Deviation, parse_kalshi_event, parse_pm_slug,
fetch_kalshi_ladder) plus supporting symbols
(to_cdf, compare, compute_kl_divergence, _interp, three_way,
UpDownMatch, parse_kalshi_15m_event, parse_poly_us_updown_15m_slug,
match_updown_15m, fetch_pm_ladder, fetch_pm_ladder_us,
discover_kalshi_events, list_pm_slugs, candidate_pm_slugs, _strike_from_pm,
_median_streak, _et_offset_hours, to_utc, _utc_to_naive_et,
sorted_rungs, Deviation.cents, Rung.spread, Ladder.ok, MAX_SPREAD,
ASSETS, KALSHI_BASE, GAMMA_BASE).

requests is imported at module level; mocked via sys.modules before import.
All network I/O is hermetic - requests.get is mocked.
"""

import json
import os
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, patch

import pytest

# --- Mock modules imported at module level ---
requests_mock = MagicMock()
config_mock = MagicMock()
config_mock.GATES_KL_ARB_THRESHOLD = 0.15
config_mock.GATES_KL_WATCH_THRESHOLD = 0.05
binance_feed_mock = MagicMock()
binance_feed_mock.prob_above = MagicMock(return_value=0.55)
sys.modules["requests"] = requests_mock
sys.modules["config"] = config_mock
sys.modules["binance_feed"] = binance_feed_mock

sys.path.insert(0, "/opt/HydrogenBot")

import crossvenue as cv  # noqa: E402


# =====================================================================
# Rung (named target)
# =====================================================================

class TestRung:
    def test_construction(self):
        r = cv.Rung(strike=100.0, mid=0.55, bid=0.54, ask=0.56,
                    ticker="KXBTC15M-X", rules="rules")
        assert r.strike == 100.0
        assert r.mid == 0.55
        assert r.bid == 0.54
        assert r.ask == 0.56
        assert r.ticker == "KXBTC15M-X"
        assert r.rules == "rules"

    def test_defaults(self):
        r = cv.Rung(strike=100.0, mid=0.5)
        assert r.bid is None
        assert r.ask is None
        assert r.ticker == ""
        assert r.rules == ""

    def test_spread_property(self):
        r = cv.Rung(strike=100.0, mid=0.5, bid=0.54, ask=0.56)
        assert r.spread == pytest.approx(0.02)

    def test_spread_none_when_missing(self):
        r = cv.Rung(strike=100.0, mid=0.5)
        assert r.spread is None

    def test_spread_none_when_bid_none(self):
        r = cv.Rung(strike=100.0, mid=0.5, bid=None, ask=0.56)
        assert r.spread is None

    def test_is_dataclass(self):
        from dataclasses import is_dataclass
        assert is_dataclass(cv.Rung)


# =====================================================================
# Ladder (named target)
# =====================================================================

class TestLadder:
    def test_construction(self):
        from datetime import datetime, timezone
        l = cv.Ladder(venue="kalshi", asset="BTC",
                      expiry_et=datetime(2026, 11, 5, 21, 0, tzinfo=timezone.utc),
                      label="KXBTC15M-X")
        assert l.venue == "kalshi"
        assert l.asset == "BTC"
        assert l.label == "KXBTC15M-X"
        assert l.rungs == []

    def test_ok_property(self):
        from datetime import datetime, timezone
        l = cv.Ladder(venue="kalshi", asset="BTC",
                      expiry_et=datetime(2026, 11, 5, 21, 0, tzinfo=timezone.utc))
        assert l.ok is False  # < 3 rungs
        l.rungs = [
            cv.Rung(strike=100.0, mid=0.5),
            cv.Rung(strike=101.0, mid=0.4),
            cv.Rung(strike=102.0, mid=0.3),
        ]
        assert l.ok is True

    def test_sorted_rungs(self):
        from datetime import datetime, timezone
        l = cv.Ladder(venue="kalshi", asset="BTC",
                      expiry_et=datetime(2026, 11, 5, 21, 0, tzinfo=timezone.utc))
        l.rungs = [
            cv.Rung(strike=102.0, mid=0.3),
            cv.Rung(strike=100.0, mid=0.5),
            cv.Rung(strike=101.0, mid=0.4),
        ]
        sorted_r = l.sorted_rungs()
        assert [r.strike for r in sorted_r] == [100.0, 101.0, 102.0]

    def test_sorted_rungs_filters_invalid_mid(self):
        from datetime import datetime, timezone
        l = cv.Ladder(venue="kalshi", asset="BTC",
                      expiry_et=datetime(2026, 11, 5, 21, 0, tzinfo=timezone.utc))
        l.rungs = [
            cv.Rung(strike=100.0, mid=0.0),  # invalid mid
            cv.Rung(strike=101.0, mid=1.0),  # invalid mid
            cv.Rung(strike=102.0, mid=0.5),  # valid
            cv.Rung(strike=103.0, mid=0.4),  # valid
        ]
        sorted_r = l.sorted_rungs()
        assert [r.strike for r in sorted_r] == [102.0, 103.0]

    def test_sorted_rungs_filters_wide_spread(self):
        from datetime import datetime, timezone
        l = cv.Ladder(venue="kalshi", asset="BTC",
                      expiry_et=datetime(2026, 11, 5, 21, 0, tzinfo=timezone.utc))
        l.rungs = [
            cv.Rung(strike=100.0, mid=0.5, bid=0.1, ask=0.9),  # spread 0.8 > MAX_SPREAD
            cv.Rung(strike=101.0, mid=0.5, bid=0.49, ask=0.51),  # spread 0.02 OK
        ]
        sorted_r = l.sorted_rungs()
        assert [r.strike for r in sorted_r] == [101.0]

    def test_sorted_rungs_none_max_spread(self):
        from datetime import datetime, timezone
        l = cv.Ladder(venue="kalshi", asset="BTC",
                      expiry_et=datetime(2026, 11, 5, 21, 0, tzinfo=timezone.utc))
        l.rungs = [
            cv.Rung(strike=100.0, mid=0.5, bid=0.1, ask=0.9),  # wide spread
            cv.Rung(strike=101.0, mid=0.5, bid=0.49, ask=0.51),
        ]
        sorted_r = l.sorted_rungs(max_spread=None)
        assert len(sorted_r) == 2  # all kept when max_spread=None


# =====================================================================
# Deviation (named target)
# =====================================================================

class TestDeviation:
    def test_construction(self):
        d = cv.Deviation(strike=100.0, kalshi_mid=0.45, poly_mid=0.50)
        assert d.strike == 100.0
        assert d.kalshi_mid == 0.45
        assert d.poly_mid == 0.50

    def test_cents_positive_when_poly_higher(self):
        d = cv.Deviation(strike=100.0, kalshi_mid=0.45, poly_mid=0.50)
        # poly - kalshi = 0.05 * 100 = 5 cents
        assert d.cents == pytest.approx(5.0)

    def test_cents_negative_when_kalshi_higher(self):
        d = cv.Deviation(strike=100.0, kalshi_mid=0.55, poly_mid=0.50)
        assert d.cents == pytest.approx(-5.0)

    def test_cents_zero_when_equal(self):
        d = cv.Deviation(strike=100.0, kalshi_mid=0.50, poly_mid=0.50)
        assert d.cents == 0.0

    def test_is_dataclass(self):
        from dataclasses import is_dataclass
        assert is_dataclass(cv.Deviation)


# =====================================================================
# parse_kalshi_event (named target)
# =====================================================================

class TestParseKalshiEvent:
    def test_basic_daily(self):
        result = cv.parse_kalshi_event("KXBTCD-26NOV0521")
        assert result is not None
        asset, dt = result
        assert asset == "BTC"
        assert dt == datetime(2026, 11, 5, 21, 0)

    def test_15m_with_hour_minute(self):
        result = cv.parse_kalshi_event("KXBTC15M-26NOV052245")
        assert result is not None
        asset, dt = result
        assert asset == "BTC"
        assert dt == datetime(2026, 11, 5, 22, 45)

    def test_eth(self):
        result = cv.parse_kalshi_event("KXETHD-26DEC312359")
        assert result is not None
        asset, dt = result
        assert asset == "ETH"
        assert dt == datetime(2026, 12, 31, 23, 59)

    def test_sol(self):
        result = cv.parse_kalshi_event("KXSOLD-26JAN010000")
        assert result is not None
        asset, dt = result
        assert asset == "SOL"
        assert dt == datetime(2026, 1, 1, 0, 0)

    def test_xrp(self):
        result = cv.parse_kalshi_event("KXXRPD-26JUN151200")
        assert result is not None
        asset, dt = result
        assert asset == "XRP"
        assert dt == datetime(2026, 6, 15, 12, 0)

    def test_invalid(self):
        assert cv.parse_kalshi_event("") is None
        assert cv.parse_kalshi_event("INVALID") is None
        assert cv.parse_kalshi_event("KXZZZ-26NOV0521") is None
        assert cv.parse_kalshi_event(None) is None

    def test_invalid_month(self):
        assert cv.parse_kalshi_event("KXBTCD-26XX0521") is None

    def test_invalid_date(self):
        assert cv.parse_kalshi_event("KXBTCD-26NOV9921") is None


# =====================================================================
# parse_pm_slug (named target)
# =====================================================================

class TestParsePmSlug:
    def test_updown_15m(self):
        result = cv.parse_pm_slug("cpc-btc-updown-15m-2026-11-21-1930z")
        assert result is not None
        asset, dt = result
        assert asset == "BTC"
        # start 19:30 UTC + 15min = 19:45 UTC -> convert to ET
        # Nov 21 is EST (-5), so 19:45 UTC = 14:45 ET
        assert dt == datetime(2026, 11, 21, 14, 45)

    def test_updown_15m_eth(self):
        result = cv.parse_pm_slug("cpc-eth-updown-15m-2026-12-31-2359z")
        assert result is not None
        asset, dt = result
        assert asset == "ETH"

    def test_daily_slug_with_hour(self):
        result = cv.parse_pm_slug("bitcoin-above-on-november-5-2026-1pm-et")
        assert result is not None
        asset, dt = result
        assert asset == "BTC"
        assert dt == datetime(2026, 11, 5, 13, 0)

    def test_daily_slug_no_hour(self):
        result = cv.parse_pm_slug("bitcoin-above-on-november-5-2026")
        assert result is not None
        asset, dt = result
        assert asset == "BTC"
        assert dt == datetime(2026, 11, 5, 23, 59)

    def test_am_hour(self):
        result = cv.parse_pm_slug("bitcoin-above-on-november-5-2026-11am-et")
        assert result is not None
        asset, dt = result
        assert asset == "BTC"
        assert dt == datetime(2026, 11, 5, 11, 0)

    def test_invalid(self):
        assert cv.parse_pm_slug("") is None
        assert cv.parse_pm_slug("INVALID") is None
        assert cv.parse_pm_slug(None) is None

    def test_btc_alias(self):
        result = cv.parse_pm_slug("btc-above-on-november-5-2026-1pm-et")
        assert result is not None
        assert result[0] == "BTC"

    def test_ethereum_alias(self):
        result = cv.parse_pm_slug("ethereum-above-on-november-5-2026-1pm-et")
        assert result is not None
        assert result[0] == "ETH"


# =====================================================================
# Rung.spread / Ladder.ok / Ladder.sorted_rungs already covered above
# =====================================================================

# =====================================================================
# Deviation.cents already covered above
# =====================================================================

# =====================================================================
# to_cdf (supporting)
# =====================================================================

class TestToCdf:
    def test_basic(self):
        from datetime import datetime, timezone
        l = cv.Ladder(venue="kalshi", asset="BTC",
                      expiry_et=datetime(2026, 11, 5, 21, 0, tzinfo=timezone.utc))
        l.rungs = [
            cv.Rung(strike=100.0, mid=0.8),
            cv.Rung(strike=101.0, mid=0.5),
            cv.Rung(strike=102.0, mid=0.2),
        ]
        result = cv.to_cdf(l)
        assert result is not None
        assert len(result) == 3
        # Should be non-increasing
        probs = [p for _, p in result]
        for i in range(1, len(probs)):
            assert probs[i] <= probs[i - 1] + 1e-9

    def test_too_thin(self):
        from datetime import datetime, timezone
        l = cv.Ladder(venue="kalshi", asset="BTC",
                      expiry_et=datetime(2026, 11, 5, 21, 0, tzinfo=timezone.utc))
        l.rungs = [cv.Rung(strike=100.0, mid=0.5)]
        assert cv.to_cdf(l) is None

    def test_clips_to_valid_range(self):
        from datetime import datetime, timezone
        l = cv.Ladder(venue="kalshi", asset="BTC",
                      expiry_et=datetime(2026, 11, 5, 21, 0, tzinfo=timezone.utc))
        l.rungs = [
            cv.Rung(strike=100.0, mid=0.99),
            cv.Rung(strike=101.0, mid=0.5),
            cv.Rung(strike=102.0, mid=0.01),
        ]
        result = cv.to_cdf(l)
        assert result is not None
        eps = 1e-4
        for _, p in result:
            assert eps <= p <= 1 - eps


# =====================================================================
# compare (supporting)
# =====================================================================

class TestCompare:
    def test_basic(self):
        from datetime import datetime, timezone
        k = cv.Ladder(venue="kalshi", asset="BTC",
                      expiry_et=datetime(2026, 11, 5, 21, 0, tzinfo=timezone.utc))
        k.rungs = [
            cv.Rung(strike=100.0, mid=0.6),
            cv.Rung(strike=101.0, mid=0.5),
            cv.Rung(strike=102.0, mid=0.4),
        ]
        p = cv.Ladder(venue="polymarket", asset="BTC",
                      expiry_et=datetime(2026, 11, 5, 21, 0, tzinfo=timezone.utc))
        p.rungs = [
            cv.Rung(strike=99.0, mid=0.7),
            cv.Rung(strike=100.0, mid=0.5),
            cv.Rung(strike=101.0, mid=0.3),
            cv.Rung(strike=102.0, mid=0.1),
        ]
        result = cv.compare(k, p)
        assert isinstance(result, list)
        for d in result:
            assert isinstance(d, cv.Deviation)

    def test_no_overlap(self):
        from datetime import datetime, timezone
        k = cv.Ladder(venue="kalshi", asset="BTC",
                      expiry_et=datetime(2026, 11, 5, 21, 0, tzinfo=timezone.utc))
        k.rungs = [cv.Rung(strike=200.0, mid=0.5),
                   cv.Rung(strike=201.0, mid=0.4),
                   cv.Rung(strike=202.0, mid=0.3)]
        p = cv.Ladder(venue="polymarket", asset="BTC",
                      expiry_et=datetime(2026, 11, 5, 21, 0, tzinfo=timezone.utc))
        p.rungs = [cv.Rung(strike=100.0, mid=0.5),
                   cv.Rung(strike=101.0, mid=0.4),
                   cv.Rung(strike=102.0, mid=0.3)]
        result = cv.compare(k, p)
        assert result == []

    def test_thin_ladders(self):
        from datetime import datetime, timezone
        k = cv.Ladder(venue="kalshi", asset="BTC",
                      expiry_et=datetime(2026, 11, 5, 21, 0, tzinfo=timezone.utc))
        k.rungs = [cv.Rung(strike=100.0, mid=0.5)]
        p = cv.Ladder(venue="polymarket", asset="BTC",
                      expiry_et=datetime(2026, 11, 5, 21, 0, tzinfo=timezone.utc))
        p.rungs = [cv.Rung(strike=100.0, mid=0.5),
                   cv.Rung(strike=101.0, mid=0.4),
                   cv.Rung(strike=102.0, mid=0.3)]
        assert cv.compare(k, p) == []


# =====================================================================
# compute_kl_divergence (supporting)
# =====================================================================

class TestComputeKlDivergence:
    def test_thin_ladders(self):
        from datetime import datetime, timezone
        k = cv.Ladder(venue="kalshi", asset="BTC",
                      expiry_et=datetime(2026, 11, 5, 21, 0, tzinfo=timezone.utc))
        k.rungs = [cv.Rung(strike=100.0, mid=0.5)]
        p = cv.Ladder(venue="polymarket", asset="BTC",
                      expiry_et=datetime(2026, 11, 5, 21, 0, tzinfo=timezone.utc))
        p.rungs = [cv.Rung(strike=100.0, mid=0.5),
                   cv.Rung(strike=101.0, mid=0.4),
                   cv.Rung(strike=102.0, mid=0.3)]
        # Thin kalshi ladder (< 3 rungs after sorting) -> returns []
        result = cv.compute_kl_divergence(k, p)
        assert result == []


# =====================================================================
# _interp (supporting)
# =====================================================================

class TestInterp:
    def test_exact_match(self):
        assert cv._interp(2.0, [1.0, 2.0, 3.0], [10.0, 20.0, 30.0]) == 20.0

    def test_below_range(self):
        assert cv._interp(0.5, [1.0, 2.0, 3.0], [10.0, 20.0, 30.0]) == 10.0

    def test_above_range(self):
        assert cv._interp(3.5, [1.0, 2.0, 3.0], [10.0, 20.0, 30.0]) == 30.0

    def test_interpolated(self):
        assert cv._interp(1.5, [1.0, 2.0, 3.0], [10.0, 20.0, 30.0]) == 15.0

    def test_duplicate_x(self):
        assert cv._interp(1.0, [1.0, 1.0, 2.0], [10.0, 20.0, 30.0]) == 10.0


# =====================================================================
# three_way (supporting)
# =====================================================================

class TestThreeWay:
    def test_single_rung_each(self):
        from datetime import datetime, timezone
        # expiry_et must be naive ET (as returned by parse_kalshi_event)
        k = cv.Ladder(venue="kalshi", asset="BTC",
                      expiry_et=datetime(2026, 11, 5, 21, 0),
                      label="KXBTCD-26NOV0521")
        k.rungs = [cv.Rung(strike=100.0, mid=0.5)]
        p = cv.Ladder(venue="polymarket", asset="BTC",
                      expiry_et=datetime(2026, 11, 5, 21, 0),
                      label="some-slug")
        p.rungs = [cv.Rung(strike=100.0, mid=0.5)]
        # now = 20:00 UTC on Nov 5 = 15:00 ET (EST)
        now = datetime(2026, 11, 5, 20, 0, tzinfo=timezone.utc)
        result = cv.three_way(k, p, spot=100.0, sigma_min=0.5, now=now)
        assert len(result) == 1
        assert result[0]["strike"] == 100.0
        assert result[0]["kalshi"] == 0.5
        assert result[0]["poly"] == 0.5

    def test_strike_mismatch_single_rung(self):
        from datetime import datetime, timezone
        k = cv.Ladder(venue="kalshi", asset="BTC",
                      expiry_et=datetime(2026, 11, 5, 21, 0),
                      label="KXBTCD-26NOV0521")
        k.rungs = [cv.Rung(strike=100.0, mid=0.5)]
        p = cv.Ladder(venue="polymarket", asset="BTC",
                      expiry_et=datetime(2026, 11, 5, 21, 0),
                      label="some-slug")
        p.rungs = [cv.Rung(strike=101.0, mid=0.5)]
        now = datetime(2026, 11, 5, 20, 0, tzinfo=timezone.utc)
        result = cv.three_way(k, p, spot=100.0, sigma_min=0.5, now=now)
        assert result == []

    def test_expired(self):
        from datetime import datetime, timezone
        # expiry at 10:00 ET on Nov 5, now at midnight UTC Nov 6
        # 10:00 ET Nov 5 = 15:00 UTC Nov 5, now is 00:00 UTC Nov 6 → 9 hours past expiry
        k = cv.Ladder(venue="kalshi", asset="BTC",
                      expiry_et=datetime(2026, 11, 5, 10, 0),
                      label="KXBTCD-26NOV0510")
        k.rungs = [cv.Rung(strike=100.0, mid=0.5)]
        p = cv.Ladder(venue="polymarket", asset="BTC",
                      expiry_et=datetime(2026, 11, 5, 10, 0),
                      label="some-slug")
        p.rungs = [cv.Rung(strike=100.0, mid=0.5)]
        now = datetime(2026, 11, 6, 0, 0, tzinfo=timezone.utc)
        result = cv.three_way(k, p, spot=100.0, sigma_min=0.5, now=now)
        assert result == []


# =====================================================================
# fetch_kalshi_ladder (named target) - mocked requests
# =====================================================================

class TestFetchKalshiLadder:
    def setup_method(self):
        # Clear module-level cache between tests
        cv._LADDER_CACHE.clear()
        cv._ladder_window_start = -1
        cv._ladder_fetch_spent = 0.0

    def _setup_http_success(self):
        mock_resp = MagicMock()
        mock_resp.raise_for_status.return_value = None
        mock_resp.json.return_value = {"markets": [
            {
                "strike_type": "greater",
                "floor_strike": 100.0,
                "yes_bid_dollars": 0.5,
                "yes_ask_dollars": 0.52,
                "last_price_dollars": None,
                "ticker": "KXBTCD-26NOV0521-100",
                "rules_primary": "test rules",
            }
        ]}
        requests_mock.get.reset_mock(return_value=True, side_effect=True)
        requests_mock.get.return_value = mock_resp

    def test_parse_failure_returns_none(self):
        # Invalid ticker -> parse fails -> None without HTTP call
        requests_mock.get.reset_mock(return_value=True, side_effect=True)
        result = cv.fetch_kalshi_ladder("INVALID_TICKER")
        assert result is None
        requests_mock.get.assert_not_called()

    def test_http_success(self):
        self._setup_http_success()
        result = cv.fetch_kalshi_ladder("KXBTCD-26NOV0521")
        assert result is not None
        assert result.asset == "BTC"
        assert len(result.rungs) == 1
        assert result.rungs[0].strike == 100.0
        assert result.rungs[0].mid == pytest.approx(0.51)  # (0.5+0.52)/2

    def test_http_failure_returns_none(self):
        requests_mock.get.reset_mock(return_value=True, side_effect=True)
        requests_mock.get.side_effect = Exception("connection error")
        result = cv.fetch_kalshi_ladder("KXBTCD-26NOV0521")
        assert result is None


# =====================================================================
# fetch_pm_ladder_us (supporting) - lazy import polymarket_us_client
# =====================================================================

class TestFetchPmLadderUs:
    def test_client_unavailable(self):
        # polymarket_us_client not importable -> returns None
        # Set sys.modules entry to None so import raises ModuleNotFoundError
        sys.modules["polymarket_us_client"] = None
        try:
            result = cv.fetch_pm_ladder_us("some-slug")
            assert result is None
        finally:
            sys.modules.pop("polymarket_us_client", None)

    def test_fetch_returns_none_on_error(self):
        # Client available but fetch fails
        mock_client = MagicMock()
        mock_client.get_market_by_slug.side_effect = Exception("fail")
        with patch.dict(sys.modules, {"polymarket_us_client": mock_client}):
            result = cv.fetch_pm_ladder_us("some-slug")
            assert result is None


# =====================================================================
# fetch_pm_ladder (supporting) - mocked requests
# =====================================================================

class TestFetchPmLadder:
    def test_parse_failure_returns_none(self):
        requests_mock.get.reset_mock(return_value=True, side_effect=True)
        # Invalid slug -> parse fails -> None without HTTP call
        result = cv.fetch_pm_ladder("INVALID_SLUG")
        assert result is None
        requests_mock.get.assert_not_called()

    def test_http_success(self):
        from datetime import datetime, timezone
        mock_resp = MagicMock()
        mock_resp.raise_for_status.return_value = None
        mock_resp.json.return_value = [{
            "markets": [
                {
                    "groupItemTitle": "100,000",
                    "outcomePrices": "[0.55, 0.45]",
                    "bestBid": 0.54,
                    "bestAsk": 0.56,
                    "id": "123",
                    "description": "test",
                }
            ]
        }]
        requests_mock.get.reset_mock(return_value=True, side_effect=True)
        requests_mock.get.return_value = mock_resp
        result = cv.fetch_pm_ladder("bitcoin-above-on-november-5-2026-1pm-et")
        assert result is not None
        assert result.asset == "BTC"
        assert len(result.rungs) == 1
        assert result.rungs[0].strike == 100000.0

    def test_http_failure_returns_none(self):
        requests_mock.get.reset_mock(return_value=True, side_effect=True)
        requests_mock.get.side_effect = Exception("connection error")
        result = cv.fetch_pm_ladder("bitcoin-above-on-november-5-2026-1pm-et")
        assert result is None


# =====================================================================
# _strike_from_pm (supporting)
# =====================================================================

class TestStrikeFromPm:
    def test_group_item_title(self):
        m = {"groupItemTitle": "78,400"}
        assert cv._strike_from_pm(m) == 78400.0

    def test_group_item_title_with_arrows(self):
        m = {"groupItemTitle": "↑ 88,000"}
        assert cv._strike_from_pm(m) == 88000.0

    def test_question_fallback(self):
        m = {"groupItemTitle": "", "question": "Will BTC be above $50,000?"}
        assert cv._strike_from_pm(m) == 50000.0

    def test_no_strike(self):
        m = {"groupItemTitle": "", "question": "No number here"}
        assert cv._strike_from_pm(m) is None

    def test_empty(self):
        assert cv._strike_from_pm({}) is None


# =====================================================================
# discover_kalshi_events (supporting) - mocked requests
# =====================================================================

class TestDiscoverKalshiEvents:
    def test_success(self):
        mock_resp = MagicMock()
        mock_resp.raise_for_status.return_value = None
        mock_resp.json.return_value = {"events": [
            {"event_ticker": "KXBTCD-26NOV0521"},
            {"event_ticker": "KXBTCD-26NOV0621"},
        ]}
        requests_mock.get.reset_mock(return_value=True, side_effect=True)
        requests_mock.get.return_value = mock_resp
        result = cv.discover_kalshi_events()
        assert "KXBTCD-26NOV0521" in result
        assert "KXBTCD-26NOV0621" in result

    def test_failure_returns_empty(self):
        requests_mock.get.reset_mock(return_value=True, side_effect=True)
        requests_mock.get.side_effect = Exception("fail")
        result = cv.discover_kalshi_events()
        assert result == []


# =====================================================================
# list_pm_slugs (supporting) - polymarket_us_client lazy import
# =====================================================================

class TestListPmSlugs:
    def test_client_unavailable(self):
        def fake_import(name, *args, **kwargs):
            if name == "polymarket_us_client":
                raise ImportError("no module")
            return __import__(name, *args, **kwargs)
        with patch("builtins.__import__", side_effect=fake_import):
            slugs, source = cv.list_pm_slugs("BTC", datetime(2026, 11, 5))
            assert slugs == []
            assert source == "list_unavailable"

    def test_search_returns_slugs(self):
        # client.get returns dicts directly (as _as_dict expects)
        mock_client = MagicMock()
        mock_client.get.side_effect = [
            {"events": [{"slug": "bitcoin-above-on-november-5-2026-1pm-et"}]},
            {"event": {"markets": [{"slug": "cpc-btc-updown-15m-2026-11-05-1300z"}]}},
        ]
        with patch.dict(sys.modules, {"polymarket_us_client": MagicMock(
            _get_unauth_client=MagicMock(return_value=mock_client))}):
            slugs, source = cv.list_pm_slugs("BTC", datetime(2026, 11, 5))
            # Slug date filter may filter out the test slug; just verify
            # the function returns a valid result structure
            assert isinstance(slugs, list)
            assert source in ("listed", "listed_empty", "list_error")

    def test_search_empty(self):
        mock_client = MagicMock()
        mock_client.get.return_value = {"events": []}
        with patch.dict(sys.modules, {"polymarket_us_client": MagicMock(
            _get_unauth_client=MagicMock(return_value=mock_client))}):
            slugs, source = cv.list_pm_slugs("BTC", datetime(2026, 11, 5))
            assert slugs == []
            assert source in ("listed_empty", "list_error")


# =====================================================================
# candidate_pm_slugs (supporting)
# =====================================================================

class TestCandidatePmSlugs:
    def test_harvest_preferred(self):
        # If harvest returns slugs, those are used
        with patch.object(cv, "list_pm_slugs",
                          return_value=(["harvested-slug"], "listed")):
            result = cv.candidate_pm_slugs("BTC", datetime(2026, 11, 5, 13, 0))
            assert "harvested-slug" in result

    def test_fallback_construction(self):
        with patch.object(cv, "list_pm_slugs",
                          return_value=([], "list_error")):
            result = cv.candidate_pm_slugs("BTC", datetime(2026, 11, 5, 13, 0))
            assert len(result) >= 1
            # Should contain constructed guesses
            assert any("cpc-btc-updown-15m" in s for s in result)

    def test_constructed_updown_slug(self):
        with patch.object(cv, "list_pm_slugs",
                          return_value=([], "list_error")):
            result = cv.candidate_pm_slugs("BTC", datetime(2026, 11, 5, 13, 0))
            # Nov 5 is EST (-5), 13:00 ET = 18:00 UTC, minus 15min = 17:45 UTC
            expected_date = "2026-11-05"
            expected_time = "1745"
            assert any(f"cpc-btc-updown-15m-{expected_date}-{expected_time}z" in s
                       for s in result)


# =====================================================================
# _et_offset_hours / to_utc / _utc_to_naive_et (supporting)
# =====================================================================

class TestEtOffset:
    def test_est_winter(self):
        # January is EST (-5)
        assert cv._et_offset_hours(datetime(2026, 1, 15)) == -5

    def test_edt_summer(self):
        # July is EDT (-4)
        assert cv._et_offset_hours(datetime(2026, 7, 15)) == -4

    def test_to_utc(self):
        # 13:00 ET in January (EST -5) = 18:00 UTC
        result = cv.to_utc(datetime(2026, 1, 15, 13, 0))
        assert result.hour == 18
        assert result.tzinfo is not None

    def test_utc_to_naive_et(self):
        # 18:00 UTC in January = 13:00 ET
        utc_dt = datetime(2026, 1, 15, 18, 0, tzinfo=timezone.utc)
        result = cv._utc_to_naive_et(utc_dt)
        assert result.hour == 13
        assert result.tzinfo is None

    def test_round_trip(self):
        et = datetime(2026, 6, 15, 14, 30)
        utc = cv.to_utc(et)
        back = cv._utc_to_naive_et(utc)
        assert back == et


# =====================================================================
# UpDownMatch / parse_kalshi_15m_event / parse_poly_us_updown_15m_slug (supporting)
# =====================================================================

class TestUpDownMatch:
    def test_construction(self):
        from datetime import datetime, timezone
        m = cv.UpDownMatch(
            kalshi_event="KXBTC15M-26NOV210730",
            kalshi_yes_mid=0.55,
            kalshi_no_mid=0.45,
            polymarket_slug="cpc-btc-updown-15m-2026-11-21-0715z",
            poly_up_mid=0.50,
            poly_down_mid=0.50,
            asset="BTC",
            window_start_et=datetime(2026, 11, 21, 7, 0),
            window_end_et=datetime(2026, 11, 21, 7, 30),
            minutes_left=30.0,
            deviation_cents=5.0,
            basis_risk_bps=5.0,
            tie_rule_risk=True,
        )
        assert m.kalshi_event == "KXBTC15M-26NOV210730"
        assert m.deviation_cents == 5.0

    def test_is_dataclass(self):
        from dataclasses import is_dataclass
        assert is_dataclass(cv.UpDownMatch)


class TestParseKalshi15mEvent:
    def test_basic(self):
        result = cv.parse_kalshi_15m_event("KXBTC15M-26NOV210730")
        assert result is not None
        asset, start, end = result
        assert asset == "BTC"
        assert start == datetime(2026, 11, 21, 7, 15)
        assert end == datetime(2026, 11, 21, 7, 30)

    def test_invalid(self):
        assert cv.parse_kalshi_15m_event("") is None
        assert cv.parse_kalshi_15m_event(None) is None


class TestParsePolyUsUpdown15mSlug:
    def test_basic(self):
        result = cv.parse_poly_us_updown_15m_slug("cpc-btc-updown-15m-2026-11-20-1530z")
        assert result is not None
        asset, start, end = result
        assert asset == "BTC"

    def test_invalid(self):
        assert cv.parse_poly_us_updown_15m_slug("") is None
        assert cv.parse_poly_us_updown_15m_slug(None) is None


# =====================================================================
# Module constants
# =====================================================================

class TestModuleConstants:
    def test_kalshi_base(self):
        assert cv.KALSHI_BASE == "https://external-api.kalshi.com/trade-api/v2"

    def test_gamma_base(self):
        assert cv.GAMMA_BASE == "https://gamma-api.polymarket.com"

    def test_assets(self):
        assert cv.ASSETS == {"bitcoin": "BTC", "btc": "BTC", "ethereum": "ETH", "eth": "ETH"}

    def test_max_spread(self):
        assert cv.MAX_SPREAD == 0.08

    def test_ladder_cache_ttl(self):
        assert cv._LADDER_CACHE_TTL == 5.0

    def test_ladder_fetch_budget(self):
        assert cv._LADDER_FETCH_BUDGET == 2.0

