#!/usr/bin/env python3
"""GAP108-05: Unit tests for kalshi_client.py (third-pass audit).

DRY-only, pure/mocked fixtures - no live network, keys, services, or
production source edits. Tests cover edge cases the first
tests/test_kalshi_client.py and the second-pass
tests/test_gap105_03_..._second_pass.py suites leave open:

- _min_request_gap / _min_balance_gap: config read at call time, 0 and string
  coercion, the 1.1s balance floor and the 2x scaling
- _TokenLedger.record: row shape, string status coercion, default costs per
  bucket, a non-serializable header value drops the whole row silently, close
  idempotence and no file without a handle
- _parse_book_payload: the 1.0 dollar/cents boundary, Infinity OverflowError
  (only NaN is filtered), missing price defaulting to 0 cents, negative
  quantities and duplicate prices preserved, legacy *_dollars keys
- get_orderbook: non-int/str depth TypeError, fractional clamping, 1/50
  pass-through, orderbook_fp fallback, non-dict orderbook
- get_orderbooks_batch: a per-chunk failure omits the failed chunk's tickers
  (the docstring promises an empty book per ticker), duplicate tickers
  last-wins, non-list orderbooks
- cancel_order: any error text containing "404" (e.g. "1404") is misread as
  not_found; a 500 still raises
- get_balance / get_total_equity / get_portfolio_value: malformed balance
  string ValueError, "nan" dollars propagates, empty dollars falls back,
  whitespace parses, malformed portfolio_value ValueError, missing key 0.0
- get_shard_balance: exchange_index None TypeError, breakdown dict AttributeError,
  string index accepted
- transfer_shard: negative/zero/sub-cent amounts sent unvalidated, missing
  transfer_id -> ""
- set_target_balance_allocation: percent 0/101/-1/50.5 sent verbatim
- fetch_all_historical_markets: limit 0, page_size 0, non-dict page
  AttributeError, cursor forwarding and page clamping to the remaining limit
- _verify_key: success sets _verified, failure resets the reentrancy guard and
  raises RuntimeError, a reentrant call returns without verifying
- _request: 429 exhaustion after 5 attempts, negative/NaN Retry-After raise
  ValueError with the real Backoff, inf capped at 30s, 0 and non-numeric
  handled, 3xx raises, success-only timestamp update, request_count per
  attempt, 201/204, explicit/zero timeout, slash-normalized path
- get_market: exchange_index only for crypto 15M
- invalidate_markets: status-only partial clear, empty string is a literal
  filter (not None/clear, not a wildcard)

config is patched on the already-imported module (kc.config) so the file does
not replace sys.modules["config"] for other tests.
"""

import json
import math
import threading
from unittest.mock import MagicMock, patch

import pytest

import kalshi_client as kc


def _client():
    """Client without __init__ (no key load, no network); rate/backoff real."""
    client = kc.KalshiClient.__new__(kc.KalshiClient)
    client._privkey = MagicMock()
    client._privkey.sign.return_value = b"sig"
    client._api_path = "/trade-api/v2"
    client.base_url = "https://example.com/trade-api/v2"
    client.key_id = "test_key_id"
    client.request_count = 0
    client.session = MagicMock()
    client._verified = True
    client._last_req = 0.0
    client._last_balance_req = 0.0
    client._lock = threading.Lock()
    client._balance_cache = None
    client._balance_cache_ts = 0.0
    client._backoff = kc.rate_limit.Backoff(base=0.7, cap=30.0, max_attempts=5)
    return client


def _ledger(tmp_path, monkeypatch, name="ledger.jsonl"):
    path = tmp_path / name
    monkeypatch.setattr(kc, "_TOKEN_LEDGER_PATH", str(path))
    return kc._TokenLedger(), path


# =====================================================================
# Rate-gap helpers (config read at call time)
# =====================================================================

