"""GAP60-04: scripts/hf_gate_sweep.py - gate sweep config evaluation.

Contract (from the module source):
- FEE_RATE = 0.07; BANDS / WINDOWS / MARGINS exact constant lists.
- eval_cfg(j, b0, b1, w0, w1, margin, mode):
  filter inclusive band (ask_c in [b0,b1]) and window (minute in [w0,w1]) and
  (fv_c - ask_c) >= margin*100; sort ticker,minute then keep the FIRST row per
  ticker (earliest qualifying minute). None when nothing qualifies.
  taker: net = (100 if win else 0) - ask_c - ceil(0.07*ask_c*(100-ask_c)/100);
        n = rows, fill_rate = 1.0, ev_c mean net, win_rate mean win, total_c sum.
  maker: px = max(ask_c - 1, 1.0); keep rows with n1_ask not null and
        n1_ask <= px (rest at ask-1, no fee, honest 1-min fill); net = payout - px.
        Zero qualifying rows but no fills -> zeros dict (not None).
        fill_rate = n / qualifying rows.
- load(): joins fair_value_log to quote_history; win = first quote_history
  result per ticker; ask_c/fv_c scaled x100; minute = (15 - minutes_remaining)
  rounded int; attaches next-minute ask (n1_ask) per ticker. ROOT is a module
  global (patched in tests).
Fixtures: tmp parquet files for load(), in-memory polars frames for eval_cfg.
Pure, no network/keys. DRY only.
"""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import polars as pl
import pytest

sys.path.insert(0, "/opt/HydrogenBot")

_SPEC = importlib.util.spec_from_file_location(
    "hfs", Path("/opt/HydrogenBot/scripts/hf_gate_sweep.py"),
)
hfs = importlib.util.module_from_spec(_SPEC)
sys.modules["hfs"] = hfs
_SPEC.loader.exec_module(hfs)


def _j(rows):
    return pl.DataFrame(rows)


# ---------------------------------------------------------------------------
# constants
# ---------------------------------------------------------------------------

class TestConstants:
    def test_fee_rate(self):
        assert hfs.FEE_RATE == 0.07

    def test_bands_exact(self):
        assert hfs.BANDS == [(98, 99), (97, 99), (95, 99), (93, 99),
                            (90, 99), (85, 99), (75, 99)]

    def test_windows_exact(self):
        assert hfs.WINDOWS == [(1, 10), (3, 9), (4, 12), (6, 11), (0, 5)]

    def test_margins_exact(self):
        assert hfs.MARGINS == [0.0, 0.005, 0.01, 0.02, 0.03, 0.05, 0.08]


# ---------------------------------------------------------------------------
# eval_cfg: taker
# ---------------------------------------------------------------------------

