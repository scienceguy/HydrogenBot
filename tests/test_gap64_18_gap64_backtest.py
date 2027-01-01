#!/usr/bin/env python3
"""GAP64-18: backtest.py - fetch_closed_markets.

Pure/mocked fixtures: a duck-typed FakeClient stands in for KalshiClient, so
no credentials, network, DB or services are touched. Covers the public
fetch_closed_markets helper (no test referenced it before this file).

Pins:
  * empty series_list -> [] with no client calls and no sleeps
  * historical tier used directly when it returns a non-empty list
  * historical None -> public get_markets(status="closed") fallback
  * historical [] does NOT fall back (only None triggers it; current semantics)
  * historical raising -> public fallback; both tiers raising -> [] for that
    series while other series still process and no exception escapes
  * limit_per_series passed to both tiers (default 100, positional OK)
  * one 0.15s sleep per series, including series that yield nothing
  * each market dict is mutated in place with "_series" (identity preserved)
  * result order = series order, then market order
  * non-dict market entries raise TypeError (current behavior; no validation)

DRY-only: no production edits, no live network/keys/services.
"""

from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))

import backtest as B  # noqa: E402


class FakeClient:
    def __init__(self, hist=None, pub=None, hist_error=None, pub_error=None):
        self.hist = dict(hist or {})
        self.pub = dict(pub or {})
        self.hist_error = dict(hist_error or {})
        self.pub_error = dict(pub_error or {})
        self.calls = []

    def fetch_all_historical_markets(self, series_ticker, limit):
        self.calls.append(("hist", series_ticker, limit))
        if series_ticker in self.hist_error:
            raise self.hist_error[series_ticker]
        return self.hist.get(series_ticker)

    def get_markets(self, series_ticker, status, limit):
        self.calls.append(("pub", series_ticker, status, limit))
        if series_ticker in self.pub_error:
            raise self.pub_error[series_ticker]
        return self.pub.get(series_ticker)


@pytest.fixture
def sleeps(monkeypatch):
    recorded = []
    monkeypatch.setattr(B, "time", SimpleNamespace(sleep=recorded.append))
    return recorded


class TestFetchClosedMarkets:
    def test_empty_series_list_returns_empty_without_calls(self):
        client = FakeClient()
        assert B.fetch_closed_markets(client, []) == []
        assert client.calls == []

    def test_historical_list_used_directly_and_series_tagged(self):
        m1, m2 = {"ticker": "A"}, {"ticker": "B"}
        client = FakeClient(hist={"S1": [m1, m2]})
        result = B.fetch_closed_markets(client, ["S1"])
        assert [m["ticker"] for m in result] == ["A", "B"]
        assert all(m["_series"] == "S1" for m in result)
        # the public tier is not called when historical returned data
        assert client.calls == [("hist", "S1", 100)]

    def test_historical_none_falls_back_to_public_closed(self):
        client = FakeClient(hist={"S1": None}, pub={"S1": [{"ticker": "C"}]})
        result = B.fetch_closed_markets(client, ["S1"])
        assert [m["ticker"] for m in result] == ["C"]
        assert result[0]["_series"] == "S1"
        assert client.calls == [("hist", "S1", 100), ("pub", "S1", "closed", 100)]

    def test_empty_historical_list_does_not_fall_back(self):
        # CURRENT SEMANTICS pinned: only None triggers the public tier; an
        # empty historical list is treated as "no markets" and no fallback runs.
        client = FakeClient(hist={"S1": []}, pub={"S1": [{"ticker": "C"}]})
        assert B.fetch_closed_markets(client, ["S1"]) == []
        assert client.calls == [("hist", "S1", 100)]

    def test_historical_error_falls_back_to_public(self):
        client = FakeClient(
            hist_error={"S1": RuntimeError("hist boom")},
            pub={"S1": [{"ticker": "D"}]},
        )
        result = B.fetch_closed_markets(client, ["S1"])
        assert [m["ticker"] for m in result] == ["D"]
        assert result[0]["_series"] == "S1"

    def test_both_tiers_failing_yields_empty_and_continues(self):
        client = FakeClient(
            hist_error={"S1": RuntimeError("hist")},
            pub_error={"S1": RuntimeError("pub")},
            hist={"S2": [{"ticker": "E"}]},
        )
        result = B.fetch_closed_markets(client, ["S1", "S2"])
        assert [m["ticker"] for m in result] == ["E"]
        assert result[0]["_series"] == "S2"
        assert ("hist", "S1", 100) in client.calls
        assert ("pub", "S1", "closed", 100) in client.calls

    def test_limit_per_series_passthrough_kwarg(self):
        client = FakeClient(hist={"S1": [{"ticker": "A"}]})
        B.fetch_closed_markets(client, ["S1"], limit_per_series=7)
        assert client.calls == [("hist", "S1", 7)]

    def test_limit_per_series_positional_and_default(self):
        client = FakeClient(hist={"S1": [{"ticker": "A"}]})
        B.fetch_closed_markets(client, ["S1"], 3)
        assert client.calls == [("hist", "S1", 3)]
        client2 = FakeClient(hist={"S2": [{"ticker": "B"}]})
        B.fetch_closed_markets(client2, ["S2"])
        assert client2.calls == [("hist", "S2", 100)]

    def test_sleeps_once_per_series_including_empty(self, sleeps):
        client = FakeClient(hist={"S1": [], "S2": [{"ticker": "B"}]})
        B.fetch_closed_markets(client, ["S1", "S2"])
        assert sleeps == [0.15, 0.15]

    def test_series_key_overwrites_existing_value(self):
        m = {"ticker": "A", "_series": "old"}
        result = B.fetch_closed_markets(FakeClient(hist={"S1": [m]}), ["S1"])
        assert result[0] is m
        assert result[0]["_series"] == "S1"

    def test_result_order_follows_series_then_market_order(self):
        client = FakeClient(hist={
            "S1": [{"ticker": "A1"}, {"ticker": "A2"}],
            "S2": [{"ticker": "B1"}],
        })
        result = B.fetch_closed_markets(client, ["S1", "S2"])
        assert [m["ticker"] for m in result] == ["A1", "A2", "B1"]
        assert [m["_series"] for m in result] == ["S1", "S1", "S2"]

    def test_public_tier_called_with_exact_kwargs(self):
        client = FakeClient(hist={"S1": None}, pub={"S1": [{"ticker": "C"}]})
        B.fetch_closed_markets(client, ["S1"], limit_per_series=5)
        assert client.calls == [
            ("hist", "S1", 5),
            ("pub", "S1", "closed", 5),
        ]

    @pytest.mark.parametrize("bad", ["notadict", 5, None, ["nested"]])
    def test_non_dict_market_entry_raises_typeerror_current_behavior(self, bad):
        # Current behavior: the helper has no market validation, so a non-dict
        # entry raises TypeError on the "_series" assignment. Pinned for the
        # audit; revisit if input validation is ever added.
        client = FakeClient(hist={"S1": [bad]})
        with pytest.raises(TypeError):
            B.fetch_closed_markets(client, ["S1"])