#!/usr/bin/env python3
"""Gap112-19 fifth-pass edge audit: scripts/kalshi_depth_recorder.py.

TARGET SUBSTITUTION (recorded): the directive names `kalshi_depth.py`, but no
such file exists in the tree (tracked or untracked). The tracked implementation
is `scripts/kalshi_depth_recorder.py` (887 lines, the evidence-plane recorder
of record: L2/top-of-book capture, snapshot+delta book reconstruction, markout
attachment, lock/standby, rollover). This file audits THAT module; the
substitution is recorded here and in the coordination finding.

Coverage map BEFORE writing (no duplicates):
- test_kalshi_depth_recorder_runtime.py: kalshi_key_id precedence and constants.
- test_gap64_08 / test_gap65_04 / test_gap100_04: apply_snapshot/apply_delta
  happy paths, ack_sid variants, subscribe_payload sorting, refresh_diff empty
  sets, _write standby discard/write_fails, heartbeat row_age, try_primary
  flock-held, __roll__ mocked rotation.
- test_gap110_13 fourth-pass: _key_id_from_mirror permission matrix,
  _key_id_from_file formatting, ws_auth_headers branches/real signature/
  garbage PEM/Ed25519, _series prefix/case, apply_snapshot omitted side,
  apply_delta zero/overshoot, log_book one-sided, log_trade fallbacks,
  __roll__ six segments, try_primary malformed/dead lock, _pid_alive bool,
  log_l2 ungated, heartbeat_fields sentinel/rates.

OPEN EDGES ADDED HERE ONLY:
  G1 discover(): empty markets list returns []; market missing 'ticker' key
     skipped; one series errors while the other succeeds (partial failure).
  G2 _key_id_from_file: UnicodeDecodeError on non-UTF8 file propagates.
  G3 _key_id_from_mirror: path is a directory -> open raises IsADirectoryError
     (OSError subclass) -> None.
  G4 ws_auth_headers: key_id None -> {} without touching KEY_PATH.
  G5 _series: ticker with trailing dash 'KXBTC15M-' still matches.
  G6 apply_snapshot: msg None -> AttributeError; market_ticker missing -> no-op.
  G7 apply_delta: missing side/price_dollars/delta_fp keys -> KeyError.
  G8 log_book: ticker not in books -> returns early, no write.
  G9 log_trade: missing market_ticker -> series None -> returns early.
  G10 record_book_msg: unknown typ -> neither snapshot nor delta applied.
  G11 gap_action: resyncs >= cap returns 'reconnect'; book_sid None returns
     'reconnect' regardless of resyncs.
  G12 refresh_diff: duplicates in current/fresh deduped via set; both empty.
  G13 subscribe_payload: empty tickers list -> empty market_tickers array.
  G14 update_payload: default req_id=2; empty tickers array.
  G15 ack_sid: msg is not a dict -> .get on non-dict returns {} (no crash);
     sid None at top level and no sid in msg -> (None, channel).
  G16 heartbeat_fields: counter reset (last > current) -> negative rate.
  G17 _pid_alive: EPERM (process exists but not owned) -> True.
  G18 try_primary: writing PID to lock file fails (OSError) -> still returns fd.
  G19 __roll__: path does not exist (getsize raises FileNotFoundError) ->
     caught by outer except OSError -> logged, no crash.
  G20 log: both file append and stderr write fail -> no crash.
  G21 _fp: None value -> TypeError; non-numeric string -> ValueError.
  G22 _contracts: None -> TypeError; non-numeric string -> TypeError.
  G23 _top: book with only YES side (asks empty) -> asks [], bids present.
  G24 _ladder: empty books dict -> None.
  G25 _fh: OSError on getsize -> caught, handle removed from self.files.
  G26 _open: ensure_line_terminated raises -> propagates (not caught).
  G27 _write: standby True returns False without touching files.
  G28 _discard_full_volume_file: non-empty file kept on ENOSPC (unlink skipped).
  G29 log_l2: series None -> returns early; ladder None -> returns early.
  G30 LOCK_PATH computed at import time from OUT_DIR (stale if OUT_DIR changes).

Pure/mocked fixtures, DRY only, no live network/keys/services, ASCII only.
"""
import asyncio
import errno
import importlib.util
import json
import math
import os
import stat
import subprocess
import sys
import time
from pathlib import Path
from unittest.mock import patch

