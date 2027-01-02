#!/usr/bin/env python3
"""GAP108-15 third-pass edge audit of polymarket_us_client.py.

DRY-only, pure/mocked fixtures: no live network, keys or services. No
production edits.

Filled gaps (existing suites leave these open):
1. _build_order_params - ZERO direct coverage anywhere. Construction plus
   edges: yes/no intents, YES-price literal vs NO complement (4-decimal
   complement then 2-decimal amount), GTC vs GTD and empty good_till_time,
   optional client_order_id (empty/None omitted), zero/negative/huge
   contracts, 0/1 prices, non-finite prices (nan/inf/-inf), case-sensitive
   side (only exact "yes" is YES), empty slug.
2. usd_cash_balance - NO direct coverage anywhere. Missing/None/empty
   balances, missing/None/non-numeric currentBalance, case-sensitive
   currency, negative/huge/non-finite values, and a malformed non-dict
   entry (currently raises AttributeError - finding).
3. get_events - the box/arbitrage tests use fake clients, not this function.
   Dict/object return shapes, missing events key, None events, exception
   swallowing, limit passthrough (0/negative/huge) and the reads lane.
4. close_position - no direct coverage. Dry-run block before client access,
   success call shape, exception -> False, orders lane.
5. find_fill_by_client_order_id - basic linked-fill test only. Cursor/eof
   pagination, non-trade skip, trade None, missing activities key, the
   100-page cap (off-by-one), API error wrapping without secrets.
6. find_order_by_client_order_id - basic pagination only. snake_case
   client_order_id in open orders, order missing id skipped then a short
   history page breaks, history exception and open-orders exception wrapped.
7. cancel_order - auto-resolve covered. Explicit market_slug skips the
   lookup, cancel exception -> False, auto-lookup no-match -> False,
   auto-lookup list exception -> False, dry-run block.

Characterization tests pin current unvalidated behavior for non-finite
prices, negative/sub-cent amounts, case-sensitive side, and malformed
balance entries; they are audit findings, not fixes.
"""

from __future__ import annotations

import math
import sys
from unittest.mock import MagicMock

import pytest

pytest.importorskip("polymarket_us")
sys.path.insert(0, "/opt/HydrogenBot")

import polymarket_us_client as c


# ---------------------------------------------------------------------------
# Shared fixtures/helpers: no sleeps, no network, record rate-limit lanes
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _rate_spy(monkeypatch):
    """Replace the pacer with a recorder so tests stay fast and can assert lanes."""
    calls = []

    def _spy(min_gap=0.20, lane="reads"):
        calls.append((min_gap, lane))

    monkeypatch.setattr(c, "_enforce_rate_limit", _spy)
    return calls


def _authed_client(monkeypatch):
    client = MagicMock()
    monkeypatch.setattr(c, "_get_authenticated_client", lambda: client)
    return client


def _unauth_client(monkeypatch, result=None, exc=None):
    client = MagicMock()
    if exc is not None:
        client.events.list.side_effect = exc
    else:
        client.events.list.return_value = result
    monkeypatch.setattr(c, "_get_unauth_client", lambda: client)
    return client


def _build(**overrides):
    kwargs = {
        "slug": "m",
        "side": "yes",
        "price_dollars": 0.62,
        "contracts": 5,
    }
    kwargs.update(overrides)
    return c._build_order_params(**kwargs)


# ---------------------------------------------------------------------------
# 1. _build_order_params: pure construction, zero existing direct coverage
# ---------------------------------------------------------------------------


