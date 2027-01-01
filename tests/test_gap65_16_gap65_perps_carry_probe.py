#!/usr/bin/env python3
"""GAP65-16: Unit tests for tools/perps_carry_probe.py.

DRY-only, pure/mocked fixtures - no live network, keys, services, or
production source edits. Tests focus on recorder_notional (named target) plus
period_price, carry_windows, _period_carry, summarize, rows_from_docs,
load_recorder_rows, recorder_docs, load_tape, run, and module constants.
"""

import json
import statistics
import sys
import tempfile
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

sys.path.insert(0, "/opt/HydrogenBot/tools")

import perps_carry_probe as p  # noqa: E402


# =====================================================================
# Constants
# =====================================================================

class TestConstants:
    def test_maker_bps(self):
        assert p.MAKER_BPS == 5.0

    def test_taker_bps(self):
        assert p.TAKER_BPS == 12.0

    def test_notional(self):
        assert p.NOTIONAL == 65630.0

    def test_promotion_line(self):
        assert p.PROMOTION_LINE == 0.05

    def test_interest_apy(self):
        assert p.INTEREST_APY == 0.07

    def test_leverage(self):
        assert p.LEVERAGE == 3.0

    def test_days_per_year(self):
        assert p.DAYS_PER_YEAR == 365.0


# =====================================================================
# period_price
# =====================================================================

class TestPeriodPrice:
    def test_spot_wins(self):
        row = {"spot": 100000.0, "perp": 200000.0}
        assert p.period_price(row) == 100000.0

    def test_perp_fallback(self):
        row = {"spot": None, "perp": 150000.0}
        assert p.period_price(row) == 150000.0

    def test_both_none(self):
        row = {"spot": None, "perp": None}
        assert p.period_price(row) is None

    def test_spot_zero_falls_back(self):
        # spot=0 is falsy, so perp is used
        row = {"spot": 0.0, "perp": 150000.0}
        assert p.period_price(row) == 150000.0

    def test_perp_zero(self):
        row = {"spot": None, "perp": 0.0}
        assert p.period_price(row) == 0.0


# =====================================================================
# recorder_notional (named target)
# =====================================================================

class TestRecorderNotional:
    def test_median_of_prices(self):
        rows = [
            {"spot": 100.0, "perp": None},
            {"spot": 200.0, "perp": None},
            {"spot": 300.0, "perp": None},
        ]
        assert p.recorder_notional(rows) == 200.0

    def test_even_count_median(self):
        rows = [
            {"spot": 100.0, "perp": None},
            {"spot": 200.0, "perp": None},
            {"spot": 300.0, "perp": None},
            {"spot": 400.0, "perp": None},
        ]
        assert p.recorder_notional(rows) == statistics.median([100, 200, 300, 400])

    def test_perp_used_when_spot_none(self):
        rows = [
            {"spot": None, "perp": 50000.0},
            {"spot": None, "perp": 60000.0},
            {"spot": None, "perp": 70000.0},
        ]
        assert p.recorder_notional(rows) == 60000.0

    def test_mixed_spot_and_perp(self):
        rows = [
            {"spot": 100.0, "perp": None},
            {"spot": None, "perp": 300.0},
            {"spot": 200.0, "perp": None},
        ]
        # period_price: spot wins, else perp -> [100, 300, 200] -> median 200
        assert p.recorder_notional(rows) == 200.0

    def test_all_none_returns_none(self):
        rows = [
            {"spot": None, "perp": None},
            {"spot": None, "perp": None},
        ]
        assert p.recorder_notional(rows) is None

    def test_empty_returns_none(self):
        assert p.recorder_notional([]) is None

    def test_single_price(self):
        rows = [{"spot": 42424.24, "perp": None}]
        assert p.recorder_notional(rows) == 42424.24


# =====================================================================
# carry_windows
# =====================================================================

