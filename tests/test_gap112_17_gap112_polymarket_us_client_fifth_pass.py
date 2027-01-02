#!/usr/bin/env python3
"""GAP112-17 fifth-pass edge audit of polymarket_us_client.py.

DRY-only, pure/mocked fixtures: no live network, keys or services. No
production edits.

Already pinned by earlier passes and deliberately NOT duplicated here:
GAP102-05 (book 429 ladder/404/guard/fallback/non-dict conversion, missing
settlement key, unauth fallback, retry-after helpers), GAP64-04 (get_order_by_id
quoting, liquidity-program happy path/no client/exception/reads lane),
GAP108-15 (order params, usd_cash_balance, get_events, close_position,
find_fill/find_order pagination, cancel_order), tests/test_polymarket_us_client.py
(creds loading, portfolio/balances calls, preview/place happy paths, create
ambiguity, settlement success), and tests/test_polymarket_us_latency.py (ledger
rows, rotation, prune, verify-fail).

Filled gaps in this file:
1. place_maker_order: dry-run blocks BEFORE preview; preview=False skips the
   preview; preview None -> no create; GTD accepted -> create with GTD; GTD
   rejected + POLY_ALLOW_GTC_FALLBACK false -> None plus a critical emit event
   (key/severity/payload); GTD rejected + fallback enabled -> STILL creates
   with GTD (the fallback never substitutes GTC); ambiguous create raises
   PolymarketOrderAmbiguous vs non-ambiguous None; orders lane and arg
   passthrough.
2. get_market_settlement: object .settlement, string coercion, non-numeric
   settlement swallowed to None (no raise), 404/not-found/not-settled text
   variants, bulk lane, authenticated client preferred over unauth when creds
   exist.
3. prewarm: no creds False, success True, exception False, never raises.
4. close(): closes both cached clients, swallows close errors, resets both to
   None, no-op when both None.
5. _create_outcome_ambiguous direct matrix: TimeoutError/connection/timeout
   class names, 408/409/429, 500-599 inclusive, 4xx/600 not, and a STRING
   status "429" NOT ambiguous (characterization: status codes must be int).
6. _throttle_wait: ladder floors 1/2/4 with index clamp past the end, cap at
   _THROTTLE_MAX_S, Retry-After above the floor used, negative/invalid -> floor.
7. _retry_after_seconds: numeric, negative clamp, http-date future/past/naive
   (naive treated UTC), missing/invalid -> None, non-string header coerced.
8. get_active_liquidity_programs: parent metadata merged into timePeriods with
   PARENT winning on key conflict, liquidityProgram filter, period lacking
   marketSlug still merged, duplicate slug last-wins, program without
   timePeriods contributes nothing, non-dict entry -> error key (no programs
   key), non-list timePeriods -> TypeError error, error message truncated at
   200 chars, never_credited True, reads lane only.
9. find_order_by_client_order_id: exactly-100 page CONTINUES at offset 100
   with includeClosed (off-by-one boundary), match on the first page stops.
10. usd_cash_balance: a dict balances payload iterates keys and raises
    AttributeError (entry is str) - pinned crash edge.
11. get_open_orders: missing/None orders key -> [].
12. get_portfolio_positions/get_account_balances: reads lane, and missing creds
    raise RuntimeError (from outside the try) not PolymarketAPIError.
13. get_event_by_slug: a NON-429 failure is retried 3x with ZERO backoff and
    then returns {} (unlike get_market_book, which breaks) - pinned loop
    asymmetry; success dict passthrough and object without model_dump -> {}.
14. _get_client: credential change rebuilds the client, same creds reuse,
    partial creds -> None without constructing.
15. preview_order: venue exception -> None (no raise), orders lane.

Characterization tests pin current unvalidated behavior; they are audit
findings, not fixes. ASCII only, compile-clean.
"""

from __future__ import annotations

import sys
import types
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
from unittest.mock import MagicMock

import pytest

pytest.importorskip("polymarket_us")
sys.path.insert(0, "/opt/HydrogenBot")

import polymarket_us_client as c  # noqa: E402


# ---------------------------------------------------------------------------
# Shared helpers/fixtures: no sleeps, no network, record rate-limit lanes
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _rate_spy(monkeypatch):
    """Replace the pacer with a recorder so tests stay fast and assert lanes."""
    calls = []

    def _spy(min_gap=0.20, lane="reads"):
        calls.append((min_gap, lane))

    monkeypatch.setattr(c, "_enforce_rate_limit", _spy)
    return calls


