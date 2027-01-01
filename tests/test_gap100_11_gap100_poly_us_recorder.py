#!/usr/bin/env python3
"""GAP100-11: scripts/poly_us_recorder.py audit (DRY-only, pure/mocked).

DELTA, not a duplicate: tests/test_gap64_10_gap64_poly_us_recorder.py (283 lines)
already pins fetch_page basics, discover_slugs (pagination/skip/dedupe/max-pages/
priority), clock_slugs, gap_fields, write_snapshot, apply_book (MagicMock stream,
plain-string px via a side effect) and resync_book (mocked fetch_book/apply_book).
This file covers only what that file does NOT reach, for the six named symbols:

  * log: the exact UTC ISO-8601 format string and message passthrough (stubbed
    time module asserting the format), order preserved across calls, and a
    real-clock check that the emitted stamp is current UTC (gmtime, not local).
  * note_rest: counter monotonic vs the windowed list, pruning only strictly
    older than 60s (the exactly-60s boundary is RETAINED), and the counter
    keeping its total while the list is pruned.
  * fetch_page: missing "markets" key / null -> [] (not KeyError/None), utf-8
    decoding preserves non-ASCII (source uses a unicode escape, not a raw byte)capes), note_rest called
    exactly once per page, the exact query string + User-Agent + timeout, and
    one labeled characterization: a non-list "markets" document is returned
    verbatim (no list enforcement).
  * fetch_book: marketData returned when present; the WHOLE payload returned
    when marketData is absent OR empty (the `or` fallback, pinned); URL
    <MARKETS_URL>/<slug>/book; timeout 30; the real note_rest counter +1.
  * apply_book with a REAL PolyStream (auto_start=False: no thread, no network)
    and the venue's real amount-dict shape {"px": {"value": ...}} - the
    existing test used plain strings through a MagicMock side effect, which
    masks the real contract: bids sorted desc / asks asc, malformed levels
    (missing qty, missing px, non-numeric px/qty, plain-string px) skipped,
    a prior book for the same slug fully replaced, empty/missing keys -> empty
    lists + BBO None/None, updated_at set on both and recent.
  * resync_book: empty slug list short-circuits with 0 and ZERO fetch calls;
    FALSY books ({} / None) are skipped and not counted while a TRUTHY book
    with empty ladders is valid and gets counted/landed (measured, not assumed),
    and a raising fetch is logged per slug; mixed results count only successes,
    log the REST_SYNC totals line, and really land the good book on the stream.
"""

from __future__ import annotations

import datetime
import json
import re
import sys
import time
from pathlib import Path
from unittest.mock import MagicMock

import pytest

_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_ROOT / "scripts"))
sys.path.insert(0, str(_ROOT))

import poly_us_recorder as MOD  # noqa: E402
import poly_us_stream  # noqa: E402


# --- helpers ----------------------------------------------------------------


class _Resp:
    """Context-manager stand-in for the urllib response object."""

    def __init__(self, payload):
        self._payload = payload

    def read(self):
        return json.dumps(self._payload).encode("utf-8")

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def _patch_urlopen(monkeypatch, payload, calls=None):
    if calls is None:
        calls = []

    def fake_urlopen(req, timeout=None):
        calls.append((req, timeout))
        return _Resp(payload)

    monkeypatch.setattr(MOD.urllib.request, "urlopen", fake_urlopen)
    return calls


class _FakeTime:
    """Fixed time stand-in for poly_us_recorder's module-level `time`."""

    def __init__(self, now=1000.0, stamp="2026-12-04T23:30:00Z"):
        self.now = now
        self._stamp = stamp
        self._tm = time.struct_time((2026, 12, 4, 23, 30, 0, 3, 338, 0))

    def time(self):
        return self.now

    def gmtime(self, t=None):
        return self._tm

    def strftime(self, fmt, tm):
        # Pinning the format string: if log ever switches layout this fails
        # loudly instead of silently drifting the timestamp.
        assert fmt == "%Y-%m-%dT%H:%M:%SZ", fmt
        return self._stamp


def _book(bids, offers):
    return {"bids": bids, "offers": offers}


@pytest.fixture(autouse=True)
def _clean_rest(monkeypatch):
    monkeypatch.setattr(MOD, "_rest_calls", 0)
    monkeypatch.setattr(MOD, "_rest_times", [])


