#!/usr/bin/env python3
"""Gap113-09 deep edge audit of tools/depth_fill_curve.py.

Existing suites (test_gap53_11, test_gap106_03, test_gap112_21) cover:
loaders Kalshi/Poly missing fields and invalid-JSON skipping (including the
valid non-dict JSON number 123 in load_book), _iter_rows jsonl/zstd/corrupt
zstd/subprocess errors, _trades_between bounds/None price/empty list,
decay_curve empty/price changes/prints/crosses/ratios 0/1/2/-0.1/NaN-in
snapshots/small numbers/negative and zero sizes/duplicate and reverse
timestamps per key/large numbers/many intervals/CLI args 0/1/2/-0.1/--out
with mocks/main return 0/Poly ladder fallback/string ladder price/
constants.

This pass adds ONLY gaps those leave open (new edges, not restatements):

  A1-A5 valid JSON non-object lines in load_trades (null/str/list/bool)
     raise AttributeError; gap106 covers only the number 123 in load_book.
  B1-B5 Path/bytes path objects to load_book/load_trades/_iter_rows raise
     AttributeError/TypeError because they call path.endswith; a str
     subclass works.
  C1-C8 Poly ladder wrong container types (str/list/int -> AttributeError,
     yes_bids int -> TypeError), yes_bids null/empty -> skip, first match
     wins and breaks (later entries ignored), a first-match null size
     aborts, and bestBidSize 0 is kept when the ladder has no best price.
  D1-D8 _trades_between non-finite ts/price are excluded (nan/inf/-inf ->
     0) while a non-finite size propagates (nan/-inf).
  E1-E3 decay_curve non-finite cross_print_ratio nan/inf/-inf are not
     clamped the way the docstring implies: nan crosses, -inf crosses, inf
     caps at the unexplained decrease.
  F1 Overall decay_rate is NOT clamped to cross_print_ratio_bound (0.9
     overall vs 0.5 bound with ratio 0.5) while per-key/point decay_rate
     is clamped.
  G1-G3 4-decimal rounding: 1e-5/5e-5 decrease rounds to 0.0 everywhere,
     9e-5 keeps 0.0001, and in a two-interval run a point decrease 0.0
     disagrees with its cumulative_volume/decrease_total 0.0001.
  H1-H2 a size-increase interval is skipped and its trades are dropped
     from prints/consumed entirely; trades in the following decrease
     interval are counted normally.
  I1-I3 curve order follows snaps insertion order (not global ts), and
     curve points alias per_key points (mutating one changes the other);
     inputs are not mutated.
  J1-J5 CLI non-standard JSON: =nan / =-inf exit 0 and write NaN/-Infinity
     rejected by strict parsers; separate -inf exits 2 (argparse) while
     separate nan exits 0; --out prints "Wrote ..." instead of JSON.
  K1-K5 loader numeric coercion: numeric strings -> float, bools ->
     1.0/0.0, dict/list numeric fields -> TypeError float() ... 'dict'/
     'list' (gap106's TypeError test is a non-dict JSON line, not a
     numeric field).
  L1-L2 duplicate snapshot timestamps: a trade exactly at the duplicated
     ts is counted in neither interval (lo is exclusive on both sides),
     while a trade at the final interval's hi is counted.

Pure/mocked fixtures, DRY only, no live network/keys/services, ASCII only.
"""
import copy
import json
import math
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))

import depth_fill_curve as dfc


TOOL = Path(__file__).resolve().parents[1] / "tools" / "depth_fill_curve.py"


def _write_raw(tmp_path, name, lines):
    path = tmp_path / name
    path.write_text("".join(line + "\n" for line in lines))
    return str(path)


def _write_objs(tmp_path, name, objs):
    path = tmp_path / name
    path.write_text("".join(json.dumps(obj) + "\n" for obj in objs))
    return str(path)


def _cli(args):
    return subprocess.run(
        [sys.executable, str(TOOL)] + args, capture_output=True, text=True
    )