class _FakeAPIError(Exception):
    """Exception carrying a venue-style status_code (or a string one)."""

    def __init__(self, msg="boom", status_code=None):
        super().__init__(msg)
        if status_code is not None:
            self.status_code = status_code


class _ReadTimeout(Exception):
    """Class name contains 'timeout' for the name-based ambiguity test."""


class _ConnectionReset(Exception):
    """Class name contains 'connection' for the name-based ambiguity test."""


class _WithRetryAfter:
    """Stand-in for an SDK exception exposing response.headers."""

    def __init__(self, retry_after):
        self.status_code = 429
        headers = {} if retry_after is None else {"retry-after": retry_after}
        self.response = types.SimpleNamespace(headers=headers)


def _authed_client(monkeypatch, result=None, exc=None):
    client = MagicMock()
    if exc is not None:
        client.orders.preview.side_effect = exc
    elif result is not None:
        client.orders.preview.return_value = result
    monkeypatch.setattr(c, "_get_authenticated_client", lambda: client)
    return client


def _set_live(monkeypatch, dry=False, allow_fallback=None):
    monkeypatch.setattr(c.config, "DRY_RUN", dry)
    if allow_fallback is not None:
        monkeypatch.setattr(c.config, "POLY_ALLOW_GTC_FALLBACK", allow_fallback)


# ---------------------------------------------------------------------------
# 1. place_maker_order: preview/GTD/ambiguity/dry-run
# ---------------------------------------------------------------------------