class TestEvalTaker:
    def test_eligible_win_one_ticker(self):
        j = _j([{"ticker": "A", "minute": 5, "ask_c": 98.0, "fv_c": 99.0,
                 "win": True, "n1_ask": None}])
        m = hfs.eval_cfg(j, 98, 99, 1, 10, 0.0, "taker")
        assert m["n"] == 1
        assert m["fill_rate"] == 1.0
        # fee = ceil(0.07*98*2/100) = ceil(0.1372) = 1
        assert m["ev_c"] == pytest.approx(1.0)
        assert m["win_rate"] == 1.0
        assert m["total_c"] == pytest.approx(1.0)

    def test_loser_negative_ev(self):
        j = _j([{"ticker": "A", "minute": 5, "ask_c": 98.0, "fv_c": 99.0,
                 "win": False, "n1_ask": None}])
        m = hfs.eval_cfg(j, 98, 99, 1, 10, 0.0, "taker")
        assert m["n"] == 1
        assert m["ev_c"] == pytest.approx(-99.0)  # 0 - 98 - 1
        assert m["win_rate"] == 0.0

    def test_fee_formula_at_60(self):
        j = _j([{"ticker": "A", "minute": 5, "ask_c": 60.0, "fv_c": 100.0,
                 "win": True, "n1_ask": None}])
        m = hfs.eval_cfg(j, 0, 100, 0, 100, 0.0, "taker")
        # fee = ceil(0.07*60*40/100) = ceil(1.68) = 2 (ceil, not floor: 1)
        assert m["ev_c"] == pytest.approx(38.0)  # 100 - 60 - 2

    def test_fee_at_99(self):
        j = _j([{"ticker": "A", "minute": 5, "ask_c": 99.0, "fv_c": 100.0,
                 "win": True, "n1_ask": None}])
        m = hfs.eval_cfg(j, 98, 99, 1, 10, 0.0, "taker")
        # fee = ceil(0.07*99*1/100) = ceil(0.0693) = 1 -> ev 0
        assert m["ev_c"] == pytest.approx(0.0)

    def test_margin_equal_included(self):
        # (fv-ask) == margin*100 exactly -> included (>=)
        j = _j([{"ticker": "A", "minute": 5, "ask_c": 98.0, "fv_c": 98.5,
                 "win": True, "n1_ask": None}])
        assert hfs.eval_cfg(j, 98, 99, 1, 10, 0.005, "taker")["n"] == 1

    def test_margin_just_below_excluded(self):
        j = _j([{"ticker": "A", "minute": 5, "ask_c": 98.0, "fv_c": 98.4999,
                 "win": True, "n1_ask": None}])
        assert hfs.eval_cfg(j, 98, 99, 1, 10, 0.005, "taker") is None

    def test_band_lower_bound_included(self):
        j = _j([{"ticker": "A", "minute": 5, "ask_c": 98.0, "fv_c": 99.0,
                 "win": True, "n1_ask": None}])
        assert hfs.eval_cfg(j, 98, 99, 1, 10, 0.0, "taker")["n"] == 1

    def test_band_upper_bound_included(self):
        j = _j([{"ticker": "A", "minute": 5, "ask_c": 99.0, "fv_c": 100.0,
                 "win": True, "n1_ask": None}])
        assert hfs.eval_cfg(j, 98, 99, 1, 10, 0.0, "taker")["n"] == 1

    def test_band_above_excluded(self):
        j = _j([{"ticker": "A", "minute": 5, "ask_c": 99.001, "fv_c": 100.0,
                 "win": True, "n1_ask": None}])
        assert hfs.eval_cfg(j, 98, 99, 1, 10, 0.0, "taker") is None

    def test_band_below_excluded(self):
        j = _j([{"ticker": "A", "minute": 5, "ask_c": 97.999, "fv_c": 99.0,
                 "win": True, "n1_ask": None}])
        assert hfs.eval_cfg(j, 98, 99, 1, 10, 0.0, "taker") is None

    def test_window_bounds_included(self):
        j = _j([{"ticker": "A", "minute": 1, "ask_c": 98.0, "fv_c": 99.0,
                 "win": True, "n1_ask": None},
                {"ticker": "B", "minute": 10, "ask_c": 98.0, "fv_c": 99.0,
                 "win": True, "n1_ask": None}])
        assert hfs.eval_cfg(j, 98, 99, 1, 10, 0.0, "taker")["n"] == 2

    def test_window_just_outside_excluded(self):
        j = _j([{"ticker": "A", "minute": 0, "ask_c": 98.0, "fv_c": 99.0,
                 "win": True, "n1_ask": None},
                {"ticker": "B", "minute": 11, "ask_c": 98.0, "fv_c": 99.0,
                 "win": True, "n1_ask": None}])
        assert hfs.eval_cfg(j, 98, 99, 1, 10, 0.0, "taker") is None

    def test_empty_config_none(self):
        j = _j([{"ticker": "A", "minute": 50, "ask_c": 50.0, "fv_c": 99.0,
                 "win": True, "n1_ask": None}])
        assert hfs.eval_cfg(j, 98, 99, 1, 10, 0.0, "taker") is None

    def test_first_row_per_ticker_only(self):
        # two qualifying rows for the same ticker: n counts tickers, ev is the
        # earliest qualifying minute (minute 5, ask 98 -> ev 1)
        j = _j([{"ticker": "A", "minute": 5, "ask_c": 98.0, "fv_c": 99.0,
                 "win": True, "n1_ask": None},
                {"ticker": "A", "minute": 6, "ask_c": 90.0, "fv_c": 100.0,
                 "win": False, "n1_ask": None}])
        m = hfs.eval_cfg(j, 90, 99, 1, 10, 0.0, "taker")
        assert m["n"] == 1
        assert m["ev_c"] == pytest.approx(1.0)
        assert m["win_rate"] == 1.0

    def test_win_rate_mixed(self):
        j = _j([{"ticker": "A", "minute": 5, "ask_c": 98.0, "fv_c": 99.0,
                 "win": True, "n1_ask": None},
                {"ticker": "B", "minute": 5, "ask_c": 98.0, "fv_c": 99.0,
                 "win": False, "n1_ask": None}])
        m = hfs.eval_cfg(j, 98, 99, 1, 10, 0.0, "taker")
        assert m["n"] == 2
        assert m["win_rate"] == pytest.approx(0.5)
        # winner +1, loser -99 (0 - 98 - 1)
        assert m["total_c"] == pytest.approx(-98.0)


