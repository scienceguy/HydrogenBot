"""ETH series parity for the read-only settlement recorder (Delta, 2026-12-04).

The fixture is a verbatim row from the live tape
/tmp/opencode/collected/settlement/2026-12-03.jsonl (Dec-3 bounded run). ETH was
never captured before SERIES_COINS existed, so the ETH index payload below is a
TEST INPUT in the recorded shape: no ETH venue value is claimed here, only that
the recorder asks that series' own index and emits the recorded BTC field set.
"""
import importlib.util
import json
from datetime import datetime, timezone
from pathlib import Path

from kalshi_ws import MarketData

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "settlement_recorder.py"
SPEC = importlib.util.spec_from_file_location("settlement_recorder_eth", SCRIPT)
MOD = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MOD)

# recv_ts 1796256021.7966037, record_type settlement, 2026-12-03.jsonl line 1 match
BTC_RECORDED_ROW = {
    "recv_ts": 1796256021.7966037,
    "record_type": "settlement",
    "ticker": "KXBTC15M-26DEC021900-00",
    "close_ts": 1796256000.0,
    "yes_bid": "0.0000",
    "yes_ask": "1.0000",
    "no_bid": 0.0,
    "no_ask": 1.0,
    "brti_value": 58879.47,
    "brti_age": 0.7455611228942871,
    "avg_60s_data": {"value": "58886.07883333", "window_size": 60,
                     "window_start_ts_ms": 1796255961000,
                     "window_end_ts_exclusive": 1796256021000,
                     "received_ts": 1796256021.0510361},
    "last_60s_windowed_average_15min": {
        "value": "58883.60300000", "window_size": 60,
        "window_start_ts_ms": 1796255940000,
        "window_end_ts_exclusive": 1796256000000,
        "received_ts": 1796256000.1104155},
    "result": "no",
    "expiration_value": "58884.14",
}
BTC_RECORDED_LINE = json.dumps(BTC_RECORDED_ROW, separators=(",", ":"))


class _IndexWS:
    """Replays the recorded index payload for whichever index is asked."""

    def __init__(self, index_id, value, avg_value, windowed_value):
        self.index_id = index_id
        self.value = value
        self.avg_value = avg_value
        self.windowed_value = windowed_value
        self.asked = []

    def get_ticker(self, ticker):
        return MarketData(ticker=ticker, yes_bid="0.0000", yes_ask="1.0000")

    def get_cfb_with_age(self, index_id):
        self.asked.append(index_id)
        assert index_id == self.index_id
        return self.value, BTC_RECORDED_ROW["brti_age"]

    def get_cfb_averages(self, index_id):
        self.asked.append(index_id)
        return {
            "avg_60s_data": {"value": self.avg_value, "window_size": 60,
                             "window_start_ts_ms": 1796255961000,
                             "window_end_ts_exclusive": 1796256021000,
                             "received_ts": 1796256021.0510361},
            "last_60s_windowed_average_15min": {
                "value": self.windowed_value, "window_size": 60,
                "window_start_ts_ms": 1796255940000,
                "window_end_ts_exclusive": 1796256000000,
                "received_ts": 1796256000.1104155},
        }


def test_eth_ticker_matches_the_recorded_btc_settlement_row():
    market = {"ticker": "KXETH15M-26DEC040900-00",
              "close_time": "2026-12-04T09:00:00Z",
              "result": "no", "expiration_value": "4124.14"}
    ws = _IndexWS("ETHUSD_RTI", 4126.5, "4125.07883333", "4124.60300000")
    row = MOD.make_row(ws, market, recv_ts=BTC_RECORDED_ROW["recv_ts"])

    assert MOD._index_id_for(market["ticker"]) == "ETHUSD_RTI"
    assert MOD._index_id_for(BTC_RECORDED_ROW["ticker"]) == "BRTI"
    assert ws.asked == ["ETHUSD_RTI", "ETHUSD_RTI"]
    assert list(row) == list(BTC_RECORDED_ROW), sorted(row)
    assert row["record_type"] == "settlement"
    assert row["brti_value"] == 4126.5
    assert row["avg_60s_data"]["value"] == "4125.07883333"
    assert row["expiration_value"] == "4124.14"

    # BTC is untouched: the same fixture reproduced through the BTC path is
    # byte-identical to the recorded line (same separators, same field order).
    btc_ws = _IndexWS("BRTI", BTC_RECORDED_ROW["brti_value"],
                      "58886.07883333", "58883.60300000")
    close_time = datetime.fromtimestamp(BTC_RECORDED_ROW["close_ts"],
                                        tz=timezone.utc).isoformat()
    btc_row = MOD.make_row(btc_ws, {"ticker": BTC_RECORDED_ROW["ticker"],
                                    "close_time": close_time,
                                    "result": "no",
                                    "expiration_value": "58884.14"},
                           recv_ts=BTC_RECORDED_ROW["recv_ts"])
    assert json.dumps(btc_row, separators=(",", ":")) == BTC_RECORDED_LINE