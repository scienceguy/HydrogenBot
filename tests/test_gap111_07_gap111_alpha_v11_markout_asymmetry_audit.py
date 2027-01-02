#!/usr/bin/env python3
"""GAP111-07: DRY-only edge audit of tools/alpha_v11_markout_asymmetry.py.

Focus: edges existing suites leave open.

Filled gaps:
- gap57_21: trivial smoke only (loaders assert len >= 0, no filename/glob or
  non-finite edges; compute_markout basic only).
- gap65_12: bucket_price boundary basics, mid basics, index basics,
  find_near basics, compute_markout basics, loader basics, _sign_for_side.
- gap103_22: STALE - imports scripts.alpha_v11_markout_asymmetry, which does
  not exist, so it does not exercise tools/alpha_v11_markout_asymmetry.py.

Gaps covered here:
1. mid_fill era conversion: 1.0 / 1.0001 (double-converts) / 100 / 0.9999 /
   0 / -1 / nan / inf / True / False / string TypeError; mid_fill_cents echo
   (raw, pre-conversion) vs the probability actually used.
2. fill_ts precedence: orderbook_ts 0/""/None fall back to ts; str raises
   TypeError; missing ts wins over missing mid_fill in the reason.
3. find_near_book: ties prefer after; duplicate afters keep the first; tol 0
   exact/off-by-one; negative/nan tolerance not found; inf finds far;
   target bool-as-int; str target TypeError; empty index overrides records;
   index missing keys KeyError; index built from unsorted input equals linear;
   index-only use with empty records.
4. bucket_price: fraction boundaries, 1e308/-1e308, nan/inf/-inf, bools,
   None, string TypeError.
5. build_book_index: no input mutation, non-dict AttributeError, mixed str/int
   TypeError, bool/float ts, huge/tiny ints, empty.
6. loaders: glob case/pattern ignores (uppercase, books_, .bak, .JSONL),
   empty-series key "", empty file yields no key, BOM-only line skipped,
   scalar JSON lines kept as non-dicts (no validation), nonexistent dir {},
   file path {} silently, directory matching pattern IsADirectoryError,
   trade non-dicts kept in order, per-file order preserved.
7. _series_key_from_ticker: KX/no dash/extra segments, non-KX length 6/8/5,
   lowercase truncation to 6 (bug), None "", int AttributeError.
8. compute_markout: reason floor division (1500 -> "1s"/"t+1s"), side case
   sensitivity and bool, horizon 0/negative, non-dict trade/book AttributeError,
   index empty override.
9. main: ZeroDivisionError on empty trades or when every trade lacks its book
   series; UNMEASURED path when books exist but are out of tolerance; bucket
   table excludes computable trades without "price"; mocked loaders only.

DRY-only, ASCII only, compile-clean. Pure/mocked fixtures. No live network,
keys, services, or production source edits.
"""
from __future__ import annotations

import contextlib
import io
import json
import math
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

sys.path.insert(0, "/opt/HydrogenBot/tools")

import alpha_v11_markout_asymmetry as am  # type: ignore


BOOK_60 = {"ts": 10000, "yes_bid": 40, "yes_ask": 80}  # mid 60 cents


def _run_main(books, trades):
    buf = io.StringIO()
    with patch.multiple(
        am,
        load_book_records=lambda _d: books,
        load_trade_records=lambda _d: trades,
    ):
        with contextlib.redirect_stdout(buf):
            am.main()
    return buf.getvalue()


class TestMidEraConversion:
    @pytest.mark.parametrize(
        "fill, expected_adverse",
        [
            (1.0, -40.0),
            (100.0, -40.0),
            (0.9999, -39.99),
            (0, 60.0),
            (0.0, 60.0),
            (-1, 160.0),
            (True, -40.0),
            (False, 60.0),
        ],
    )
    def test_threshold_heuristic(self, fill, expected_adverse):
        result = am.compute_markout([BOOK_60], {"side": "yes", "mid_fill": fill, "ts": 10000}, 1000)
        assert result["computable"] is True
        assert result["adverse_cents"] == pytest.approx(expected_adverse)

    def test_one_point_zero_zero_zero_one_double_converts(self):
        result = am.compute_markout([BOOK_60], {"side": "yes", "mid_fill": 1.0001, "ts": 10000}, 1000)
        assert result["computable"] is True
        assert result["adverse_cents"] == pytest.approx(58.9999)
        assert result["mid_fill_cents"] == 1.0001

    def test_nan_is_not_divided(self):
        result = am.compute_markout([BOOK_60], {"side": "yes", "mid_fill": float("nan"), "ts": 10000}, 1000)
        assert result["computable"] is True
        assert math.isnan(result["adverse_cents"])

    def test_inf_is_divided_to_inf(self):
        result = am.compute_markout([BOOK_60], {"side": "yes", "mid_fill": float("inf"), "ts": 10000}, 1000)
        assert result["computable"] is True
        assert math.isinf(result["adverse_cents"]) and result["adverse_cents"] < 0

    def test_string_raises_type_error(self):
        with pytest.raises(TypeError):
            am.compute_markout([BOOK_60], {"side": "yes", "mid_fill": "50", "ts": 10000}, 1000)