class TestCarryWindows:
    def test_single_window_all_positive(self):
        rows = [
            {"rate": 0.001, "ts": "t1"},
            {"rate": 0.002, "ts": "t2"},
            {"rate": 0.003, "ts": "t3"},
        ]
        wins = p.carry_windows(rows)
        assert len(wins) == 1
        assert len(wins[0]) == 3

    def test_multiple_windows(self):
        rows = [
            {"rate": 0.001, "ts": "t1"},
            {"rate": 0.0, "ts": "t2"},
            {"rate": -0.001, "ts": "t3"},
            {"rate": 0.005, "ts": "t4"},
            {"rate": 0.006, "ts": "t5"},
        ]
        wins = p.carry_windows(rows)
        assert len(wins) == 2
        assert len(wins[0]) == 1
        assert wins[0][0]["ts"] == "t1"
        assert len(wins[1]) == 2
        assert wins[1][0]["ts"] == "t4"

    def test_all_negative(self):
        rows = [
            {"rate": -0.001, "ts": "t1"},
            {"rate": -0.002, "ts": "t2"},
        ]
        assert p.carry_windows(rows) == []

    def test_zero_rate_breaks_window(self):
        rows = [
            {"rate": 0.001, "ts": "t1"},
            {"rate": 0.0, "ts": "t2"},
            {"rate": 0.003, "ts": "t3"},
        ]
        wins = p.carry_windows(rows)
        assert len(wins) == 2
        assert len(wins[0]) == 1
        assert len(wins[1]) == 1

    def test_empty(self):
        assert p.carry_windows([]) == []


# =====================================================================
# _period_carry
# =====================================================================

class TestPeriodCarry:
    def test_basic_price_valued(self):
        window = [
            {"rate": 0.001, "spot": 100000.0, "perp": None},
            {"rate": 0.002, "spot": 100000.0, "perp": None},
        ]
        total, gaps = p._period_carry(window, notional=65630.0, flat=False)
        assert total == 0.001 * 100000.0 + 0.002 * 100000.0
        assert gaps == 0

    def test_flat_mode(self):
        window = [
            {"rate": 0.001, "spot": 100000.0, "perp": None},
            {"rate": 0.002, "spot": 200000.0, "perp": None},
        ]
        total, gaps = p._period_carry(window, notional=150000.0, flat=True)
        assert total == 0.001 * 150000.0 + 0.002 * 150000.0
        assert gaps == 0

    def test_price_gap_falls_back_to_notional(self):
        window = [
            {"rate": 0.001, "spot": None, "perp": None},
            {"rate": 0.002, "spot": 100000.0, "perp": None},
        ]
        total, gaps = p._period_carry(window, notional=50000.0, flat=False)
        assert gaps == 1
        assert total == 0.001 * 50000.0 + 0.002 * 100000.0

    def test_empty_window(self):
        total, gaps = p._period_carry([], notional=1000.0, flat=False)
        assert total == 0.0
        assert gaps == 0


# =====================================================================
# summarize
# =====================================================================

class TestSummarize:
    def test_basic(self):
        windows = [
            [
                {"rate": 0.001, "ts": "2026-01-01T00:00:00Z", "spot": 100000.0,
                 "perp": None, "epoch": 1767225600},
                {"rate": 0.002, "ts": "2026-01-01T08:00:00Z", "spot": 100000.0,
                 "perp": None, "epoch": 1767254400},
            ]
        ]
        s = p.summarize(windows, notional=65630.0)
        assert s["window_count"] == 1
        assert s["net_pos_taker"] == 1  # carry > 2*taker_bps*notional
        assert s["best"] is not None
        assert s["best"]["periods"] == 2
        assert s["promotion_line"] == 0.05

    def test_no_windows(self):
        s = p.summarize([], notional=65630.0)
        assert s["window_count"] == 0
        assert s["best"] is None
        assert s["net_pos_taker"] == 0
        assert s["clears_promotion_maker"] is False

    def test_hold_all(self):
        windows = [
            [
                {"rate": 0.001, "ts": "t1", "spot": 100000.0, "perp": None,
                 "epoch": 1000},
                {"rate": 0.001, "ts": "t2", "spot": 100000.0, "perp": None,
                 "epoch": 11000},
            ]
        ]
        s = p.summarize(windows, notional=65630.0)
        assert s["hold_all"]["carry_usd"] == 0.001 * 100000.0 + 0.001 * 100000.0
        assert s["hold_all"]["net_maker_usd"] == s["hold_all"]["carry_usd"] - 2 * 5.0 / 10000.0 * 65630.0

    def test_rows_for_positive_periods(self):
        windows = [
            [
                {"rate": 0.001, "ts": "t1", "spot": 100000.0, "perp": None,
                 "epoch": 1000},
            ],
            [
                {"rate": -0.001, "ts": "t2", "spot": 100000.0, "perp": None,
                 "epoch": 2000},
            ],
        ]
        all_rows = windows[0] + windows[1]
        s = p.summarize(windows, notional=65630.0, rows=all_rows)
        assert s["positive_periods"] == 1


