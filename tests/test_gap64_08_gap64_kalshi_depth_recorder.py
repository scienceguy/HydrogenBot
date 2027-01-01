#!/usr/bin/env python3
"""GAP64-08: Unit tests for scripts/kalshi_depth_recorder.py.

Focus: public symbols not yet referenced by tests:
  * ws_auth_headers() - RSA-PSS signed handshake headers
  * Core logic: Recorder, discover(), gap_action(), subscribe_payload(),
    ack_sid(), update_payload(), refresh_diff(), heartbeat_fields(),
    subscribe payload construction
  * Helpers: _key_id_from_file, _key_id_from_mirror, kalshi_key_id(),
    now_ms(), _top, _ladder, _fp, _contracts, _series,
    apply_snapshot, apply_delta, log_trade, log_book, log_l2,
    record_book_msg, _write

Covers: core logic, boundaries, malformed/empty input, pure/mocked fixtures.
DRY-only, ASCII, compile-clean. No live network/keys/services.
"""

import asyncio
import json
import math
import os
import sys
import tempfile
import time
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

sys.path.insert(0, "/opt/HydrogenBot/scripts")

# Mock websockets and cryptography BEFORE importing (module-level import)
mock_websockets = MagicMock()
mock_websockets.asyncio = MagicMock()
mock_websockets.asyncio.client = MagicMock()
mock_websockets.asyncio.client.ClientConnection = MagicMock()
mock_websockets.asyncio.client.connect = MagicMock()
mock_crypto = MagicMock()
sys.modules["websockets"] = mock_websockets
sys.modules["cryptography"] = mock_crypto
sys.modules["cryptography.hazmat.primitives"] = mock_crypto.hazmat.primitives
sys.modules["cryptography.hazmat.primitives.hashes"] = mock_crypto.hazmat.primitives.hashes
sys.modules["cryptography.hazmat.primitives.asymmetric"] = mock_crypto.hazmat.primitives.asymmetric
sys.modules["cryptography.hazmat.primitives.asymmetric.padding"] = mock_crypto.hazmat.primitives.asymmetric.padding

# Mock modules that kalshi_depth_recorder transitively imports
sys.modules["poly_us_trader"] = MagicMock()
sys.modules["poly_us_stream"] = MagicMock()
sys.modules["polymarket_us"] = MagicMock()
sys.modules["polymarket_us.websocket"] = MagicMock()
sys.modules["polymarket_us.websocket.markets"] = MagicMock()
sys.modules["polymarket_us.websocket.base"] = MagicMock()
sys.modules["recorder_retention"] = MagicMock()

import kalshi_depth_recorder as kdr  # noqa: E402


# --- Test class: kalshi_key_id / _key_id helpers --------------------------

class TestKeyId:
    """kalshi_key_id: unit env -> BW mirror -> /etc env file."""

    def test_env_wins(self, monkeypatch):
        monkeypatch.setenv("KALSHI_KEY_ID", "env_key")
        assert kdr.kalshi_key_id() == "env_key"

    def test_key_id_from_file(self, tmp_path, monkeypatch):
        p = tmp_path / "kalshi.env"
        p.write_text("KALSHI_KEY_ID=file_key\n")
        assert kdr._key_id_from_file(str(p)) == "file_key"

    def test_key_id_from_file_missing(self, tmp_path):
        p = tmp_path / "nope.env"
        assert kdr._key_id_from_file(str(p)) is None

    def test_key_id_from_file_quoted(self, tmp_path, monkeypatch):
        p = tmp_path / "kalshi.env"
        p.write_text('KALSHI_KEY_ID="quoted_key"\n')
        assert kdr._key_id_from_file(str(p)) == "quoted_key"

    def test_key_id_mirror_permission_refused(self, tmp_path, monkeypatch):
        p = tmp_path / "kalshi_gpt_api_key.json"
        p.write_text('{"value": "mirror_key"}')
        os.chmod(str(p), 0o666)  # insecure -> refused
        monkeypatch.setattr(kdr, "KEY_ID_MIRROR", str(p))
        assert kdr._key_id_from_mirror(str(p)) is None

    def test_key_id_mirror_ok(self, tmp_path, monkeypatch):
        p = tmp_path / "kalshi_gpt_api_key.json"
        p.write_text('{"value": "mirror_key"}')
        os.chmod(str(p), 0o600)
        monkeypatch.setattr(kdr, "KEY_ID_MIRROR", str(p))
        assert kdr._key_id_from_mirror(str(p)) == "mirror_key"

    def test_key_id_mirror_invalid_json(self, tmp_path, monkeypatch):
        p = tmp_path / "kalshi_gpt_api_key.json"
        p.write_text("not json {{{")
        os.chmod(str(p), 0o600)
        monkeypatch.setattr(kdr, "KEY_ID_MIRROR", str(p))
        assert kdr._key_id_from_mirror(str(p)) is None

    def test_key_id_mirror_empty(self, tmp_path, monkeypatch):
        p = tmp_path / "kalshi_gpt_api_key.json"
        p.write_text('{"value": ""}')
        os.chmod(str(p), 0o600)
        monkeypatch.setattr(kdr, "KEY_ID_MIRROR", str(p))
        assert kdr._key_id_from_mirror(str(p)) is None