class TestBuildOrderParams:
    def test_yes_side_buys_long_at_literal_price(self):
        p = _build(side="yes", price_dollars=0.62, contracts=5)
        assert p["intent"] == "ORDER_INTENT_BUY_LONG"
        assert p["price"] == {"value": "0.62", "currency": "USD"}
        assert p["quantity"] == 5
        assert p["type"] == "ORDER_TYPE_LIMIT"
        assert p["participateDontInitiate"] is True
        assert p["manualOrderIndicator"] == "MANUAL_ORDER_INDICATOR_AUTOMATIC"
        assert p["tif"] == "TIME_IN_FORCE_GOOD_TILL_CANCEL"
        assert "goodTillTime" not in p
        assert "clientOrderId" not in p

    def test_no_side_buys_short_at_complement(self):
        p = _build(side="no", price_dollars=0.38)
        assert p["intent"] == "ORDER_INTENT_BUY_SHORT"
        assert p["price"]["value"] == "0.62"

    def test_no_side_rounds_complement_to_four_decimals_then_two(self):
        # 1 - 0.3333 = 0.6667 (4dp), then formatted to 2dp -> "0.67"
        p = _build(side="no", price_dollars=0.3333)
        assert p["price"]["value"] == "0.67"

    def test_good_till_time_sets_gtd_and_includes_value(self):
        tif = "2026-11-19T15:30:00+00:00"
        p = _build(good_till_time=tif)
        assert p["tif"] == "TIME_IN_FORCE_GOOD_TILL_DATE"
        assert p["goodTillTime"] == tif

    def test_empty_good_till_time_falls_back_to_gtc(self):
        p = _build(good_till_time="")
        assert p["tif"] == "TIME_IN_FORCE_GOOD_TILL_CANCEL"
        assert "goodTillTime" not in p

    def test_client_order_id_included_when_truthy(self):
        p = _build(client_order_id="CID-1")
        assert p["clientOrderId"] == "CID-1"

    @pytest.mark.parametrize("cid", [None, ""])
    def test_client_order_id_omitted_when_falsy(self, cid):
        p = _build(client_order_id=cid)
        assert "clientOrderId" not in p

    @pytest.mark.parametrize("contracts", [0, -1, 10 ** 9])
    def test_contracts_pass_through_without_validation(self, contracts):
        p = _build(contracts=contracts)
        assert p["quantity"] == contracts

    @pytest.mark.parametrize("price,expected", [(0.0, "0.00"), (1.0, "1.00")])
    def test_price_zero_and_one_boundaries(self, price, expected):
        p = _build(price_dollars=price)
        assert p["price"]["value"] == expected

    @pytest.mark.parametrize(
        "price,expected",
        [
            (float("nan"), "nan"),
            (float("inf"), "inf"),
            (float("-inf"), "-inf"),
        ],
    )
    def test_non_finite_price_is_not_clamped(self, price, expected):
        # Finding: no validation, so non-finite prices reach the venue payload.
        p = _build(price_dollars=price)
        assert p["price"]["value"] == expected

    @pytest.mark.parametrize("side", ["YES", "NO", "yes ", "no "])
    def test_side_is_case_sensitive_only_exact_yes(self, side):
        # Finding: only the exact string "yes" is YES; every other value
        # (including wrong case/trailing space) is treated as BUY_SHORT.
        p = _build(side=side, price_dollars=0.25)
        assert p["intent"] == "ORDER_INTENT_BUY_SHORT"
        assert p["price"]["value"] == "0.75"

    def test_empty_slug_passes_through(self):
        p = _build(slug="")
        assert p["marketSlug"] == ""


# ---------------------------------------------------------------------------
# 2. _poly_amount formatting edges
# ---------------------------------------------------------------------------


class TestPolyAmountFormatting:
    @pytest.mark.parametrize(
        "value,expected",
        [
            (0.0, "0.00"),
            (1.0, "1.00"),
            (0.91, "0.91"),
            (0.001, "0.00"),
            (-0.001, "-0.00"),
            (-0.01, "-0.01"),
            (1e20, "100000000000000000000.00"),
            (float("nan"), "nan"),
            (float("inf"), "inf"),
        ],
    )
    def test_two_decimal_amount_formatting(self, value, expected):
        # Finding: no validation/clamping; sub-cent values round to 0.00 and
        # non-finite values emit non-numeric strings.
        assert c._poly_amount(value) == {"value": expected, "currency": "USD"}

    def test_negative_zero_formatting(self):
        assert c._poly_amount(-0.0)["value"] == "-0.00"


# ---------------------------------------------------------------------------
# 3. usd_cash_balance: no direct coverage anywhere
# ---------------------------------------------------------------------------


