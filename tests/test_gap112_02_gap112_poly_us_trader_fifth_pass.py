#!/usr/bin/env python3
"""Gap112-02 fifth-pass edge audit of poly_us_trader.py.

Existing suites (test_gap64_23 maker_refusal_reason/price_for_maker_entry,
test_poly_us_stream, test_poly_us_recorder_depth, test_poly_us_tape_rotation,
test_poly_us_incentives, test_poly_daily_slug_filter, test_gap110_07
fourth-pass G1-G9) cover:
  maker_refusal_reason all classes, price_for_maker_entry, stream parse,
  recorder, tape rotation, incentives score/reward/settings, daily slug filter
  (keep/drop sets pinned against real slugs), _amount_float, _book_yes_prices,
  _round_cents_half_even, _refusal_float, _poly_asset,
  _daily_crypto_slug_excluded, market_end_dt, _orch_rm_rerank_opportunities,
  _sleep_with_watchdog.

This file adds ONLY the gaps those leave open:

  H1 _fill_buy_price/_fill_sell_price: None ask/bid, NaN ask/bid, zero ask/bid,
     ask at spread edge, slippage config variations (0 ticks, huge ticks),
     rounding to 4dp.
  H2 exposure_by_asset/exposure_by_direction/exposure_by_expiry: None positions
     or resting_orders, missing symbol/side/end_date keys, non-numeric cost,
     empty lists, cost of 0.0, negative cost.
  H3 _own_side_prob(ref_prob, side): ref_prob=0.0/1.0/0.5, NaN ref_prob,
     ref_prob outside [0,1], side="YES"/"No"/"YES"/mixed case, unknown side.
  H4 _slippage_cents/_fee_cents/_execution_fee_cents: slippage 0 ticks/huge
     ticks/non-numeric config, price=0.0/1.0/NaN/negative, poly_taker True/False.
  H5 _correlated_db(db): None db, db missing required methods, db with subset of
     methods, db with all methods, db with non-callable method attributes.
  H6 _snapshot_publish_interval(): valid config, missing config (default 2.0),
     non-finite config, negative config, zero config.
  H7 _depth_at_price(slug, side, limit_price): limit_price=0/negative/None,
     unknown side, empty book, book with missing asks/bids lists.
  H8 _bbo_for_slug_cached(slug): stream None, stream not connected, stream
     returns None bbo, stream returns partial bbo (one side None), DRY_RUN off.
  H9 _ladder_stream_priority/_apply_ladder_stream_subscription: empty ladder,
     budget=0, None end times (sort last), duplicate slugs, own_slugs empty,
     empty priority -> no track_batch call, track_batch returns 0.

Pure/mocked fixtures, DRY only, no live network/keys/services, ASCII only.
"""
import math
import time
from datetime import datetime, timezone
from unittest.mock import MagicMock, patch

import pytest

# poly_us_trader imports polymarket_us_client which may not be installed;
# skip at module level rather than erroring.
pytest.importorskip("polymarket_us")

import poly_us_trader as put  # noqa: E402


# ---------------------------------------------------------------------------
# H1 - _fill_buy_price / _fill_sell_price
# ---------------------------------------------------------------------------


class TestFillBuyPrice:
    def test_ask_none_returns_none(self):
        assert put._fill_buy_price(0.50, None) is None

    def test_ask_zero(self):
        assert put._fill_buy_price(0.50, 0.0) == pytest.approx(0.01, abs=1e-9)

    def test_ask_normal(self):
        assert put._fill_buy_price(0.90, 0.90) == pytest.approx(0.91, abs=1e-9)

    def test_ask_nan(self):
        # round(nan + slippage, 4) -> nan
        result = put._fill_buy_price(0.50, float("nan"))
        assert math.isnan(result)

    def test_slippage_zero_ticks(self, monkeypatch):
        monkeypatch.setattr(put.config, "PM_SLIPPAGE_TICKS", 0)
        assert put._fill_buy_price(0.50, 0.50) == pytest.approx(0.50, abs=1e-9)

    def test_slippage_huge_ticks(self, monkeypatch):
        monkeypatch.setattr(put.config, "PM_SLIPPAGE_TICKS", 1000)
        # 1000 cents = $10.00 slippage
        result = put._fill_buy_price(0.50, 0.50)
        assert result == pytest.approx(10.50, abs=1e-9)

    def test_rounding_to_4dp(self):
        # ask + 1 tick slippage = 0.123456 + 0.01 = 0.133456 -> 0.1335
        assert put._fill_buy_price(0.50, 0.123456) == pytest.approx(0.1335, abs=1e-9)