# =====================================================================
# A. Valid JSON non-object lines (gap106 covers only the number 123 in
#    load_book; load_trades and the other non-object types are new).
# =====================================================================

class TestNonObjectJSONLines:
    @pytest.mark.parametrize("line", ["null", '"str"', "[1,2]", "true"])
    def test_load_trades_non_object_line_raises(self, tmp_path, line):
        path = _write_raw(
            tmp_path,
            "trades.jsonl",
            ['{"ticker":"T","ts":1000,"price":0.5,"size":10}', line],
        )
        with pytest.raises(AttributeError) as exc:
            dfc.load_trades(path, dfc.KALSHI)
        assert "get" in str(exc.value)

    @pytest.mark.parametrize("line", ["null", '"str"', "[1,2]", "true"])
    def test_load_book_non_object_line_raises(self, tmp_path, line):
        path = _write_raw(
            tmp_path,
            "book.jsonl",
            ['{"ticker":"T","ts":1000,"yes_bid":0.5,"yes_bid_size":100}', line],
        )
        with pytest.raises(AttributeError) as exc:
            dfc.load_book(path, dfc.KALSHI)
        assert "get" in str(exc.value)


# =====================================================================
# B. Path/bytes inputs: the loaders call path.endswith, so only str works.
# =====================================================================

class TestPathLikeInputs:
    def test_load_book_path_object_raises(self, tmp_path):
        path = tmp_path / "book.jsonl"
        path.write_text('{"ticker":"T","ts":1000,"yes_bid":0.5,"yes_bid_size":100}\n')
        with pytest.raises(AttributeError, match="endswith"):
            dfc.load_book(path, dfc.KALSHI)

    def test_load_trades_path_object_raises(self, tmp_path):
        path = tmp_path / "trades.jsonl"
        path.write_text('{"ticker":"T","ts":1000,"price":0.5,"size":10}\n')
        with pytest.raises(AttributeError, match="endswith"):
            dfc.load_trades(path, dfc.KALSHI)

    def test_iter_rows_path_object_raises(self, tmp_path):
        path = tmp_path / "book.jsonl"
        path.write_text('{"ticker":"T","ts":1000,"yes_bid":0.5,"yes_bid_size":100}\n')
        with pytest.raises(AttributeError, match="endswith"):
            list(dfc._iter_rows(path))

    def test_load_book_bytes_path_raises(self, tmp_path):
        path = tmp_path / "book.jsonl"
        path.write_text('{"ticker":"T","ts":1000,"yes_bid":0.5,"yes_bid_size":100}\n')
        with pytest.raises(TypeError, match="endswith first arg must be bytes"):
            dfc.load_book(str(path).encode(), dfc.KALSHI)

    def test_str_subclass_path_works(self, tmp_path):
        path = tmp_path / "book.jsonl"
        path.write_text('{"ticker":"T","ts":1000,"yes_bid":0.5,"yes_bid_size":100}\n')

        class _Str(str):
            pass

        assert dfc.load_book(_Str(str(path)), dfc.KALSHI) == {
            "T": [(1000.0, 0.5, 100.0)]
        }


# =====================================================================
# C. Poly ladder container/entry edges (gap112 covers missing fields and a
#    string ladder price, not wrong ladder types or first-match semantics).
# =====================================================================

def _poly_book(tmp_path, obj):
    return _write_objs(tmp_path, "book.jsonl", [obj])