class TestRateGapConfig:
    def test_min_request_gap_reads_config_at_call_time(self, monkeypatch):
        for value in (0.0, 0.05, 2.0, "0.3"):
            monkeypatch.setattr(kc.config, "REQUEST_MIN_GAP_SECONDS", value)
            assert kc._min_request_gap() == float(value)

    def test_min_balance_gap_floor_and_scaling(self, monkeypatch):
        cases = [(0.0, 1.1), (0.05, 1.1), (0.5, 1.1), (0.6, 1.2), (2.0, 4.0)]
        for gap, expected in cases:
            monkeypatch.setattr(kc.config, "REQUEST_MIN_GAP_SECONDS", gap)
            assert kc._min_balance_gap() == expected


# =====================================================================
# _TokenLedger.record robustness
# =====================================================================

class TestTokenLedgerEdges:
    def test_record_row_shape_status_coercion_and_default_costs(
        self, tmp_path, monkeypatch
    ):
        ledger, path = _ledger(tmp_path, monkeypatch)
        headers = {"X-RateLimit-Limit": "600", "X-RateLimit-Remaining": "593",
                   "X-RateLimit-Reset": "123"}
        with_cost = MagicMock()
        with_cost.headers = dict(headers, **{"X-RateLimit-Cost": "7"})
        ledger.record("get", "/markets", "200", with_cost, elapsed=0.25)
        ledger.record("POST", "/orders", 201, MagicMock(headers={}))
        # Cache-hit row: cost 0.0, labelled, and omitted from the read/write
        # cost accounting.
        ledger.record("GET", "/portfolio/balance", 200, None, cache_hit=True)

        rows = [json.loads(line) for line in path.read_text().splitlines()]
        assert len(rows) == 3
        read_row, write_row, cache_row = rows
        assert read_row["method"] == "GET"
        assert read_row["status"] == 200
        assert read_row["cost"] == 7.0
        assert read_row["cost_src"] == "header"
        assert read_row["bucket"] == "read"
        assert read_row["latency_ms"] == 250.0
        assert read_row["limit"] == "600"
        assert read_row["remaining"] == "593"
        assert read_row["reset"] == "123"
        # Non-cache rows omit the cache_hit key entirely (the cache-hit row
        # below is the only shape that carries it).
        assert "cache_hit" not in read_row
        assert write_row["bucket"] == "write"
        assert write_row["cost"] == 0.0
        assert write_row["cost_src"] == "default"
        assert write_row["latency_ms"] is None
        assert ledger.rows == 2  # cache-hit rows are written but not counted (current behavior)
        # The cache-hit row is cost 0.0, labelled, and has a zero latency.
        assert cache_row["cache_hit"] is True
        assert cache_row["cost"] == 0.0
        assert cache_row["cost_src"] == "cache_hit"
        assert cache_row["bucket"] == "read"
        assert cache_row["latency_ms"] == 0.0
        assert cache_row["limit"] is None
        ledger.close()

    def test_record_non_serializable_header_drops_row_without_raising(
        self, tmp_path, monkeypatch
    ):
        ledger, path = _ledger(tmp_path, monkeypatch)
        resp = MagicMock()
        resp.headers = {"X-RateLimit-Cost": object()}
        ledger.record("GET", "/markets", 200, resp, elapsed=0.1)
        assert ledger.rows == 0
        assert not path.exists()
        ledger.close()

    def test_close_is_idempotent_and_creates_no_file_without_handle(
        self, tmp_path, monkeypatch
    ):
        ledger, path = _ledger(tmp_path, monkeypatch)
        ledger.close()
        ledger.close()
        assert ledger.rows == 0
        assert not path.exists()

        plain = kc._TokenLedger()
        plain.close()
        assert plain.rows == 0


# =====================================================================
# _parse_book_payload boundaries
# =====================================================================

