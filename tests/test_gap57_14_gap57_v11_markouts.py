"""Tests for tools/v11_markouts.py (GAP57-14).

Verifies v11_markouts: markout math boundaries, empty input, pure fixtures.
Target scope: tools/v11_markouts.py.

Pure fixtures, no live network/keys/services.
"""
import sys
from pathlib import Path
from unittest.mock import patch, MagicMock

import pytest

sys.path.insert(0, "/opt/HydrogenBot/tools")

import v11_markouts as vm


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

def _book_rec(ts: int, yes_bid: float | None = 68.0, yes_ask: float | None = 72.0) -> dict:
    return {"ts": ts, "yes_bid": yes_bid, "yes_ask": yes_ask}


def _book_rec_none() -> dict:
    return {"ts": 1000, "yes_bid": None, "yes_ask": None}


def _trade(trade_ts: int, side: str = "yes", mid_fill: float = 0.70, orderbook_ts: int | None = None) -> dict:
    return {
        "ticker": "KXBTC15M",
        "side": side,
        "mid_fill": mid_fill,
        "orderbook_ts": orderbook_ts if orderbook_ts is not None else trade_ts,
        "ts": trade_ts,
    }


def _book_records(count: int = 5, base_ts: int = 1000, step_ms: int = 500) -> list:
    return [_book_rec(base_ts + i * step_ms) for i in range(count)]


# ---------------------------------------------------------------------------
# compute_mid_cents tests
# ---------------------------------------------------------------------------

class TestComputeMidCents:
    def test_mid_average(self):
        rec = _book_rec(1000, yes_bid=68.0, yes_ask=72.0)
        assert vm.compute_mid_cents(rec) == 70.0

    def test_mid_when_both_none(self):
        rec = _book_rec_none()
        assert vm.compute_mid_cents(rec) is None

    def test_mid_when_only_bid(self):
        rec = {"ts": 1000, "yes_bid": 68.0, "yes_ask": None}
        assert vm.compute_mid_cents(rec) is None

    def test_mid_when_only_ask(self):
        rec = {"ts": 1000, "yes_bid": None, "yes_ask": 72.0}
        assert vm.compute_mid_cents(rec) is None


# ---------------------------------------------------------------------------
# compute_mid_prob tests
# ---------------------------------------------------------------------------

class TestComputeMidProb:
    def test_mid_prob_converts_cents(self):
        rec = _book_rec(1000, yes_bid=68.0, yes_ask=72.0)
        assert vm.compute_mid_prob(rec) == 0.70

    def test_mid_prob_none_when_both_none(self):
        rec = _book_rec_none()
        assert vm.compute_mid_prob(rec) is None


# ---------------------------------------------------------------------------
# build_book_index tests
# ---------------------------------------------------------------------------

class TestBuildBookIndex:
    def test_returns_ts_and_recs(self):
        recs = _book_records(3)
        idx = vm.build_book_index(recs)
        assert "ts" in idx and "recs" in idx
        assert idx["ts"] == sorted(idx["ts"])
        assert len(idx["recs"]) == 3

    def test_empty_input(self):
        idx = vm.build_book_index([])
        assert idx["ts"] == []
        assert idx["recs"] == []

    def test_sorts_by_ts(self):
        recs = [_book_rec(3000), _book_rec(1000), _book_rec(2000)]
        idx = vm.build_book_index(recs)
        assert idx["ts"] == [1000, 2000, 3000]


# ---------------------------------------------------------------------------
# find_near_book tests
# ---------------------------------------------------------------------------