class TestPolyLadderShapeEdges:
    @pytest.mark.parametrize("ladder", ["x", ["x"], 5])
    def test_ladder_wrong_container_raises(self, tmp_path, ladder):
        path = _poly_book(
            tmp_path,
            {"slug": "S", "recv_ts": 1, "bestBid": 0.5, "ladder": ladder},
        )
        with pytest.raises(AttributeError, match="get"):
            dfc.load_book(path, dfc.POLY)

    def test_ladder_yes_bids_non_iterable_raises(self, tmp_path):
        path = _poly_book(
            tmp_path,
            {"slug": "S", "recv_ts": 1, "bestBid": 0.5, "ladder": {"yes_bids": 5}},
        )
        with pytest.raises(TypeError, match="not iterable"):
            dfc.load_book(path, dfc.POLY)

    @pytest.mark.parametrize("ladder", [{"yes_bids": None}, {"yes_bids": []}])
    def test_ladder_yes_bids_null_or_empty_skips(self, tmp_path, ladder):
        path = _poly_book(
            tmp_path,
            {"slug": "S", "recv_ts": 1, "bestBid": 0.5, "ladder": ladder},
        )
        assert dfc.load_book(path, dfc.POLY) == {}

    def test_ladder_first_match_wins_and_breaks(self, tmp_path):
        path = _poly_book(
            tmp_path,
            {
                "slug": "S",
                "recv_ts": 1,
                "bestBid": 0.5,
                "ladder": {"yes_bids": [[0.5, 0], [0.6, 10]]},
            },
        )
        assert dfc.load_book(path, dfc.POLY) == {"S": [(1.0, 0.5, 0.0)]}

    def test_ladder_first_match_null_size_aborts(self, tmp_path):
        path = _poly_book(
            tmp_path,
            {
                "slug": "S",
                "recv_ts": 1,
                "bestBid": 0.5,
                "ladder": {"yes_bids": [[0.5, None], [0.6, 10]]},
            },
        )
        assert dfc.load_book(path, dfc.POLY) == {}

    def test_ladder_null_non_best_entry_ignored(self, tmp_path):
        path = _poly_book(
            tmp_path,
            {
                "slug": "S",
                "recv_ts": 1,
                "bestBid": 0.5,
                "ladder": {"yes_bids": [[0.5, 0], [0.6, None]]},
            },
        )
        assert dfc.load_book(path, dfc.POLY) == {"S": [(1.0, 0.5, 0.0)]}

    def test_best_bid_size_zero_kept_when_ladder_missing_best_price(self, tmp_path):
        path = _poly_book(
            tmp_path,
            {
                "slug": "S",
                "recv_ts": 1,
                "bestBid": 0.5,
                "bestBidSize": 0,
                "ladder": {"yes_bids": [[0.6, 10]]},
            },
        )
        assert dfc.load_book(path, dfc.POLY) == {"S": [(1.0, 0.5, 0.0)]}


# =====================================================================
# D. _trades_between non-finite ts/price are excluded; sizes propagate.
# =====================================================================

class TestTradesBetweenNonFinite:
    @pytest.mark.parametrize(
        "ts", [float("nan"), float("inf"), float("-inf")]
    )
    def test_non_finite_ts_excluded(self, ts):
        trades = [(ts, 0.5, 30.0)]
        assert dfc._trades_between(trades, 1000.0, 1010.0, 0.5) == 0

    def test_non_finite_ts_excluded_but_valid_counted(self):
        trades = [
            (float("nan"), 0.5, 30.0),
            (float("inf"), 0.5, 40.0),
            (float("-inf"), 0.5, 50.0),
            (1000.5, 0.5, 10.0),
        ]
        assert dfc._trades_between(trades, 1000.0, 1010.0, 0.5) == 10.0

    @pytest.mark.parametrize(
        "price", [float("nan"), float("inf"), float("-inf")]
    )
    def test_non_finite_price_excluded(self, price):
        assert dfc._trades_between([(1000.5, price, 30.0)], 1000.0, 1010.0, 0.5) == 0
        assert dfc._trades_between(
            [(1000.5, price, 30.0), (1000.5, 0.5, 10.0)],
            1000.0,
            1010.0,
            0.5,
        ) == 10.0

    def test_nan_size_propagates(self):
        assert math.isnan(
            dfc._trades_between([(1000.5, 0.5, float("nan"))], 1000.0, 1010.0, 0.5)
        )

    def test_negative_inf_size_propagates(self):
        assert dfc._trades_between(
            [(1000.5, 0.5, float("-inf"))], 1000.0, 1010.0, 0.5
        ) == float("-inf")

    def test_mixed_inf_sizes_sum_to_nan(self):
        assert math.isnan(
            dfc._trades_between(
                [(1000.5, 0.5, float("inf")), (1000.6, 0.5, float("-inf"))],
                1000.0,
                1010.0,
                0.5,
            )
        )