class TestPlaceMakerOrderGtdAndAmbiguity:
    def test_dry_run_blocks_before_preview(self, monkeypatch, _rate_spy):
        _set_live(monkeypatch, dry=True)
        preview = MagicMock()
        create = MagicMock()
        monkeypatch.setattr(c, "preview_order", preview)
        monkeypatch.setattr(
            c, "_get_authenticated_client", lambda: MagicMock(create=create))
        assert c.place_maker_order("m", "yes", 0.5, 3) is None
        preview.assert_not_called()
        create.assert_not_called()
        assert _rate_spy == []

    def test_preview_false_skips_preview_and_creates(self, monkeypatch, _rate_spy):
        _set_live(monkeypatch, dry=False)
        preview = MagicMock()
        client = MagicMock()
        client.orders.create.return_value = {"orderId": "O1"}
        monkeypatch.setattr(c, "preview_order", preview)
        monkeypatch.setattr(c, "_get_authenticated_client", lambda: client)
        assert c.place_maker_order("m", "yes", 0.62, 5, preview=False) == {
            "orderId": "O1"}
        preview.assert_not_called()
        params = client.orders.create.call_args.args[0]
        assert params["marketSlug"] == "m"
        assert params["intent"] == "ORDER_INTENT_BUY_LONG"
        assert params["price"] == {"value": "0.62", "currency": "USD"}
        assert params["quantity"] == 5
        assert params["tif"] == "TIME_IN_FORCE_GOOD_TILL_CANCEL"
        assert params["participateDontInitiate"] is True
        assert "goodTillTime" not in params
        assert ("orders",) in [(lane,) for _, lane in _rate_spy]

    def test_preview_none_returns_none_without_create(self, monkeypatch, _rate_spy):
        _set_live(monkeypatch, dry=False)
        create = MagicMock()
        monkeypatch.setattr(c, "preview_order", MagicMock(return_value=None))
        monkeypatch.setattr(c, "_get_authenticated_client",
                            lambda: MagicMock(create=create))
        assert c.place_maker_order("m", "yes", 0.5, 3) is None
        create.assert_not_called()

    def test_gtd_accepted_creates_with_gtd(self, monkeypatch, _rate_spy):
        _set_live(monkeypatch, dry=False)
        tif = "2027-01-03T00:00:00+00:00"
        client = MagicMock()
        client.orders.create.return_value = {"orderId": "O2"}
        monkeypatch.setattr(
            c, "preview_order",
            MagicMock(return_value={"tif": "TIME_IN_FORCE_GOOD_TILL_DATE"}))
        monkeypatch.setattr(c, "_get_authenticated_client", lambda: client)
        assert c.place_maker_order("m", "yes", 0.5, 3,
                                   good_till_time=tif) == {"orderId": "O2"}
        params = client.orders.create.call_args.args[0]
        assert params["tif"] == "TIME_IN_FORCE_GOOD_TILL_DATE"
        assert params["goodTillTime"] == tif

    def test_gtd_rejected_fallback_disabled_emits_and_returns_none(
            self, monkeypatch, _rate_spy):
        _set_live(monkeypatch, dry=False, allow_fallback=False)
        fake_emit = MagicMock()
        monkeypatch.setitem(sys.modules, "emit", fake_emit)
        create = MagicMock()
        monkeypatch.setattr(
            c, "preview_order",
            MagicMock(return_value={"tif": "TIME_IN_FORCE_GOOD_TILL_CANCEL"}))
        monkeypatch.setattr(c, "_get_authenticated_client",
                            lambda: MagicMock(create=create))
        assert c.place_maker_order(
            "m", "no", 0.4, 6,
            good_till_time="2027-01-03T00:00:00+00:00") is None
        create.assert_not_called()
        fake_emit.emit_event.assert_called_once()
        args, kwargs = fake_emit.emit_event.call_args
        assert args[0] == "polymarket_us_client"
        assert args[1] == "order.gtd_rejected"
        assert kwargs["key"] == "gtd_rejected:m:no"
        assert kwargs["severity"] == "critical"
        assert args[2]["slug"] == "m"
        assert args[2]["side"] == "no"
        assert args[2]["contracts"] == 6

    def test_gtd_rejected_fallback_enabled_still_creates_with_gtd(
            self, monkeypatch, _rate_spy):
        # Characterization: POLY_ALLOW_GTC_FALLBACK does NOT substitute GTC;
        # the order is still created with the GTD goodTillTime.
        _set_live(monkeypatch, dry=False, allow_fallback=True)
        tif = "2027-01-03T00:00:00+00:00"
        client = MagicMock()
        client.orders.create.return_value = {"orderId": "O3"}
        monkeypatch.setattr(
            c, "preview_order",
            MagicMock(return_value={"tif": "TIME_IN_FORCE_GOOD_TILL_CANCEL"}))
        monkeypatch.setattr(c, "_get_authenticated_client", lambda: client)
        assert c.place_maker_order(
            "m", "yes", 0.5, 3, good_till_time=tif) == {"orderId": "O3"}
        params = client.orders.create.call_args.args[0]
        assert params["tif"] == "TIME_IN_FORCE_GOOD_TILL_DATE"
        assert params["goodTillTime"] == tif

    def test_ambiguous_create_raises(self, monkeypatch, _rate_spy):
        _set_live(monkeypatch, dry=False)
        monkeypatch.setattr(c, "preview_order",
                            MagicMock(return_value={"tif": "TIME_IN_FORCE_GOOD_TILL_CANCEL"}))
        client = MagicMock()
        client.orders.create.side_effect = TimeoutError("create timeout")
        monkeypatch.setattr(c, "_get_authenticated_client", lambda: client)
        with pytest.raises(c.PolymarketOrderAmbiguous):
            c.place_maker_order("m", "yes", 0.5, 3, preview=False)

    def test_non_ambiguous_create_returns_none(self, monkeypatch, _rate_spy):
        _set_live(monkeypatch, dry=False)
        monkeypatch.setattr(c, "preview_order",
                            MagicMock(return_value={"tif": "TIME_IN_FORCE_GOOD_TILL_CANCEL"}))
        client = MagicMock()
        client.orders.create.side_effect = _FakeAPIError(
            "rejected", status_code=422)
        monkeypatch.setattr(c, "_get_authenticated_client", lambda: client)
        assert c.place_maker_order("m", "yes", 0.5, 3, preview=False) is None

    def test_no_side_passthrough_uses_complement_and_lane(
            self, monkeypatch, _rate_spy):
        _set_live(monkeypatch, dry=False)
        client = MagicMock()
        client.orders.create.return_value = {"orderId": "O4"}
        monkeypatch.setattr(c, "preview_order", MagicMock())
        monkeypatch.setattr(c, "_get_authenticated_client", lambda: client)
        assert c.place_maker_order(
            "m", "no", 0.4, 7, preview=False,
            client_order_id="CID-7") == {"orderId": "O4"}
        params = client.orders.create.call_args.args[0]
        assert params["intent"] == "ORDER_INTENT_BUY_SHORT"
        assert params["price"]["value"] == "0.60"
        assert params["quantity"] == 7
        assert params["clientOrderId"] == "CID-7"
        assert ("orders",) in [(lane,) for _, lane in _rate_spy]