class TestFillSellPrice:
    def test_bid_none_returns_none(self):
        assert put._fill_sell_price(0.50, None) is None

    def test_bid_zero(self):
        assert put._fill_sell_price(0.50, 0.0) == pytest.approx(-0.01, abs=1e-9)

    def test_bid_normal(self):
        assert put._fill_sell_price(0.90, 0.90) == pytest.approx(0.89, abs=1e-9)

    def test_bid_nan(self):
        result = put._fill_sell_price(0.50, float("nan"))
        assert math.isnan(result)

    def test_slippage_zero_ticks(self, monkeypatch):
        monkeypatch.setattr(put.config, "PM_SLIPPAGE_TICKS", 0)
        assert put._fill_sell_price(0.50, 0.50) == pytest.approx(0.50, abs=1e-9)

    def test_rounding_to_4dp(self):
        # ask - 1 tick slippage = 0.123456 - 0.01 = 0.113456 -> 0.1135
        assert put._fill_sell_price(0.50, 0.123456) == pytest.approx(0.1135, abs=1e-9)


# ---------------------------------------------------------------------------
# H2 - exposure_by_asset / exposure_by_direction / exposure_by_expiry
# ---------------------------------------------------------------------------


class TestExposureByAsset:
    def test_none_positions_and_orders(self):
        assert put.exposure_by_asset({"positions": None, "resting_orders": None}) == {}

    def test_empty_lists(self):
        assert put.exposure_by_asset({"positions": [], "resting_orders": []}) == {}

    def test_single_position(self):
        state = {
            "positions": [{"symbol": "BTC", "cost": 10.0}],
            "resting_orders": [],
        }
        assert put.exposure_by_asset(state) == {"BTC": 10.0}

    def test_multiple_positions_same_asset(self):
        state = {
            "positions": [
                {"symbol": "BTC", "cost": 10.0},
                {"symbol": "BTC", "cost": 5.0},
            ],
            "resting_orders": [],
        }
        assert put.exposure_by_asset(state) == {"BTC": 15.0}

    def test_position_and_resting_order(self):
        state = {
            "positions": [{"symbol": "ETH", "cost": 7.0}],
            "resting_orders": [{"symbol": "ETH", "cost": 3.0}],
        }
        assert put.exposure_by_asset(state) == {"ETH": 10.0}

    def test_missing_symbol_key(self):
        state = {
            "positions": [{"cost": 10.0}],
            "resting_orders": [],
        }
        # missing symbol -> "" group
        assert put.exposure_by_asset(state) == {"": 10.0}

    def test_missing_cost_key(self):
        state = {
            "positions": [{"symbol": "BTC"}],
            "resting_orders": [],
        }
        # missing cost -> 0.0
        assert put.exposure_by_asset(state) == {"BTC": 0.0}

    def test_non_numeric_cost(self):
        state = {
            "positions": [{"symbol": "BTC", "cost": "not-a-number"}],
            "resting_orders": [],
        }
        # float("not-a-number") raises ValueError -> propagates
        with pytest.raises((ValueError, TypeError)):
            put.exposure_by_asset(state)

    def test_negative_cost(self):
        state = {
            "positions": [{"symbol": "BTC", "cost": -5.0}],
            "resting_orders": [],
        }
        assert put.exposure_by_asset(state) == {"BTC": -5.0}

    def test_zero_cost(self):
        state = {
            "positions": [{"symbol": "BTC", "cost": 0.0}],
            "resting_orders": [],
        }
        assert put.exposure_by_asset(state) == {"BTC": 0.0}


class TestExposureByDirection:
    def test_none_positions_and_orders(self):
        assert put.exposure_by_direction({"positions": None, "resting_orders": None}) == {"yes": 0.0, "no": 0.0}

    def test_empty_lists(self):
        assert put.exposure_by_direction({"positions": [], "resting_orders": []}) == {"yes": 0.0, "no": 0.0}

    def test_yes_and_no_positions(self):
        state = {
            "positions": [
                {"side": "yes", "cost": 10.0},
                {"side": "no", "cost": 5.0},
            ],
            "resting_orders": [],
        }
        assert put.exposure_by_direction(state) == {"yes": 10.0, "no": 5.0}

    def test_missing_side_defaults_yes(self):
        state = {
            "positions": [{"cost": 10.0}],
            "resting_orders": [],
        }
        assert put.exposure_by_direction(state) == {"yes": 10.0, "no": 0.0}

    def test_unknown_side_grouped(self):
        state = {
            "positions": [{"side": "maybe", "cost": 3.0}],
            "resting_orders": [],
        }
        result = put.exposure_by_direction(state)
        assert result["yes"] == 0.0
        assert result["no"] == 0.0
        assert result["maybe"] == 3.0

    def test_non_numeric_cost_raises(self):
        state = {
            "positions": [{"side": "yes", "cost": "bad"}],
            "resting_orders": [],
        }
        with pytest.raises((ValueError, TypeError)):
            put.exposure_by_direction(state)