class TestParseBookPayloadEdges:
    def test_price_boundary_one_dollar_vs_one_cent(self):
        client = kc.KalshiClient.__new__(kc.KalshiClient)
        # <= 1.0 is read as dollars (100c), above 1.0 as cents (1c): the
        # same "1.00" is ambiguous and picks the dollar reading.
        assert client._parse_book_payload({"yes": [[1.0, 5]], "no": []})["yes"] == [[100, 5]]
        assert client._parse_book_payload({"yes": [[1.01, 5]], "no": []})["yes"] == [[1, 5]]
        assert client._parse_book_payload({"yes": [[0.999, 5]], "no": []})["yes"] == [[100, 5]]

    def test_infinite_price_raises_overflow_error(self):
        client = kc.KalshiClient.__new__(kc.KalshiClient)
        # NaN is filtered by the <= 1.0 test failing and int(round(nan))
        # ValueError; Infinity is not caught and raises OverflowError.
        with pytest.raises(OverflowError):
            client._parse_book_payload({"yes": [[float("inf"), 5]], "no": []})
        with pytest.raises(OverflowError):
            client._parse_book_payload(
                {"yes": [{"price": float("inf"), "quantity": 1}], "no": []}
            )

    def test_nan_skipped_negative_qty_duplicates_and_missing_price(self):
        client = kc.KalshiClient.__new__(kc.KalshiClient)
        book = client._parse_book_payload({
            "yes": [[float("nan"), 5], [50, -3], [50, 1], ["abc", 2], [50]],
            "no": [],
        })
        # NaN, the string entry and the 1-element list are skipped; negative
        # quantities and duplicate prices survive. The missing-price dict is
        # covered separately (it defaults to 0 cents, not skipped).
        assert book["yes"] == [[50, -3], [50, 1]]
        assert client._parse_book_payload({"yes": ["50", 5], "no": []})["yes"] == []
        assert client._parse_book_payload({"yes": [(50, 2)], "no": []})["yes"] == [[50, 2]]

    def test_missing_price_defaults_to_zero_cents(self):
        client = kc.KalshiClient.__new__(kc.KalshiClient)
        # A dict entry with no price defaults to 0 instead of being skipped.
        assert client._parse_book_payload(
            {"yes": [{"quantity": 7}], "no": []}
        )["yes"] == [[0, 7]]

    def test_legacy_dollars_keys_are_accepted(self):
        client = kc.KalshiClient.__new__(kc.KalshiClient)
        assert client._parse_book_payload({
            "yes_dollars": [[0.5, 3]],
            "no_dollars": [[0.4, 2]],
        }) == {"yes": [[50, 3]], "no": [[40, 2]]}


# =====================================================================
# get_orderbook depth and payload shape
# =====================================================================

class TestGetOrderbookEdges:
    def test_non_int_depth_raises_type_error(self):
        client = _client()
        client._request = MagicMock(return_value={"orderbook": {"yes": [], "no": []}})
        with pytest.raises(TypeError):
            client.get_orderbook("KXBTC15M", depth="5")

    def test_fractional_depth_clamps_and_boundaries_pass_through(self):
        client = _client()
        captured = {}

        def fake(method, path, params=None, **kwargs):
            captured["params"] = params
            return {"orderbook": {"yes": [], "no": []}}

        client._request = fake
        assert client.get_orderbook("KXBTC15M", depth=0.5) == {"yes": [], "no": []}
        assert captured["params"]["depth"] == 1
        client.get_orderbook("KXBTC15M", depth=50.5)
        assert captured["params"]["depth"] == 50
        client.get_orderbook("KXBTC15M", depth=1)
        assert captured["params"]["depth"] == 1
        client.get_orderbook("KXBTC15M", depth=50)
        assert captured["params"]["depth"] == 50

    def test_orderbook_fp_fallback_and_non_dict_orderbook(self):
        client = _client()
        client._request = MagicMock(
            return_value={"orderbook_fp": {"yes": [[50, 1]], "no": [[51, 2]]}}
        )
        assert client.get_orderbook("KXBTC15M") == {"yes": [[50, 1]], "no": [[51, 2]]}
        client._request = MagicMock(return_value={"orderbook": []})
        assert client.get_orderbook("KXBTC15M") == {"yes": [], "no": []}


# =====================================================================
# get_orderbooks_batch per-chunk failure
# =====================================================================

