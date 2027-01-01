#!/usr/bin/env python3
"""Tests for scripts/lip_programs.py (GAP64-09).

Covers: kalshi_schedules, poly_market_params plus edge cases for
normalize_kalshi / normalize_poly / family_flags / _days. DRY only:
pure/mocked fixtures, no live network/keys/services.
"""

import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

sys.path.insert(0, "/opt/HydrogenBot")

import scripts.lip_programs as lp


# ---------------------------------------------------------------------------
# kalshi_schedules
# ---------------------------------------------------------------------------


class TestKalshiSchedules:
    def test_kalshi_schedules_returns_list(self):
        fake_page = {"schedules": [{"series_ticker": "BTC", "event_ticker": ""}]}
        with patch.object(lp, "_get", return_value=fake_page):
            rows = lp.kalshi_schedules()
        assert rows == [{"series_ticker": "BTC", "event_ticker": ""}]

    def test_kalshi_schedules_empty(self):
        with patch.object(lp, "_get", return_value={}):
            rows = lp.kalshi_schedules()
        assert rows == []

    def test_kalshi_schedules_none_schedules(self):
        with patch.object(lp, "_get", return_value={"schedules": None}):
            rows = lp.kalshi_schedules()
        assert rows == []

    def test_kalshi_schedules_calls_correct_url(self):
        called = {}
        def fake_get(url, params):
            called["url"] = url
            called["params"] = params
            return {"schedules": []}
        with patch.object(lp, "_get", side_effect=fake_get):
            lp.kalshi_schedules()
        assert called["url"] == "https://external-api.kalshi.com/trade-api/v2/incentive_schedules"
        assert called["params"] == {}


# ---------------------------------------------------------------------------
# poly_market_params
# ---------------------------------------------------------------------------


class TestPolyMarketParams:
    def test_poly_market_params_returns_dict(self):
        fake = {"condition_id": "MARKET-001", "mos": "1.0", "mts": "0.1"}
        with patch.object(lp, "_get", return_value=fake):
            result = lp.poly_market_params("MARKET-001")
        assert result == fake

    def test_poly_market_params_empty_dict(self):
        with patch.object(lp, "_get", return_value={}):
            result = lp.poly_market_params("MARKET-001")
        assert result == {}

    def test_poly_market_params_calls_correct_url(self):
        called = {}
        def fake_get(url, params):
            called["url"] = url
            called["params"] = params
            return {}
        with patch.object(lp, "_get", side_effect=fake_get):
            lp.poly_market_params("COND-123")
        assert called["url"] == "https://clob.polymarket.com/clob-markets/COND-123"
        assert called["params"] == {}


# ---------------------------------------------------------------------------
# normalize_kalshi edge cases
# ---------------------------------------------------------------------------


class TestNormalizeKalshiEdgeCases:
    def test_normalize_kalshi_zero_days_reward_zero(self):
        # start == end => days=0 => reward_per_day_usd=0
        programs = [{
            "market_ticker": "KXBTC15M",
            "series_ticker": "BTC-2027",
            "incentive_type": "liquidity",
            "period_reward": "1588910000",
            "start_date": "2026-12-01T00:00:00Z",
            "end_date": "2026-12-01T00:00:00Z",
            "target_size_fp": "100000",
            "discount_factor_bps": "500",
        }]
        rows = lp.normalize_kalshi(programs, [])
        assert rows[0]["period_days"] == 0.0
        assert rows[0]["reward_per_day_usd"] == 0.0

    def test_normalize_kalshi_missing_period_reward(self):
        programs = [{
            "market_ticker": "KXBTC15M",
            "series_ticker": "BTC-2027",
            "incentive_type": "liquidity",
            "start_date": "2026-12-01T00:00:00Z",
            "end_date": "2026-12-02T00:00:00Z",
        }]
        rows = lp.normalize_kalshi(programs, [])
        assert rows[0]["period_reward_units"] == 0.0
        assert rows[0]["reward_per_day_usd"] == 0.0

    def test_normalize_kalshi_missing_fields_defaults(self):
        programs = [{}]
        rows = lp.normalize_kalshi(programs, [])
        assert rows[0]["market_id"] == ""
        assert rows[0]["series_id"] == ""
        assert rows[0]["incentive_type"] == ""
        assert rows[0]["target_size_fp"] == 0.0
        assert rows[0]["discount_factor_bps"] == 0
        assert rows[0]["start"] == ""
        assert rows[0]["end"] == ""

    def test_normalize_kalshi_in_schedules_true(self):
        programs = [{
            "market_ticker": "KXBTC15M",
            "series_ticker": "BTC-2027",
            "event_ticker": "EVENT-1",
            "incentive_type": "liquidity",
            "period_reward": "100",
            "start_date": "2026-12-01T00:00:00Z",
            "end_date": "2026-12-02T00:00:00Z",
        }]
        schedules = [{"series_ticker": "BTC-2027", "event_ticker": "EVENT-1"}]
        rows = lp.normalize_kalshi(programs, schedules)
        assert rows[0]["in_schedules"] is True

    def test_normalize_kalshi_in_schedules_event_only_match(self):
        programs = [{
            "market_ticker": "KXBTC15M",
            "series_ticker": "X",
            "event_ticker": "EVENT-1",
            "incentive_type": "liquidity",
            "period_reward": "100",
            "start_date": "2026-12-01T00:00:00Z",
            "end_date": "2026-12-02T00:00:00Z",
        }]
        schedules = [{"series_ticker": "Z", "event_ticker": "EVENT-1"}]
        rows = lp.normalize_kalshi(programs, schedules)
        assert rows[0]["in_schedules"] is True

    def test_normalize_kalshi_sorted_by_reward_desc(self):
        programs = [
            {"market_ticker": "A", "series_ticker": "S1", "incentive_type": "liq",
             "period_reward": "10000", "start_date": "2026-12-01T00:00:00Z",
             "end_date": "2026-12-02T00:00:00Z"},
            {"market_ticker": "B", "series_ticker": "S2", "incentive_type": "liq",
             "period_reward": "50000", "start_date": "2026-12-01T00:00:00Z",
             "end_date": "2026-12-02T00:00:00Z"},
        ]
        rows = lp.normalize_kalshi(programs, [])
        assert rows[0]["market_id"] == "B"
        assert rows[1]["market_id"] == "A"