# ---------------------------------------------------------------------------
# 2. get_market_settlement: shapes, coercion, swallowed errors, lanes
# ---------------------------------------------------------------------------


class TestMarketSettlementEdges:
    def _client(self, monkeypatch, result):
        client = MagicMock()
        if isinstance(result, Exception):
            client.markets.settlement.side_effect = result
        else:
            client.markets.settlement.return_value = result
        monkeypatch.setattr(c, "_get_client", lambda: client)
        # If the unauth client were used, this would blow up.
        monkeypatch.setattr(
            c, "_get_unauth_client",
            lambda: (_ for _ in ()).throw(AssertionError("unauth used")))
        return client

    def test_object_settlement_attribute_converted(self, monkeypatch, _rate_spy):
        client = self._client(monkeypatch, types.SimpleNamespace(settlement="0.25"))
        assert c.get_market_settlement("s1") == {
            "slug": "s1", "settlement": 0.25}
        client.markets.settlement.assert_called_once_with("s1")
        assert ("bulk",) in [(lane,) for _, lane in _rate_spy]

    def test_string_settlement_coerced(self, monkeypatch, _rate_spy):
        self._client(monkeypatch, {"settlement": "1"})
        assert c.get_market_settlement("s1")["settlement"] == 1.0

    def test_non_numeric_settlement_string_returns_none(
            self, monkeypatch, _rate_spy):
        # Characterization: float() ValueError is swallowed by the broad
        # handler and silently reported as "not settled".
        self._client(monkeypatch, {"settlement": "abc"})
        assert c.get_market_settlement("s1") is None

    @pytest.mark.parametrize("msg", [
        "404 client error", "market not found", "NOT SETTLED YET",
    ])
    def test_404_and_not_settled_text_return_none(
            self, monkeypatch, _rate_spy, msg):
        self._client(monkeypatch, RuntimeError(msg))
        assert c.get_market_settlement("s1") is None

    def test_non_404_exception_returns_none(self, monkeypatch, _rate_spy):
        self._client(monkeypatch, RuntimeError("boom-secret"))
        assert c.get_market_settlement("s1") is None

    def test_missing_settlement_key_returns_none(self, monkeypatch, _rate_spy):
        self._client(monkeypatch, {"foo": 1})
        assert c.get_market_settlement("s1") is None

    def test_object_without_settlement_attribute_returns_none(
            self, monkeypatch, _rate_spy):
        self._client(monkeypatch, types.SimpleNamespace(other=1))
        assert c.get_market_settlement("s1") is None


# ---------------------------------------------------------------------------
# 3. prewarm / close
# ---------------------------------------------------------------------------


class TestPrewarmAndClose:
    def test_prewarm_no_creds_false(self, monkeypatch, _rate_spy):
        monkeypatch.setattr(c, "_get_client", lambda: None)
        assert c.prewarm() is False

    def test_prewarm_success_true(self, monkeypatch, _rate_spy):
        client = MagicMock()
        client.get.return_value = {"balances": []}
        monkeypatch.setattr(c, "_get_client", lambda: client)
        assert c.prewarm() is True
        client.get.assert_called_once_with(
            "/v1/account/balances", authenticated=True)

    def test_prewarm_exception_false(self, monkeypatch, _rate_spy):
        client = MagicMock()
        client.get.side_effect = RuntimeError("warm-secret")
        monkeypatch.setattr(c, "_get_client", lambda: client)
        assert c.prewarm() is False

    def test_close_closes_both_and_resets(self, monkeypatch, _rate_spy):
        auth = MagicMock()
        unauth = MagicMock()
        monkeypatch.setattr(c, "_cached_client", auth)
        monkeypatch.setattr(c, "_cached_unauth_client", unauth)
        c.close()
        auth.close.assert_called_once_with()
        unauth.close.assert_called_once_with()
        assert c._cached_client is None
        assert c._cached_unauth_client is None

    def test_close_swallows_close_errors(self, monkeypatch, _rate_spy):
        auth = MagicMock()
        auth.close.side_effect = RuntimeError("close-secret")
        unauth = MagicMock()
        monkeypatch.setattr(c, "_cached_client", auth)
        monkeypatch.setattr(c, "_cached_unauth_client", unauth)
        assert c.close() is None
        assert c._cached_client is None
        assert c._cached_unauth_client is None

    def test_close_with_no_clients_is_noop(self, monkeypatch, _rate_spy):
        monkeypatch.setattr(c, "_cached_client", None)
        monkeypatch.setattr(c, "_cached_unauth_client", None)
        assert c.close() is None