# ---------------------------------------------------------------------------
# eval_cfg: maker
# ---------------------------------------------------------------------------

class TestEvalMaker:
    def test_fills_when_next_ask_le_price(self):
        j = _j([{"ticker": "A", "minute": 5, "ask_c": 98.0, "fv_c": 99.0,
                 "win": True, "n1_ask": 97.0}])
        m = hfs.eval_cfg(j, 98, 99, 1, 10, 0.0, "maker")
        # px = 98-1 = 97; n1_ask 97 <= 97 -> fill; net 100-97 = 3
        assert m["n"] == 1
        assert m["ev_c"] == pytest.approx(3.0)
        assert m["fill_rate"] == 1.0

    def test_no_fill_when_next_ask_above_price(self):
        j = _j([{"ticker": "A", "minute": 5, "ask_c": 98.0, "fv_c": 99.0,
                 "win": True, "n1_ask": 97.001}])
        m = hfs.eval_cfg(j, 98, 99, 1, 10, 0.0, "maker")
        assert m["n"] == 0
        assert m["fill_rate"] == 0.0
        assert m["ev_c"] == 0.0 and m["win_rate"] == 0.0 and m["total_c"] == 0.0

    def test_null_next_ask_no_fill(self):
        j = _j([{"ticker": "A", "minute": 5, "ask_c": 98.0, "fv_c": 99.0,
                 "win": True, "n1_ask": None}])
        m = hfs.eval_cfg(j, 98, 99, 1, 10, 0.0, "maker")
        assert m["n"] == 0 and m["fill_rate"] == 0.0

    def test_fill_at_exact_price(self):
        j = _j([{"ticker": "A", "minute": 5, "ask_c": 98.0, "fv_c": 99.0,
                 "win": True, "n1_ask": 97.0}])
        assert hfs.eval_cfg(j, 98, 99, 1, 10, 0.0, "maker")["n"] == 1

    def test_price_floor_at_one_dollar(self):
        # ask 1.5 -> px max(0.5, 1.0) = 1.0; n1_ask 1.0 <= 1.0 fills
        j = _j([{"ticker": "A", "minute": 5, "ask_c": 1.5, "fv_c": 2.0,
                 "win": True, "n1_ask": 1.0}])
        m = hfs.eval_cfg(j, 1, 2, 0, 100, 0.0, "maker")
        assert m["n"] == 1
        assert m["ev_c"] == pytest.approx(99.0)  # 100 - 1.0

    def test_fill_rate_partial(self):
        j = _j([{"ticker": "A", "minute": 5, "ask_c": 98.0, "fv_c": 99.0,
                 "win": True, "n1_ask": 97.0},
                {"ticker": "B", "minute": 5, "ask_c": 98.0, "fv_c": 99.0,
                 "win": True, "n1_ask": 99.0}])
        m = hfs.eval_cfg(j, 98, 99, 1, 10, 0.0, "maker")
        assert m["n"] == 1
        assert m["fill_rate"] == pytest.approx(0.5)

    def test_zero_qualifying_returns_none(self):
        j = _j([{"ticker": "A", "minute": 50, "ask_c": 50.0, "fv_c": 99.0,
                 "win": True, "n1_ask": None}])
        assert hfs.eval_cfg(j, 98, 99, 1, 10, 0.0, "maker") is None


# ---------------------------------------------------------------------------
# load(): parquet join (ROOT patched)
# ---------------------------------------------------------------------------