# =====================================================================
# E. Non-finite cross_print_ratio: no max/min clamp in the math.
# =====================================================================

class TestNonFiniteRatio:
    SNAPS = {"T": [(1000.0, 0.5, 100.0), (1010.0, 0.5, 50.0)]}
    TRADES = {"T": [(1005.0, 0.5, 30.0)]}

    def test_nan_ratio_not_clamped(self):
        result = dfc.decay_curve(
            self.SNAPS, self.TRADES, cross_print_ratio=float("nan")
        )
        assert math.isnan(result["cross_print_ratio_bound"])
        assert math.isnan(result["crosses_total"])
        assert math.isnan(result["consumed_total"])
        assert math.isnan(result["decay_rate"])
        point = result["curve"][0]
        assert math.isnan(point["crosses"])
        assert math.isnan(point["consumed"])
        assert math.isnan(point["decay_rate"])

    def test_inf_ratio_caps_at_unexplained(self):
        result = dfc.decay_curve(
            self.SNAPS, self.TRADES, cross_print_ratio=float("inf")
        )
        assert result["crosses_total"] == 20.0
        assert result["consumed_total"] == 50.0
        assert result["decay_rate"] == 1.0
        point = result["curve"][0]
        assert point["crosses"] == 20.0
        assert point["consumed"] == 50.0
        assert point["decay_rate"] == 1.0

    def test_neg_inf_ratio_not_clamped(self):
        result = dfc.decay_curve(
            self.SNAPS, self.TRADES, cross_print_ratio=float("-inf")
        )
        assert result["crosses_total"] == float("-inf")
        assert result["consumed_total"] == float("-inf")
        assert result["decay_rate"] == float("-inf")
        point = result["curve"][0]
        assert point["crosses"] == float("-inf")
        assert point["consumed"] == float("-inf")
        assert point["decay_rate"] == float("-inf")


# =====================================================================
# F. Overall decay_rate is not clamped to the bound (gap53/106 check the
#    per-key/point rate, not the overall field).
# =====================================================================

class TestOverallDecayRateNotClamped:
    def test_overall_exceeds_bound_default(self):
        result = dfc.decay_curve(
            {"T": [(1000.0, 0.5, 100.0), (1010.0, 0.5, 50.0)]},
            {"T": [(1005.0, 0.5, 30.0)]},
        )
        assert result["cross_print_ratio_bound"] == 0.301
        assert result["decay_rate"] == pytest.approx(0.7806)
        assert result["decay_rate"] > result["cross_print_ratio_bound"]
        assert result["per_key"]["T"]["decay_rate"] == 0.301
        assert result["curve"][0]["decay_rate"] == 0.301
        expected = (
            result["prints_total"] + result["crosses_total"]
        ) / result["decrease_total"]
        assert result["decay_rate"] == pytest.approx(expected)

    def test_overall_exceeds_custom_bound(self):
        result = dfc.decay_curve(
            {"T": [(1000.0, 0.5, 100.0), (1010.0, 0.5, 50.0)]},
            {"T": [(1005.0, 0.5, 30.0)]},
            cross_print_ratio=0.5,
        )
        assert result["cross_print_ratio_bound"] == 0.5
        assert result["decay_rate"] == pytest.approx(0.9)
        assert result["decay_rate"] > 0.5
        assert result["per_key"]["T"]["decay_rate"] == 0.5
        assert result["curve"][0]["decay_rate"] == 0.5


# =====================================================================
# G. 4-decimal rounding: point decrease vs cumulative/total can disagree.
# =====================================================================