# --- Test class: ws_auth_headers ------------------------------------------

class TestWsAuthHeaders:
    """ws_auth_headers: RSA-PSS signed handshake headers."""

    def test_no_key_id_returns_empty(self, monkeypatch):
        monkeypatch.setattr(kdr, "kalshi_key_id", lambda: None)
        assert kdr.ws_auth_headers() == {}

    def test_no_key_path_returns_empty(self, monkeypatch, tmp_path):
        monkeypatch.setattr(kdr, "kalshi_key_id", lambda: "key1")
        monkeypatch.setattr(kdr, "KEY_PATH", str(tmp_path / "nonexistent.pem"))
        assert kdr.ws_auth_headers() == {}

    def test_headers_present(self, monkeypatch, tmp_path):
        # Mock the private key loading/signing chain (cryptography is mocked)
        mock_privkey = MagicMock()
        mock_privkey.sign.return_value = b"fake_signature_bytes"
        monkeypatch.setattr(kdr.serialization, "load_pem_private_key", lambda *a, **k: mock_privkey)
        monkeypatch.setattr(kdr, "kalshi_key_id", lambda: "key_id_123")
        key_path = tmp_path / "kalshi_private.pem"
        key_path.write_bytes(b"fake_pem")  # file must exist for os.path.exists
        monkeypatch.setattr(kdr, "KEY_PATH", str(key_path))
        monkeypatch.setattr(kdr, "now_ms", lambda: 1234567890000)
        headers = kdr.ws_auth_headers()
        assert headers.get("KALSHI-ACCESS-KEY") == "key_id_123"
        assert headers.get("KALSHI-ACCESS-TIMESTAMP") == "1234567890000"
        assert "KALSHI-ACCESS-SIGNATURE" in headers
        import base64
        assert headers["KALSHI-ACCESS-SIGNATURE"] == base64.b64encode(b"fake_signature_bytes").decode()


# --- Test class: now_ms ---------------------------------------------------

class TestNowMs:
    """now_ms: epoch milliseconds."""

    def test_returns_int(self):
        v = kdr.now_ms()
        assert isinstance(v, int)
        assert v > 1700000000000


# --- Test class: discover -------------------------------------------------

class TestDiscover:
    """discover: fetch open markets per series."""

    def test_discover_empty_on_error(self, monkeypatch):
        def fake_urlopen(*a, **k):
            raise OSError("network down")
        monkeypatch.setattr(kdr.urllib.request, "urlopen", fake_urlopen)
        assert kdr.discover() == []

    def test_discover_parses_markets(self, monkeypatch):
        class FakeResp:
            def __enter__(self):
                return self
            def __exit__(self, *a):
                return False
            def read(self):
                return json.dumps({
                    "markets": [
                        {"ticker": "KXBTC15M-X", "status": "open"},
                        {"ticker": "KXETH15M-Y", "status": "open"},
                    ]
                }).encode()
        monkeypatch.setattr(kdr.urllib.request, "urlopen", lambda req, timeout: FakeResp())
        tickers = kdr.discover()
        assert "KXBTC15M-X" in tickers
        assert "KXETH15M-Y" in tickers