class TestMidFillEcho:
    def test_cents_echo_is_raw_not_converted(self):
        result = am.compute_markout([BOOK_60], {"side": "yes", "mid_fill": 50, "ts": 10000}, 1000)
        assert result["mid_fill_cents"] == 50
        assert result["adverse_cents"] == pytest.approx(10.0)

    def test_probability_echo_is_raw(self):
        result = am.compute_markout([BOOK_60], {"side": "yes", "mid_fill": 0.165, "ts": 10000}, 1000)
        assert result["mid_fill_cents"] == 0.165
        assert result["adverse_cents"] == pytest.approx(43.5)


class TestFillTimestampPrecedence:
    @pytest.mark.parametrize("fallback", [0, "", None])
    def test_falsy_orderbook_ts_falls_back_to_ts(self, fallback):
        books = [{"ts": 11000, "yes_bid": 40, "yes_ask": 80}]
        result = am.compute_markout(books, {"side": "yes", "mid_fill": 50, "orderbook_ts": fallback, "ts": 10000}, 1000)
        assert result["computable"] is True
        assert result["adverse_cents"] == pytest.approx(10.0)

    def test_string_orderbook_ts_raises(self):
        with pytest.raises(TypeError):
            am.compute_markout([BOOK_60], {"side": "yes", "mid_fill": 50, "orderbook_ts": "10000", "ts": 10000}, 1000)

    def test_missing_ts_wins_over_missing_mid_fill(self):
        result = am.compute_markout([BOOK_60], {"mid_fill": 50}, 1000)
        assert result["reason"] == "no fill timestamp"

    def test_zero_orderbook_ts_only_has_no_timestamp(self):
        result = am.compute_markout([BOOK_60], {"side": "yes", "mid_fill": 50, "orderbook_ts": 0}, 1000)
        assert result["reason"] == "no fill timestamp"


class TestFindNearBookEdges:
    def test_tie_prefers_after(self):
        rec, found = am.find_near_book([{"ts": 999, "m": "before"}, {"ts": 1001, "m": "after"}], 1000, 5)
        assert found is True and rec["m"] == "after"

    def test_duplicate_ties_keep_first(self):
        rec, found = am.find_near_book([{"ts": 1002, "m": "first"}, {"ts": 1002, "m": "second"}], 1001, 5)
        assert found is True and rec["m"] == "first"

    def test_tolerance_zero_exact(self):
        rec, found = am.find_near_book([{"ts": 1000}], 1000, 0)
        assert found is True and rec["ts"] == 1000

    def test_tolerance_zero_off_by_one(self):
        rec, found = am.find_near_book([{"ts": 1001}], 1000, 0)
        assert rec is None and found is False

    def test_negative_tolerance_not_found(self):
        rec, found = am.find_near_book([{"ts": 1000}], 1000, -1)
        assert rec is None and found is False

    def test_infinite_tolerance_finds_far(self):
        rec, found = am.find_near_book([{"ts": 50000}], 1000, float("inf"))
        assert found is True and rec["ts"] == 50000

    def test_nan_tolerance_not_found(self):
        rec, found = am.find_near_book([{"ts": 1000}], 1000, float("nan"))
        assert rec is None and found is False

    def test_target_bool_is_int_one(self):
        rec, found = am.find_near_book([{"ts": 1}, {"ts": 3}], True, 5)
        assert found is True and rec["ts"] == 1

    def test_string_target_raises(self):
        with pytest.raises(TypeError):
            am.find_near_book([{"ts": 1000}], "1000", 1000)

    def test_empty_index_overrides_records(self):
        rec, found = am.find_near_book([{"ts": 1000}], 1000, 1000, book_index={"ts": [], "recs": []})
        assert rec is None and found is False

    def test_index_missing_keys_raise(self):
        with pytest.raises(KeyError):
            am.find_near_book([], 1000, 1000, book_index={"recs": []})
        with pytest.raises(KeyError):
            am.find_near_book([], 1000, 1000, book_index={"ts": []})

    def test_index_built_from_unsorted_input_matches_linear(self):
        records = [{"ts": 2000}, {"ts": 1000}]
        index = am.build_book_index(records)
        linear = am.find_near_book(records, 1200, 1000)
        via_index = am.find_near_book(records, 1200, 1000, book_index=index)
        assert linear == via_index
        assert linear[0]["ts"] == 1000

    def test_index_only_with_empty_records(self):
        index = am.build_book_index([{"ts": 1000}])
        rec, found = am.find_near_book([], 1000, 1000, book_index=index)
        assert found is True and rec["ts"] == 1000

    def test_linear_and_index_agree_on_ties(self):
        records = [{"ts": 999, "m": "b1"}, {"ts": 1001, "m": "a1"}, {"ts": 1001, "m": "a2"}]
        assert am.find_near_book(records, 1000, 5) == am.find_near_book(records, 1000, 5, book_index=am.build_book_index(records))