# =====================================================================
# rows_from_docs
# =====================================================================

class TestRowsFromDocs:
    def test_basic_join(self):
        import datetime as _dt
        epoch = 1767225600
        ft = _dt.datetime.fromtimestamp(epoch, tz=_dt.timezone.utc).strftime(
            "%Y-%m-%dT%H:%M:%SZ")
        fdoc = {"funding_rates": [
            {"funding_time": ft, "funding_rate": 0.001},
        ]}
        sdoc = {"chunks": [{"response": [
            [epoch, 99000, 101000, 99500, 100000, 100],
        ]}]}
        pd = {"response": {"candlesticks": [
            {"end_period_ts": epoch, "bid": {"close": 10.0}},
        ]}}
        rows = p.rows_from_docs(fdoc, sdoc, pd)
        assert len(rows) == 1
        assert rows[0]["rate"] == 0.001
        assert rows[0]["spot"] == 100000.0
        assert rows[0]["perp"] == 10.0 * 10000.0  # 100000.0

    def test_missing_chunks(self):
        fdoc = {"funding_rates": [
            {"funding_time": "2026-12-02T00:00:00Z", "funding_rate": 0.001},
        ]}
        sdoc = {}
        pd = {}
        rows = p.rows_from_docs(fdoc, sdoc, pd)
        assert len(rows) == 1
        assert rows[0]["spot"] is None
        assert rows[0]["perp"] is None

    def test_sorted_by_epoch(self):
        fdoc = {"funding_rates": [
            {"funding_time": "2026-12-02T08:00:00Z", "funding_rate": 0.001},
            {"funding_time": "2026-12-02T00:00:00Z", "funding_rate": 0.002},
        ]}
        sdoc = {"chunks": [{"response": []}]}
        pd = {"response": {"candlesticks": []}}
        rows = p.rows_from_docs(fdoc, sdoc, pd)
        assert rows[0]["ts"] == "2026-12-02T00:00:00Z"
        assert rows[1]["ts"] == "2026-12-02T08:00:00Z"


# =====================================================================
# load_recorder_rows
# =====================================================================

class TestLoadRecorderRows:
    def test_missing_dir(self):
        rows, bad = p.load_recorder_rows("/nonexistent/dir")
        assert rows is None
        assert bad == 0

    def test_empty_dir(self, tmp_path):
        rows, bad = p.load_recorder_rows(str(tmp_path))
        assert rows == []
        assert bad == 0

    def test_reads_perps_forward(self, tmp_path):
        d = Path(tmp_path)
        (d / "perps_forward.jsonl").write_text(
            '{"recv_ts": 100, "funding_latest": {"funding_time": "t1", "funding_rate": 0.001, "mark_price": 100}}\n'
            '{"recv_ts": 200, "funding_latest": {"funding_time": "t2", "funding_rate": 0.002, "mark_price": 200}}\n'
        )
        (d / "other_file.jsonl").write_text("ignore me\n")
        rows, bad = p.load_recorder_rows(str(d))
        assert len(rows) == 2
        assert bad == 0

    def test_skips_raw_forward(self, tmp_path):
        d = Path(tmp_path)
        # The raw-payload file should NOT be read (not perps_forward*.jsonl)
        (d / "2026-12-02_forward.jsonl").write_text(
            '{"recv_ts": 100, "raw": "payload"}\n'
        )
        (d / "perps_forward.jsonl").write_text(
            '{"recv_ts": 200, "funding_latest": {"funding_time": "t1", "funding_rate": 0.001, "mark_price": 100}}\n'
        )
        rows, bad = p.load_recorder_rows(str(d))
        assert len(rows) == 1

    def test_torn_lines(self, tmp_path):
        d = Path(tmp_path)
        (d / "perps_forward.jsonl").write_text(
            '{"recv_ts": 100}\n'
            'not json\n'
            '{"recv_ts": 200}\n'
        )
        rows, bad = p.load_recorder_rows(str(d))
        assert len(rows) == 2
        assert bad == 1

    def test_non_dict_skipped(self, tmp_path):
        d = Path(tmp_path)
        (d / "perps_forward.jsonl").write_text(
            '[1, 2, 3]\n'
            '{"recv_ts": 100}\n'
        )
        rows, bad = p.load_recorder_rows(str(d))
        assert len(rows) == 1
        assert bad == 0