@pytest.fixture
def stream():
    # auto_start=False and no credentials: no thread, no network, but the real
    # caches, locks, _amount_float/_safe_float and dataclasses.
    return poly_us_stream.PolyStream()


# --- log --------------------------------------------------------------------


def test_log_format_is_utc_iso8601_plus_message(monkeypatch, capsys):
    monkeypatch.setattr(MOD, "time", _FakeTime(stamp="2026-12-04T23:30:00Z"))
    MOD.log("discovery done")
    out = capsys.readouterr()
    assert out.out == "2026-12-04T23:30:00Z discovery done\n"
    assert out.err == ""


def test_log_preserves_order_and_stamps_every_line(monkeypatch, capsys):
    monkeypatch.setattr(MOD, "time", _FakeTime())
    for i in range(3):
        MOD.log("line %d" % i)
    lines = capsys.readouterr().out.splitlines()
    assert lines == ["2026-12-04T23:30:00Z line %d" % i for i in range(3)]


def test_log_timestamp_is_current_utc_not_local(monkeypatch, capsys):
    # Real clock: the stamp must parse to ~now in UTC, which is what makes
    # gmtime() (UTC) distinguishable from localtime() on a non-UTC host.
    MOD.log("tick")
    stamp = capsys.readouterr().out.split(" ", 1)[0]
    parsed = datetime.datetime.fromisoformat(stamp.replace("Z", "+00:00"))
    assert parsed.tzinfo is not None
    assert abs(parsed.timestamp() - time.time()) < 5


# --- note_rest --------------------------------------------------------------


def test_note_rest_counts_and_records_one_timestamp(monkeypatch):
    monkeypatch.setattr(MOD, "time", _FakeTime(now=1000.0))
    MOD.note_rest()
    assert MOD._rest_calls == 1
    assert MOD._rest_times == [1000.0]


def test_note_rest_prunes_only_strictly_older_than_60s(monkeypatch):
    clock = _FakeTime(now=1000.0)
    monkeypatch.setattr(MOD, "time", clock)
    MOD.note_rest()                      # t=1000
    clock.now = 1030.0
    MOD.note_rest()                      # t=1030
    assert MOD._rest_times == [1000.0, 1030.0]
    clock.now = 1061.0                   # 61s after the first, 31s after second
    MOD.note_rest()
    assert MOD._rest_times == [1030.0, 1061.0]
    assert MOD._rest_calls == 3


def test_note_rest_exactly_60s_is_retained(monkeypatch):
    # The prune uses `now - first > 60`, so a 60.0s-old entry is kept.
    # Pinned boundary: changing it to >= would silently drop a live sample.
    clock = _FakeTime(now=1000.0)
    monkeypatch.setattr(MOD, "time", clock)
    MOD.note_rest()
    clock.now = 1060.0
    MOD.note_rest()
    assert MOD._rest_times == [1000.0, 1060.0]
    assert MOD._rest_calls == 2


def test_note_rest_counter_is_monotonic_across_pruning(monkeypatch):
    clock = _FakeTime(now=1000.0)
    monkeypatch.setattr(MOD, "time", clock)
    for _ in range(5):
        clock.now += 61.0
        MOD.note_rest()
    # list holds only the newest, the counter does not go back.
    assert len(MOD._rest_times) == 1
    assert MOD._rest_times == [clock.now]
    assert MOD._rest_calls == 5


# --- fetch_page -------------------------------------------------------------


def test_fetch_page_missing_markets_key_returns_empty_list(monkeypatch):
    _patch_urlopen(monkeypatch, {"ok": True})
    assert MOD.fetch_page(0) == []


def test_fetch_page_null_markets_returns_empty_list(monkeypatch):
    _patch_urlopen(monkeypatch, {"markets": None})
    assert MOD.fetch_page(0) == []


def test_fetch_page_decodes_utf8_not_ascii(monkeypatch):
    # Non-ASCII in the payload must survive: the source decodes utf-8, and a
    # latin-1/ascii decode would raise or mangle it.
    payload = {"markets": [{"slug": "cpc-btc-updown-15m-2026-12-04-0000z",
                           "question": "caf\u00e9 - na\u00efve"}]}
    _patch_urlopen(monkeypatch, payload)
    out = MOD.fetch_page(0)
    assert out[0]["question"] == "caf\u00e9 - na\u00efve"
    assert out[0]["slug"] == "cpc-btc-updown-15m-2026-12-04-0000z"