class TestFourDecimalRounding:
    def test_decrease_below_1e_4_rounds_to_zero(self):
        result = dfc.decay_curve(
            {"T": [(1000.0, 0.5, 1.0), (1001.0, 0.5, 1.0 - 0.00001)]}, {}
        )
        point = result["curve"][0]
        assert point["decrease"] == 0.0
        assert point["cumulative_volume"] == 0.0
        assert result["decrease_total"] == 0.0
        assert result["per_key"]["T"]["decrease_total"] == 0.0

    def test_decrease_nine_1e_5_keeps_0_0001(self):
        result = dfc.decay_curve(
            {"T": [(1000.0, 0.5, 1.0), (1001.0, 0.5, 1.0 - 0.00009)]}, {}
        )
        point = result["curve"][0]
        assert point["decrease"] == 0.0001
        assert point["cumulative_volume"] == 0.0001
        assert result["decrease_total"] == 0.0001

    def test_point_decrease_zero_vs_cumulative(self):
        result = dfc.decay_curve(
            {
                "T": [
                    (1000.0, 0.5, 1.0),
                    (1001.0, 0.5, 1.0 - 0.00005),
                    (1002.0, 0.5, 1.0 - 0.0001),
                ]
            },
            {},
        )
        points = result["curve"]
        assert [(p["decrease"], p["cumulative_volume"]) for p in points] == [
            (0.0, 0.0),
            (0.0, 0.0001),
        ]
        assert result["decrease_total"] == 0.0001
        assert sum(p["decrease"] for p in points) == 0.0
        assert sum(p["cumulative_volume"] for p in points) == pytest.approx(
            0.0001
        )


# =====================================================================
# H. A size-increase interval is skipped and its trades drop out entirely.
# =====================================================================

class TestSizeIncreaseDropsTrades:
    SNAPS = {
        "T": [
            (1000.0, 0.5, 100.0),
            (1001.0, 0.5, 120.0),
            (1002.0, 0.5, 100.0),
        ]
    }

    def test_trade_in_skipped_increase_is_dropped(self):
        result = dfc.decay_curve(self.SNAPS, {"T": [(1000.5, 0.5, 5.0)]})
        assert result["intervals"] == 1
        assert result["decrease_total"] == 20.0
        assert result["prints_total"] == 0.0
        assert result["consumed_total"] == 0.0
        assert result["decay_rate"] == 0.0
        point = result["curve"][0]
        assert (point["ts"], point["decrease"], point["prints"]) == (
            1001.0,
            20.0,
            0.0,
        )

    def test_trade_in_decrease_interval_counted(self):
        result = dfc.decay_curve(self.SNAPS, {"T": [(1001.5, 0.5, 7.0)]})
        assert result["prints_total"] == 7.0
        assert result["consumed_total"] == pytest.approx(9.107)
        point = result["curve"][0]
        assert point["prints"] == 7.0
        assert point["crosses"] == pytest.approx(2.107)
        assert point["decay_rate"] == 0.301


# =====================================================================
# I. Curve order is per-key (not global ts) and points alias per_key.
# =====================================================================

class TestCrossKeyOrderAndAliasing:
    def test_curve_order_follows_snaps_insertion_order(self):
        snaps = {
            "B": [(1003.0, 0.5, 100.0), (1001.0, 0.5, 80.0)],
            "A": [(1002.0, 0.5, 100.0), (1000.0, 0.5, 70.0)],
        }
        result = dfc.decay_curve(snaps, {})
        assert list(result["per_key"]) == ["B", "A"]
        assert [p["ts"] for p in result["curve"]] == [1003.0, 1002.0]
        assert result["per_key"]["B"]["points"][0]["ts"] == 1003.0
        assert result["per_key"]["A"]["points"][0]["ts"] == 1002.0
        assert [p["ts"] for p in result["curve"]] != sorted(
            p["ts"] for p in result["curve"]
        )

    def test_curve_points_alias_per_key_points(self):
        snaps = {"T": [(1000.0, 0.5, 100.0), (1010.0, 0.5, 50.0)]}
        trades = {"T": [(1005.0, 0.5, 30.0)]}
        snaps_before = copy.deepcopy(snaps)
        trades_before = copy.deepcopy(trades)
        result = dfc.decay_curve(snaps, trades)
        assert result["curve"] is not result["per_key"]["T"]["points"]
        assert result["curve"][0] is result["per_key"]["T"]["points"][0]
        result["curve"][0]["decrease"] = 999.0
        assert result["per_key"]["T"]["points"][0]["decrease"] == 999.0
        assert snaps == snaps_before
        assert trades == trades_before