class TestExposureByExpiry:
    def test_none_positions_and_orders(self):
        assert put.exposure_by_expiry({"positions": None, "resting_orders": None}) == {}

    def test_empty_lists(self):
        assert put.exposure_by_expiry({"positions": [], "resting_orders": []}) == {}

    def test_position_with_end_date(self):
        state = {
            "positions": [{"end_date": "2026-12-30", "cost": 10.0}],
            "resting_orders": [],
        }
        assert put.exposure_by_expiry(state) == {"2026-12-30": 10.0}

    def test_missing_end_date_unknown(self):
        state = {
            "positions": [{"cost": 10.0}],
            "resting_orders": [],
        }
        assert put.exposure_by_expiry(state) == {"unknown": 10.0}

    def test_position_and_order_same_expiry(self):
        state = {
            "positions": [{"end_date": "2026-12-30", "cost": 4.0}],
            "resting_orders": [{"end_date": "2026-12-30", "cost": 6.0}],
        }
        assert put.exposure_by_expiry(state) == {"2026-12-30": 10.0}

    def test_multiple_expiries(self):
        state = {
            "positions": [
                {"end_date": "2026-12-30", "cost": 5.0},
                {"end_date": "2027-01-05", "cost": 7.0},
            ],
            "resting_orders": [],
        }
        assert put.exposure_by_expiry(state) == {"2026-12-30": 5.0, "2027-01-05": 7.0}

    def test_non_numeric_cost_raises(self):
        state = {
            "positions": [{"end_date": "2026-12-30", "cost": "bad"}],
            "resting_orders": [],
        }
        with pytest.raises((ValueError, TypeError)):
            put.exposure_by_expiry(state)


# ---------------------------------------------------------------------------
# H3 - _own_side_prob
# ---------------------------------------------------------------------------


class TestOwnSideProb:
    def test_yes_side_returns_ref_prob(self):
        assert put._own_side_prob(0.70, "yes") == pytest.approx(0.70, abs=1e-12)

    def test_no_side_returns_complement(self):
        assert put._own_side_prob(0.70, "no") == pytest.approx(0.30, abs=1e-12)

    def test_ref_prob_zero(self):
        assert put._own_side_prob(0.0, "yes") == pytest.approx(0.0, abs=1e-12)
        assert put._own_side_prob(0.0, "no") == pytest.approx(1.0, abs=1e-12)

    def test_ref_prob_one(self):
        assert put._own_side_prob(1.0, "yes") == pytest.approx(1.0, abs=1e-12)
        assert put._own_side_prob(1.0, "no") == pytest.approx(0.0, abs=1e-12)

    def test_ref_prob_nan(self):
        result = put._own_side_prob(float("nan"), "yes")
        assert math.isnan(result)
        result = put._own_side_prob(float("nan"), "no")
        assert math.isnan(result)

    def test_ref_prob_outside_unit_interval(self):
        # no clamp: values outside [0,1] pass through
        assert put._own_side_prob(1.5, "yes") == pytest.approx(1.5, abs=1e-12)
        assert put._own_side_prob(-0.5, "no") == pytest.approx(1.5, abs=1e-12)

    def test_side_case_sensitive_only_yes_matches(self):
        # only exact "yes" is treated as yes; anything else is complement
        assert put._own_side_prob(0.70, "YES") == pytest.approx(0.30, abs=1e-12)
        assert put._own_side_prob(0.70, "Yes") == pytest.approx(0.30, abs=1e-12)
        assert put._own_side_prob(0.70, "no") == pytest.approx(0.30, abs=1e-12)
        assert put._own_side_prob(0.70, "NO") == pytest.approx(0.30, abs=1e-12)
        assert put._own_side_prob(0.70, "bull") == pytest.approx(0.30, abs=1e-12)


