#!/usr/bin/env python3
"""GAP61-16: scripts/perps_forward_recorder.py - perps forward recorder contract.

Pure logic with mocked HTTP/time/file I/O. Tests use tmp paths and fake
get_json/time/urlopen; no live network, keys, services, or repo data.

Covered:
  * bbo: max bid / min ask, empty or missing sides -> (None, None),
    one-sided keeps the present side
  * fts: strict "%Y-%m-%dT%H:%M:%SZ" UTC parse to epoch, invalid -> ValueError
  * annualization_factor: 8h -> 1095.0, 1h -> 8760.0, and the documented
    fallbacks (single/empty rows, zero gap, unsorted rows, malformed time)
    all give ANN_FACTOR_DEFAULT (1095.0)
  * get_json: parses JSON, sets the recorder User-Agent/Accept and a 15s
    timeout, and propagates urlopen errors (main() is what catches them)
  * log: appends a UTC-timestamped line
  * __roll__: active -> .1, existing .1-.5 shift to .2-.6, no rotation below
    the cap, missing file is a no-op, and retain_async receives the family
    root (the active path) - the contract recorder_retention.retain documents
    ("The segments define the family"; the active file is absent mid-rotation)
  * main() one cycle: the full record (funding_latest, annualized rate +
    factor, perp bid/ask/mid, spot, basis, cum_short_carry), the pid file,
    the started log line, and funding dedupe across cycles (cum_short_carry
    does not double-count)
  * main() failure paths: a failed funding and/or spot pull is logged and
    omitted from the record (never fabricated) while the sides that did
    answer are still recorded; empty funding rows are not an error
  * main() rotation: with a tiny cap the pre-existing active file is rotated
    to .1 before the new record is appended, and retain_async is called with
    the family root

DRY-only: pure/mocked fixtures, no live network/keys/services.
No production edits.
"""

from __future__ import annotations

import json
import os
import re
import sys
import time as _real_time
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "scripts"))

import perps_forward_recorder as P  # noqa: E402

NOW = 1796256030.0  # 30s after the newest funding row used below
NEWEST = "2026-12-03T00:00:00Z"  # 1796256000
OLDER = "2026-12-02T16:00:00Z"  # 1796227200, exactly 8h before NEWEST
FUND_ROWS = [
    {"funding_time": NEWEST, "funding_rate": 0.0001, "mark_price": 5.0},
    {"funding_time": OLDER, "funding_rate": 0.0002, "mark_price": 4.9},
]
ORDERBOOK = {"orderbook": {"bids": [["5.00", 1], ["4.99", 2]], "asks": [["5.10", 1]]}}
SPOT = {"data": {"amount": "50000.0"}}


class FakeTime:
    """Delegates strftime/gmtime to the real module; fixes time()/sleep()."""

    def __init__(self, now, stop_after_sleeps=1):
        self.now = now
        self.sleeps = 0
        self.stop_after = stop_after_sleeps

    def __getattr__(self, name):
        return getattr(_real_time, name)

    def time(self):
        return self.now

    def sleep(self, seconds):
        self.sleeps += 1
        if self.sleeps > self.stop_after:
            raise StopIteration


def _install_time(monkeypatch, now=NOW, stop_after_sleeps=1):
    fake = FakeTime(now, stop_after_sleeps)
    monkeypatch.setattr(P, "time", fake)
    return fake


def _install_get_json(monkeypatch, handler):
    monkeypatch.setattr(P, "get_json", handler)
    return handler


def _routes(funding=None, orderbook=None, spot=None, fail=()):
    """Build a get_json dispatcher from per-URL overrides / failures."""
    funding = FUND_ROWS if funding is None else funding
    orderbook = ORDERBOOK if orderbook is None else orderbook
    spot = SPOT if spot is None else spot

    def handler(url):
        if "funding_rates" in url:
            if url in fail:
                raise OSError("fund down")
            return {"funding_rates": funding}
        if "/orderbook" in url:
            if url in fail:
                raise OSError("ob down")
            return orderbook
        if "coinbase" in url:
            if url in fail:
                raise OSError("spot down")
            return spot
        raise AssertionError("unexpected URL: %r" % (url,))

    return handler


@pytest.fixture(autouse=True)
def _tmp_paths(tmp_path, monkeypatch):
    monkeypatch.setattr(P, "OUT", str(tmp_path / "out.jsonl"))
    monkeypatch.setattr(P, "PIDF", str(tmp_path / "recorder.pid"))
    monkeypatch.setattr(P, "LOG", str(tmp_path / "recorder.log"))
    monkeypatch.setattr(P, "ROLL_BYTES", 10**9)
    return tmp_path


def _records():
    path = Path(P.OUT)
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip]


def _log_lines():
    path = Path(P.LOG)
    return path.read_text().splitlines() if path.exists() else []


# ---------------------------------------------------------------------------
# bbo
# ---------------------------------------------------------------------------