# ---------------------------------------------------------------------------
# 4. _create_outcome_ambiguous direct matrix
# ---------------------------------------------------------------------------


class TestCreateOutcomeAmbiguous:
    @pytest.mark.parametrize("factory,expected", [
        (lambda: TimeoutError("slow"), True),
        (lambda: _ReadTimeout("x"), True),
        (lambda: _ConnectionReset("x"), True),
        (lambda: _FakeAPIError("t", 408), True),
        (lambda: _FakeAPIError("t", 409), True),
        (lambda: _FakeAPIError("t", 429), True),
        (lambda: _FakeAPIError("t", 500), True),
        (lambda: _FakeAPIError("t", 503), True),
        (lambda: _FakeAPIError("t", 599), True),
        (lambda: _FakeAPIError("t", 400), False),
        (lambda: _FakeAPIError("t", 401), False),
        (lambda: _FakeAPIError("t", 404), False),
        (lambda: _FakeAPIError("t", 422), False),
        (lambda: _FakeAPIError("t", 600), False),
        (lambda: RuntimeError("boom"), False),
        (lambda: _FakeAPIError("t", None), False),
        # Characterization: a STRING status "429" is not recognized as a
        # throttle/ambiguity signal; only int statuses are.
        (lambda: _FakeAPIError("t", "429"), False),
        (lambda: _FakeAPIError("t", "500"), False),
    ])
    def test_matrix(self, factory, expected):
        assert c._create_outcome_ambiguous(factory()) is expected


# ---------------------------------------------------------------------------
# 5. _throttle_wait floors/caps and _retry_after_seconds parsing
# ---------------------------------------------------------------------------


class TestThrottleWaitAndRetryAfter:
    @pytest.mark.parametrize("attempt,expected", [
        (0, 1.0), (1, 2.0), (2, 4.0), (3, 4.0), (9, 4.0),
    ])
    def test_floors_per_attempt_with_index_clamp(self, attempt, expected):
        assert c._throttle_wait(_WithRetryAfter("0"), attempt) == expected

    def test_retry_after_above_floor_is_used(self):
        assert c._throttle_wait(_WithRetryAfter("3"), 0) == 3.0
        assert c._throttle_wait(_WithRetryAfter("7"), 0) == 7.0

    def test_cap_at_throttle_max(self, monkeypatch):
        monkeypatch.setattr(c, "_THROTTLE_MAX_S", 3.0)
        assert c._throttle_wait(_WithRetryAfter("100"), 0) == 3.0
        # floor 4.0 above the cap still yields the cap, not 4.0
        assert c._throttle_wait(_WithRetryAfter("0"), 2) == 3.0

    def test_negative_retry_after_uses_floor(self):
        assert c._throttle_wait(_WithRetryAfter("-5"), 0) == 1.0

    def test_invalid_retry_after_uses_floor(self):
        assert c._throttle_wait(_WithRetryAfter("soon"), 1) == 2.0

    def test_retry_after_seconds_numeric_and_negative(self):
        assert c._retry_after_seconds(_WithRetryAfter("2.5")) == 2.5
        assert c._retry_after_seconds(_WithRetryAfter("0")) == 0.0
        assert c._retry_after_seconds(_WithRetryAfter("-3")) == 0.0

    def test_retry_after_seconds_missing_or_invalid_is_none(self):
        assert c._retry_after_seconds(_WithRetryAfter(None)) is None
        assert c._retry_after_seconds(_WithRetryAfter("not a date")) is None

    def test_retry_after_seconds_http_date_future(self):
        future = datetime.now(timezone.utc) + timedelta(seconds=60)
        exc = _WithRetryAfter(format_datetime(future, usegmt=True))
        got = c._retry_after_seconds(exc)
        assert 55.0 <= got <= 65.0

    def test_retry_after_seconds_http_date_past_is_zero(self):
        past = datetime.now(timezone.utc) - timedelta(hours=1)
        exc = _WithRetryAfter(format_datetime(past, usegmt=True))
        assert c._retry_after_seconds(exc) == 0.0

    def test_retry_after_seconds_naive_http_date_treated_utc(self):
        naive = (datetime.now(timezone.utc) + timedelta(seconds=60)).replace(
            tzinfo=None)
        exc = _WithRetryAfter(format_datetime(naive))
        got = c._retry_after_seconds(exc)
        assert 55.0 <= got <= 65.0

    def test_retry_after_seconds_non_string_header_coerced(self):
        exc = _WithRetryAfter(5)
        assert c._retry_after_seconds(exc) == 5.0