class TestGetOrderbooksBatchChunkFailure:
    def test_chunk_failure_omits_the_failed_chunk_tickers(self):
        client = kc.KalshiClient.__new__(kc.KalshiClient)
        tickers = [f"T{i}" for i in range(150)]

        def fake(raise_on_call, books_for_call):
            calls = {"n": 0}

            def _fake(method, path, params=None, **kwargs):
                calls["n"] += 1
                if calls["n"] == raise_on_call:
                    raise RuntimeError("boom")
                return {"orderbooks": [
                    {"ticker": t, "orderbook": {"yes": [[50, 1]], "no": []}}
                    for t in books_for_call
                ]}

            return _fake

        # Chunk 1 (100 tickers) fails, chunk 2 (50) succeeds: the failed
        # tickers are absent, not empty books (the docstring promises one
        # book per ticker).
        client._request = fake(1, tickers[100:])
        out = client.get_orderbooks_batch(tickers)
        assert out == {t: {"yes": [[50, 1]], "no": []} for t in tickers[100:]}

        # Chunk 1 succeeds, chunk 2 fails: same omission on the right side.
        client._request = fake(2, tickers[:100])
        out = client.get_orderbooks_batch(tickers)
        assert len(out) == 100
        assert "T0" in out and "T99" in out
        assert "T100" not in out and "T149" not in out

    def test_chunk_boundary_100_and_101_requests(self):
        client = kc.KalshiClient.__new__(kc.KalshiClient)
        tickers = [f"T{i}" for i in range(100)]
        calls = {"n": 0}

        def fake(method, path, params=None, **kwargs):
            calls["n"] += 1
            requested = [v for k, v in (params or []) if k == "tickers"]
            return {"orderbooks": [
                {"ticker": t, "orderbook": {"yes": [[50, 1]], "no": []}}
                for t in requested
            ]}

        client._request = fake
        assert len(client.get_orderbooks_batch(tickers)) == 100
        assert calls["n"] == 1

        tickers101 = tickers + ["T100"]
        calls["n"] = 0
        out = client.get_orderbooks_batch(tickers101)
        assert calls["n"] == 2
        assert len(out) == 101
        assert "T100" in out

    def test_ticker_missing_from_batch_response_is_omitted_not_empty(self):
        client = kc.KalshiClient.__new__(kc.KalshiClient)
        client._request = MagicMock(return_value={"orderbooks": [
            {"ticker": "A", "orderbook": {"yes": [[50, 1]], "no": []}},
        ]})
        # A requested ticker absent from the response is omitted from the
        # result entirely (not an empty book), so the caller's per-ticker
        # accounting is not guaranteed despite the docstring.
        assert client.get_orderbooks_batch(["A", "B"]) == {
            "A": {"yes": [[50, 1]], "no": []}
        }

    def test_duplicate_tickers_last_wins_and_non_list_orderbooks(self):
        client = kc.KalshiClient.__new__(kc.KalshiClient)
        client._request = MagicMock(return_value={"orderbooks": [
            {"ticker": "A", "orderbook": {"yes": [[50, 1]], "no": []}},
            {"ticker": "A", "orderbook": {"yes": [[60, 2]], "no": []}},
        ]})
        assert client.get_orderbooks_batch(["A", "A"]) == {
            "A": {"yes": [[60, 2]], "no": []}
        }
        client._request = MagicMock(return_value={"orderbooks": {"A": {}}})
        assert client.get_orderbooks_batch(["A"]) == {}
        client._request = MagicMock(return_value={"orderbooks": "nope"})
        assert client.get_orderbooks_batch(["A"]) == {}


# =====================================================================
# cancel_order 404 substring false positive
# =====================================================================

class TestCancelOrderSubstring:
    def test_error_text_containing_404_is_misread_as_not_found(self, monkeypatch):
        monkeypatch.setattr(kc.config, "DRY_RUN", False)
        client = kc.KalshiClient.__new__(kc.KalshiClient)

        client._request = MagicMock(
            side_effect=kc.KalshiAPIError(
                "1404 GET /portfolio/events/orders/o1: gateway error"
            )
        )
        assert client.cancel_order("o1") == {"cancelled": False, "reason": "not_found"}

        client._request = MagicMock(
            side_effect=kc.KalshiAPIError(
                "500 GET /portfolio/events/orders/o1: server error"
            )
        )
        with pytest.raises(kc.KalshiAPIError):
            client.cancel_order("o1")

        client._request = MagicMock(
            side_effect=kc.KalshiAPIError(
                "404 GET /portfolio/events/orders/o1: not found"
            )
        )
        assert client.cancel_order("o1") == {"cancelled": False, "reason": "not_found"}