class TestBbo:
    def test_returns_max_bid_and_min_ask(self):
        assert P.bbo(ORDERBOOK["orderbook"]) == (5.0, 5.1)

    def test_empty_sides_return_none(self):
        assert P.bbo({"bids": [], "asks": []}) == (None, None)

    def test_missing_keys_return_none(self):
        assert P.bbo({}) == (None, None)

    def test_one_sided_book_keeps_the_present_side(self):
        assert P.bbo({"bids": [["5.00", 1]]}) == (5.0, None)
        assert P.bbo({"asks": [["5.10", 1]]}) == (None, 5.1)


# ---------------------------------------------------------------------------
# fts
# ---------------------------------------------------------------------------


class TestFts:
    def test_parses_utc_timestamp_to_epoch(self):
        assert P.fts(NEWEST) == 1796256000.0

    def test_malformed_timestamp_raises_value_error(self):
        with pytest.raises(ValueError):
            P.fts("not-a-time")


# ---------------------------------------------------------------------------
# annualization_factor
# ---------------------------------------------------------------------------


class TestAnnualizationFactor:
    def test_8h_interval_gives_1095(self):
        rows = [
            {"funding_time": "2026-12-03T08:00:00Z"},
            {"funding_time": "2026-12-03T00:00:00Z"},
        ]
        assert P.annualization_factor(rows) == 1095.0

    def test_1h_interval_gives_8760(self):
        rows = [
            {"funding_time": "2026-12-03T01:00:00Z"},
            {"funding_time": "2026-12-03T00:00:00Z"},
        ]
        assert P.annualization_factor(rows) == 8760.0

    @pytest.mark.parametrize(
        "rows",
        [
            [],  # empty
            [{"funding_time": NEWEST}],  # single row: no gap
            [
                {"funding_time": NEWEST},
                {"funding_time": NEWEST},  # zero gap
            ],
            [
                {"funding_time": NEWEST},
                {"funding_time": "2026-12-04T00:00:00Z"},  # unsorted: negative gap
            ],
            [
                {"funding_time": "not-a-time"},
                {"funding_time": NEWEST},  # malformed timestamp
            ],
        ],
        ids=["empty", "single", "zero-gap", "unsorted", "bad-time"],
    )
    def test_degenerate_rows_fall_back_to_1095(self, rows):
        assert P.annualization_factor(rows) == P.ANN_FACTOR_DEFAULT


# ---------------------------------------------------------------------------
# get_json
# ---------------------------------------------------------------------------


class TestGetJson:
    def test_parses_json_and_sets_headers_and_timeout(self, monkeypatch):
        captured = {}

        class Resp:
            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def read(self):
                return b'{"ok": true}'

        def fake_urlopen(req, timeout=None):
            captured["url"] = req.full_url
            captured["ua"] = req.get_header("User-agent")
            captured["accept"] = req.get_header("Accept")
            captured["timeout"] = timeout
            return Resp()

        monkeypatch.setattr(P.urllib.request, "urlopen", fake_urlopen)
        assert P.get_json("http://example.test/x") == {"ok": True}
        assert captured["url"] == "http://example.test/x"
        assert captured["ua"] == "perps-forward-recorder/1.0"
        assert captured["accept"] == "application/json"
        assert captured["timeout"] == 15

    def test_propagates_urlopen_errors(self, monkeypatch):
        def boom(*args, **kwargs):
            raise OSError("net down")

        monkeypatch.setattr(P.urllib.request, "urlopen", boom)
        with pytest.raises(OSError):
            P.get_json("http://example.test/x")


# ---------------------------------------------------------------------------
# log
# ---------------------------------------------------------------------------