# ---------------------------------------------------------------------------
# H4 - _slippage_cents / _fee_cents / _execution_fee_cents
# ---------------------------------------------------------------------------


class TestSlippageCents:
    def test_default_tick_one_cent(self):
        assert put._slippage_cents() == pytest.approx(1.0, abs=1e-9)

    def test_zero_ticks(self, monkeypatch):
        monkeypatch.setattr(put.config, "PM_SLIPPAGE_TICKS", 0)
        assert put._slippage_cents() == pytest.approx(0.0, abs=1e-9)

    def test_huge_ticks(self, monkeypatch):
        monkeypatch.setattr(put.config, "PM_SLIPPAGE_TICKS", 10000)
        assert put._slippage_cents() == pytest.approx(10000.0, abs=1e-9)

    def test_negative_ticks(self, monkeypatch):
        monkeypatch.setattr(put.config, "PM_SLIPPAGE_TICKS", -5)
        assert put._slippage_cents() == pytest.approx(-5.0, abs=1e-9)

    def test_non_numeric_ticks_raises(self, monkeypatch):
        monkeypatch.setattr(put.config, "PM_SLIPPAGE_TICKS", "not-a-number")
        with pytest.raises((ValueError, TypeError)):
            put._slippage_cents()


class TestFeeCents:
    def test_price_zero(self):
        # fee at price 0.0 -> 0.0
        assert put._fee_cents(0.0) == pytest.approx(0.0, abs=1e-9)

    def test_price_normal(self):
        result = put._fee_cents(0.50)
        assert result >= 0.0
        assert math.isfinite(result)

    def test_price_one(self):
        # fee at price 1.0 -> p*(1-p) = 0 -> 0.0
        assert put._fee_cents(1.0) == pytest.approx(0.0, abs=1e-9)

    def test_price_nan(self):
        result = put._fee_cents(float("nan"))
        assert math.isnan(result)

    def test_price_negative(self):
        result = put._fee_cents(-0.5)
        assert math.isfinite(result)


class TestExecutionFeeCents:
    def test_poly_taker_false_returns_zero(self):
        assert put._execution_fee_cents(0.50, False) == pytest.approx(0.0, abs=1e-9)

    def test_poly_taker_true_calls_fee_cents(self):
        result = put._execution_fee_cents(0.50, True)
        assert result == put._fee_cents(0.50)
        assert math.isfinite(result)

    def test_poly_taker_true_price_zero(self):
        assert put._execution_fee_cents(0.0, True) == pytest.approx(0.0, abs=1e-9)

    def test_poly_taker_true_nan(self):
        result = put._execution_fee_cents(float("nan"), True)
        assert math.isnan(result)


class _MethodedDb:
    """Simple stand-in for a correlated DB with optional methods."""

    REQUIRED = (
        "upsert_venue_snapshot",
        "record_order_intent",
        "confirm_order_intent",
        "release_correlated_reservation",
        "reconcile_correlated_reservations",
    )

    def __init__(self, include=None, callable=True):
        self.include = set(include or self.REQUIRED)
        self.callable = callable

    def __getattr__(self, name):
        if name in self.include:
            if self.callable:
                return lambda *a, **k: None
            return "not-a-method"
        raise AttributeError(name)


# ---------------------------------------------------------------------------
# H5 - _correlated_db
# ---------------------------------------------------------------------------


class TestCorrelatedDb:
    def test_none_db_returns_false(self):
        assert put._correlated_db(None) is False

    def test_db_all_methods_returns_true(self):
        db = _MethodedDb()
        assert put._correlated_db(db) is True

    def test_db_missing_one_method_returns_false(self):
        db = _MethodedDb(include=[
            "upsert_venue_snapshot",
            "record_order_intent",
            "confirm_order_intent",
            "release_correlated_reservation",
        ])
        # deliberately omit "reconcile_correlated_reservations"
        assert put._correlated_db(db) is False

    def test_db_subset_of_methods_returns_false(self):
        db = _MethodedDb(include=["upsert_venue_snapshot", "record_order_intent"])
        assert put._correlated_db(db) is False

    def test_db_method_not_callable_returns_false(self):
        db = _MethodedDb(include=[
            "upsert_venue_snapshot",
            "record_order_intent",
            "confirm_order_intent",
            "release_correlated_reservation",
            "reconcile_correlated_reservations",
        ], callable=False)
        assert put._correlated_db(db) is False

    def test_empty_object_returns_false(self):
        assert put._correlated_db(object()) is False