# =====================================================================
# J. CLI: non-standard JSON, argparse negative token, --out message.
# =====================================================================

class TestCliNonStandardJsonAndArgparse:
    def _fixture(self, tmp_path):
        book = tmp_path / "book.jsonl"
        book.write_text(
            '{"ticker":"T","ts":1000,"yes_bid":0.5,"yes_bid_size":100}\n'
            '{"ticker":"T","ts":1010,"yes_bid":0.5,"yes_bid_size":50}\n'
        )
        trades = tmp_path / "trades.jsonl"
        trades.write_text('{"ticker":"T","ts":1005,"price":0.5,"size":30}\n')
        return str(book), str(trades)

    @staticmethod
    def _reject_constant(value):
        raise ValueError("non-standard " + value)

    def test_cli_nan_equals_writes_nonstandard_json(self, tmp_path):
        book, trades = self._fixture(tmp_path)
        result = _cli(
            ["--book", book, "--trades", trades, "--cross-print-ratio=nan"]
        )
        assert result.returncode == 0
        assert "NaN" in result.stdout
        assert json.loads(result.stdout)  # Python accepts NaN by default
        with pytest.raises(ValueError):
            json.loads(result.stdout, parse_constant=self._reject_constant)

    def test_cli_neg_inf_equals_writes_nonstandard_json(self, tmp_path):
        book, trades = self._fixture(tmp_path)
        result = _cli(
            ["--book", book, "--trades", trades, "--cross-print-ratio=-inf"]
        )
        assert result.returncode == 0
        assert "-Infinity" in result.stdout
        with pytest.raises(ValueError):
            json.loads(result.stdout, parse_constant=self._reject_constant)

    def test_cli_separate_negative_inf_exits_two(self, tmp_path):
        book, trades = self._fixture(tmp_path)
        result = _cli(
            ["--book", book, "--trades", trades, "--cross-print-ratio", "-inf"]
        )
        assert result.returncode == 2
        assert "expected one argument" in result.stderr

    def test_cli_separate_nan_accepted(self, tmp_path):
        book, trades = self._fixture(tmp_path)
        result = _cli(
            ["--book", book, "--trades", trades, "--cross-print-ratio", "nan"]
        )
        assert result.returncode == 0
        assert "NaN" in result.stdout

    def test_cli_out_prints_message_not_json(self, tmp_path):
        book, trades = self._fixture(tmp_path)
        out = tmp_path / "out.json"
        result = _cli(
            ["--book", book, "--trades", trades, "--out", str(out)]
        )
        assert result.returncode == 0
        assert result.stdout.startswith("Wrote ")
        assert not result.stdout.lstrip().startswith("{")
        assert out.read_text().startswith("{")
        assert json.loads(out.read_text())["keys"] == 1
        assert result.stdout.strip() != out.read_text()


# =====================================================================
# K. Loader numeric coercion: strings/bools coerce, dict/list raise
#    TypeError from float() (gap106's TypeError test is a non-dict JSON
#    line, not a numeric field).
# =====================================================================