class TestLog:
    def test_appends_a_utc_timestamped_line(self):
        P.log("hello world")
        line = Path(P.LOG).read_text().strip()
        assert re.match(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z hello world$", line)


# ---------------------------------------------------------------------------
# __roll__
# ---------------------------------------------------------------------------


class TestRoll:
    def _fake_retention(self, monkeypatch, calls):
        fake = type(
            "R",
            (),
            {"retain_async": staticmethod(lambda path, log=None: calls.append(path))},
        )()
        monkeypatch.setitem(sys.modules, "recorder_retention", fake)
        return calls

    def test_rotates_active_to_dot1_and_shifts_existing(self, tmp_path, monkeypatch):
        out = tmp_path / "big.jsonl"
        out.write_text("ACTIVE\n" + "X" * 100)
        for i in range(1, 6):
            (tmp_path / f"big.jsonl.{i}").write_text("SEG%d\n" % i)
        monkeypatch.setattr(P, "ROLL_BYTES", 10)
        calls = self._fake_retention(monkeypatch, [])

        P.__roll__(str(out))

        assert not out.exists()
        assert (tmp_path / "big.jsonl.1").read_text().startswith("ACTIVE\n")
        for i in range(1, 6):
            assert (tmp_path / f"big.jsonl.{i + 1}").read_text() == "SEG%d\n" % i
        assert calls == [str(out)]  # family root, not .1

    def test_no_rotation_below_cap(self, tmp_path, monkeypatch):
        out = tmp_path / "small.jsonl"
        out.write_text("SMALL\n")
        monkeypatch.setattr(P, "ROLL_BYTES", 10**9)
        calls = self._fake_retention(monkeypatch, [])

        P.__roll__(str(out))

        assert out.exists()
        assert out.read_text() == "SMALL\n"
        assert calls == []

    def test_missing_file_is_a_noop(self, tmp_path, monkeypatch):
        monkeypatch.setattr(P, "ROLL_BYTES", 10)
        calls = self._fake_retention(monkeypatch, [])
        P.__roll__(str(tmp_path / "nope.jsonl"))  # must not raise
        assert calls == []


# ---------------------------------------------------------------------------
# main() - one happy cycle
# ---------------------------------------------------------------------------


class TestMainHappyCycle:
    def test_records_all_fields_and_pid(self, tmp_path, monkeypatch):
        _install_time(monkeypatch, NOW, stop_after_sleeps=0)
        _install_get_json(monkeypatch, _routes())

        with pytest.raises(StopIteration):
            P.main()

        recs = _records()
        assert len(recs) == 1
        rec = recs[0]
        assert rec["cycle"] == 1
        assert rec["recv_ts"] == NOW
        assert rec["funding_latest"] == {
            "funding_time": NEWEST,
            "funding_rate": 0.0001,
            "mark_price": 5.0,
        }
        assert rec["annualization_factor"] == 1095.0
        assert rec["annualized_funding_rate"] == pytest.approx(0.1095)
        assert (rec["perp_bid"], rec["perp_ask"], rec["perp_mid"]) == (5.0, 5.1, 5.05)
        assert rec["spot"] == 50000.0
        # basis = (perp_mid * SCALE - spot) / spot = (50500 - 50000) / 50000
        assert rec["basis"] == pytest.approx(0.01)
        # only the newest row is inside the start-60s window
        assert rec["cum_short_carry"] == pytest.approx(0.0001)
        assert Path(P.PIDF).read_text().strip() == str(os.getpid())
        assert any("recorder started" in ln for ln in _log_lines())
        assert any("pulls_ok=funding+orderbook+spot" in ln for ln in _log_lines())

    def test_dedupes_funding_rows_across_cycles(self, tmp_path, monkeypatch):
        _install_time(monkeypatch, NOW, stop_after_sleeps=1)
        _install_get_json(monkeypatch, _routes())

        with pytest.raises(StopIteration):
            P.main()

        recs = _records()
        assert [r["cycle"] for r in recs] == [1, 2]
        # the same funding times must not be counted twice
        assert recs[0]["cum_short_carry"] == pytest.approx(0.0001)
        assert recs[1]["cum_short_carry"] == pytest.approx(0.0001)


# ---------------------------------------------------------------------------
# main() - failure and malformed-input paths
# ---------------------------------------------------------------------------


class TestMainFailures:
    def test_failed_pulls_are_logged_and_omitted_never_fabricated(
        self, tmp_path, monkeypatch
    ):
        _install_time(monkeypatch, NOW, stop_after_sleeps=0)
        _install_get_json(
            monkeypatch,
            _routes(fail={P.FUND_URL, P.SPOT_URL}),
        )

        with pytest.raises(StopIteration):
            P.main()

        rec = _records()[0]
        assert (rec["perp_bid"], rec["perp_ask"], rec["perp_mid"]) == (5.0, 5.1, 5.05)
        assert "funding_latest" not in rec
        assert "spot" not in rec
        assert "basis" not in rec
        assert rec["cum_short_carry"] == 0.0
        log = "\n".join(_log_lines())
        assert "funding pull failed" in log
        assert "spot pull failed" in log
        assert "pulls_ok=orderbook" in log

    def test_empty_funding_rows_is_not_an_error(self, tmp_path, monkeypatch):
        _install_time(monkeypatch, NOW, stop_after_sleeps=0)
        _install_get_json(
            monkeypatch, _routes(funding=[])
        )

        with pytest.raises(StopIteration):
            P.main()

        rec = _records()[0]
        assert "funding_latest" not in rec
        assert "annualized_funding_rate" not in rec
        assert rec["spot"] == 50000.0
        assert rec["basis"] == pytest.approx(0.01)
        assert not any("pull failed" in ln for ln in _log_lines())


# ---------------------------------------------------------------------------
# main() - rotation before append
# ---------------------------------------------------------------------------


class TestMainRotation:
    def test_rotates_output_before_appending_the_new_record(
        self, tmp_path, monkeypatch
    ):
        out = Path(P.OUT)
        out.write_text("PRE\n" + "Y" * 100 + "\n")  # > cap
        monkeypatch.setattr(P, "ROLL_BYTES", 10)
        calls = []
        fake = type(
            "R",
            (),
            {"retain_async": staticmethod(lambda path, log=None: calls.append(path))},
        )()
        monkeypatch.setitem(sys.modules, "recorder_retention", fake)

        _install_time(monkeypatch, NOW, stop_after_sleeps=0)
        _install_get_json(monkeypatch, _routes())

        with pytest.raises(StopIteration):
            P.main()

        assert (tmp_path / "out.jsonl.1").read_text().startswith("PRE\n")
        recs = _records()
        assert len(recs) == 1
        assert recs[0]["cycle"] == 1
        assert calls == [str(out)]  # retain_async got the family root