class TestUsdCashBalance:
    def test_missing_balances_key_returns_zero(self):
        assert c.usd_cash_balance({}) == 0.0

    @pytest.mark.parametrize("data", [{"balances": None}, {"balances": []}])
    def test_none_or_empty_balances_returns_zero(self, data):
        assert c.usd_cash_balance(data) == 0.0

    def test_returns_usd_entry(self):
        data = {"balances": [{"currency": "USD", "currentBalance": 12.34}]}
        assert c.usd_cash_balance(data) == 12.34

    def test_skips_non_usd_before_usd(self):
        data = {
            "balances": [
                {"currency": "USD", "currentBalance": 1.0},
                {"currency": "EUR", "currentBalance": 999.0},
            ]
        }
        assert c.usd_cash_balance(data) == 1.0

    def test_non_usd_only_returns_zero(self):
        data = {"balances": [{"currency": "EUR", "currentBalance": 999.0}]}
        assert c.usd_cash_balance(data) == 0.0

    def test_missing_current_balance_returns_zero(self):
        data = {"balances": [{"currency": "USD"}]}
        assert c.usd_cash_balance(data) == 0.0

    def test_none_current_balance_returns_zero(self):
        data = {"balances": [{"currency": "USD", "currentBalance": None}]}
        assert c.usd_cash_balance(data) == 0.0

    @pytest.mark.parametrize("raw", ["12.5", 12.5, True])
    def test_numeric_string_or_number_coerced(self, raw):
        data = {"balances": [{"currency": "USD", "currentBalance": raw}]}
        assert c.usd_cash_balance(data) == float(raw)

    @pytest.mark.parametrize("raw", ["abc", ""])
    def test_non_numeric_string_returns_zero(self, raw):
        data = {"balances": [{"currency": "USD", "currentBalance": raw}]}
        assert c.usd_cash_balance(data) == 0.0

    def test_currency_match_is_case_sensitive(self):
        data = {"balances": [{"currency": "usd", "currentBalance": 5.0}]}
        # Finding: the currency filter is case-sensitive.
        assert c.usd_cash_balance(data) == 0.0

    def test_negative_and_huge_preserved(self):
        neg = {"balances": [{"currency": "USD", "currentBalance": -5.0}]}
        huge = {"balances": [{"currency": "USD", "currentBalance": 1e308}]}
        assert c.usd_cash_balance(neg) == -5.0
        assert c.usd_cash_balance(huge) == 1e308

    def test_non_finite_balance_preserved(self):
        nan = {"balances": [{"currency": "USD", "currentBalance": float("nan")}]}
        inf = {"balances": [{"currency": "USD", "currentBalance": float("inf")}]}
        assert math.isnan(c.usd_cash_balance(nan))
        assert c.usd_cash_balance(inf) == float("inf")

    def test_malformed_non_dict_entry_raises_attribute_error(self):
        # Finding: a non-dict entry raises AttributeError; only the numeric
        # conversion is guarded, not the entry shape.
        with pytest.raises(AttributeError):
            c.usd_cash_balance({"balances": ["USD"]})


# ---------------------------------------------------------------------------
# 4. get_events: shape normalization and limit passthrough
# ---------------------------------------------------------------------------


class _EventsResponse:
    def __init__(self, events):
        self.events = events


class TestGetEvents:
    def test_dict_with_events_returns_list(self, monkeypatch, _rate_spy):
        client = _unauth_client(monkeypatch, {"events": [{"id": "1"}]})
        assert c.get_events(7) == [{"id": "1"}]
        client.events.list.assert_called_once_with({"limit": 7})
        assert ("reads",) in [(lane,) for _, lane in _rate_spy]

    def test_dict_missing_events_returns_empty(self, monkeypatch):
        client = _unauth_client(monkeypatch, {"foo": 1})
        assert c.get_events() == []
        client.events.list.assert_called_once_with({"limit": 100})

    def test_object_with_events_attribute(self, monkeypatch):
        client = _unauth_client(monkeypatch, _EventsResponse([{"id": "2"}]))
        assert c.get_events() == [{"id": "2"}]

    def test_object_events_none_returns_empty(self, monkeypatch):
        client = _unauth_client(monkeypatch, _EventsResponse(None))
        assert c.get_events() == []

    def test_exception_returns_empty(self, monkeypatch):
        _unauth_client(monkeypatch, exc=RuntimeError("network-secret"))
        assert c.get_events() == []

    @pytest.mark.parametrize("limit", [0, -1, 10 ** 9])
    def test_limit_passthrough_edges(self, monkeypatch, limit):
        client = _unauth_client(monkeypatch, {"events": []})
        assert c.get_events(limit) == []
        client.events.list.assert_called_once_with({"limit": limit})

    def test_reads_lane_used(self, monkeypatch, _rate_spy):
        _unauth_client(monkeypatch, {"events": []})
        c.get_events()
        assert any(lane == "reads" for _, lane in _rate_spy)


# ---------------------------------------------------------------------------
# 5. close_position: no direct coverage
# ---------------------------------------------------------------------------