class TestBucketPriceEdges:
    @pytest.mark.parametrize(
        "price, expected",
        [
            (49.999, "<50"),
            (50, "50-60"),
            (59.999, "50-60"),
            (60, "60-70"),
            (69.999, "60-70"),
            (70, "70-80"),
            (79.999, "70-80"),
            (80, "80-90"),
            (89.999, "80-90"),
            (90, "90-100"),
            (100, "90-100"),
            (101, "90-100"),
            (1e308, "90-100"),
            (-1e308, "<50"),
            (float("nan"), "90-100"),
            (float("inf"), "90-100"),
            (float("-inf"), "<50"),
            (True, "<50"),
            (False, "<50"),
        ],
    )
    def test_boundaries_and_non_finite(self, price, expected):
        assert am.bucket_price(price) == expected

    def test_none(self):
        assert am.bucket_price(None) == "none"

    def test_string_raises(self):
        with pytest.raises(TypeError):
            am.bucket_price("50")


class TestBuildBookIndexEdges:
    def test_does_not_mutate_input(self):
        records = [{"ts": 2000}, {"ts": 1000}]
        index = am.build_book_index(records)
        assert [r["ts"] for r in records] == [2000, 1000]
        assert index["ts"] == [1000, 2000]

    def test_empty(self):
        assert am.build_book_index([]) == {"ts": [], "recs": []}

    def test_non_dict_raises(self):
        with pytest.raises(AttributeError):
            am.build_book_index([{"ts": 1}, 5])

    def test_mixed_str_int_ts_raises(self):
        with pytest.raises(TypeError):
            am.build_book_index([{"ts": 1}, {"ts": "2"}])

    def test_bool_ts_sorts_as_ints(self):
        index = am.build_book_index([{"ts": False, "m": "a"}, {"ts": True, "m": "b"}])
        assert index["ts"] == [False, True]

    def test_float_ts_sorted(self):
        index = am.build_book_index([{"ts": 1000.5}, {"ts": 999.5}])
        assert index["ts"] == [999.5, 1000.5]

    def test_huge_and_tiny_int_ts(self):
        index = am.build_book_index([{"ts": 10**300}, {"ts": -10**300}])
        assert index["ts"] == [-10**300, 10**300]