# ---------------------------------------------------------------------------
# 6. get_active_liquidity_programs merge/filter/error shapes
# ---------------------------------------------------------------------------


class TestLiquidityProgramsMergeAndFilter:
    def _client(self, monkeypatch, result):
        client = MagicMock()
        if isinstance(result, Exception):
            client.get.side_effect = result
        else:
            client.get.return_value = result
        monkeypatch.setattr(c, "_get_client", lambda: client)
        return client

    def test_parent_metadata_merged_and_parent_wins_on_conflicts(
            self, monkeypatch, _rate_spy):
        self._client(monkeypatch, {"programs": [
            {"marketSlug": "s1", "programType": "liquidityProgram",
             "rewardPool": "R1",
             "timePeriods": [
                 {"period": "p1", "marketSlug": "child",
                  "programType": "other"}]},
            {"marketSlug": "s2", "programType": "other",
             "timePeriods": [{"period": "p2"}]},
        ]})
        assert c.get_active_liquidity_programs() == {
            "programs": [{
                "period": "p1",
                "marketSlug": "s1",
                "programType": "liquidityProgram",
                "rewardPool": "R1",
                # Characterization: the parent's own timePeriods key is copied
                # into each merged period by the parent-wins merge.
                "timePeriods": [{"period": "p1", "marketSlug": "child",
                                 "programType": "other"}],
            }],
            "never_credited": True,
        }
        assert ("reads",) in [(lane,) for _, lane in _rate_spy]
        assert ("orders",) not in [(lane,) for _, lane in _rate_spy]

    def test_period_without_market_slug_still_gets_parent(self, monkeypatch, _rate_spy):
        self._client(monkeypatch, {"programs": [
            {"marketSlug": "s1", "programType": "liquidityProgram",
             "timePeriods": [{"period": "p1"}]},
        ]})
        assert c.get_active_liquidity_programs()["programs"] == [{
            "period": "p1", "marketSlug": "s1",
            "programType": "liquidityProgram",
            "timePeriods": [{"period": "p1"}]}]

    def test_duplicate_market_slug_last_parent_wins(self, monkeypatch, _rate_spy):
        self._client(monkeypatch, {"programs": [
            {"marketSlug": "s1", "programType": "liquidityProgram",
             "rewardPool": "FIRST",
             "timePeriods": [{"period": "p1"}]},
            {"marketSlug": "s1", "programType": "liquidityProgram",
             "rewardPool": "SECOND",
             "timePeriods": [{"period": "p2"}]},
        ]})
        programs = c.get_active_liquidity_programs()["programs"]
        assert [p["period"] for p in programs] == ["p1", "p2"]
        assert all(p["rewardPool"] == "SECOND" for p in programs)

    def test_program_without_time_periods_contributes_nothing(
            self, monkeypatch, _rate_spy):
        self._client(monkeypatch, {"programs": [
            {"marketSlug": "s1", "programType": "liquidityProgram"},
        ]})
        assert c.get_active_liquidity_programs()["programs"] == []

    def test_empty_programs_has_no_error_key(self, monkeypatch, _rate_spy):
        self._client(monkeypatch, {"programs": []})
        result = c.get_active_liquidity_programs()
        assert result == {"programs": [], "never_credited": True}

    def test_non_dict_program_entry_returns_error_without_programs_key(
            self, monkeypatch, _rate_spy):
        self._client(monkeypatch, {"programs": ["x"]})
        result = c.get_active_liquidity_programs()
        assert "programs" not in result
        assert result["never_credited"] is True
        assert result["error"].startswith("AttributeError")

    def test_non_list_time_periods_returns_type_error(
            self, monkeypatch, _rate_spy):
        self._client(monkeypatch, {"programs": [
            {"marketSlug": "s1", "programType": "liquidityProgram",
             "timePeriods": 5},
        ]})
        result = c.get_active_liquidity_programs()
        assert result["error"].startswith("TypeError")

    def test_error_message_truncated_at_200_chars(self, monkeypatch, _rate_spy):
        self._client(monkeypatch, RuntimeError("e" * 500))
        result = c.get_active_liquidity_programs()
        assert result["error"] == "RuntimeError: " + ("e" * 200)
        assert result["never_credited"] is True

    def test_no_client_returns_error_sentinel(self, monkeypatch, _rate_spy):
        monkeypatch.setattr(c, "_get_client", lambda: None)
        assert c.get_active_liquidity_programs() == {
            "error": "no_authenticated_client", "never_credited": True}


