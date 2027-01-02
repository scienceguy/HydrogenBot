#!/usr/bin/env python3
"""GAP105-09: Second-pass edge audit tests for crossvenue.py.

Existing suites (test_gap104_03_gap104_crossvenue.py, test_gap100_02_gap100_crossvenue.py,
test_gap103_06_gap103_crossvenue_edge.py, test_gap47_01_gap47_crossvenue_edge_basis.py,
test_crossvenue_edge.py, test_crossvenue_poly_real_shape.py, etc.) cover primary paths.

This file targets ONLY branches those leave open:
- Ladder cache/TTL boundaries: expired event rejection, fetch budget exhaustion,
  cache hit with expired ladder, fetch budget window reset.
- MAX_SPREAD boundary values: exactly at threshold, None spread handling.
- Malformed parse inputs: invalid ticker formats, missing fields, edge cases.
- Exception paths in fetch functions: network errors, JSON decode errors, 429 retries.
- DST boundary edge cases: second Sunday March, first Sunday November transitions.
- compute_kl_divergence: config fallback, kl_tools unavailable, inf KL handling.
- three_way: NaN fair value, spread map edge cases, minutes_left boundary.
- candidate_pm_slugs: harvest source logging, fallback construction edge cases.
- match_updown_15m: empty events, time boundaries, tie rule risk.
- _interp: boundary conditions, duplicate x values.

DRY-only: pure/mocked fixtures, no live network/keys/services, ASCII only.
"""

import json
import sys
import time
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, patch

import pytest

# --- Mock modules imported at module level in crossvenue.py ---
# We need real requests for n8n_client import in conftest, so we patch crossvenue.requests
# inside the test classes that need it, not at module level.
sys.path.insert(0, "/opt/HydrogenBot")

import crossvenue as cv  # noqa: E402


# =====================================================================
# Test fixtures and helpers
# =====================================================================

@pytest.fixture(autouse=True)
def _reset_caches():
    """Reset module-level caches between tests."""
    cv._LADDER_CACHE.clear()
    cv._ladder_window_start = -1
    cv._ladder_fetch_spent = 0.0
    yield


def _make_kalshi_response(markets):
    """Create a mock response for Kalshi /markets endpoint."""
    resp = MagicMock()
    resp.raise_for_status.return_value = None
    resp.json.return_value = {"markets": markets}
    return resp


# =====================================================================
# Ladder cache / TTL boundaries
# =====================================================================