# =====================================================================
# Balance / equity / portfolio value malformed or non-finite
# =====================================================================

class TestBalanceEdges:
    def test_get_balance_malformed_balance_raises_and_nan_dollars_propagate(
        self, monkeypatch
    ):
        monkeypatch.setattr(kc.config, "DRY_RUN", False)
        client = kc.KalshiClient.__new__(kc.KalshiClient)

        client._request = MagicMock(return_value={"balance": "abc"})
        with pytest.raises(ValueError):
            client.get_balance()

        client._request = MagicMock(return_value={"balance": 123, "balance_dollars": "nan"})
        assert math.isnan(client.get_balance())

        client._request = MagicMock(return_value={"balance": 123, "balance_dollars": ""})
        assert client.get_balance() == 1.23

        client._request = MagicMock(return_value={"balance": 123, "balance_dollars": " 1.25 "})
        assert client.get_balance() == 1.25

    def test_get_total_equity_and_portfolio_value_malformed_or_missing(self, monkeypatch):
        monkeypatch.setattr(kc.config, "DRY_RUN", False)
        client = kc.KalshiClient.__new__(kc.KalshiClient)

        client._request = MagicMock(return_value={"balance": 100, "portfolio_value": "abc"})
        with pytest.raises(ValueError):
            client.get_total_equity()

        client._request = MagicMock(return_value={"balance": 100})
        assert client.get_total_equity() == 1.0
        assert client.get_portfolio_value() == 0.0

        client._request = MagicMock(return_value={"balance": 100, "portfolio_value": "nan"})
        assert math.isnan(client.get_portfolio_value())
        assert math.isnan(client.get_total_equity())

    def test_get_shard_balance_none_index_and_non_list_breakdown_raise(self, monkeypatch):
        monkeypatch.setattr(kc.config, "DRY_RUN", False)
        client = kc.KalshiClient.__new__(kc.KalshiClient)

        client._request = MagicMock(return_value={"balance_breakdown": [
            {"exchange_index": None, "balance": "1"},
        ]})
        with pytest.raises(TypeError):
            client.get_shard_balance(0)

        client._request = MagicMock(return_value={"balance_breakdown": {"0": {"balance": "1"}}})
        with pytest.raises(AttributeError):
            client.get_shard_balance(0)

        client._request = MagicMock(return_value={"balance_breakdown": [
            {"exchange_index": "2", "balance": "2.5"},
        ]})
        assert client.get_shard_balance(2) == 2.5


# =====================================================================
# transfer_shard / set_target_balance_allocation unvalidated inputs
# =====================================================================

class TestUnvalidatedAmounts:
    def test_transfer_shard_negative_zero_and_sub_cent_amounts(self, monkeypatch):
        monkeypatch.setattr(kc.config, "DRY_RUN", False)
        client = kc.KalshiClient.__new__(kc.KalshiClient)
        captured = {}

        def fake(method, path, json=None, **kwargs):
            captured["json"] = json
            return {"transfer_id": "t1"}

        client._request = fake
        assert client.transfer_shard(0, 2, -5) == "t1"
        assert captured["json"]["amount"] == -50000
        client.transfer_shard(0, 2, 0)
        assert captured["json"]["amount"] == 0
        client.transfer_shard(0, 2, 0.00004)
        assert captured["json"]["amount"] == 0
        client.transfer_shard(0, 2, 0.00015)
        assert captured["json"]["amount"] == 1

        client._request = lambda *a, **k: {}
        assert client.transfer_shard(0, 2, 1) == ""

    def test_set_target_balance_allocation_percent_is_not_clamped(self, monkeypatch):
        monkeypatch.setattr(kc.config, "DRY_RUN", False)
        client = kc.KalshiClient.__new__(kc.KalshiClient)
        captured = {}

        def fake(method, path, json=None, **kwargs):
            captured["json"] = json
            return {}

        client._request = fake
        for percent in (0, 101, -1, 50.5):
            client.set_target_balance_allocation(percent)
            assert captured["json"] == {
                "allocations": [{"exchange_index": 2, "percent": percent}]
            }


