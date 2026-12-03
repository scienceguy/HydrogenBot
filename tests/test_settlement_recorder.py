"""Focused schema test for the read-only settlement recorder."""
import importlib.util
import json
from datetime import datetime, timezone
from pathlib import Path

from kalshi_ws import MarketData

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "settlement_recorder.py"
SPEC = importlib.util.spec_from_file_location("settlement_recorder_ut", SCRIPT)
MOD = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MOD)


class _FakeWS:
    def get_ticker(self, ticker):
        return MarketData(ticker=ticker, yes_bid=0.41, yes_ask=0.43,
                          no_bid=0.57, no_ask=0.59)

    def get_cfb_with_age(self, index_id):
        assert index_id == "BRTI"
        return 91234.5, 0.25

    def get_cfb_averages(self, index_id):
        assert index_id == "BRTI"
        return {
            "avg_60s_data": {"value": 91230.25, "window_size": 60,
                             "received_ts": 1796117700.0},
            "last_60s_windowed_average_15min": {
                "value": 91231.0, "window_size": 60,
                "window_start": "2026-12-01T09:44:00Z",
                "window_end": "2026-12-01T09:45:00Z",
                "received_ts": 1796117700.0,
            },
        }


def test_recorded_row_round_trips_with_settlement_windows(tmp_path):
    market = {"ticker": "KXBTC15M-26DEC010945-90",
              "close_time": "2026-12-01T09:45:00Z"}
    row = MOD.make_row(_FakeWS(), market, recv_ts=1796117700.5)
    path = tmp_path / "settlement.jsonl"
    MOD.append_row(path, row)

    parsed = json.loads(path.read_text().strip())
    assert parsed["recv_ts"] == 1796117700.5
    assert parsed["ticker"] == market["ticker"]
    assert parsed["yes_bid"] == 0.41
    assert parsed["no_ask"] == 0.59
    assert parsed["brti_value"] == 91234.5
    assert parsed["brti_age"] == 0.25
    assert parsed["avg_60s_data"]["value"] == 91230.25
    assert parsed["last_60s_windowed_average_15min"]["window_end"] == \
        "2026-12-01T09:45:00Z"
    assert parsed["result"] is None
    assert parsed["expiration_value"] is None


def test_no_bbo_uses_the_traders_yes_complement_when_venue_omits_no_fields():
    class YesOnlyWS(_FakeWS):
        def get_ticker(self, ticker):
            return MarketData(ticker=ticker, yes_bid="0.41", yes_ask="0.43")

    row = MOD.make_row(YesOnlyWS(), {"ticker": "KXBTC15M-test"}, recv_ts=1.0)
    assert row["no_bid"] == 0.57
    assert row["no_ask"] == 0.59


def test_contested_summary_counts_actionable_seconds():
    assert MOD.contested_summary(["0.0010", "0.0500", "0.9500", "0.9900", None]) == {
        "yes_ask_min": 0.001,
        "yes_ask_max": 0.99,
        "seconds_5c_95c": 2,
    }


def test_missing_feed_fields_stay_null():
    class EmptyWS:
        def get_ticker(self, ticker):
            return None

        def get_cfb_with_age(self, index_id):
            return None, None

        def get_cfb_averages(self, index_id):
            return {}

    row = MOD.make_row(EmptyWS(), {"ticker": "KXBTC15M-test"}, recv_ts=1.0)
    assert all(row[key] is None for key in (
        "yes_bid", "yes_ask", "no_bid", "no_ask", "brti_value", "brti_age",
        "avg_60s_data", "last_60s_windowed_average_15min",
    ))


def test_trade_row_is_written(tmp_path):
    import scripts.settlement_recorder as sr
    out = tmp_path / (datetime.now(timezone.utc).date().isoformat() + ".jsonl")
    sr.OUT_DIR = tmp_path
    sr._on_trade({"market_ticker": "KXBTC15M-X", "price": 0.95,
                  "size": 12, "side": "yes", "trade_id": "t1"})
    rows = [json.loads(line) for line in out.read_text().splitlines()]
    assert rows[0]["record_type"] == "trade"
    assert rows[0]["ticker"] == "KXBTC15M-X"
    assert rows[0]["size"] == 12


def test_trade_row_key_fallbacks_and_parse_error(tmp_path):
    import scripts.settlement_recorder as sr
    sr.OUT_DIR = tmp_path
    sr._on_trade({"market_ticker": "KXBTC15M-X", "yes_price_dollars": 0.57,
                  "count_fp": 3.5, "side": "yes", "ts": 1})
    sr._on_trade({"market_ticker": "KXBTC15M-X", "yes_price": 57})
    sr._on_trade({"market_ticker": "KXBTC15M-X", "side": "yes"})
    rows = [json.loads(line) for line in
            (tmp_path / (datetime.now(timezone.utc).date().isoformat()
                         + ".jsonl")).read_text().splitlines()]
    assert rows[0]["price"] == 0.57 and rows[0]["size"] == 3.5
    assert rows[1]["price"] == 0.57
    assert rows[2]["price"] is None and rows[2]["parse_error"] == "price"
    assert all("parse_error" not in row for row in rows[:2])