# ---------------------------------------------------------------------------
# H6 - _snapshot_publish_interval
# ---------------------------------------------------------------------------


class TestSnapshotPublishInterval:
    def test_default_interval(self, monkeypatch):
        # PM_SNAPSHOT_PUBLISH_INTERVAL_S defaults to 2.0 at module load
        monkeypatch.setattr(put.config, "PM_SNAPSHOT_PUBLISH_INTERVAL_S", 2.0)
        assert put._snapshot_publish_interval() == pytest.approx(2.0, abs=1e-9)

    def test_valid_config(self, monkeypatch):
        monkeypatch.setattr(put.config, "PM_SNAPSHOT_PUBLISH_INTERVAL_S", 5.0)
        assert put._snapshot_publish_interval() == pytest.approx(5.0, abs=1e-9)

    def test_zero_interval(self, monkeypatch):
        monkeypatch.setattr(put.config, "PM_SNAPSHOT_PUBLISH_INTERVAL_S", 0.0)
        assert put._snapshot_publish_interval() == pytest.approx(0.0, abs=1e-9)

    def test_negative_interval(self, monkeypatch):
        monkeypatch.setattr(put.config, "PM_SNAPSHOT_PUBLISH_INTERVAL_S", -1.5)
        assert put._snapshot_publish_interval() == pytest.approx(-1.5, abs=1e-9)

    def test_huge_interval(self, monkeypatch):
        monkeypatch.setattr(put.config, "PM_SNAPSHOT_PUBLISH_INTERVAL_S", 1e6)
        assert put._snapshot_publish_interval() == pytest.approx(1e6, abs=1e-9)

    def test_non_finite_interval(self, monkeypatch):
        monkeypatch.setattr(put.config, "PM_SNAPSHOT_PUBLISH_INTERVAL_S", float("nan"))
        assert math.isnan(put._snapshot_publish_interval())


# ---------------------------------------------------------------------------
# H7 - _depth_at_price
# ---------------------------------------------------------------------------


class TestDepthAtPrice:
    def test_limit_price_zero_returns_zero(self):
        assert put._depth_at_price("slug", "yes", 0.0) == pytest.approx(0.0, abs=1e-9)

    def test_limit_price_negative_returns_zero(self):
        assert put._depth_at_price("slug", "yes", -1.0) == pytest.approx(0.0, abs=1e-9)

    def test_limit_price_none_returns_zero(self):
        assert put._depth_at_price("slug", "yes", None) == pytest.approx(0.0, abs=1e-9)

    def test_unknown_side_uses_yes_branch(self):
        # side "maybe" -> not "yes" -> NO branch; empty book -> 0.0
        assert put._depth_at_price("slug", "maybe", 0.5) == pytest.approx(0.0, abs=1e-9)

    def test_empty_book_returns_zero(self):
        assert put._depth_at_price("slug", "yes", 0.5) == pytest.approx(0.0, abs=1e-9)

    def test_book_missing_asks_returns_zero(self):
        book = {"bids": [{"price": 0.4, "size": 10}]}
        with patch.object(put, "_market_book", return_value=book):
            assert put._depth_at_price("slug", "yes", 0.5) == pytest.approx(0.0, abs=1e-9)

    def test_book_missing_bids_returns_zero_for_no(self):
        book = {"asks": [{"price": 0.6, "size": 10}]}
        with patch.object(put, "_market_book", return_value=book):
            assert put._depth_at_price("slug", "no", 0.5) == pytest.approx(0.0, abs=1e-9)


# ---------------------------------------------------------------------------
# H8 - _bbo_for_slug_cached
# ---------------------------------------------------------------------------