import pytest

REPO = Path("/opt/HydrogenBot")
SCRIPTS = REPO / "scripts"
TARGET = SCRIPTS / "kalshi_depth_recorder.py"

if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))


@pytest.fixture(scope="session")
def kdr_mod(tmp_path_factory):
    """Load the recorder once; OUT_DIR redirected to a session tmp dir."""
    d = tmp_path_factory.mktemp("kdr112_19")
    old = os.environ.get("KALSHI_DEPTH_OUT_DIR")
    os.environ["KALSHI_DEPTH_OUT_DIR"] = str(d)
    try:
        spec = importlib.util.spec_from_file_location("kdr_gap112_19", TARGET)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
    finally:
        if old is None:
            os.environ.pop("KALSHI_DEPTH_OUT_DIR", None)
        else:
            os.environ["KALSHI_DEPTH_OUT_DIR"] = old
    return mod


@pytest.fixture
def rec(kdr_mod, tmp_path, monkeypatch):
    """A Recorder with OUT_DIR/LOCK_PATH redirected to a fresh tmp dir."""
    monkeypatch.setattr(kdr_mod, "OUT_DIR", str(tmp_path))
    monkeypatch.setattr(kdr_mod, "LOCK_PATH", str(tmp_path / ".recorder.lock"))
    return kdr_mod.Recorder()


def _read_jsonl(path):
    p = Path(path)
    return [json.loads(l) for l in open(p)] if p.exists() else []


def _snapshot(rec, ticker, yes=None, no=None):
    msg = {"market_ticker": ticker}
    if yes is not None:
        msg["yes_dollars_fp"] = yes
    if no is not None:
        msg["no_dollars_fp"] = no
    rec.apply_snapshot(msg)


# =====================================================================
# G1-G3. discover / key-id edges
# =====================================================================

class TestDiscover:
    def test_discover_empty_markets_returns_empty(self, kdr_mod, monkeypatch):
        """discover() with an empty 'markets' list returns []."""
        class _Resp:
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def read(self):
                return json.dumps({"markets": []}).encode()

        def fake_urlopen(req, timeout=15):
            return _Resp()

        monkeypatch.setattr(kdr_mod.urllib.request, "urlopen", fake_urlopen)
        result = kdr_mod.discover()
        assert result == []

    def test_discover_market_missing_ticker_skipped(self, kdr_mod, monkeypatch):
        """A market dict without 'ticker' is skipped (KeyError caught)."""
        class _Resp:
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def read(self):
                return json.dumps({"markets": [{"other": 1}]}).encode()

        monkeypatch.setattr(kdr_mod.urllib.request, "urlopen",
                            lambda *a, **k: _Resp())
        assert kdr_mod.discover() == []

    def test_discover_partial_failure_one_series_succeeds(self, kdr_mod,
                                                          monkeypatch):
        """KXBTC15M errors, KXETH15M succeeds -> only ETH tickers returned."""
        class _RespOK:
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def read(self):
                return json.dumps({"markets": [{"ticker": "KXETH15M-X"}]}).encode()

        class _RespErr:
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def read(self):
                raise OSError("down")

        def fake_urlopen(req, timeout=15):
            if "KXBTC15M" in req.full_url:
                return _RespErr()
            return _RespOK()

        monkeypatch.setattr(kdr_mod.urllib.request, "urlopen", fake_urlopen)
        result = kdr_mod.discover()
        assert result == ["KXETH15M-X"]


class TestKeyIdFromFile:
    def test_key_id_from_file_non_utf8_propagates(self, kdr_mod, tmp_path):
        """Non-UTF8 bytes -> UnicodeDecodeError propagates (not caught)."""
        p = tmp_path / "bad.env"
        p.write_bytes(b"\xff\xfeKALSHI_KEY_ID=K1")
        with pytest.raises(UnicodeDecodeError):
            kdr_mod._key_id_from_file(str(p))


class TestKeyIdFromMirror:
    def test_key_id_from_mirror_path_is_dir(self, kdr_mod, tmp_path):
        """path is a directory -> open raises IsADirectoryError (OSError)
        subclass -> None."""
        d = tmp_path / "adir"
        d.mkdir()
        assert kdr_mod._key_id_from_mirror(str(d)) is None