def test_fetch_page_calls_note_rest_once(monkeypatch):
    _patch_urlopen(monkeypatch, {"markets": []})
    note = MagicMock()
    monkeypatch.setattr(MOD, "note_rest", note)
    MOD.fetch_page(0)
    note.assert_called_once_with()
    assert MOD._rest_calls == 0  # the mock replaced the real counter


def test_fetch_page_exact_query_user_agent_and_timeout(monkeypatch):
    calls = _patch_urlopen(monkeypatch, {"markets": []})
    MOD.fetch_page(7)
    (req, timeout), = calls
    assert req.full_url == (
        "%s?closed=false&categories=crypto&limit=%d&offset=7"
        % (MOD.MARKETS_URL, MOD.PAGE_LIMIT)
    )
    assert req.get_header("User-agent") == "poly-us-recorder/1"
    assert timeout == 30


def test_fetch_page_non_list_markets_document_returned_verbatim(monkeypatch):
    """Characterization (not a blessed contract): there is no list enforcement,
    so a non-list "markets" value passes through. discover_slugs would then
    iterate it as if it were a sequence. When a type check is added this must
    be flipped to expect None/[]."""
    _patch_urlopen(monkeypatch, {"markets": "not-a-list"})
    assert MOD.fetch_page(0) == "not-a-list"


# --- fetch_book -------------------------------------------------------------


def test_fetch_book_returns_marketdata_when_present(monkeypatch):
    md = {"bids": [], "offers": []}
    _patch_urlopen(monkeypatch, {"marketData": md, "extra": 1})
    assert MOD.fetch_book("s1") == md


def test_fetch_book_falls_back_to_whole_payload_when_marketdata_absent(monkeypatch):
    payload = {"slug": "s1", "other": 2}
    _patch_urlopen(monkeypatch, payload)
    assert MOD.fetch_book("s1") == payload


def test_fetch_book_falls_back_when_marketdata_is_empty_dict(monkeypatch):
    # `payload.get("marketData") or payload`: an empty dict is falsy, so the
    # whole payload is returned. Pinned; an `is not None` check would flip this.
    payload = {"marketData": {}, "slug": "s1"}
    _patch_urlopen(monkeypatch, payload)
    assert MOD.fetch_book("s1") == payload


def test_fetch_book_url_timeout_and_real_rest_count(monkeypatch):
    calls = _patch_urlopen(monkeypatch, {"marketData": {}})
    slug = "cpc-btc-updown-15m-2026-12-04-0000z"
    MOD.fetch_book(slug)
    (req, timeout), = calls
    assert req.full_url == "%s/%s/book" % (MOD.MARKETS_URL, slug)
    assert timeout == 30
    assert MOD._rest_calls == 1  # the real note_rest, not mocked


# --- apply_book (real stream, real amount-dict shape) ------------------------


def test_apply_book_real_shape_and_sorting(stream):
    MOD.apply_book(stream, "s1", _book(
        [{"px": {"value": "0.03"}, "qty": "30"},
         {"px": {"value": "0.05"}, "qty": "10"},
         {"px": {"value": "0.04"}, "qty": "20"}],
        [{"px": {"value": "0.07"}, "qty": "5"},
         {"px": {"value": "0.06"}, "qty": "15"}],
    ))
    ob = stream._orderbook["s1"]
    # bids descending, asks ascending, sizes preserved per level.
    assert [l.price for l in ob.yes_bids] == [0.05, 0.04, 0.03]
    assert [l.size for l in ob.yes_bids] == [10.0, 20.0, 30.0]
    assert [l.price for l in ob.yes_asks] == [0.06, 0.07]
    # NO side is never populated by a YES-side book.
    assert ob.no_bids == [] and ob.no_asks == []
    bbo = stream._bbo["s1"]
    assert (bbo.yes_bid, bbo.yes_ask) == (0.05, 0.06)