# =====================================================================
# recorder_docs
# =====================================================================

class TestRecorderDocs:
    def test_basic(self):
        cycles = [
            {
                "recv_ts": 200,
                "funding_latest": {
                    "funding_time": "2026-12-02T08:00:00Z",
                    "funding_rate": 0.002,
                    "mark_price": 200,
                },
                "spot": 150000.0,
                "perp_bid": 15.0,
            },
            {
                "recv_ts": 100,
                "funding_latest": {
                    "funding_time": "2026-12-02T00:00:00Z",
                    "funding_rate": 0.001,
                    "mark_price": 100,
                },
                "spot": 100000.0,
                "perp_bid": 10.0,
            },
        ]
        fdoc, sdoc, pd, counts = p.recorder_docs(cycles)
        assert counts["funding"] == 2
        assert counts["spot"] == 2
        assert counts["perp"] == 2
        assert len(fdoc["funding_rates"]) == 2
        # First funding rate (sorted by time)
        assert fdoc["funding_rates"][0]["funding_time"] == "2026-12-02T00:00:00Z"
        assert fdoc["funding_rates"][0]["funding_rate"] == 0.001
        # Coinbase-style spot rows
        assert len(sdoc["chunks"][0]["response"]) == 2
        # Kalshi candlesticks
        assert len(pd["response"]["candlesticks"]) == 2

    def test_empty(self):
        fdoc, sdoc, pd, counts = p.recorder_docs([])
        assert counts["funding"] == 0
        assert counts["spot"] == 0
        assert counts["perp"] == 0
        assert fdoc["funding_rates"] == []


# =====================================================================
# load_tape
# =====================================================================

class TestLoadTape:
    def test_missing_dir(self):
        assert p.load_tape("/nonexistent/dir") is None

    def test_missing_file(self, tmp_path):
        d = Path(tmp_path)
        (d / "KXBTCPERP_funding_20261202T112807Z.json").write_text("{}")
        assert p.load_tape(str(d)) is None

    def test_all_files(self, tmp_path):
        d = Path(tmp_path)
        (d / "KXBTCPERP_funding_20261202T112807Z.json").write_text(
            '{"funding_rates": [{"funding_time": "2026-12-02T00:00:00Z", "funding_rate": 0.001}]}'
        )
        (d / "Coinbase_BTC-USD_hourly_20260603_20261202.json").write_text(
            '{"chunks": [{"response": [[1767225600, 99, 101, 99.5, 100, 10]]}]}'
        )
        (d / "KXBTCPERP_hourly_20260603_20261202.json").write_text(
            '{"response": {"candlesticks": [{"end_period_ts": 1767225600, "bid": {"close": 10.0}}]}}'
        )
        rows = p.load_tape(str(d))
        assert rows is not None
        assert len(rows) == 1
        assert rows[0]["rate"] == 0.001


# =====================================================================
# run
# =====================================================================

class TestRun:
    def test_missing_tape_dir(self, capsys):
        rc = p.run(tape_dir="/nonexistent/dir")
        assert rc == 2
        out = capsys.readouterr().out
        assert "PROBE FAILED" in out

    def test_recorder_dir_missing(self, capsys):
        rc = p.run(recorder_dir="/nonexistent/dir")
        assert rc == 2

    def test_recorder_empty(self, tmp_path, capsys):
        # tmp_path already exists as a directory
        rc = p.run(recorder_dir=str(tmp_path))
        assert rc == 2

    def test_successful_snapshot_run(self, tmp_path, capsys):
        d = Path(tmp_path)
        (d / "KXBTCPERP_funding_20261202T112807Z.json").write_text(
            '{"funding_rates": [{"funding_time": "2026-12-02T00:00:00Z", "funding_rate": 0.001}]}'
        )
        (d / "Coinbase_BTC-USD_hourly_20260603_20261202.json").write_text(
            '{"chunks": [{"response": [[1767225600, 99, 101, 99.5, 100, 10]]}]}'
        )
        (d / "KXBTCPERP_hourly_20260603_20261202.json").write_text(
            '{"response": {"candlesticks": [{"end_period_ts": 1767225600, "bid": {"close": 10.0}}]}}'
        )
        rc = p.run(tape_dir=str(d))
        assert rc == 0
        out = capsys.readouterr().out
        assert "perps carry probe" in out