# =====================================================================
# fetch_all_historical_markets pagination edges
# =====================================================================

class TestFetchAllHistoricalEdges:
    def test_limit_zero_makes_no_request(self):
        client = kc.KalshiClient.__new__(kc.KalshiClient)
        client.get_historical_markets = MagicMock()
        assert client.fetch_all_historical_markets(limit=0) == []
        client.get_historical_markets.assert_not_called()

    def test_page_size_zero_and_non_dict_page(self):
        client = kc.KalshiClient.__new__(kc.KalshiClient)
        client.get_historical_markets = MagicMock(return_value={"markets": []})
        assert client.fetch_all_historical_markets(limit=5, page_size=0) == []
        assert client.get_historical_markets.call_args.kwargs["limit"] == 0

        client.get_historical_markets = MagicMock(return_value=[])
        with pytest.raises(AttributeError):
            client.fetch_all_historical_markets(limit=5)

    def test_cursor_forwarding_and_page_clamped_to_remaining(self):
        client = kc.KalshiClient.__new__(kc.KalshiClient)
        seen = []
        pages = iter([
            {"markets": [1, 2], "cursor": "c1"},
            {"markets": [3], "cursor": ""},
        ])

        def fake(series_ticker="", limit=100, cursor=""):
            seen.append((series_ticker, limit, cursor))
            return next(pages)

        client.get_historical_markets = fake
        assert client.fetch_all_historical_markets(
            series_ticker="KXBTC15M", limit=3, page_size=2
        ) == [1, 2, 3]
        assert seen == [("KXBTC15M", 2, ""), ("KXBTC15M", 1, "c1")]


# =====================================================================
# _verify_key lifecycle and reentrancy
# =====================================================================

class TestVerifyKeyLifecycle:
    def test_success_failure_and_reentrant_call(self):
        client = kc.KalshiClient.__new__(kc.KalshiClient)
        client._verified = False
        client._verifying = False
        client.get_markets = MagicMock(return_value=[])

        client._verify_key()
        assert client._verified is True
        assert client._verifying is False

        client._verified = False
        client.get_markets = MagicMock(side_effect=RuntimeError("boom"))
        with pytest.raises(RuntimeError, match="key verification failed"):
            client._verify_key()
        assert client._verified is False
        assert client._verifying is False

        # Re-entrant call returns without verifying and leaves the guard set:
        # the guard is not re-entrant, so a nested verifier cannot re-enter.
        client._verifying = True
        client.get_markets = MagicMock(return_value=[])
        assert client._verify_key() is None
        assert client._verified is False
        assert client._verifying is True


# =====================================================================
# _request edges: exhaustion, Retry-After, 3xx, timestamp, timeout/path
# =====================================================================