def test_apply_book_skips_malformed_levels(stream):
    MOD.apply_book(stream, "s1", _book(
        [{"px": {"value": "0.05"}, "qty": "10"},        # valid
         {"px": {"value": "0.04"}},                     # no qty -> skipped
         {"qty": "10"},                                 # no px -> skipped
         {"px": {"value": "abc"}, "qty": "10"},         # non-numeric px
         {"px": {"value": "0.06"}, "qty": "oops"},      # non-numeric qty
         {"px": "0.07", "qty": "10"},                   # plain string, not a dict
         ],
        [],
    ))
    assert [l.price for l in stream._orderbook["s1"].yes_bids] == [0.05]


def test_apply_book_replaces_prior_book_for_slug(stream):
    MOD.apply_book(stream, "s1", _book([{"px": {"value": "0.05"}, "qty": "10"}], []))
    MOD.apply_book(stream, "s1", _book([{"px": {"value": "0.09"}, "qty": "2"}], []))
    assert [l.price for l in stream._orderbook["s1"].yes_bids] == [0.09]
    assert stream._bbo["s1"].yes_bid == 0.09


def test_apply_book_empty_or_missing_keys(stream):
    MOD.apply_book(stream, "s1", {})
    ob = stream._orderbook["s1"]
    assert ob.yes_bids == [] and ob.yes_asks == []
    assert (stream._bbo["s1"].yes_bid, stream._bbo["s1"].yes_ask) == (None, None)
    assert stream._bbo["s1"].updated_at == ob.updated_at


def test_apply_book_sets_recent_updated_at(stream):
    before = time.time()
    MOD.apply_book(stream, "s1", _book([], []))
    after = time.time()
    ts = stream._bbo["s1"].updated_at
    assert before <= ts <= after
    assert ts == stream._orderbook["s1"].updated_at


# --- resync_book ------------------------------------------------------------


def test_resync_book_empty_slug_list_makes_no_calls(stream, monkeypatch):
    fetch = MagicMock(side_effect=AssertionError("must not fetch"))
    apply = MagicMock(side_effect=AssertionError("must not apply"))
    monkeypatch.setattr(MOD, "fetch_book", fetch)
    monkeypatch.setattr(MOD, "apply_book", apply)
    assert MOD.resync_book(stream, []) == 0
    fetch.assert_not_called()
    apply.assert_not_called()


def test_resync_book_skips_empty_dicts_none_and_logs_per_slug_failure(
        stream, monkeypatch, capsys):
    # Only a FALSY book is skipped: {"bids": [], "offers": []} is a truthy
    # dict, so it is a valid book and is counted/landed (measured, not assumed).
    books = {"s1": _book([{"px": {"value": "0.05"}, "qty": "1"}], []),
             "s2": {}, "s3": None}

    def fake_fetch(slug):
        if slug not in books:
            raise RuntimeError("boom")
        return books[slug]

    apply = MagicMock()
    monkeypatch.setattr(MOD, "fetch_book", fake_fetch)
    monkeypatch.setattr(MOD, "apply_book", apply)
    # s1 valid -> counted; s2/s3 falsy -> skipped; s4 raises -> logged.
    assert MOD.resync_book(stream, ["s1", "s2", "s3", "s4"]) == 1
    assert apply.call_count == 1
    assert apply.call_args.args[1] == "s1"
    out = capsys.readouterr().out
    assert "rest resync empty s2" in out
    assert "rest resync empty s3" in out
    assert "rest resync failed s4" in out
    # the mocked apply_book proves skipped/failed slugs are NOT applied:
    # exactly one apply, for the valid slug only.
    assert apply.call_count == 1
    assert apply.call_args.args[1] == "s1"


def test_resync_book_counts_only_successes_and_lands_the_good_book(
        stream, monkeypatch, capsys):
    books = {"s1": _book([{"px": {"value": "0.05"}, "qty": "1"}], [])}

    def fake_fetch(slug):
        if slug == "s2":
            raise RuntimeError("boom")
        return books[slug]

    monkeypatch.setattr(MOD, "fetch_book", fake_fetch)
    assert MOD.resync_book(stream, ["s1", "s2"]) == 1
    out = capsys.readouterr().out
    assert "rest resync failed s2" in out
    m = re.search(r"REST_SYNC slugs=(\d+) rest_ms=(\d+)", out)
    assert m is not None
    assert int(m.group(1)) == 1
    assert int(m.group(2)) >= 0
    # the good book really landed through the real apply_book
    assert stream._bbo["s1"].yes_bid == 0.05
    assert "s2" not in stream._bbo