# --- Test class: Recorder -------------------------------------------------

class TestRecorder:
    """Recorder: book, trades, l2 logging."""

    def test_recorder_init(self):
        rec = kdr.Recorder()
        assert rec.books == {}
        assert rec.last_top == {}
        assert rec.books_logged == 0
        assert rec.trades_logged == 0
        assert rec.l2_logged == 0
        assert rec.seq_gaps == 0
        assert rec.gaps == 0
        assert rec.resyncs == 0
        assert rec.refreshes == 0
        assert rec.standby is False
        assert rec._lock_regime is False
        assert rec.write_fails == 0

    def test_series(self):
        rec = kdr.Recorder()
        assert rec._series("KXBTC15M-XYZ") == "KXBTC15M"
        assert rec._series("KXETH15M-XYZ") == "KXETH15M"
        assert rec._series("UNKNOWN") is None

    def test_fp(self):
        assert kdr.Recorder._fp("300.50") == 30050
        assert kdr.Recorder._fp(50.0) == 5000
        assert kdr.Recorder._fp(0) == 0

    def test_contracts(self):
        assert kdr.Recorder._contracts(30050) == 300.50
        assert kdr.Recorder._contracts(0) == 0.0


# --- Test class: _top / _ladder ------------------------------------------

class TestTopLadder:
    """_top / _ladder: book summaries."""

    def test_top_empty(self):
        rec = kdr.Recorder()
        assert rec._top("KXBTC15M-X") is None

    def test_top_one_side_empty(self):
        rec = kdr.Recorder()
        rec.books["KXBTC15M-X"] = {"yes": {}, "no": {}}
        assert rec._top("KXBTC15M-X") == ([], [])

    def test_top_bids_asks(self):
        rec = kdr.Recorder()
        rec.books["KXBTC15M-X"] = {
            "yes": {50: 100, 49: 200},
            "no": {48: 300, 47: 400},
        }
        top = rec._top("KXBTC15M-X")
        assert top is not None
        bids, asks = top
        assert bids[0] == (50, 100)
        assert bids[1] == (49, 200)
        assert asks[0] == (52, 300)
        assert asks[1] == (53, 400)

    def test_ladder(self):
        rec = kdr.Recorder()
        rec.books["KXBTC15M-X"] = {
            "yes": {50: 100, 49: 200},
            "no": {48: 300, 47: 400},
        }
        yes, no = rec._ladder("KXBTC15M-X")
        assert yes == [[50, 100], [49, 200]]
        assert no == [[52, 300], [53, 400]]

    def test_ladder_empty(self):
        rec = kdr.Recorder()
        assert rec._ladder("KXBTC15M-X") is None


# --- Test class: apply_snapshot / apply_delta ------------------------------

class TestApply:
    """apply_snapshot / apply_delta: book updates."""

    def test_apply_snapshot(self):
        rec = kdr.Recorder()
        msg = {
            "market_ticker": "KXBTC15M-X",
            "yes_dollars_fp": [["50.00", "100.00"], ["49.00", "200.00"]],
            "no_dollars_fp": [["48.00", "300.00"]],
        }
        rec.apply_snapshot(msg)
        book = rec.books["KXBTC15M-X"]
        assert book["yes"][5000] == 10000
        assert book["yes"][4900] == 20000
        assert book["no"][4800] == 30000

    def test_apply_delta(self):
        rec = kdr.Recorder()
        rec.books["KXBTC15M-X"] = {"yes": {5000: 10000}, "no": {}}
        msg = {
            "market_ticker": "KXBTC15M-X",
            "side": "yes",
            "price_dollars": "50.00",
            "delta_fp": "0.50",
        }
        assert rec.apply_delta(msg) is True
        assert rec.books["KXBTC15M-X"]["yes"][5000] == 10050

    def test_apply_delta_unknown_ticker(self):
        rec = kdr.Recorder()
        msg = {"market_ticker": "UNKNOWN", "side": "yes", "price_dollars": "50.00", "delta_fp": "50.00"}
        assert rec.apply_delta(msg) is False

    def test_apply_delta_removes_zero(self):
        rec = kdr.Recorder()
        rec.books["KXBTC15M-X"] = {"yes": {5000: 100}, "no": {}}
        msg = {"market_ticker": "KXBTC15M-X", "side": "yes", "price_dollars": "50.00", "delta_fp": "-1.00"}
        rec.apply_delta(msg)
        assert 5000 not in rec.books["KXBTC15M-X"]["yes"]