class TestRequestEdges:
    def test_429_exhaustion_after_five_attempts(self):
        client = _client()
        client.session.request.side_effect = [
            MagicMock(status_code=429, headers={}) for _ in range(5)
        ]
        with patch.object(kc.time, "sleep"):
            with pytest.raises(kc.KalshiAPIError, match="429 rate limit exceeded after 5 retries"):
                client._request("GET", "/markets")
        assert client.request_count == 5

    def test_retry_after_negative_or_nan_raises_value_error(self):
        client = _client()
        for raw in ("-1", "nan"):
            client.session.request.side_effect = [
                MagicMock(status_code=429, headers={"Retry-After": raw}),
                MagicMock(status_code=200, json=lambda: {"ok": 1}),
            ]
            with pytest.raises(ValueError):
                client._request("GET", "/markets")

    def test_retry_after_inf_capped_zero_and_non_numeric(self):
        client = _client()
        with patch.object(kc.time, "sleep") as sleep_mock:
            client.session.request.side_effect = [
                MagicMock(status_code=429, headers={"Retry-After": "inf"}),
                MagicMock(status_code=200, json=lambda: {"ok": 1}),
            ]
            assert client._request("GET", "/markets") == {"ok": 1}
            sleep_mock.assert_called_once_with(30.0)
            sleep_mock.reset_mock()
            # Reset the rate-limit timers so the only sleep observed in this
            # part is the Retry-After backoff, not the inter-request min gap.
            client._last_req = 0.0
            client._last_balance_req = 0.0

            client.session.request.side_effect = [
                MagicMock(status_code=429, headers={"Retry-After": "0"}),
                MagicMock(status_code=200, json=lambda: {"ok": 1}),
            ]
            assert client._request("GET", "/markets") == {"ok": 1}
            sleep_mock.assert_called_once_with(0.0)
            sleep_mock.reset_mock()

            client.session.request.side_effect = [
                MagicMock(status_code=429, headers={"Retry-After": "soon"}),
                MagicMock(status_code=200, json=lambda: {"ok": 1}),
            ]
            assert client._request("GET", "/markets") == {"ok": 1}
            assert 0.0 <= sleep_mock.call_args[0][0] <= 0.7

    def test_3xx_raises_and_timestamp_updates_only_on_success(self):
        client = _client()
        client._last_req = 123.0
        client.session.request.return_value = MagicMock(status_code=302, json=lambda: {})
        with pytest.raises(kc.KalshiAPIError):
            client._request("GET", "/markets")
        assert client._last_req == 123.0
        assert client.request_count == 1

        client.session.request.return_value = MagicMock(status_code=201, json=lambda: {"ok": 1})
        assert client._request("GET", "/markets") == {"ok": 1}
        assert client._last_req > 123.0
        assert client.request_count == 2

    def test_201_204_timeout_and_path_normalization(self):
        client = _client()
        client.session.request.return_value = MagicMock(status_code=201, json=lambda: {"id": 1})
        assert client._request("POST", "/orders", json={}) == {"id": 1}
        assert client.session.request.call_args[1]["timeout"] == kc.config.REQUEST_TIMEOUT_SECONDS

        client.session.request.return_value = MagicMock(
            status_code=204, json=lambda: {"empty": True}
        )
        assert client._request("GET", "/markets", timeout=3) == {"empty": True}
        assert client.session.request.call_args[1]["timeout"] == 3

        client.session.request.return_value = MagicMock(
            status_code=200, json=lambda: {"ok": 1}
        )
        assert client._request("get", "markets") == {"ok": 1}
        assert client.session.request.call_args[0][0] == "get"
        assert client.session.request.call_args[0][1] == (
            "https://example.com/trade-api/v2/markets"
        )

        client._request("GET", "/markets", timeout=0)
        assert client.session.request.call_args[1]["timeout"] == 0


# =====================================================================
# get_market exchange_index and invalidate_markets filters
# =====================================================================

class TestParamAndFilterEdges:
    def test_get_market_adds_exchange_index_only_for_crypto_15m(self):
        client = kc.KalshiClient.__new__(kc.KalshiClient)
        captured = {}

        def fake(method, path, params=None, **kwargs):
            captured["params"] = params
            return {"market": {"ticker": "x"}}

        client._request = fake
        client.get_market("KXBTC15M-26NOV0521-48000")
        assert captured["params"] == {"exchange_index": 2}
        client.get_market("KXBTC1H")
        assert captured["params"] == {}

    def test_invalidate_markets_status_only_and_empty_string_is_literal(self):
        client = kc.KalshiClient.__new__(kc.KalshiClient)
        client._markets_cache = {
            ("KXBTC15M", "open", 100): [1],
            ("KXBTC15M", "closed", 100): [2],
            ("KXETH15M", "closed", 100): [3],
            ("", "open", 100): [4],
        }
        client.invalidate_markets(status="closed")
        assert client._markets_cache == {
            ("KXBTC15M", "open", 100): [1],
            ("", "open", 100): [4],
        }
        # Empty string is a literal filter, not None/clear and not a wildcard.
        client.invalidate_markets(series_ticker="")
        assert client._markets_cache == {("KXBTC15M", "open", 100): [1]}