class TestLoaders:
    def test_glob_pattern_and_case_filters(self, tmp_path: Path):
        files = {
            "book_KXBTC.jsonl": json.dumps({"ts": 1, "yes_bid": 1, "yes_ask": 2}) + "\n",
            "book_.jsonl": json.dumps({"ts": 2, "yes_bid": 3, "yes_ask": 4}) + "\n",
            "book_empty.jsonl": "",
            "book_BOM.jsonl": "\ufeff" + json.dumps({"ts": 8, "yes_bid": 15, "yes_ask": 16}) + "\n",
            "book_scalar.jsonl": "5\n\"str\"\nnull\n[1,2]\n",
            "book_badonly.jsonl": "not json\n",
            "Book_upper.jsonl": json.dumps({"ts": 7, "yes_bid": 13, "yes_ask": 14}) + "\n",
            "books_ignored.jsonl": json.dumps({"ts": 5, "yes_bid": 9, "yes_ask": 10}) + "\n",
            "book_x.jsonl.bak": json.dumps({"ts": 6, "yes_bid": 11, "yes_ask": 12}) + "\n",
            "book_x.JSONL": json.dumps({"ts": 6, "yes_bid": 11, "yes_ask": 12}) + "\n",
        }
        for name, content in files.items():
            (tmp_path / name).write_text(content)
        books = am.load_book_records(str(tmp_path))
        assert set(books) == {"", "KXBTC", "SCALAR"}
        assert len(books["KXBTC"]) == 1 and books["KXBTC"][0]["ts"] == 1
        assert len(books[""]) == 1
        assert [type(r).__name__ for r in books["SCALAR"]] == ["int", "str", "NoneType", "list"]

    def test_bom_only_file_yields_no_key(self, tmp_path: Path):
        (tmp_path / "book_BOM.jsonl").write_text("\ufeff" + json.dumps({"ts": 1}) + "\n")
        assert "BOM" not in am.load_book_records(str(tmp_path))

    def test_empty_file_yields_no_key(self, tmp_path: Path):
        (tmp_path / "book_empty.jsonl").write_text("")
        assert "EMPTY" not in am.load_book_records(str(tmp_path))

    def test_scalar_lines_are_kept_without_validation(self, tmp_path: Path):
        (tmp_path / "book_SCALAR.jsonl").write_text("5\n\"str\"\nnull\n[1,2]\n")
        books = am.load_book_records(str(tmp_path))
        assert [type(r).__name__ for r in books["SCALAR"]] == ["int", "str", "NoneType", "list"]

    def test_order_is_file_then_line_not_ts(self, tmp_path: Path):
        (tmp_path / "book_ORD.jsonl").write_text(
            json.dumps({"ts": 3000}) + "\n" + json.dumps({"ts": 1000}) + "\n" + json.dumps({"ts": 2000}) + "\n"
        )
        (tmp_path / "book_A.jsonl").write_text(json.dumps({"ts": 4000}) + "\n")
        (tmp_path / "book_B.jsonl").write_text(json.dumps({"ts": 5000}) + "\n")
        books = am.load_book_records(str(tmp_path))
        assert list(books) == ["A", "B", "ORD"]
        assert [r["ts"] for r in books["ORD"]] == [3000, 1000, 2000]

    def test_nonexistent_directory_returns_empty(self, tmp_path: Path):
        assert am.load_book_records(str(tmp_path / "missing")) == {}
        assert am.load_trade_records(str(tmp_path / "missing")) == []

    def test_file_path_returns_empty_silently(self, tmp_path: Path):
        f = tmp_path / "book_X.jsonl"
        f.write_text(json.dumps({"ts": 1}) + "\n")
        assert am.load_book_records(str(f)) == {}

    def test_directory_matching_pattern_raises(self, tmp_path: Path):
        (tmp_path / "book_dir.jsonl").mkdir()
        (tmp_path / "book_ok.jsonl").write_text(json.dumps({"ts": 1}) + "\n")
        with pytest.raises(IsADirectoryError):
            am.load_book_records(str(tmp_path))

    def test_trade_records_keep_non_dicts_in_order(self, tmp_path: Path):
        (tmp_path / "trade_a.jsonl").write_text("5\nnull\n{\"ts\":1,\"side\":\"yes\"}\n")
        trades = am.load_trade_records(str(tmp_path))
        assert [type(r).__name__ for r in trades] == ["int", "NoneType", "dict"]
        assert trades[2]["side"] == "yes"


class TestSeriesKeyFromTicker:
    @pytest.mark.parametrize(
        "ticker, expected",
        [
            ("KXBTC15M-26DEC180245-45", "KXBTC15M"),
            ("KXETH15M-26DEC180245-45", "KXETH15M"),
            ("KXBTC15M", "KXBTC15M"),
            ("KX", "KX"),
            ("KXBTC15M-26DEC180245-45-extra", "KXBTC15M"),
            ("ABCDEFGH", "ABCDEF"),
            ("ABCDEF", "ABCDEF"),
            ("ABCDE", "ABCDE"),
            ("", ""),
            (None, ""),
            ("kxbtc15m-26DEC180245-45", "kxbtc1"),
            ("kxbtc15m", "kxbtc1"),
        ],
    )
    def test_cases(self, ticker, expected):
        assert am._series_key_from_ticker(ticker) == expected

    def test_non_str_raises(self):
        with pytest.raises(AttributeError):
            am._series_key_from_ticker(123)