class TestLoaderNumericCoercion:
    def test_string_numerics_coerced(self, tmp_path):
        book = _write_raw(
            tmp_path,
            "book.jsonl",
            ['{"ticker":"T","ts":"1000","yes_bid":"0.5","yes_bid_size":"100"}'],
        )
        assert dfc.load_book(book, dfc.KALSHI) == {"T": [(1000.0, 0.5, 100.0)]}
        trades = _write_raw(
            tmp_path,
            "trades.jsonl",
            ['{"ticker":"T","ts":"1000","price":"0.5","size":"30"}'],
        )
        assert dfc.load_trades(trades, dfc.KALSHI) == {
            "T": [(1000.0, 0.5, 30.0)]
        }

    def test_bool_numerics_coerced(self, tmp_path):
        book = _write_raw(
            tmp_path,
            "book.jsonl",
            ['{"ticker":"T","ts":true,"yes_bid":false,"yes_bid_size":0}'],
        )
        assert dfc.load_book(book, dfc.KALSHI) == {"T": [(1.0, 0.0, 0.0)]}
        trades = _write_raw(
            tmp_path,
            "trades.jsonl",
            ['{"ticker":"T","ts":true,"price":false,"size":0}'],
        )
        assert dfc.load_trades(trades, dfc.KALSHI) == {"T": [(1.0, 0.0, 0.0)]}

    @pytest.mark.parametrize(
        "line",
        [
            '{"ticker":"T","ts":{"a":1},"yes_bid":0.5,"yes_bid_size":100}',
            '{"ticker":"T","ts":1000,"yes_bid":[0.5],"yes_bid_size":100}',
            '{"ticker":"T","ts":1000,"yes_bid":0.5,"yes_bid_size":{"a":1}}',
        ],
    )
    def test_book_dict_list_numeric_field_type_error(self, tmp_path, line):
        path = _write_raw(tmp_path, "book.jsonl", [line])
        with pytest.raises(TypeError, match="float\\(\\) argument"):
            dfc.load_book(path, dfc.KALSHI)

    @pytest.mark.parametrize(
        "line",
        [
            '{"ticker":"T","ts":{"a":1},"price":0.5,"size":30}',
            '{"ticker":"T","ts":1000,"price":[0.5],"size":30}',
            '{"ticker":"T","ts":1000,"price":0.5,"size":{"a":1}}',
        ],
    )
    def test_trades_dict_list_numeric_field_type_error(self, tmp_path, line):
        path = _write_raw(tmp_path, "trades.jsonl", [line])
        with pytest.raises(TypeError, match="float\\(\\) argument"):
            dfc.load_trades(path, dfc.KALSHI)


# =====================================================================
# L. Duplicate snapshot timestamps: the low bound is exclusive on both
#    sides of the duplicate, so a trade exactly there is in no interval.
# =====================================================================

class TestDuplicateTimestampBoundary:
    def test_trade_at_duplicated_ts_in_neither_interval(self):
        snaps = {
            "T": [
                (1000.0, 0.5, 100.0),
                (1000.0, 0.5, 90.0),
                (1001.0, 0.5, 80.0),
            ]
        }
        result = dfc.decay_curve(snaps, {"T": [(1000.0, 0.5, 10.0)]})
        assert result["intervals"] == 2
        assert result["decrease_total"] == 20.0
        assert result["prints_total"] == 0.0
        assert result["consumed_total"] == 0.0
        assert result["decay_rate"] == 0.0

    def test_trade_at_final_hi_is_counted(self):
        snaps = {
            "T": [
                (1000.0, 0.5, 100.0),
                (1000.0, 0.5, 90.0),
                (1001.0, 0.5, 80.0),
            ]
        }
        result = dfc.decay_curve(snaps, {"T": [(1001.0, 0.5, 5.0)]})
        assert result["intervals"] == 2
        assert result["decrease_total"] == 20.0
        assert result["prints_total"] == 5.0
        assert result["consumed_total"] == pytest.approx(6.505)
        # Overall is consumed/decrease and is NOT clamped (see the F
        # finding); per-key/point decay_rate is clamped to the bound.
        assert result["decay_rate"] == pytest.approx(6.505 / 20.0)
        assert result["per_key"]["T"]["decay_rate"] == 0.301
        assert result["curve"][-1]["decay_rate"] == 0.301