# ---------------------------------------------------------------------------
# normalize_poly edge cases
# ---------------------------------------------------------------------------


class TestNormalizePolyEdgeCases:
    def test_normalize_poly_rewards_config_rate(self):
        # total_daily_rate missing, rate_per_day from rewards_config used
        markets = [{
            "condition_id": "MARKET-001",
            "rewards_config": [{"rate_per_day": "250.50"}],
            "rewards_min_size": "5.0",
            "rewards_max_spread": "1.0",
        }]
        clob_params = {}
        rows = lp.normalize_poly(markets, clob_params)
        assert rows[0]["reward_per_day_usd"] == 250.50

    def test_normalize_poly_rate_defaults_zero(self):
        markets = [{"condition_id": "MARKET-001"}]
        rows = lp.normalize_poly(markets, {})
        assert rows[0]["reward_per_day_usd"] == 0.0

    def test_normalize_poly_target_size_from_market(self):
        markets = [{
            "condition_id": "MARKET-001",
            "total_daily_rate": "100.0",
            "rewards_min_size": "123.45",
        }]
        rows = lp.normalize_poly(markets, {})
        assert rows[0]["target_size_fp"] == 123.45

    def test_normalize_poly_max_spread_from_market(self):
        markets = [{
            "condition_id": "MARKET-001",
            "total_daily_rate": "100.0",
            "rewards_max_spread": "2.5",
        }]
        rows = lp.normalize_poly(markets, {})
        assert rows[0]["max_spread_cents"] == 2.5

    def test_normalize_poly_clob_params_empty_dict_when_missing_condition(self):
        markets = [{"condition_id": "MISSING", "total_daily_rate": "100.0"}]
        clob_params = {"OTHER": {"r": {"mos": "1.0"}}}
        rows = lp.normalize_poly(markets, clob_params)
        assert rows[0]["min_order_size"] is None
        assert rows[0]["min_tick"] is None
        assert rows[0]["maker_fee_bps"] is None
        assert rows[0]["taker_fee_bps"] is None

    def test_normalize_poly_empty_returns_empty(self):
        assert lp.normalize_poly([], {}) == []


# ---------------------------------------------------------------------------
# family_flags edge cases
# ---------------------------------------------------------------------------


class TestFamilyFlagsEdgeCases:
    def test_family_flags_none(self):
        assert lp.family_flags(None) == ""

    def test_family_flags_multiple_families_same_ticker(self):
        # KXHYPE matches both crypto (via KXHYPE) only once
        result = lp.family_flags("KXHYPE")
        assert result == "crypto"

    def test_family_flags_case_insensitive(self):
        assert "crypto" in lp.family_flags("kxbtc")


# ---------------------------------------------------------------------------
# _days edge cases
# ---------------------------------------------------------------------------


class TestDaysEdgeCases:
    def test_days_negative_duration(self):
        # end before start => max(..., 0.0) => 0.0
        result = lp._days("2027-01-02T00:00:00Z", "2027-01-01T00:00:00Z")
        assert result == 0.0

    def test_days_fractional(self):
        # 12 hours => 0.5
        result = lp._days("2027-01-01T00:00:00Z", "2027-01-01T12:00:00Z")
        assert abs(result - 0.5) < 1e-9


if __name__ == "__main__":
    import pathlib
    sys.path.insert(0, str(pathlib.Path(__file__).parent))
    pytest.main([__file__, "-v"])