# --- Test class: log_trade / log_book / log_l2 ----------------------------

class TestLogging:
    """log_trade / log_book / log_l2: write rows."""

    def test_log_book_no_series(self):
        rec = kdr.Recorder()
        assert rec.log_book("UNKNOWN", 1000) is None

    def test_log_trade_no_series(self):
        rec = kdr.Recorder()
        assert rec.log_trade({"market_ticker": "UNKNOWN"}, 1000) is None

    def test_log_l2_no_series(self):
        rec = kdr.Recorder()
        assert rec.log_l2({"market_ticker": "UNKNOWN"}, 1000) is None

    def test_log_trade_mid_fill(self, monkeypatch, tmp_path):
        rec = kdr.Recorder()
        monkeypatch.setattr(kdr, "OUT_DIR", str(tmp_path))
        rec.last_top["KXBTC15M-X"] = (900, 0.52)
        msg = {
            "market_ticker": "KXBTC15M-X",
            "yes_price_dollars": "0.52",
            "count_fp": "100.00",
            "taker_side": "yes",
            "ts_ms": 1000,
        }
        os.makedirs(str(tmp_path), exist_ok=True)
        rec._write = lambda series, kind, rec_: True
        rec.log_trade(msg, 1000)
        assert rec.trades_logged == 1


# --- Test class: record_book_msg ------------------------------------------

class TestRecordBookMsg:
    """record_book_msg: apply snapshot/delta + write book."""

    def test_record_book_msg_snapshot(self, monkeypatch):
        rec = kdr.Recorder()
        rec.standby = False
        rec._write = lambda series, kind, rec_: True
        msg = {
            "market_ticker": "KXBTC15M-X",
            "yes_dollars_fp": [["50.00", "100.00"]],
            "no_dollars_fp": [["48.00", "300.00"]],
        }
        kdr.record_book_msg(rec, "orderbook_snapshot", msg, 1000)
        assert rec.books["KXBTC15M-X"]["yes"][5000] == 10000

    def test_record_book_msg_delta(self, monkeypatch):
        rec = kdr.Recorder()
        rec.books["KXBTC15M-X"] = {"yes": {5000: 10000}, "no": {}}
        rec._write = lambda series, kind, rec_: True
        msg = {
            "market_ticker": "KXBTC15M-X",
            "side": "yes",
            "price_dollars": "50.00",
            "delta_fp": "0.50",
        }
        kdr.record_book_msg(rec, "orderbook_delta", msg, 1000)
        assert rec.books["KXBTC15M-X"]["yes"][5000] == 10050


# --- Test class: gap_action ----------------------------------------------

class TestGapAction:
    """gap_action: resync vs reconnect decision."""

    def test_resync(self):
        assert kdr.gap_action("sid1", "sid1", 0, cap=5) == "resync"

    def test_resync_cap_reached(self):
        assert kdr.gap_action("sid1", "sid1", 5, cap=5) == "reconnect"

    def test_sid_mismatch(self):
        assert kdr.gap_action("sid1", "sid2", 0, cap=5) == "reconnect"

    def test_no_book_sid(self):
        assert kdr.gap_action("sid1", None, 0, cap=5) == "reconnect"


# --- Test class: subscribe_payload / ack_sid / update_payload / refresh_diff