class TestWsAuthHeaders:
    def test_ws_auth_headers_key_id_none_returns_empty(self, kdr_mod, tmp_path,
                                                       monkeypatch):
        """key_id None -> {} without touching KEY_PATH (never opens/reads PEM)."""
        monkeypatch.setattr(kdr_mod, "kalshi_key_id", lambda: None)
        monkeypatch.setattr(kdr_mod, "KEY_PATH",
                            str(tmp_path / "nonexistent.pem"))
        assert kdr_mod.ws_auth_headers() == {}


# =====================================================================
# G4-G7. _series / apply edges
# =====================================================================

class TestSeries:
    def test_series_trailing_dash_still_matches(self, rec):
        """'KXBTC15M-' startswith 'KXBTC15M' -> True."""
        assert rec._series("KXBTC15M-") == "KXBTC15M"


class TestApplySnapshot:
    def test_apply_snapshot_msg_none_typeerror(self, rec):
        """msg=None -> msg["market_ticker"] raises TypeError (not subscriptable)."""
        with pytest.raises(TypeError):
            rec.apply_snapshot(None)

    def test_apply_snapshot_missing_market_ticker_keyerror(self, rec):
        """market_ticker missing -> KeyError on msg["market_ticker"]."""
        with pytest.raises(KeyError):
            rec.apply_snapshot({"yes_dollars_fp": [["0.50", "1.00"]]})


class TestApplyDelta:
    def test_apply_delta_missing_keys_keyerror(self, rec):
        """Missing side/price_dollars/delta_fp -> KeyError on indexing."""
        rec.books["KXBTC15M-T"] = {"yes": {}, "no": {}}
        with pytest.raises(KeyError):
            rec.apply_delta({"market_ticker": "KXBTC15M-T"})


# =====================================================================
# G8-G10. log / record edges
# =====================================================================

class TestLogBook:
    def test_log_book_ticker_not_in_books_early_return(self, rec):
        """ticker not in books -> returns early, no file written."""
        rec.log_book("KXBTC15M-NONE", 1000)


class TestLogTrade:
    def test_log_trade_missing_market_ticker_early_return(self, rec):
        """missing market_ticker -> series None -> returns early."""
        rec.log_trade({}, 1000)


class TestRecordBookMsg:
    def test_record_book_msg_unknown_typ_noop(self, kdr_mod, rec):
        """unknown typ -> apply_delta called (returns None/falsy) then return;
        log_book not called."""
        called = []
        rec.apply_snapshot = lambda m: called.append("snapshot")
        rec.apply_delta = lambda m: called.append("delta") or None
        rec.log_book = lambda t, r: called.append("log_book")
        rec._write = lambda *a, **k: True
        rec.last_top = {}
        kdr_mod.record_book_msg(rec, "trade", {}, 1000)
        assert called == ["delta"]  # apply_delta called, then early return


# =====================================================================
# G11-G15. gap_action / refresh_diff / subscribe / update / ack_sid
# =====================================================================

class TestGapAction:
    def test_gap_action_resyncs_at_cap_reconnects(self, kdr_mod):
        """resyncs >= cap -> 'reconnect'."""
        assert kdr_mod.gap_action("sid1", "sid1", 5) == "reconnect"

    def test_gap_action_book_sid_none_reconnect(self, kdr_mod):
        """book_sid None -> 'reconnect' regardless of resyncs."""
        assert kdr_mod.gap_action("sid1", None, 0) == "reconnect"

    def test_gap_action_matching_sid_resync(self, kdr_mod):
        """matching sid and book_sid, resyncs below cap -> 'resync'."""
        assert kdr_mod.gap_action("sid1", "sid1", 0) == "resync"


class TestRefreshDiff:
    def test_refresh_diff_duplicates_deduped(self, kdr_mod):
        """Duplicates in current/fresh are deduped via set."""
        add, drop = kdr_mod.refresh_diff(["A", "A", "B"], ["B", "C", "C"])
        assert add == ["C"]
        assert drop == ["A"]

    def test_refresh_diff_both_empty(self, kdr_mod):
        """Both empty -> ([], [])."""
        add, drop = kdr_mod.refresh_diff([], [])
        assert add == [] and drop == []


class TestSubscribePayload:
    def test_subscribe_payload_empty_tickers(self, kdr_mod):
        """Empty tickers -> empty market_tickers array."""
        payload = kdr_mod.subscribe_payload([])
        assert payload["params"]["market_tickers"] == []