class TestComputeMarkoutEdges:
    def test_reason_uses_floor_division(self):
        result = am.compute_markout([], {"side": "yes", "mid_fill": 50, "ts": 10000}, 1000, 1500)
        assert result["reason"] == "no book record within 1s of t+1s"
        result = am.compute_markout([], {"side": "yes", "mid_fill": 50, "ts": 10000}, 1500, 1000)
        assert result["reason"] == "no book record within 1s of t+1s"
        result = am.compute_markout([{"ts": 1001}], {"side": "yes", "mid_fill": 50, "ts": 10000}, 1000, 0)
        assert result["reason"] == "no book record within 0s of t+1s"
        result = am.compute_markout([{"ts": 1000}], {"side": "yes", "mid_fill": 50, "ts": 10000}, 1000, -1)
        assert result["reason"] == "no book record within -1s of t+1s"
        result = am.compute_markout([{"ts": 1000}], {"side": "yes", "mid_fill": 50, "ts": 10000}, 1000, float("nan"))
        assert result["reason"] == "no book record within nans of t+1s"

    def test_side_is_case_sensitive_and_bool_rejected(self):
        books = [{"ts": 10000, "yes_bid": 40, "yes_ask": 80}]
        assert am.compute_markout(books, {"side": "YES", "mid_fill": 50, "ts": 10000}, 1000)["reason"] == "unknown trade side"
        assert am.compute_markout(books, {"side": True, "mid_fill": 50, "ts": 10000}, 1000)["reason"] == "unknown trade side"

    def test_horizon_zero_uses_fill_ts(self):
        result = am.compute_markout([BOOK_60], {"side": "yes", "mid_fill": 60, "ts": 10000}, 0)
        assert result["computable"] is True
        assert result["adverse_cents"] == pytest.approx(0.0)

    def test_negative_horizon_uses_earlier_book(self):
        books = [
            {"ts": 9000, "yes_bid": 40, "yes_ask": 60},  # mid 50
            {"ts": 10000, "yes_bid": 40, "yes_ask": 80},  # mid 60
        ]
        result = am.compute_markout(books, {"side": "yes", "mid_fill": 50, "ts": 10000}, -1000)
        assert result["computable"] is True
        assert result["mid_target_cents"] == pytest.approx(50.0)
        assert result["adverse_cents"] == pytest.approx(0.0)

    def test_non_dict_trade_raises(self):
        with pytest.raises(AttributeError):
            am.compute_markout([BOOK_60], 5, 1000)

    def test_non_dict_book_raises(self):
        with pytest.raises(AttributeError):
            am.compute_markout([5], {"side": "yes", "mid_fill": 50, "ts": 10000}, 1000)

    def test_empty_index_overrides_books(self):
        result = am.compute_markout(
            [BOOK_60],
            {"side": "yes", "mid_fill": 50, "ts": 10000},
            1000,
            book_index={"ts": [], "recs": []},
        )
        assert result["computable"] is False
        assert result["reason"] == "no book record within 2s of t+1s"


class TestMain:
    def test_empty_trades_zero_division(self):
        with pytest.raises(ZeroDivisionError):
            _run_main({"KXBTC15M": []}, [])

    def test_all_trades_without_book_series_zero_division(self):
        trades = [{"ticker": "KXBTC15M", "side": "yes", "mid_fill": 50, "price": 55, "ts": 10000}]
        with pytest.raises(ZeroDivisionError):
            _run_main({}, trades)

    def test_out_of_tolerance_prints_unmeasured(self):
        books = {"KXBTC15M": [{"ts": 0, "yes_bid": 40, "yes_ask": 80}]}
        trades = [{"ticker": "KXBTC15M", "side": "yes", "mid_fill": 50, "price": 45, "ts": 1000000}]
        out = _run_main(books, trades)
        assert "UNMEASURED" in out
        assert "no_book_for_series" not in out

    def test_bucket_table_includes_price_bucket(self):
        books = {"KXBTC15M": [{"ts": 10000, "yes_bid": 40, "yes_ask": 80}]}
        trades = [{"ticker": "KXBTC15M", "side": "yes", "mid_fill": 50, "price": 45, "ts": 10000}]
        out = _run_main(books, trades)
        assert "<50: n=" in out
        assert "Mean adverse: 10.00 cents" in out

    def test_computable_without_price_is_excluded_from_buckets(self):
        books = {"KXBTC15M": [{"ts": 10000, "yes_bid": 40, "yes_ask": 80}]}
        trades = [{"ticker": "KXBTC15M", "side": "yes", "mid_fill": 50, "ts": 10000}]
        out = _run_main(books, trades)
        assert "computable=1/1" in out
        assert "mean_adv" not in out