class TestClosePosition:
    def test_dry_run_blocked_before_client_access(self, monkeypatch, _rate_spy):
        monkeypatch.setattr(c.config, "DRY_RUN", True)
        client = MagicMock()
        monkeypatch.setattr(c, "_get_authenticated_client", lambda: client)
        assert c.close_position("slug") is False
        client.orders.close_position.assert_not_called()
        assert _rate_spy == []

    def test_success_closes_by_slug(self, monkeypatch, _rate_spy):
        monkeypatch.setattr(c.config, "DRY_RUN", False)
        client = _authed_client(monkeypatch)
        assert c.close_position("slug-1") is True
        client.orders.close_position.assert_called_once_with(
            {"marketSlug": "slug-1"})
        assert ("orders",) in [(lane,) for _, lane in _rate_spy]

    def test_exception_returns_false(self, monkeypatch, _rate_spy):
        monkeypatch.setattr(c.config, "DRY_RUN", False)
        client = _authed_client(monkeypatch)
        client.orders.close_position.side_effect = RuntimeError("close-secret")
        assert c.close_position("slug-1") is False

    def test_orders_lane_used(self, monkeypatch, _rate_spy):
        monkeypatch.setattr(c.config, "DRY_RUN", False)
        _authed_client(monkeypatch)
        c.close_position("slug-1")
        assert ("orders",) in [(lane,) for _, lane in _rate_spy]


# ---------------------------------------------------------------------------
# 6. find_fill_by_client_order_id: pagination/edge gaps
# ---------------------------------------------------------------------------


def _fill_client(monkeypatch, pages):
    client = MagicMock()
    client.get.side_effect = pages
    monkeypatch.setattr(c, "_get_authenticated_client", lambda: client)
    return client


class TestFindFillPaginationEdges:
    def test_cursor_and_eof_pagination(self, monkeypatch, _rate_spy):
        client = _fill_client(monkeypatch, [
            {"activities": [
                {"type": "ACTIVITY_TYPE_ORDER",
                 "trade": {"clientOrderId": "OTHER"}},
            ], "nextCursor": "c1"},
            {"activities": [
                {"type": "ACTIVITY_TYPE_TRADE",
                 "trade": {"client_order_id": "CID", "orderId": "F1"}},
            ], "eof": True},
        ])
        fill = c.find_fill_by_client_order_id("CID", "slug")
        assert fill["orderId"] == "F1"
        assert len(client.get.call_args_list) == 2
        first_url = client.get.call_args_list[0].args[0]
        second_url = client.get.call_args_list[1].args[0]
        assert "cursor=c1" in second_url
        assert "types=ACTIVITY_TYPE_TRADE" in first_url
        assert "marketSlug=slug" in first_url

    def test_eof_without_cursor_stops_after_one_page(self, monkeypatch):
        client = _fill_client(monkeypatch, [
            {"activities": [{"type": "ACTIVITY_TYPE_TRADE",
                             "trade": {"clientOrderId": "OTHER"}}],
             "eof": True},
        ])
        assert c.find_fill_by_client_order_id("CID", "slug") is None
        assert len(client.get.call_args_list) == 1

    def test_missing_activities_key_treated_as_empty(self, monkeypatch):
        client = _fill_client(monkeypatch, [{"eof": True}])
        assert c.find_fill_by_client_order_id("CID", "slug") is None
        assert len(client.get.call_args_list) == 1

    def test_non_trade_and_none_trade_skipped(self, monkeypatch):
        client = _fill_client(monkeypatch, [
            {"activities": [
                {"type": "ACTIVITY_TYPE_ORDER", "trade": {"clientOrderId": "CID"}},
                {"type": "ACTIVITY_TYPE_TRADE", "trade": None},
                {"type": "ACTIVITY_TYPE_TRADE",
                 "trade": {"clientOrderId": "CID"}},
            ], "eof": True},
        ])
        fill = c.find_fill_by_client_order_id("CID", "slug")
        assert fill["clientOrderId"] == "CID"

    def test_100_page_cap_returns_none(self, monkeypatch):
        # Off-by-one: the loop is range(100), so exactly 100 pages is the cap
        # even though every page still carries a nextCursor.
        pages = [{"activities": [], "nextCursor": f"c{i}"} for i in range(100)]
        client = _fill_client(monkeypatch, pages)
        assert c.find_fill_by_client_order_id("CID", "slug") is None
        assert len(client.get.call_args_list) == 100

    def test_api_error_wrapped_without_secret(self, monkeypatch):
        _fill_client(monkeypatch, [RuntimeError("fill-secret-123")])
        with pytest.raises(c.PolymarketAPIError) as exc:
            c.find_fill_by_client_order_id("CID", "slug")
        assert "RuntimeError" in str(exc.value)
        assert "fill-secret-123" not in str(exc.value)