class TestPayloads:
    """subscribe_payload / ack_sid / update_payload / refresh_diff."""

    def test_subscribe_payload(self):
        p = kdr.subscribe_payload(["KXETH15M-X", "KXBTC15M-Y"])
        assert p["id"] == 1
        assert p["cmd"] == "subscribe"
        assert p["params"]["channels"] == ["orderbook_delta", "trade"]
        assert p["params"]["market_tickers"] == ["KXBTC15M-Y", "KXETH15M-X"]

    def test_ack_sid_nested(self):
        m = {"type": "subscribed", "msg": {"channel": "orderbook_delta", "sid": 5}}
        sid, chan = kdr.ack_sid(m)
        assert sid == 5
        assert chan == "orderbook_delta"

    def test_ack_sid_top_level(self):
        m = {"type": "subscribed", "sid": 7, "msg": {"channel": "trade"}}
        sid, chan = kdr.ack_sid(m)
        assert sid == 7
        assert chan == "trade"

    def test_update_payload(self):
        p = kdr.update_payload(3, ["B", "A"], "add_markets", req_id=10)
        assert p["id"] == 10
        assert p["cmd"] == "update_subscription"
        assert p["params"]["sids"] == [3]
        assert p["params"]["market_tickers"] == ["A", "B"]
        assert p["params"]["action"] == "add_markets"

    def test_refresh_diff(self):
        add, drop = kdr.refresh_diff(["A", "B"], ["B", "C"])
        assert add == ["C"]
        assert drop == ["A"]

    def test_refresh_diff_unchanged(self):
        add, drop = kdr.refresh_diff(["A", "B"], ["A", "B"])
        assert add == []
        assert drop == []


# --- Test class: heartbeat_fields ----------------------------------------

class TestHeartbeatFields:
    """heartbeat_fields: pure heartbeat line."""

    def test_heartbeat_fields(self):
        rec = kdr.Recorder()
        rec.books_logged = 600
        rec.trades_logged = 300
        rec.l2_logged = 60
        rec.seq_gaps = 2
        rec.snapshot_resyncs = 1
        rec.gaps = 1
        rec.gap_max_ms = 500
        rec.refreshes = 5
        rec.resyncs = 2
        rec.tick_count = 10
        rec.write_fails = 0
        rec.last_write_ms = kdr.now_ms() - 5000  # 5s ago
        hb = kdr.heartbeat_fields(rec, 0, 0)
        assert "HEARTBEAT" in hb
        assert "books_logged=600" in hb
        assert "trades_logged=300" in hb
        assert "l2_logged=60" in hb
        assert "books/s=10.0" in hb  # 600/60 = 10.0
        assert "trades/s=5.0" in hb  # 300/60 = 5.0
        assert "row_age_s=5.0" in hb

    def test_heartbeat_no_rows(self):
        rec = kdr.Recorder()
        rec.last_write_ms = 0
        hb = kdr.heartbeat_fields(rec, 0, 0)
        assert "row_age_s=-1.0" in hb


# --- Test class: _write --------------------------------------------------

class TestWrite:
    """_write: append one row."""

    def test_write_standby_discards(self):
        rec = kdr.Recorder()
        rec.standby = True
        assert rec._write("KXBTC15M", "book", {"ts": 1}) is False

    def test_write_fh_none(self, monkeypatch):
        rec = kdr.Recorder()
        rec.standby = False
        monkeypatch.setattr(rec, "_fh", lambda series, kind: None)
        assert rec._write("KXBTC15M", "book", {"ts": 1}) is False
        assert rec.write_fails == 1


# --- Test class: main entry path ------------------------------------------

class TestMain:
    """main: CLI entry path (no-args runs forever -> not directly testable,
    but module imports cleanly)."""

    def test_module_imports(self):
        assert kdr.BASE == "https://api.elections.kalshi.com/trade-api/v2"
        assert kdr.WS_URL == "wss://external-api-ws.kalshi.com/trade-api/ws/v2"
        assert kdr.SERIES == ["KXBTC15M", "KXETH15M"]
        assert kdr.REFRESH_S == 300
        assert kdr.SILENCE_S == 60
        assert kdr.MAX_SNAPSHOT_RESYNCS == 5
        assert kdr.HEARTBEAT_S == 60