class TestFindNearBook:
    def test_exact_match(self):
        recs = _book_records(3, base_ts=1000, step_ms=1000)
        rec, found = vm.find_near_book(recs, 2000)
        assert found is True
        assert rec["ts"] == 2000

    def test_nearest_within_tolerance(self):
        recs = _book_records(3, base_ts=1000, step_ms=1000)
        rec, found = vm.find_near_book(recs, 2400, tolerance_ms=500)
        assert found is True
        assert rec["ts"] == 2000  # closer to 2400 than 3000 (diff 400 vs 600)

    def test_no_match_outside_tolerance(self):
        recs = _book_records(3, base_ts=1000, step_ms=1000)
        rec, found = vm.find_near_book(recs, 5000, tolerance_ms=500)
        assert found is False
        assert rec is None

    def test_tie_prefers_at_or_after(self):
        # target 2000, records at 1000 and 3000 (diff 1000 each) - prefers 3000 (after)
        recs = [_book_rec(1000), _book_rec(3000)]
        rec, found = vm.find_near_book(recs, 2000, tolerance_ms=1000)
        assert found is True
        assert rec["ts"] == 3000

    def test_empty_records(self):
        rec, found = vm.find_near_book([], 1000)
        assert found is False
        assert rec is None

    def test_book_index_used(self):
        recs = _book_records(5, base_ts=1000, step_ms=1000)
        idx = vm.build_book_index(recs)
        rec, found = vm.find_near_book(recs, 3000, book_index=idx)
        assert found is True
        assert rec["ts"] == 3000

    def test_exact_tolerance_boundary(self):
        recs = [_book_rec(1000), _book_rec(3000)]
        # diff exactly equals tolerance_ms -> still found
        rec, found = vm.find_near_book(recs, 2000, tolerance_ms=1000)
        assert found is True
        # diff=1000 for both, prefers at-or-after -> 3000
        assert rec["ts"] == 3000


# ---------------------------------------------------------------------------
# _sign_for_side tests
# ---------------------------------------------------------------------------

class TestSignForSide:
    def test_yes_positive(self):
        assert vm._sign_for_side("yes") == 1

    def test_no_negative(self):
        assert vm._sign_for_side("no") == -1

    def test_unknown_zero(self):
        assert vm._sign_for_side("maybe") == 0
        assert vm._sign_for_side("") == 0
        assert vm._sign_for_side("BUY") == 0


# ---------------------------------------------------------------------------
# compute_markout tests
# ---------------------------------------------------------------------------