def _write_inputs(tmp_path, fv_rows, q_rows, monkeypatch):
    (tmp_path / "fair_value_log").mkdir(parents=True)
    (tmp_path / "quote_history").mkdir(parents=True)
    pl.DataFrame(
        fv_rows,
        schema={"ticker": pl.String, "kalshi_yes_ask": pl.Float64,
                "fair_value_prob_up": pl.Float64,
                "minutes_remaining": pl.Int64},
    ).write_parquet(tmp_path / "fair_value_log" / "fv.parquet")
    pl.DataFrame(
        q_rows,
        schema={"ticker": pl.String, "minute": pl.Int64, "yes_ask": pl.Float64,
                "yes_bid": pl.Float64, "result": pl.String},
    ).write_parquet(tmp_path / "quote_history" / "q.parquet")
    monkeypatch.setattr(hfs, "ROOT", str(tmp_path))
    return hfs.load()


class TestLoad:
    def test_join_counts_scaling_and_next_ask(self, tmp_path, monkeypatch):
        j = _write_inputs(
            tmp_path,
            fv_rows=[{"ticker": "AAAA", "kalshi_yes_ask": 0.98,
                      "fair_value_prob_up": 0.99, "minutes_remaining": 14},
                     {"ticker": "BBBB", "kalshi_yes_ask": 0.95,
                      "fair_value_prob_up": 0.96, "minutes_remaining": 14}],
            q_rows=[{"ticker": "AAAA", "minute": 1, "yes_ask": 0.98,
                     "yes_bid": 0.97, "result": "yes"},
                    {"ticker": "AAAA", "minute": 2, "yes_ask": 0.985,
                     "yes_bid": 0.975, "result": "yes"},
                    {"ticker": "BBBB", "minute": 1, "yes_ask": 0.95,
                     "yes_bid": 0.94, "result": "no"}],
            monkeypatch=monkeypatch,
        )
        # two fair_value rows, each joined to its quote_history minute
        assert j.height == 2
        a = j.filter((pl.col("ticker") == "AAAA") & (pl.col("minute") == 1))
        assert a.height == 1
        assert float(a["ask_c"][0]) == pytest.approx(98.0)  # 0.98 * 100
        assert float(a["fv_c"][0]) == pytest.approx(99.0)
        assert float(a["n1_ask"][0]) == pytest.approx(98.5)  # minute-2 ask
        assert bool(a["win"][0]) is True
        b = j.filter((pl.col("ticker") == "BBBB") & (pl.col("minute") == 1))
        assert float(b["ask_c"][0]) == pytest.approx(95.0)
        assert bool(b["win"][0]) is False
        assert b["n1_ask"][0] is None  # only one quote row for BBBB

    def test_win_uses_first_quote_row_per_ticker(self, tmp_path, monkeypatch):
        # quirk: res takes the FIRST quote_history row per ticker, so a later
        # "yes" does not flip the win when the first row was "no"
        j = _write_inputs(
            tmp_path,
            fv_rows=[{"ticker": "AAAA", "kalshi_yes_ask": 0.98,
                      "fair_value_prob_up": 0.99, "minutes_remaining": 14}],
            q_rows=[{"ticker": "AAAA", "minute": 1, "yes_ask": 0.98,
                     "yes_bid": 0.97, "result": "no"},
                    {"ticker": "AAAA", "minute": 2, "yes_ask": 0.98,
                     "yes_bid": 0.97, "result": "yes"}],
            monkeypatch=monkeypatch,
        )
        assert j.height == 1
        assert bool(j["win"][0]) is False

    def test_minute_from_minutes_remaining(self, tmp_path, monkeypatch):
        j = _write_inputs(
            tmp_path,
            fv_rows=[{"ticker": "AAAA", "kalshi_yes_ask": 0.98,
                      "fair_value_prob_up": 0.99, "minutes_remaining": 12}],
            q_rows=[{"ticker": "AAAA", "minute": 3, "yes_ask": 0.98,
                     "yes_bid": 0.97, "result": "yes"}],
            monkeypatch=monkeypatch,
        )
        # 15 - 12 = 3
        assert j["minute"].to_list() == [3]

    def test_missing_dirs_raises_not_empty_frame(self, tmp_path, monkeypatch):
        # GAP pinned: with no parquet files load() raises (polars on an empty
        # glob) instead of returning an empty joined frame. Not fixed here.
        monkeypatch.setattr(hfs, "ROOT", str(tmp_path))
        with pytest.raises(Exception):
            hfs.load()