# ---------------------------------------------------------------------------
# 7. find_order_by_client_order_id: exactly-100 page continues
# ---------------------------------------------------------------------------


class TestFindOrderHistoryBoundary:
    def test_exactly_100_page_continues_at_offset_100(self, monkeypatch, _rate_spy):
        client = MagicMock()
        client.orders.list.side_effect = [
            {"orders": []},                                  # get_open_orders
            {"orders": [{"id": f"O{i}", "clientOrderId": "OTHER"}
                        for i in range(100)]},               # page 1, full
            {"orders": [{"id": "MATCH", "clientOrderId": "CID"}]},
        ]
        client.get.return_value = {"id": "MATCH", "clientOrderId": "CID"}
        monkeypatch.setattr(c, "_get_authenticated_client", lambda: client)
        found = c.find_order_by_client_order_id("CID")
        assert found["id"] == "MATCH"
        assert len(client.orders.list.call_args_list) == 3
        assert client.orders.list.call_args_list[1].args[0] == {
            "limit": 100, "offset": 0, "includeClosed": True}
        assert client.orders.list.call_args_list[2].args[0] == {
            "limit": 100, "offset": 100, "includeClosed": True}
        client.get.assert_called_once_with(
            "/v1/order/MATCH", authenticated=True)

    def test_match_on_first_page_stops_without_offset_100(
            self, monkeypatch, _rate_spy):
        client = MagicMock()
        client.orders.list.side_effect = [
            {"orders": []},
            {"orders": [{"id": f"O{i}", "clientOrderId": "OTHER"}
                        for i in range(99)]
             + [{"id": "MATCH", "clientOrderId": "CID"}]},
        ]
        client.get.return_value = {"id": "MATCH", "clientOrderId": "CID"}
        monkeypatch.setattr(c, "_get_authenticated_client", lambda: client)
        assert c.find_order_by_client_order_id("CID")["id"] == "MATCH"
        assert len(client.orders.list.call_args_list) == 2
        assert client.orders.list.call_args_list[1].args[0]["offset"] == 0


# ---------------------------------------------------------------------------
# 8. usd_cash_balance: dict balances crash edge
# ---------------------------------------------------------------------------


class TestUsdCashBalanceDictBalances:
    def test_dict_balances_iterates_keys_and_raises_attribute_error(self):
        # Characterization: a dict balance map is iterated as keys (str), and
        # entry.get raises AttributeError; only list payloads are supported.
        with pytest.raises(AttributeError):
            c.usd_cash_balance({"balances": {"USD": 5.0}})


# ---------------------------------------------------------------------------
# 9. get_open_orders shape edges
# ---------------------------------------------------------------------------


class TestGetOpenOrdersShape:
    def _client(self, monkeypatch, result):
        client = MagicMock()
        client.orders.list.return_value = result
        monkeypatch.setattr(c, "_get_authenticated_client", lambda: client)
        return client

    def test_missing_orders_key_returns_empty(self, monkeypatch, _rate_spy):
        self._client(monkeypatch, {"foo": 1})
        assert c.get_open_orders() == []

    def test_none_orders_returns_empty(self, monkeypatch, _rate_spy):
        self._client(monkeypatch, {"orders": None})
        assert c.get_open_orders() == []


# ---------------------------------------------------------------------------
# 10. authenticated reads: lane and missing-creds error type
# ---------------------------------------------------------------------------


class TestAuthenticatedReads:
    def test_get_portfolio_positions_reads_lane_and_returns_dict(
            self, monkeypatch, _rate_spy):
        client = MagicMock()
        client.get.return_value = {"positions": [1]}
        monkeypatch.setattr(c, "_get_authenticated_client", lambda: client)
        assert c.get_portfolio_positions() == {"positions": [1]}
        client.get.assert_called_once_with(
            "/v1/portfolio/positions", authenticated=True)
        assert ("reads",) in [(lane,) for _, lane in _rate_spy]

    def test_get_account_balances_reads_lane(self, monkeypatch, _rate_spy):
        client = MagicMock()
        client.get.return_value = {"balances": []}
        monkeypatch.setattr(c, "_get_authenticated_client", lambda: client)
        assert c.get_account_balances() == {"balances": []}
        assert ("reads",) in [(lane,) for _, lane in _rate_spy]

    @pytest.mark.parametrize("func", [
        c.get_portfolio_positions, c.get_account_balances,
    ])
    def test_missing_creds_raise_runtimeerror_not_api_error(
            self, monkeypatch, _rate_spy, func):
        monkeypatch.setattr(c, "_get_client", lambda: None)
        with pytest.raises(RuntimeError):
            func()