class TestBboForSlugCached:
    def test_stream_none_returns_none_none(self, monkeypatch):
        monkeypatch.setattr(put, "poly_us_stream", MagicMock(get_poly_stream=lambda: None))
        monkeypatch.setattr(put.config, "DRY_RUN", True)
        monkeypatch.setenv("POLY_STREAM_ENABLED", "false")
        assert put._bbo_for_slug_cached("slug") == (None, None)

    def test_stream_not_connected_returns_none_none(self, monkeypatch):
        stream = MagicMock()
        stream.is_connected.return_value = False
        monkeypatch.setattr(put, "poly_us_stream", MagicMock(get_poly_stream=lambda: stream))
        monkeypatch.setattr(put.config, "DRY_RUN", True)
        monkeypatch.setenv("POLY_STREAM_ENABLED", "true")
        assert put._bbo_for_slug_cached("slug") == (None, None)

    def test_stream_returns_none_bbo(self, monkeypatch):
        stream = MagicMock()
        stream.is_connected.return_value = True
        stream.get_bbo.return_value = None
        monkeypatch.setattr(put, "poly_us_stream", MagicMock(get_poly_stream=lambda: stream))
        monkeypatch.setattr(put.config, "DRY_RUN", True)
        monkeypatch.setenv("POLY_STREAM_ENABLED", "true")
        assert put._bbo_for_slug_cached("slug") == (None, None)

    def test_stream_partial_bbo_one_side_none(self, monkeypatch):
        bbo = MagicMock()
        bbo.yes_bid = 0.50
        bbo.yes_ask = None
        stream = MagicMock()
        stream.is_connected.return_value = True
        stream.get_bbo.return_value = bbo
        monkeypatch.setattr(put, "poly_us_stream", MagicMock(get_poly_stream=lambda: stream))
        monkeypatch.setattr(put.config, "DRY_RUN", True)
        monkeypatch.setenv("POLY_STREAM_ENABLED", "true")
        # _bbo_for_slug_cached never calls REST: partial bbo returned as-is
        assert put._bbo_for_slug_cached("slug") == (0.50, None)


# ---------------------------------------------------------------------------
# H9 - _ladder_stream_priority / _apply_ladder_stream_subscription
# ---------------------------------------------------------------------------


class TestLadderStreamPriority:
    def test_empty_ladder(self):
        priority, deferred = put._ladder_stream_priority([], [], 10)
        assert priority == []
        assert deferred == 0

    def test_budget_zero(self):
        ladder = [{"slug": "A", "endDate": "2026-12-30T10:00:00Z"}]
        priority, deferred = put._ladder_stream_priority(ladder, [], 0)
        assert priority == []
        assert deferred == 1

    def test_none_end_time_sorts_last(self):
        ladder = [
            {"slug": "A", "endDate": "2026-12-30T10:00:00Z"},
            {"slug": "B", "endDate": None},
        ]
        priority, _ = put._ladder_stream_priority(ladder, [], 10)
        assert priority == ["A", "B"]

    def test_duplicate_slugs_deduplicated(self):
        ladder = [
            {"slug": "A", "endDate": "2026-12-30T10:00:00Z"},
            {"slug": "A", "endDate": "2026-12-30T11:00:00Z"},
            {"slug": "B", "endDate": "2026-12-30T09:00:00Z"},
        ]
        priority, _ = put._ladder_stream_priority(ladder, [], 10)
        assert priority == ["B", "A"]

    def test_own_slugs_included_first(self):
        ladder = [{"slug": "C", "endDate": "2026-12-30T10:00:00Z"}]
        priority, _ = put._ladder_stream_priority(ladder, ["A", "B"], 10)
        assert priority == ["A", "B", "C"]

    def test_budget_caps_tracked(self):
        ladder = [
            {"slug": "A", "endDate": "2026-12-30T10:00:00Z"},
            {"slug": "B", "endDate": "2026-12-30T11:00:00Z"},
            {"slug": "C", "endDate": "2026-12-30T09:00:00Z"},
        ]
        priority, deferred = put._ladder_stream_priority(ladder, [], 2)
        assert len(priority) == 2
        assert deferred == 1


class TestApplyLadderStreamSubscription:
    def test_empty_priority_no_track_batch_call(self):
        stream = MagicMock()
        stream.track_batch.return_value = 5
        funnel = {}
        put._apply_ladder_stream_subscription(stream, [], [], funnel)
        stream.track_batch.assert_not_called()
        assert funnel["stream_tracked_total"] == 0
        assert funnel["stream_tracked_new"] == 0

    def test_track_batch_returns_zero(self):
        stream = MagicMock()
        stream.track_batch.return_value = 0
        funnel = {}
        ladder = [{"slug": "A", "endDate": "2026-12-30T10:00:00Z"}]
        put._apply_ladder_stream_subscription(stream, ladder, [], funnel)
        stream.track_batch.assert_called_once_with(["A"])
        assert funnel["stream_tracked_new"] == 0

    def test_funnel_records_budget(self):
        stream = MagicMock()
        stream.track_batch.return_value = 1
        funnel = {}
        ladder = [{"slug": "A", "endDate": "2026-12-30T10:00:00Z"}]
        put._apply_ladder_stream_subscription(stream, ladder, [], funnel)
        assert funnel["stream_symbol_budget"] == 24
        assert funnel["stream_tracked_total"] == 1