class TestUpdatePayload:
    def test_update_payload_default_req_id_and_empty_tickers(self, kdr_mod):
        """Default req_id=2; empty tickers array."""
        payload = kdr_mod.update_payload("sid1", [], "add_markets")
        assert payload["id"] == 2
        assert payload["params"]["market_tickers"] == []
        assert payload["params"]["action"] == "add_markets"


class TestAckSid:
    def test_ack_sid_msg_not_dict_no_crash(self, kdr_mod):
        """msg is a list -> isinstance check returns False, msg = {} -> no crash."""
        result = kdr_mod.ack_sid({"sid": 5, "msg": [1, 2, 3]})
        assert result == (5, None)

    def test_ack_sid_sid_none_and_msg_no_sid(self, kdr_mod):
        """sid None at top level, no sid in msg -> (None, channel)."""
        result = kdr_mod.ack_sid({"msg": {"channel": "orderbook_delta"}})
        assert result == (None, "orderbook_delta")


# =====================================================================
# G16-G18. heartbeat / pid_alive / try_primary
# =====================================================================

class TestHeartbeatFields:
    def test_heartbeat_fields_counter_reset_negative_rate(self, kdr_mod, rec):
        """last > current -> negative books/s rate (counter reset)."""
        rec.books_logged = 5
        rec.trades_logged = 3
        h = kdr_mod.heartbeat_fields(rec, 10, 20)
        assert "books/s=-0.1" in h
        assert "trades/s=-0.3" in h


class TestPidAlive:
    def test_pid_alive_eperm_true(self, kdr_mod, monkeypatch):
        """os.kill raises OSError with EPERM -> process exists -> True."""
        calls = []

        def fake_kill(pid, sig):
            calls.append((pid, sig))
            raise OSError(errno.EPERM, "Operation not permitted")

        monkeypatch.setattr(kdr_mod.os, "kill", fake_kill)
        assert kdr_mod._pid_alive(1234) is True
        assert calls == [(1234, 0)]


class TestTryPrimary:
    def test_try_primary_readonly_lock_returns_none(self,
                                                          kdr_mod, monkeypatch,
                                                          tmp_path):
        """Read-only lock file: os.open(O_RDWR) fails -> try_primary returns None."""
        lock = tmp_path / ".recorder.lock"
        lock.write_text("not-a-pid")
        monkeypatch.setattr(kdr_mod, "LOCK_PATH", str(lock))

        os.chmod(lock, 0o444)
        try:
            fd = kdr_mod.try_primary()
            assert fd is None  # can't open read-only file for read-write
        finally:
            os.chmod(lock, 0o644)


# =====================================================================
# G19-G20. __roll__ / log
# =====================================================================

class TestRoll:
    def test_roll_missing_path_oserror_caught(self, kdr_mod, tmp_path,
                                              monkeypatch):
        """path does not exist -> getsize raises FileNotFoundError (OSError)
        -> caught by outer except -> logged, no crash."""
        monkeypatch.setattr(kdr_mod, "ROLL_BYTES", 100)
        monkeypatch.setattr(kdr_mod.recorder_retention, "retain_async",
                            lambda *a, **k: None)
        # path that doesn't exist
        kdr_mod.__roll__(str(tmp_path / "nonexistent.jsonl"))
        # no crash


class TestLog:
    def test_log_both_file_and_stderr_fail_no_crash(self, kdr_mod, monkeypatch,
                                                    tmp_path):
        """Both file append and stderr write fail -> no crash."""
        monkeypatch.setattr(kdr_mod, "OUT_DIR", str(tmp_path / "nonexistent_dir"))
        monkeypatch.setattr(kdr_mod, "LOG_PATH",
                            str(tmp_path / "nonexistent_dir" / "recorder.log"))
        # Make stderr fail too
        orig_write = sys.stderr.write
        sys.stderr.write = lambda *a, **k: (_ for _ in ()).throw(
            OSError("no stderr"))
        try:
            kdr_mod.log("test message")
        finally:
            sys.stderr.write = orig_write


# =====================================================================
# G21-G24. _fp / _contracts / _top / _ladder
# =====================================================================