# ---------------------------------------------------------------------------
# 7. find_order_by_client_order_id: pagination/edge gaps
# ---------------------------------------------------------------------------


def _order_client(monkeypatch, list_side_effect, get_result=None):
    client = MagicMock()
    client.orders.list.side_effect = list_side_effect
    if get_result is not None:
        client.get.return_value = get_result
    monkeypatch.setattr(c, "_get_authenticated_client", lambda: client)
    return client


class TestFindOrderPaginationEdges:
    def test_snake_case_client_id_in_open_orders_refetches(self, monkeypatch):
        client = _order_client(
            monkeypatch,
            [{"orders": [{"id": "V1", "client_order_id": "CID"}]}],
            get_result={"id": "V1", "client_order_id": "CID",
                        "state": "ORDER_STATE_OPEN"},
        )
        found = c.find_order_by_client_order_id("CID")
        assert found["id"] == "V1"
        client.get.assert_called_once_with("/v1/order/V1", authenticated=True)

    def test_order_missing_id_skipped_then_short_history_breaks(self, monkeypatch):
        client = _order_client(
            monkeypatch,
            [
                {"orders": [{"clientOrderId": "CID"}]},
                {"orders": [{"id": "V2", "clientOrderId": "CID"}]},
            ],
            get_result={"id": "V2", "clientOrderId": "CID",
                        "state": "ORDER_STATE_FILLED"},
        )
        found = c.find_order_by_client_order_id("CID")
        assert found["id"] == "V2"
        # Open orders + one history page (len < 100 breaks).
        assert len(client.orders.list.call_args_list) == 2

    def test_history_exception_wrapped_without_secret(self, monkeypatch):
        _order_client(monkeypatch, [{"orders": []},
                                   RuntimeError("history-secret-123")])
        with pytest.raises(c.PolymarketAPIError) as exc:
            c.find_order_by_client_order_id("CID")
        assert "RuntimeError" in str(exc.value)
        assert "history-secret-123" not in str(exc.value)

    def test_open_orders_exception_wrapped_without_secret(self, monkeypatch):
        _order_client(monkeypatch, RuntimeError("open-secret-123"))
        with pytest.raises(c.PolymarketAPIError) as exc:
            c.find_order_by_client_order_id("CID")
        assert "Open orders failed" in str(exc.value)
        assert "open-secret-123" not in str(exc.value)


# ---------------------------------------------------------------------------
# 8. cancel_order: explicit slug and failure paths
# ---------------------------------------------------------------------------


class TestCancelOrderExplicitAndFailures:
    def test_explicit_slug_skips_open_orders_lookup(self, monkeypatch, _rate_spy):
        monkeypatch.setattr(c.config, "DRY_RUN", False)
        client = _authed_client(monkeypatch)
        assert c.cancel_order("ORD-1", market_slug="slug-1") is True
        client.orders.list.assert_not_called()
        client.orders.cancel.assert_called_once_with(
            "ORD-1", {"marketSlug": "slug-1"})

    def test_cancel_exception_returns_false(self, monkeypatch, _rate_spy):
        monkeypatch.setattr(c.config, "DRY_RUN", False)
        client = _authed_client(monkeypatch)
        client.orders.cancel.side_effect = RuntimeError("cancel-secret-123")
        assert c.cancel_order("ORD-1", market_slug="slug-1") is False

    def test_auto_lookup_no_match_returns_false(self, monkeypatch, _rate_spy):
        monkeypatch.setattr(c.config, "DRY_RUN", False)
        client = _authed_client(monkeypatch)
        client.orders.list.return_value = {"orders": [{"id": "OTHER"}]}
        assert c.cancel_order("ORD-1") is False
        client.orders.cancel.assert_not_called()

    def test_auto_lookup_list_exception_returns_false(self, monkeypatch, _rate_spy):
        monkeypatch.setattr(c.config, "DRY_RUN", False)
        client = _authed_client(monkeypatch)
        client.orders.list.side_effect = RuntimeError("open-secret-123")
        assert c.cancel_order("ORD-1") is False
        client.orders.cancel.assert_not_called()

    def test_dry_run_blocked_before_client_access(self, monkeypatch, _rate_spy):
        monkeypatch.setattr(c.config, "DRY_RUN", True)
        client = MagicMock()
        monkeypatch.setattr(c, "_get_authenticated_client", lambda: client)
        assert c.cancel_order("ORD-1", market_slug="slug-1") is False
        client.orders.cancel.assert_not_called()
        assert _rate_spy == []