class TestComputeMarkout:
    def test_computable_positive_edge(self):
        trade = _trade(trade_ts=1000, side="yes", mid_fill=0.70, orderbook_ts=1000)
        # target = 1000 + 1000 = 2000; book has record at 2000 with mid 70c -> 0.70
        recs = [_book_rec(1000, yes_bid=68.0, yes_ask=72.0),
                _book_rec(2000, yes_bid=70.0, yes_ask=74.0)]
        res = vm.compute_markout(recs, trade, horizon_ms=1000)
        assert res["computable"] is True
        assert res["mid_fill_prob"] == 0.70
        # mid at 2000 = (70+74)/2 / 100 = 0.72
        assert res["mid_target_prob"] == 0.72
        # adverse = sign * (0.72 - 0.70) * 100 = 1 * 0.02 * 100 = 2.0 cents
        assert res["adverse_cents"] == pytest.approx(2.0)
        assert res["reason"] == "computable"

    def test_computable_negative_edge(self):
        # side=no -> sign -1; mid drops -> adverse positive
        trade = _trade(trade_ts=1000, side="no", mid_fill=0.80, orderbook_ts=1000)
        recs = [_book_rec(1000, yes_bid=78.0, yes_ask=82.0),
                _book_rec(2000, yes_bid=70.0, yes_ask=74.0)]
        res = vm.compute_markout(recs, trade, horizon_ms=1000)
        assert res["computable"] is True
        assert res["mid_fill_prob"] == 0.80
        assert res["mid_target_prob"] == 0.72
        # adverse = -1 * (0.72 - 0.80) * 100 = -1 * -0.08 * 100 = 8.0 cents
        assert res["adverse_cents"] == pytest.approx(8.0)

    def test_no_fill_timestamp(self):
        trade = _trade(trade_ts=1000, side="yes", mid_fill=0.70, orderbook_ts=None)
        # orderbook_ts=None, ts=1000 -> fill_ts = trade.get("ts") = 1000 actually!
        # So this won't trigger no-fill-timestamp. Use both None:
        trade2 = {"side": "yes", "mid_fill": 0.70}  # no ts at all
        res = vm.compute_markout([], trade2, horizon_ms=1000)
        assert res["computable"] is False
        assert res["reason"] == "unmeasurable: no fill timestamp"

    def test_no_mid_fill(self):
        trade = {"side": "yes", "orderbook_ts": 1000, "ts": 1000}  # no mid_fill
        recs = [_book_rec(1000)]
        res = vm.compute_markout(recs, trade, horizon_ms=1000)
        assert res["computable"] is False
        assert res["reason"] == "unmeasurable: mid_fill absent"

    def test_no_book_record_within_tolerance(self):
        trade = _trade(trade_ts=1000, side="yes", mid_fill=0.70, orderbook_ts=1000)
        # target = 1000 + 10000 = 11000, nearest book record at 1000 (diff 10000 > 2000 tolerance)
        recs = [_book_rec(1000)]
        res = vm.compute_markout(recs, trade, horizon_ms=10000)
        assert res["computable"] is False
        assert "no book record within" in res["reason"]

    def test_book_record_missing_mid(self):
        trade = _trade(trade_ts=1000, side="yes", mid_fill=0.70, orderbook_ts=1000)
        recs = [_book_rec_none()]  # yes_bid/yes_ask None
        res = vm.compute_markout(recs, trade, horizon_ms=1000)
        assert res["computable"] is False
        assert "missing yes_bid/yes_ask" in res["reason"]

    def test_unknown_side(self):
        trade = {"side": "maybe", "mid_fill": 0.70, "orderbook_ts": 1000, "ts": 1000}
        recs = [_book_rec(1000), _book_rec(2000)]
        res = vm.compute_markout(recs, trade, horizon_ms=1000)
        assert res["computable"] is False
        assert "unknown trade side" in res["reason"]

    def test_book_index_used(self):
        trade = _trade(trade_ts=1000, side="yes", mid_fill=0.70, orderbook_ts=1000)
        recs = [_book_rec(1000), _book_rec(2000)]
        idx = vm.build_book_index(recs)
        res = vm.compute_markout(recs, trade, horizon_ms=1000, book_index=idx)
        assert res["computable"] is True


# ---------------------------------------------------------------------------
# aggregate_markouts tests
# ---------------------------------------------------------------------------