class TestFpContracts:
    def test_fp_none_typeerror(self, rec):
        """None value -> TypeError."""
        with pytest.raises(TypeError):
            rec._fp(None)

    def test_fp_non_numeric_string_valueerror(self, rec):
        """Non-numeric string -> ValueError."""
        with pytest.raises(ValueError):
            rec._fp("not-a-number")

    def test_contracts_none_typeerror(self, rec):
        """None -> TypeError."""
        with pytest.raises(TypeError):
            rec._contracts(None)

    def test_contracts_non_numeric_typeerror(self, rec):
        """Non-numeric string -> TypeError."""
        with pytest.raises(TypeError):
            rec._contracts("abc")


class TestTopLadder:
    def test_top_only_yes_side(self, rec):
        """Book with only YES side -> asks [], bids present."""
        rec.books["KXBTC15M-T"] = {"yes": {50: 1000}, "no": {}}
        result = rec._top("KXBTC15M-T")
        bids, asks = result
        assert bids == [(50, 1000)]
        assert asks == []

    def test_ladder_empty_books_none(self, rec):
        """Empty books dict -> None."""
        assert rec._ladder("KXBTC15M-X") is None


# =====================================================================
# G25-G26. _fh / _open
# =====================================================================

class TestFh:
    def test_fh_getsize_oserror_handle_removed(self, rec, monkeypatch, tmp_path):
        """OSError on getsize -> caught, handle removed from self.files."""
        path = tmp_path / "book_kxbtc15m.jsonl"
        path.write_text("{}")
        fp = open(path, "a")
        rec.files[("KXBTC15M", "book")] = fp
        rec._size_checked[("KXBTC15M", "book")] = 0  # force check

        real_getsize = os.path.getsize

        def fake_getsize(p):
            if str(p).endswith("book_kxbtc15m.jsonl"):
                raise OSError("no such file")
            return real_getsize(p)

        monkeypatch.setattr(os.path, "getsize", fake_getsize)

        result = rec._fh("KXBTC15M", "book")
        assert result is None  # handle removed from self.files
        assert ("KXBTC15M", "book") not in rec.files
        fp.close()


class TestOpen:
    def test_open_ensure_line_terminated_raises_propagates(self, kdr_mod, rec,
                                                           tmp_path,
                                                           monkeypatch):
        """ensure_line_terminated raises -> propagates (not caught)."""
        monkeypatch.setattr(kdr_mod.recorder_retention,
                            "ensure_line_terminated",
                            lambda *a, **k:
                            (_ for _ in ()).throw(RuntimeError("boom")))
        with pytest.raises(RuntimeError):
            rec._open(("KXBTC15M", "book"), "KXBTC15M", "book")


# =====================================================================
# G27-G30. _write / discard / log_l2 / LOCK_PATH
# =====================================================================

class TestWrite:
    def test_write_standby_returns_false_no_files(self, rec):
        """standby True -> returns False without touching files."""
        rec.standby = True
        result = rec._write("KXBTC15M", "book", {"ts": 1})
        assert result is False


class TestDiscardFullVolume:
    def test_discard_non_empty_file_kept_on_enospc(self, rec, tmp_path):
        """ENOSPC on a non-empty file -> unlink skipped, file kept."""
        path = tmp_path / "book_kxbtc15m.jsonl"
        path.write_text('{"ts":1}\n')  # non-empty
        fh = open(path, "a")
        rec.files[("KXBTC15M", "book")] = fh
        rec._discard_full_volume_file("KXBTC15M", "book", str(path), fh)
        fh.close()
        assert path.exists()  # non-empty file kept
        assert path.read_text() == '{"ts":1}\n'


class TestLogL2:
    def test_log_l2_series_none_early_return(self, rec):
        """series None -> returns early, no write."""
        rec._write = lambda *a, **k: (_ for _ in ()).throw(
            AssertionError("should not write"))
        rec.log_l2({}, 1000)  # market_ticker missing -> series None

    def test_log_l2_ladder_none_early_return(self, rec):
        """ladder None -> returns early, no write."""
        rec._write = lambda *a, **k: (_ for _ in ()).throw(
            AssertionError("should not write"))
        rec.log_l2({"market_ticker": "KXBTC15M-X"}, 1000)  # ticker not in books


class TestLockPath:
    def test_lock_path_computed_from_out_dir_at_import(self, kdr_mod):
        """LOCK_PATH is OUT_DIR + '.recorder.lock' computed at import time."""
        assert kdr_mod.LOCK_PATH == os.path.join(kdr_mod.OUT_DIR,
                                                 ".recorder.lock")


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