# ---------------------------------------------------------------------------
# 11. get_event_by_slug: non-429 retries 3x with zero backoff; shapes
# ---------------------------------------------------------------------------


class TestGetEventBySlugLoopAsymmetry:
    def _client(self, monkeypatch, exc=None, result=None):
        client = MagicMock()
        if exc is not None:
            client.events.retrieve_by_slug.side_effect = exc
        else:
            client.events.retrieve_by_slug.return_value = result
        monkeypatch.setattr(c, "_get_events_unauth_client", lambda: client)
        return client

    def test_non_429_failure_retries_three_times_with_zero_backoff(
            self, monkeypatch, _rate_spy):
        sleeps = []
        monkeypatch.setattr(c.time, "sleep", lambda s: sleeps.append(s))
        self._client(monkeypatch, exc=_FakeAPIError("boom", status_code=400))
        assert c.get_event_by_slug("e1") == {}
        assert len(sleeps) == 0          # no backoff for non-429
        # The loop has no break for non-429: three rapid attempts, then {}.
        client = c._get_events_unauth_client()
        assert client.events.retrieve_by_slug.call_count == 3

    def test_success_dict_passthrough(self, monkeypatch, _rate_spy):
        result = {"id": "e1", "events": []}
        self._client(monkeypatch, result=result)
        assert c.get_event_by_slug("e1") == result

    def test_object_with_model_dump_converted(self, monkeypatch, _rate_spy):
        self._client(monkeypatch, result=types.SimpleNamespace(
            model_dump=lambda: {"id": "e2"}))
        assert c.get_event_by_slug("e2") == {"id": "e2"}

    def test_object_without_model_dump_becomes_empty(
            self, monkeypatch, _rate_spy):
        self._client(monkeypatch, result=types.SimpleNamespace(other=1))
        assert c.get_event_by_slug("e1") == {}


# ---------------------------------------------------------------------------
# 12. _get_client cache refresh and partial creds
# ---------------------------------------------------------------------------


class TestGetClientCredsRefresh:
    def _loaders(self, monkeypatch, creds):
        state = {"creds": list(creds)}

        def _key_id():
            return state["creds"][0]

        def _secret():
            return state["creds"][1]

        monkeypatch.setattr(c, "_load_key_id", _key_id)
        monkeypatch.setattr(c, "_load_secret_key", _secret)
        monkeypatch.setattr(c, "_cached_client", None)
        monkeypatch.setattr(c, "_cached_creds", ("", ""))
        return state

    def test_same_creds_reuse_change_rebuilds(self, monkeypatch):
        state = self._loaders(monkeypatch, ["k1", "s1"])
        built = []

        def _factory(key_id=None, secret_key=None, **kwargs):
            built.append((key_id, secret_key))
            return MagicMock()

        monkeypatch.setattr(c, "PolymarketUS", _factory)
        first = c._get_client()
        assert first is not None
        assert built == [("k1", "s1")]
        assert c._get_client() is first          # same creds -> reuse
        assert len(built) == 1
        state["creds"] = ["k2", "s2"]
        second = c._get_client()
        assert second is not first
        assert built == [("k1", "s1"), ("k2", "s2")]

    def test_partial_credentials_return_none_without_constructing(
            self, monkeypatch):
        self._loaders(monkeypatch, ["k1", ""])
        built = []
        monkeypatch.setattr(
            c, "PolymarketUS",
            lambda **kwargs: built.append(kwargs) or MagicMock())
        assert c._get_client() is None
        assert built == []


# ---------------------------------------------------------------------------
# 13. preview_order failure swallowing and lane
# ---------------------------------------------------------------------------


class TestPreviewOrderFailure:
    def test_venue_exception_returns_none(self, monkeypatch, _rate_spy):
        client = MagicMock()
        client.orders.preview.side_effect = RuntimeError(
            "preview-secret-123")
        monkeypatch.setattr(c, "_get_authenticated_client", lambda: client)
        assert c.preview_order("m", "yes", 0.5, 3) is None
        assert ("orders",) in [(lane,) for _, lane in _rate_spy]