class TestAggregateMarkouts:
    def test_all_computable(self):
        results = [
            {"horizon": "+1s", "computable": True, "adverse_cents": 1.0, "reason": "computable"},
            {"horizon": "+1s", "computable": True, "adverse_cents": 3.0, "reason": "computable"},
            {"horizon": "+1s", "computable": False, "adverse_cents": None, "reason": "unmeasurable: mid_fill absent"},
        ]
        agg = vm.aggregate_markouts(results)
        ph = agg["per_horizon"]["+1s"]
        assert ph["total"] == 3
        assert ph["computable"] == 2
        assert ph["mean_adverse_cents"] == 2.0
        assert ph["median_adverse_cents"] == 2.0

    def test_no_computable(self):
        results = [
            {"horizon": "+1s", "computable": False, "adverse_cents": None, "reason": "unmeasurable: mid_fill absent"},
        ]
        agg = vm.aggregate_markouts(results)
        ph = agg["per_horizon"]["+1s"]
        assert ph["total"] == 1
        assert ph["computable"] == 0
        assert ph["mean_adverse_cents"] is None
        assert ph["median_adverse_cents"] is None

    def test_empty_results(self):
        agg = vm.aggregate_markouts([])
        for label in ["+1s", "+3s", "+10s"]:
            assert agg["per_horizon"][label]["total"] == 0
            assert agg["per_horizon"][label]["computable"] == 0
            assert agg["per_horizon"][label]["mean_adverse_cents"] is None
        assert agg["unmeasurable_counts"] == {}

    def test_unmeasurable_counts(self):
        results = [
            {"horizon": "+1s", "computable": False, "adverse_cents": None, "reason": "unmeasurable: mid_fill absent"},
            {"horizon": "+1s", "computable": False, "adverse_cents": None, "reason": "unmeasurable: mid_fill absent"},
            {"horizon": "+1s", "computable": False, "adverse_cents": None, "reason": "unmeasurable: no fill timestamp"},
        ]
        agg = vm.aggregate_markouts(results)
        assert agg["unmeasurable_counts"]["unmeasurable: mid_fill absent"] == 2
        assert agg["unmeasurable_counts"]["unmeasurable: no fill timestamp"] == 1

    def test_median_even_count(self):
        results = [
            {"horizon": "+3s", "computable": True, "adverse_cents": 1.0, "reason": "computable"},
            {"horizon": "+3s", "computable": True, "adverse_cents": 3.0, "reason": "computable"},
            {"horizon": "+3s", "computable": True, "adverse_cents": 5.0, "reason": "computable"},
            {"horizon": "+3s", "computable": True, "adverse_cents": 7.0, "reason": "computable"},
        ]
        agg = vm.aggregate_markouts(results)
        assert agg["per_horizon"]["+3s"]["median_adverse_cents"] == 4.0

    def test_horizons_ignored_if_wrong_label(self):
        results = [
            {"horizon": "+1s", "computable": True, "adverse_cents": 1.0, "reason": "computable"},
            {"horizon": "+3s", "computable": True, "adverse_cents": 2.0, "reason": "computable"},
        ]
        agg = vm.aggregate_markouts(results)
        assert agg["per_horizon"]["+1s"]["total"] == 1
        assert agg["per_horizon"]["+3s"]["total"] == 1
        assert agg["per_horizon"]["+10s"]["total"] == 0


# ---------------------------------------------------------------------------
# _series_key_from_ticker tests
# ---------------------------------------------------------------------------

class TestSeriesKeyFromTicker:
    def test_kx_prefix(self):
        assert vm._series_key_from_ticker("KXBTC15M-26DEC180245-45") == "KXBTC15M"
        assert vm._series_key_from_ticker("KXETH15M-26DEC180245-45") == "KXETH15M"

    def test_short_ticker(self):
        assert vm._series_key_from_ticker("ABCDEF") == "ABCDEF"
        assert vm._series_key_from_ticker("ABCD") == "ABCD"

    def test_empty(self):
        assert vm._series_key_from_ticker("") == ""


# ---------------------------------------------------------------------------
# load_book_records / load_trade_records (mocked filesystem)
# ---------------------------------------------------------------------------

class TestLoadBookRecords:
    def test_nonexistent_dir_returns_empty(self, monkeypatch):
        import pathlib
        monkeypatch.setattr(pathlib.Path, "exists", lambda self: False)
        # Actually glob on nonexistent yields nothing
        result = vm.load_book_records("/tmp/nonexistent_dir_xyz")
        assert result == {}

    def test_loads_book_jsonl(self, tmp_path, monkeypatch):
        d = tmp_path / "recorder"
        d.mkdir()
        (d / "book_kxbtc15m.jsonl").write_text(
            '{"ts": 1000, "yes_bid": 68.0, "yes_ask": 72.0}\n'
            '{"ts": 2000, "yes_bid": 70.0, "yes_ask": 74.0}\n'
        )
        (d / "trade_ignored.jsonl").write_text('{"ts": 1}\n')
        result = vm.load_book_records(str(d))
        assert "KXBTC15M" in result
        assert len(result["KXBTC15M"]) == 2


# ---------------------------------------------------------------------------
# Constants tests
# ---------------------------------------------------------------------------

class TestConstants:
    def test_book_tolerance(self):
        assert vm.BOOK_TOLERANCE_MS == 2000

    def test_horizons(self):
        assert vm.HORIZONS_MS == (1000, 3000, 10000)


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