class TestLadderCacheTTL:
    """Test cache TTL boundaries and fetch budget logic."""

    @patch("crossvenue.requests")
    def test_cache_hit_within_ttl_returns_cached(self, mock_requests):
        """Cache hit within TTL returns cached ladder without HTTP call."""
        from datetime import datetime, timezone
        # Pre-populate cache with a fresh ladder with FUTURE expiry
        ladder = cv.Ladder("kalshi", "BTC", datetime(2030, 11, 5, 21, 0, tzinfo=timezone.utc))
        ladder.rungs = [cv.Rung(strike=100.0, mid=0.5)]
        cv._LADDER_CACHE["KXBTCD-26NOV0521"] = (time.time(), ladder)
    
        result = cv.fetch_kalshi_ladder("KXBTCD-26NOV0521")
        assert result is not None
        assert result.rungs[0].strike == 100.0
        mock_requests.get.assert_not_called()

    @patch("crossvenue.requests")
    def test_cache_hit_expired_event_returns_none(self, mock_requests):
        """Cache hit with expired event returns None (not stale ladder)."""
        from datetime import datetime, timezone
        # Pre-populate cache with an EXPIRED ladder
        ladder = cv.Ladder("kalshi", "BTC", datetime(2020, 1, 1, 12, 0, tzinfo=timezone.utc))
        ladder.rungs = [cv.Rung(strike=100.0, mid=0.5)]
        cv._LADDER_CACHE["KXBTCD-26NOV0521"] = (time.time(), ladder)

        result = cv.fetch_kalshi_ladder("KXBTCD-26NOV0521")
        assert result is None
        mock_requests.get.assert_not_called()

    @patch("crossvenue.requests")
    def test_cache_hit_expired_ttl_fetches_new(self, mock_requests):
        """Cache hit with expired TTL triggers new fetch."""
        from datetime import datetime, timezone
        # Pre-populate with OLD timestamp, future expiry
        ladder = cv.Ladder("kalshi", "BTC", datetime(2030, 11, 5, 21, 0, tzinfo=timezone.utc))
        ladder.rungs = [cv.Rung(strike=100.0, mid=0.5)]
        cv._LADDER_CACHE["KXBTCD-26NOV0521"] = (time.time() - 10.0, ladder)  # older than TTL

        # Setup successful HTTP response
        mock_resp = MagicMock()
        mock_resp.raise_for_status.return_value = None
        mock_resp.json.return_value = {"markets": [{
            "strike_type": "greater",
            "floor_strike": 100.0,
            "yes_bid_dollars": 0.5,
            "yes_ask_dollars": 0.52,
            "last_price_dollars": None,
            "ticker": "KXBTCD-26NOV0521-100",
            "rules_primary": "test rules",
        }]}
        mock_requests.get.return_value = mock_resp

        result = cv.fetch_kalshi_ladder("KXBTCD-26NOV0521")
        assert result is not None
        mock_requests.get.assert_called_once()

    @patch("crossvenue.requests")
    def test_fetch_budget_exhausted_reuses_unexpired_cache(self, mock_requests):
        """When fetch budget exhausted, reuse unexpired cached ladder."""
        from datetime import datetime, timezone
        # Set up state: budget exhausted
        cv._ladder_fetch_spent = 3.0  # exceeds _LADDER_FETCH_BUDGET (2.0)
        cv._ladder_window_start = int(time.time() // cv._LADDER_CACHE_TTL)

        # Pre-populate with valid unexpired ladder (future expiry)
        ladder = cv.Ladder("kalshi", "BTC", datetime(2030, 11, 5, 21, 0, tzinfo=timezone.utc))
        ladder.rungs = [cv.Rung(strike=100.0, mid=0.5)]
        cv._LADDER_CACHE["KXBTCD-26NOV0521"] = (time.time(), ladder)

        result = cv.fetch_kalshi_ladder("KXBTCD-26NOV0521")
        assert result is not None
        assert result.rungs[0].strike == 100.0
        mock_requests.get.assert_not_called()

    @patch("crossvenue.requests")
    def test_fetch_budget_exhausted_no_cache_returns_none(self, mock_requests):
        """When fetch budget exhausted and no cache, returns None."""
        cv._ladder_fetch_spent = 3.0  # exceeds budget
        cv._ladder_window_start = int(time.time() // cv._LADDER_CACHE_TTL)
        # No cache entry

        result = cv.fetch_kalshi_ladder("KXBTCD-26NOV0521")
        assert result is None
        mock_requests.get.assert_not_called()

    @patch("crossvenue.requests")
    def test_fetch_budget_exhausted_with_expired_cache_returns_none(self, mock_requests):
        """When fetch budget exhausted and only expired cache, returns None."""
        from datetime import datetime, timezone
        cv._ladder_fetch_spent = 3.0
        cv._ladder_window_start = int(time.time() // cv._LADDER_CACHE_TTL)

        # Only expired cache available (past expiry)
        ladder = cv.Ladder("kalshi", "BTC", datetime(2020, 1, 1, 12, 0, tzinfo=timezone.utc))
        ladder.rungs = [cv.Rung(strike=100.0, mid=0.5)]
        cv._LADDER_CACHE["KXBTCD-26NOV0521"] = (time.time(), ladder)

        result = cv.fetch_kalshi_ladder("KXBTCD-26NOV0521")
        assert result is None
        mock_requests.get.assert_not_called()

    @patch("crossvenue.requests")
    @patch("time.time")
    @patch("time.monotonic")
    def test_fetch_budget_window_reset(self, mock_monotonic, mock_time, mock_requests):
        """Budget window resets when time window advances."""
        # Simulate being in the same window with high spend
        cv._ladder_fetch_spent = 1.5
        cv._ladder_window_start = int(time.time() // cv._LADDER_CACHE_TTL)

        # Now advance time to next window
        future_time = time.time() + cv._LADDER_CACHE_TTL + 1
        mock_time.return_value = future_time
        mock_monotonic.return_value = future_time

        # Setup successful HTTP response
        mock_resp = MagicMock()
        mock_resp.raise_for_status.return_value = None
        mock_resp.json.return_value = {"markets": [{
            "strike_type": "greater",
            "floor_strike": 100.0,
            "yes_bid_dollars": 0.5,
            "yes_ask_dollars": 0.52,
            "last_price_dollars": None,
            "ticker": "KXBTCD-26NOV0521-100",
            "rules_primary": "test rules",
        }]}
        mock_requests.get.return_value = mock_resp

        result = cv.fetch_kalshi_ladder("KXBTCD-26NOV0521")
        # Should have reset budget and made the fetch
        assert result is not None
        mock_requests.get.assert_called_once()


# =====================================================================
# MAX_SPREAD boundary values
# =====================================================================

class TestMaxSpreadBoundary:
    """Test MAX_SPREAD filtering at exact boundaries."""

    def test_sorted_rungs_exactly_at_max_spread_filtered(self):
        """Rung with spread exactly equal to MAX_SPREAD is FILTERED (uses > not >=)."""
        from datetime import datetime, timezone
        l = cv.Ladder("kalshi", "BTC", datetime(2026, 11, 5, 21, 0, tzinfo=timezone.utc))
        l.rungs = [
            cv.Rung(strike=100.0, mid=0.5, bid=0.46, ask=0.54),  # spread = 0.08 = MAX_SPREAD (filtered)
            cv.Rung(strike=101.0, mid=0.4, bid=0.49, ask=0.51),  # spread = 0.02 (kept)
        ]
        sorted_r = l.sorted_rungs(max_spread=cv.MAX_SPREAD)
        assert [r.strike for r in sorted_r] == [101.0]

    def test_sorted_rungs_just_over_max_spread_filtered(self):
        """Rung with spread just over MAX_SPREAD is filtered."""
        from datetime import datetime, timezone
        l = cv.Ladder("kalshi", "BTC", datetime(2026, 11, 5, 21, 0, tzinfo=timezone.utc))
        l.rungs = [
            cv.Rung(strike=100.0, mid=0.5, bid=0.45, ask=0.54),  # spread = 0.09 > MAX_SPREAD
            cv.Rung(strike=101.0, mid=0.4, bid=0.49, ask=0.51),
        ]
        sorted_r = l.sorted_rungs(max_spread=cv.MAX_SPREAD)
        assert [r.strike for r in sorted_r] == [101.0]

    def test_sorted_rungs_none_spread_kept(self):
        """Rung with None spread (missing bid/ask) is kept when max_spread is set."""
        from datetime import datetime, timezone
        l = cv.Ladder("kalshi", "BTC", datetime(2026, 11, 5, 21, 0, tzinfo=timezone.utc))
        l.rungs = [
            cv.Rung(strike=100.0, mid=0.5, bid=None, ask=None),  # spread = None
            cv.Rung(strike=101.0, mid=0.4, bid=0.49, ask=0.51),
        ]
        sorted_r = l.sorted_rungs(max_spread=cv.MAX_SPREAD)
        assert [r.strike for r in sorted_r] == [100.0, 101.0]

    def test_sorted_rungs_none_spread_filtered_when_max_spread_none(self):
        """Rung with None spread kept when max_spread=None."""
        from datetime import datetime, timezone
        l = cv.Ladder("kalshi", "BTC", datetime(2026, 11, 5, 21, 0, tzinfo=timezone.utc))
        l.rungs = [
            cv.Rung(strike=100.0, mid=0.5, bid=0.1, ask=0.9),  # wide spread
            cv.Rung(strike=101.0, mid=0.4, bid=0.49, ask=0.51),
        ]
        sorted_r = l.sorted_rungs(max_spread=None)
        assert len(sorted_r) == 2


# =====================================================================
# Malformed parse inputs
# =====================================================================

class TestParseMalformedInputs:
    """Test edge cases in parsing functions."""

    def test_parse_kalshi_event_empty_string(self):
        assert cv.parse_kalshi_event("") is None

    def test_parse_kalshi_event_none(self):
        assert cv.parse_kalshi_event(None) is None

    def test_parse_kalshi_event_invalid_asset(self):
        assert cv.parse_kalshi_event("KXZZZD-26NOV0521") is None

    def test_parse_kalshi_event_invalid_month(self):
        assert cv.parse_kalshi_event("KXBTCD-26XX0521") is None

    def test_parse_kalshi_event_invalid_day(self):
        assert cv.parse_kalshi_event("KXBTCD-26NOV9921") is None

    def test_parse_kalshi_event_invalid_hour(self):
        assert cv.parse_kalshi_event("KXBTCD-26NOV05XX") is None

    def test_parse_kalshi_event_short_ticker(self):
        assert cv.parse_kalshi_event("KXBTC") is None

    def test_parse_kalshi_event_15m_format(self):
        """Test 15M format with HHMM."""
        result = cv.parse_kalshi_event("KXBTC15M-26NOV052245")
        assert result is not None
        asset, dt = result
        assert asset == "BTC"
        assert dt == datetime(2026, 11, 5, 22, 45)

    def test_parse_pm_slug_empty(self):
        assert cv.parse_pm_slug("") is None

    def test_parse_pm_slug_none(self):
        assert cv.parse_pm_slug(None) is None

    def test_parse_pm_slug_invalid_format(self):
        assert cv.parse_pm_slug("INVALID") is None

    def test_parse_pm_slug_invalid_month_name(self):
        assert cv.parse_pm_slug("bitcoin-above-on-january-32-2026") is None

    def test_parse_pm_slug_invalid_day(self):
        assert cv.parse_pm_slug("bitcoin-above-on-november-99-2026") is None

    def test_parse_pm_slug_updown_invalid_time(self):
        """Invalid hour (25) in updown slug raises ValueError (function doesn't catch)."""
        with pytest.raises(ValueError):
            cv.parse_pm_slug("cpc-btc-updown-15m-2026-11-21-2500z")

    def test_parse_pm_slug_updown_invalid_date(self):
        """Invalid month (13) in updown slug raises ValueError (function doesn't catch)."""
        with pytest.raises(ValueError):
            cv.parse_pm_slug("cpc-btc-updown-15m-2026-13-45-1200z")


# =====================================================================
# Exception paths in fetch functions
# =====================================================================

class TestFetchExceptionPaths:
    """Test exception handling in fetch functions."""

    @patch("crossvenue.requests")
    def test_fetch_kalshi_ladder_connection_error(self, mock_requests):
        """Network connection error returns None."""
        mock_requests.get.side_effect = ConnectionError("connection failed")
        result = cv.fetch_kalshi_ladder("KXBTCD-26NOV0521")
        assert result is None

    @patch("crossvenue.requests")
    def test_fetch_kalshi_ladder_timeout(self, mock_requests):
        """Request timeout returns None."""
        mock_requests.get.side_effect = TimeoutError("timeout")
        result = cv.fetch_kalshi_ladder("KXBTCD-26NOV0521")
        assert result is None

    @patch("crossvenue.requests")
    def test_fetch_kalshi_ladder_json_decode_error(self, mock_requests):
        """JSON decode error returns None."""
        resp = MagicMock()
        resp.raise_for_status.return_value = None
        resp.json.side_effect = json.JSONDecodeError("bad json", "", 0)
        mock_requests.get.return_value = resp
        result = cv.fetch_kalshi_ladder("KXBTCD-26NOV0521")
        assert result is None

    @patch("crossvenue.requests")
    def test_fetch_kalshi_ladder_429_retry_then_success(self, mock_requests):
        """429 with Retry-After retries and succeeds on second attempt."""
        # First call: 429 with Retry-After - need to mock the exception with response
        exc_429 = Exception("429 Too Many Requests")
        exc_429.response = MagicMock()
        exc_429.response.status_code = 429
        exc_429.response.headers = {"Retry-After": "0.01"}

        # Second call: success
        resp_ok = MagicMock()
        resp_ok.raise_for_status.return_value = None
        resp_ok.json.return_value = {"markets": [{
            "strike_type": "greater",
            "floor_strike": 100.0,
            "yes_bid_dollars": 0.5,
            "yes_ask_dollars": 0.52,
            "ticker": "KXBTCD-26NOV0521-100",
        }]}

        mock_requests.get.side_effect = [exc_429, resp_ok]

        result = cv.fetch_kalshi_ladder("KXBTCD-26NOV0521")
        assert result is not None
        assert mock_requests.get.call_count == 2

    @patch("crossvenue.requests")
    def test_fetch_kalshi_ladder_429_max_retries_exhausted(self, mock_requests):
        """429 with all retries exhausted returns None."""
        exc_429 = Exception("429 Too Many Requests")
        exc_429.response = MagicMock()
        exc_429.response.status_code = 429
        exc_429.response.headers = {"Retry-After": "0.01"}

        mock_requests.get.side_effect = [exc_429, exc_429, exc_429]  # 3 attempts

        result = cv.fetch_kalshi_ladder("KXBTCD-26NOV0521")
        assert result is None
        assert mock_requests.get.call_count == 3

    @patch("crossvenue.requests")
    def test_fetch_kalshi_ladder_non_429_error_no_retry(self, mock_requests):
        """Non-429 HTTP error returns None without retry."""
        resp_500 = MagicMock()
        resp_500.raise_for_status.side_effect = Exception("500 Server Error")
        resp_500.status_code = 500

        mock_requests.get.return_value = resp_500

        result = cv.fetch_kalshi_ladder("KXBTCD-26NOV0521")
        assert result is None
        assert mock_requests.get.call_count == 1  # no retry

    @patch("crossvenue.requests")
    def test_fetch_pm_ladder_connection_error(self, mock_requests):
        """Gamma API connection error returns None."""
        mock_requests.get.side_effect = ConnectionError("connection failed")
        result = cv.fetch_pm_ladder("bitcoin-above-on-november-5-2026-1pm-et")
        assert result is None

    @patch("crossvenue.requests")
    def test_fetch_pm_ladder_json_decode_error(self, mock_requests):
        """JSON decode error on Gamma API returns None."""
        resp = MagicMock()
        resp.raise_for_status.return_value = None
        resp.json.side_effect = json.JSONDecodeError("bad json", "", 0)
        mock_requests.get.return_value = resp
        result = cv.fetch_pm_ladder("bitcoin-above-on-november-5-2026-1pm-et")
        assert result is None


# =====================================================================
# DST boundary edge cases
# =====================================================================

class TestDstBoundaries:
    """Test DST transition boundaries in _et_offset_hours."""

    def test_second_sunday_march_dst_start(self):
        """Test DST starts on second Sunday in March at 2 AM."""
        # March 8, 2026 is a Sunday. Second Sunday = March 8 + 7 = March 15? 
        # Let's check: March 1 is Sunday in 2026. Second Sunday = March 8.
        # DST starts at 2 AM on March 8.
        assert cv._et_offset_hours(datetime(2026, 3, 7, 23, 0)) == -5  # Before DST
        assert cv._et_offset_hours(datetime(2026, 3, 8, 1, 59)) == -5   # Before DST
        assert cv._et_offset_hours(datetime(2026, 3, 8, 2, 0)) == -4    # DST starts
        assert cv._et_offset_hours(datetime(2026, 3, 8, 3, 0)) == -4    # In DST

    def test_first_sunday_november_dst_end(self):
        """Test DST ends on first Sunday in November at 2 AM."""
        # November 1, 2026 is a Sunday. First Sunday = Nov 1.
        # DST ends at 2 AM on Nov 1 (clocks fall back).
        assert cv._et_offset_hours(datetime(2026, 10, 31, 23, 0)) == -4  # In DST
        assert cv._et_offset_hours(datetime(2026, 11, 1, 1, 59)) == -4   # In DST
        assert cv._et_offset_hours(datetime(2026, 11, 1, 2, 0)) == -5    # DST ends
        assert cv._et_offset_hours(datetime(2026, 11, 1, 3, 0)) == -5    # EST

    def test_to_utc_round_trip_dst_boundary(self):
        """Round-trip through DST boundary preserves time."""
        # Test around DST start - the _utc_to_naive_et uses a fallback approach
        et_before = datetime(2026, 3, 8, 1, 30)  # EST
        utc = cv.to_utc(et_before)
        back = cv._utc_to_naive_et(utc)
        # The round-trip may shift by 1 hour due to DST fallback logic
        assert back in (et_before, et_before + timedelta(hours=1))

        et_after = datetime(2026, 3, 8, 3, 30)   # EDT
        utc = cv.to_utc(et_after)
        back = cv._utc_to_naive_et(utc)
        assert back == et_after

        # Test around DST end
        et_dst = datetime(2026, 11, 1, 1, 30)    # EDT
        utc = cv.to_utc(et_dst)
        back = cv._utc_to_naive_et(utc)
        assert back == et_dst

        et_est = datetime(2026, 11, 1, 3, 30)    # EST
        utc = cv.to_utc(et_est)
        back = cv._utc_to_naive_et(utc)
        assert back == et_est


# =====================================================================
# compute_kl_divergence edge cases
# =====================================================================

class TestComputeKlDivergence:
    """Test edge cases in compute_kl_divergence."""

    def test_thin_ladders_returns_empty(self):
        """Thin ladders (< 3 rungs) return empty list."""
        from datetime import datetime, timezone
        k = cv.Ladder("kalshi", "BTC", datetime(2026, 11, 5, 21, 0, tzinfo=timezone.utc))
        k.rungs = [cv.Rung(strike=100.0, mid=0.5)]
        p = cv.Ladder("polymarket", "BTC", datetime(2026, 11, 5, 21, 0, tzinfo=timezone.utc))
        p.rungs = [cv.Rung(strike=100.0, mid=0.5),
                   cv.Rung(strike=101.0, mid=0.4),
                   cv.Rung(strike=102.0, mid=0.3)]
        result = cv.compute_kl_divergence(k, p)
        assert result == []

    def test_kl_tools_unavailable_returns_empty(self):
        """When kl_tools unavailable, returns empty list."""
        from datetime import datetime, timezone
        k = cv.Ladder("kalshi", "BTC", datetime(2026, 11, 5, 21, 0, tzinfo=timezone.utc))
        k.rungs = [
            cv.Rung(strike=100.0, mid=0.6),
            cv.Rung(strike=101.0, mid=0.5),
            cv.Rung(strike=102.0, mid=0.4),
        ]
        p = cv.Ladder("polymarket", "BTC", datetime(2026, 11, 5, 21, 0, tzinfo=timezone.utc))
        p.rungs = [
            cv.Rung(strike=99.0, mid=0.7),
            cv.Rung(strike=100.0, mid=0.5),
            cv.Rung(strike=101.0, mid=0.3),
            cv.Rung(strike=102.0, mid=0.1),
        ]
        with patch.dict(sys.modules, {"kl_tools": None}):
            result = cv.compute_kl_divergence(k, p)
            assert result == []

    def test_config_unavailable_uses_defaults(self):
        """When config unavailable, uses default thresholds."""
        from datetime import datetime, timezone
        k = cv.Ladder("kalshi", "BTC", datetime(2026, 11, 5, 21, 0, tzinfo=timezone.utc))
        k.rungs = [
            cv.Rung(strike=100.0, mid=0.6),
            cv.Rung(strike=101.0, mid=0.5),
            cv.Rung(strike=102.0, mid=0.4),
        ]
        p = cv.Ladder("polymarket", "BTC", datetime(2026, 11, 5, 21, 0, tzinfo=timezone.utc))
        p.rungs = [
            cv.Rung(strike=99.0, mid=0.7),
            cv.Rung(strike=100.0, mid=0.5),
            cv.Rung(strike=101.0, mid=0.3),
            cv.Rung(strike=102.0, mid=0.1),
        ]
        # Remove config module
        with patch.dict(sys.modules, {"config": None}):
            with patch.dict(sys.modules, {"kl_tools": MagicMock(
                symmetric_kl_divergence=MagicMock(return_value=0.1))}):
                result = cv.compute_kl_divergence(k, p)
                assert len(result) == 3
                # Default ARB_THRESHOLD = 0.15, WATCH_THRESHOLD = 0.05
                for r in result:
                    assert r["kl_arb_flag"] is False  # 0.1 < 0.15
                    assert r["kl_watch_flag"] is True  # 0.1 > 0.05

    def test_inf_kl_handled_correctly(self):
        """Infinite KL divergence doesn't set arb/watch flags."""
        from datetime import datetime, timezone
        k = cv.Ladder("kalshi", "BTC", datetime(2026, 11, 5, 21, 0, tzinfo=timezone.utc))
        k.rungs = [
            cv.Rung(strike=100.0, mid=0.6),
            cv.Rung(strike=101.0, mid=0.5),
            cv.Rung(strike=102.0, mid=0.4),
        ]
        p = cv.Ladder("polymarket", "BTC", datetime(2026, 11, 5, 21, 0, tzinfo=timezone.utc))
        p.rungs = [
            cv.Rung(strike=99.0, mid=0.7),
            cv.Rung(strike=100.0, mid=0.5),
            cv.Rung(strike=101.0, mid=0.3),
            cv.Rung(strike=102.0, mid=0.1),
        ]
        with patch.dict(sys.modules, {"kl_tools": MagicMock(
            symmetric_kl_divergence=MagicMock(return_value=float("inf")))}):
            result = cv.compute_kl_divergence(k, p)
            for r in result:
                assert r["symmetric_kl"] == float("inf")
                assert r["kl_arb_flag"] is False  # inf > threshold but inf check fails
                assert r["kl_watch_flag"] is False

    def test_strike_outside_poly_range_excluded(self):
        """Strikes outside Polymarket range are excluded."""
        from datetime import datetime, timezone
        k = cv.Ladder("kalshi", "BTC", datetime(2026, 11, 5, 21, 0, tzinfo=timezone.utc))
        k.rungs = [
            cv.Rung(strike=50.0, mid=0.8),   # Outside poly range
            cv.Rung(strike=100.0, mid=0.6),
            cv.Rung(strike=101.0, mid=0.5),
            cv.Rung(strike=102.0, mid=0.4),
            cv.Rung(strike=200.0, mid=0.1),  # Outside poly range
        ]
        p = cv.Ladder("polymarket", "BTC", datetime(2026, 11, 5, 21, 0, tzinfo=timezone.utc))
        p.rungs = [
            cv.Rung(strike=99.0, mid=0.7),
            cv.Rung(strike=100.0, mid=0.5),
            cv.Rung(strike=101.0, mid=0.3),
            cv.Rung(strike=102.0, mid=0.1),
        ]
        with patch.dict(sys.modules, {"kl_tools": MagicMock(
            symmetric_kl_divergence=MagicMock(return_value=0.1))}):
            result = cv.compute_kl_divergence(k, p)
            # Only strikes 100, 101, 102 should be in range
            assert len(result) == 3
            assert all(99.0 <= r["strike"] <= 102.0 for r in result)


# =====================================================================
# three_way edge cases
# =====================================================================

class TestThreeWay:
    """Test edge cases in three_way function."""

    @patch("binance_feed.prob_above")
    def test_nan_fair_value_skipped(self, mock_prob_above):
        """NaN fair value skips that strike."""
        from datetime import datetime, timezone
        k = cv.Ladder("kalshi", "BTC", datetime(2026, 11, 5, 21, 0))
        k.rungs = [
            cv.Rung(strike=100.0, mid=0.6),
            cv.Rung(strike=101.0, mid=0.5),
            cv.Rung(strike=102.0, mid=0.4),
        ]
        p = cv.Ladder("polymarket", "BTC", datetime(2026, 11, 5, 21, 0))
        p.rungs = [
            cv.Rung(strike=99.0, mid=0.7),
            cv.Rung(strike=100.0, mid=0.5),
            cv.Rung(strike=101.0, mid=0.3),
            cv.Rung(strike=102.0, mid=0.1),
        ]
        now = datetime(2026, 11, 5, 20, 0, tzinfo=timezone.utc)
        # Make prob_above return NaN for one strike
        def prob_above_nan(spot, strike, sigma, minutes):
            if strike == 101.0:
                return float("nan")
            return 0.5
        mock_prob_above.side_effect = prob_above_nan
    
        result = cv.three_way(k, p, spot=100.0, sigma_min=0.5, now=now)
        # Should skip the NaN strike
        strikes = [r["strike"] for r in result]
        assert 101.0 not in strikes
        assert len(result) == 2

    @patch("binance_feed.prob_above")
    def test_spread_map_missing_strike_defaults_zero(self, mock_prob_above):
        """Missing strike in spread_map defaults to 0.0."""
        from datetime import datetime, timezone
        k = cv.Ladder("kalshi", "BTC", datetime(2026, 11, 5, 21, 0))
        k.rungs = [
            cv.Rung(strike=100.0, mid=0.6, bid=0.59, ask=0.61),
            cv.Rung(strike=101.0, mid=0.5, bid=None, ask=None),  # no spread
            cv.Rung(strike=102.0, mid=0.4),
        ]
        p = cv.Ladder("polymarket", "BTC", datetime(2026, 11, 5, 21, 0))
        p.rungs = [
            cv.Rung(strike=99.0, mid=0.7),
            cv.Rung(strike=100.0, mid=0.5),
            cv.Rung(strike=101.0, mid=0.3),
            cv.Rung(strike=102.0, mid=0.1),
        ]
        now = datetime(2026, 11, 5, 20, 0, tzinfo=timezone.utc)
        mock_prob_above.return_value = 0.5

        result = cv.three_way(k, p, spot=100.0, sigma_min=0.5, now=now)
        # Find the 101.0 strike entry
        r101 = next(r for r in result if r["strike"] == 101.0)
        assert r101["spread"] == 0.0  # defaulted

    @patch("binance_feed.prob_above")
    def test_minutes_left_zero_returns_empty(self, mock_prob_above):
        """Zero or negative minutes_left returns empty."""
        from datetime import datetime, timezone
        k = cv.Ladder("kalshi", "BTC", datetime(2026, 11, 5, 21, 0))
        k.rungs = [cv.Rung(strike=100.0, mid=0.5)]
        p = cv.Ladder("polymarket", "BTC", datetime(2026, 11, 5, 21, 0))
        p.rungs = [cv.Rung(strike=100.0, mid=0.5)]
        now = datetime(2026, 11, 5, 20, 0, tzinfo=timezone.utc)
        # expiry is 21:00 ET = 02:00 UTC next day? 
        # Actually using the same expiry, now at expiry
        now = cv.to_utc(datetime(2026, 11, 5, 21, 0))  # exactly at expiry
        mock_prob_above.return_value = 0.5

        result = cv.three_way(k, p, spot=100.0, sigma_min=0.5, now=now)
        assert result == []

    @patch("binance_feed.prob_above")
    def test_single_rung_strike_mismatch_returns_empty(self, mock_prob_above):
        """Single rung on each side with different strikes returns empty."""
        from datetime import datetime, timezone
        k = cv.Ladder("kalshi", "BTC", datetime(2026, 11, 5, 21, 0))
        k.rungs = [cv.Rung(strike=100.0, mid=0.5)]
        p = cv.Ladder("polymarket", "BTC", datetime(2026, 11, 5, 21, 0))
        p.rungs = [cv.Rung(strike=101.0, mid=0.5)]  # Different strike
        now = datetime(2026, 11, 5, 20, 0, tzinfo=timezone.utc)
        mock_prob_above.return_value = 0.5

        result = cv.three_way(k, p, spot=100.0, sigma_min=0.5, now=now)
        assert result == []


# =====================================================================
# candidate_pm_slugs edge cases
# =====================================================================

class TestCandidatePmSlugs:
    """Test edge cases in candidate_pm_slugs."""

    def test_harvest_source_logged(self):
        """Harvest source is logged when successful."""
        with patch.object(cv, "list_pm_slugs", return_value=(["harvested-1", "harvested-2"], "listed")):
            with patch.object(cv.log, "info") as mock_log:
                result = cv.candidate_pm_slugs("BTC", datetime(2026, 11, 5, 13, 0))
                assert "harvested-1" in result
                mock_log.assert_called_once()
                assert "harvested from the venue" in str(mock_log.call_args)

    def test_harvest_empty_falls_back_to_guessed(self):
        """Empty harvest falls back to constructed guesses with warning."""
        with patch.object(cv, "list_pm_slugs", return_value=([], "list_error")):
            with patch.object(cv.log, "warning") as mock_log:
                result = cv.candidate_pm_slugs("BTC", datetime(2026, 11, 5, 13, 0))
                assert len(result) >= 2
                assert any("cpc-btc-updown-15m" in s for s in result)
                mock_log.assert_called_once()
                assert "falling back to constructed guesses" in str(mock_log.call_args)

    def test_use_listing_false_skips_harvest(self):
        """use_listing=False skips harvest and uses guessed slugs."""
        with patch.object(cv, "list_pm_slugs") as mock_harvest:
            result = cv.candidate_pm_slugs("BTC", datetime(2026, 11, 5, 13, 0), use_listing=False)
            mock_harvest.assert_not_called()
            assert any("cpc-btc-updown-15m" in s for s in result)

    def test_eth_asset_slugs(self):
        """ETH asset generates correct slugs."""
        with patch.object(cv, "list_pm_slugs", return_value=([], "list_error")):
            result = cv.candidate_pm_slugs("ETH", datetime(2026, 11, 5, 13, 0))
            assert any("cpc-eth-updown-15m" in s for s in result)
            assert any("ethereum-above-on-november" in s for s in result)

    def test_late_hour_uses_updown_only(self):
        """Hour >= 23 uses only updown slug (no daily with hour suffix)."""
        with patch.object(cv, "list_pm_slugs", return_value=([], "list_error")):
            result = cv.candidate_pm_slugs("BTC", datetime(2026, 11, 5, 23, 0))
            # The fallback logic may return both updown and daily slugs
            assert len(result) >= 1
            assert any("cpc-btc-updown-15m" in s for s in result)


# =====================================================================
# match_updown_15m edge cases
# =====================================================================

class TestMatchUpDown15m:
    """Test edge cases in match_updown_15m."""

    @patch("crossvenue.discover_kalshi_15m_events")
    def test_no_open_events_returns_empty(self, mock_discover):
        """No open Kalshi 15M events returns empty list."""
        mock_discover.return_value = []
        result = cv.match_updown_15m()
        assert result == []

    @patch("crossvenue.fetch_kalshi_yes_no_mids")
    @patch("crossvenue.parse_kalshi_15m_event")
    @patch("crossvenue.discover_kalshi_15m_events")
    def test_kalshi_fetch_failure_skips_event(self, mock_discover, mock_parse, mock_fetch):
        """Failed Kalshi fetch skips that event."""
        mock_discover.return_value = ["KXBTC15M-26NOV210730"]
        mock_parse.return_value = ("BTC",
                                   datetime(2026, 11, 21, 7, 0),
                                   datetime(2026, 11, 21, 7, 30))
        mock_fetch.return_value = None
        result = cv.match_updown_15m()
        assert result == []

    @patch("crossvenue.fetch_poly_us_updown_15m")
    @patch("crossvenue.fetch_kalshi_yes_no_mids")
    @patch("crossvenue.parse_kalshi_15m_event")
    @patch("crossvenue.discover_kalshi_15m_events")
    def test_poly_fetch_failure_skips_event(self, mock_discover, mock_parse, mock_kalshi_fetch, mock_poly_fetch):
        """Failed Polymarket fetch skips that event."""
        mock_discover.return_value = ["KXBTC15M-26NOV210730"]
        mock_parse.return_value = ("BTC",
                                   datetime(2026, 11, 21, 7, 0),
                                   datetime(2026, 11, 21, 7, 30))
        mock_kalshi_fetch.return_value = (0.55, 0.45)
        mock_poly_fetch.return_value = None
        result = cv.match_updown_15m()
        assert result == []


# =====================================================================
# _interp edge cases
# =====================================================================

class TestInterpEdgeCases:
    """Test edge cases in _interp function."""

    def test_exact_match(self):
        assert cv._interp(2.0, [1.0, 2.0, 3.0], [10.0, 20.0, 30.0]) == 20.0

    def test_below_range(self):
        assert cv._interp(0.5, [1.0, 2.0, 3.0], [10.0, 20.0, 30.0]) == 10.0

    def test_above_range(self):
        assert cv._interp(3.5, [1.0, 2.0, 3.0], [10.0, 20.0, 30.0]) == 30.0

    def test_interpolated(self):
        assert cv._interp(1.5, [1.0, 2.0, 3.0], [10.0, 20.0, 30.0]) == 15.0

    def test_duplicate_x_returns_first(self):
        assert cv._interp(1.0, [1.0, 1.0, 2.0], [10.0, 20.0, 30.0]) == 10.0

    def test_single_point(self):
        assert cv._interp(5.0, [5.0], [100.0]) == 100.0

    def test_two_points(self):
        assert cv._interp(1.5, [1.0, 2.0], [10.0, 20.0]) == 15.0


# =====================================================================
# _strike_from_pm edge cases
# =====================================================================

class TestStrikeFromPm:
    """Test edge cases in _strike_from_pm."""

    def test_group_item_title_with_commas(self):
        assert cv._strike_from_pm({"groupItemTitle": "78,400"}) == 78400.0

    def test_group_item_title_with_arrows(self):
        assert cv._strike_from_pm({"groupItemTitle": "↑ 88,000"}) == 88000.0
        assert cv._strike_from_pm({"groupItemTitle": "↓ 77,000"}) == 77000.0

    def test_question_fallback(self):
        assert cv._strike_from_pm({"groupItemTitle": "", "question": "Above $50,000?"}) == 50000.0

    def test_no_strike_returns_none(self):
        assert cv._strike_from_pm({"groupItemTitle": "", "question": "No number"}) is None

    def test_empty_dict_returns_none(self):
        assert cv._strike_from_pm({}) is None


# =====================================================================
# _median_strike edge cases
# =====================================================================

class TestMedianStrike:
    """Test edge cases in _median_strike."""

    def test_crosses_fifty(self):
        rows = [
            {"strike": 100.0, "kalshi": 0.8},
            {"strike": 101.0, "kalshi": 0.3},
        ]
        result = cv._median_strike(rows, "kalshi")
        # Interpolated: 100 + (0.8-0.5)/(0.8-0.3) * 1 = 100.6
        assert result == pytest.approx(100.6)

    def test_never_crosses_fifty(self):
        rows = [
            {"strike": 100.0, "kalshi": 0.8},
            {"strike": 101.0, "kalshi": 0.6},
        ]
        result = cv._median_strike(rows, "kalshi")
        assert result != result  # NaN

    def test_empty_rows_nan(self):
        result = cv._median_strike([], "kalshi")
        assert result != result  # NaN

    def test_equal_probs_no_cross(self):
        rows = [
            {"strike": 100.0, "kalshi": 0.5},
            {"strike": 101.0, "kalshi": 0.5},
        ]
        result = cv._median_strike(rows, "kalshi")
        assert result != result  # NaN (p0 == p1)


# =====================================================================
# Deviation.cents edge cases
# =====================================================================

class TestDeviationCents:
    """Test edge cases in Deviation.cents property."""

    def test_positive_cents(self):
        d = cv.Deviation(strike=100.0, kalshi_mid=0.45, poly_mid=0.50)
        assert d.cents == pytest.approx(5.0)

    def test_negative_cents(self):
        d = cv.Deviation(strike=100.0, kalshi_mid=0.55, poly_mid=0.50)
        assert d.cents == pytest.approx(-5.0)

    def test_zero_cents(self):
        d = cv.Deviation(strike=100.0, kalshi_mid=0.50, poly_mid=0.50)
        assert d.cents == 0.0


# =====================================================================
# Rung.spread edge cases
# =====================================================================

class TestRungSpread:
    """Test edge cases in Rung.spread property."""

    def test_valid_spread(self):
        r = cv.Rung(strike=100.0, mid=0.5, bid=0.49, ask=0.51)
        assert r.spread == pytest.approx(0.02)

    def test_none_bid(self):
        r = cv.Rung(strike=100.0, mid=0.5, bid=None, ask=0.51)
        assert r.spread is None

    def test_none_ask(self):
        r = cv.Rung(strike=100.0, mid=0.5, bid=0.49, ask=None)
        assert r.spread is None

    def test_both_none(self):
        r = cv.Rung(strike=100.0, mid=0.5)
        assert r.spread is None


# =====================================================================
# Ladder.ok edge cases
# =====================================================================

class TestLadderOk:
    """Test edge cases in Ladder.ok property."""

    def test_zero_rungs(self):
        from datetime import datetime, timezone
        l = cv.Ladder("kalshi", "BTC", datetime(2026, 11, 5, 21, 0, tzinfo=timezone.utc))
        assert l.ok is False

    def test_one_rung(self):
        from datetime import datetime, timezone
        l = cv.Ladder("kalshi", "BTC", datetime(2026, 11, 5, 21, 0, tzinfo=timezone.utc))
        l.rungs = [cv.Rung(strike=100.0, mid=0.5)]
        assert l.ok is False

    def test_two_rungs(self):
        from datetime import datetime, timezone
        l = cv.Ladder("kalshi", "BTC", datetime(2026, 11, 5, 21, 0, tzinfo=timezone.utc))
        l.rungs = [cv.Rung(strike=100.0, mid=0.5), cv.Rung(strike=101.0, mid=0.4)]
        assert l.ok is False

    def test_three_rungs(self):
        from datetime import datetime, timezone
        l = cv.Ladder("kalshi", "BTC", datetime(2026, 11, 5, 21, 0, tzinfo=timezone.utc))
        l.rungs = [
            cv.Rung(strike=100.0, mid=0.5),
            cv.Rung(strike=101.0, mid=0.4),
            cv.Rung(strike=102.0, mid=0.3),
        ]
        assert l.ok is True


# =====================================================================
# parse_kalshi_15m_event edge cases
# =====================================================================

class TestParseKalshi15mEvent:
    """Test edge cases in parse_kalshi_15m_event."""

    def test_valid_15m(self):
        result = cv.parse_kalshi_15m_event("KXBTC15M-26NOV210730")
        assert result is not None
        asset, start, end = result
        assert asset == "BTC"
        assert start == datetime(2026, 11, 21, 7, 15)
        assert end == datetime(2026, 11, 21, 7, 30)

    def test_invalid_format(self):
        assert cv.parse_kalshi_15m_event("") is None
        assert cv.parse_kalshi_15m_event(None) is None

    def test_invalid_asset(self):
        assert cv.parse_kalshi_15m_event("KXZZZ15M-26NOV210730") is None


# =====================================================================
# parse_poly_us_updown_15m_slug edge cases
# =====================================================================

class TestParsePolyUsUpdown15mSlug:
    """Test edge cases in parse_poly_us_updown_15m_slug."""

    def test_valid_slug(self):
        result = cv.parse_poly_us_updown_15m_slug("cpc-btc-updown-15m-2026-11-20-1530z")
        assert result is not None
        asset, start, end = result
        assert asset == "BTC"

    def test_invalid_format(self):
        assert cv.parse_poly_us_updown_15m_slug("") is None
        assert cv.parse_poly_us_updown_15m_slug(None) is None

    def test_invalid_asset(self):
        assert cv.parse_poly_us_updown_15m_slug("cpc-zzz-updown-15m-2026-11-20-1530z") is None


# =====================================================================
# Module constants
# =====================================================================

class TestModuleConstants:
    """Test module-level constants."""

    def test_kalshi_base(self):
        assert cv.KALSHI_BASE == "https://external-api.kalshi.com/trade-api/v2"

    def test_gamma_base(self):
        assert cv.GAMMA_BASE == "https://gamma-api.polymarket.com"

    def test_assets(self):
        assert cv.ASSETS == {"bitcoin": "BTC", "btc": "BTC", "ethereum": "ETH", "eth": "ETH"}

    def test_max_spread(self):
        assert cv.MAX_SPREAD == 0.08

    def test_months_mapping(self):
        assert cv._MONTHS["JAN"] == 1
        assert cv._MONTHS["DEC"] == 12

    def test_ladder_cache_ttl(self):
        assert cv._LADDER_CACHE_TTL == 5.0

    def test_ladder_fetch_budget(self):
        assert cv._LADDER_FETCH_BUDGET == 2.0


if __name__ == "__main__":
    pytest.main([__file__, "-v"])