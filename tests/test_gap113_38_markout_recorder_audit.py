#!/usr/bin/env python3
"""GAP113-38: DRY deep edge audit of markout_recorder.py (root module).

Prior coverage is already substantial and is NOT duplicated here:
- tests/test_gap107_22_gap107_markout_recorder_audit.py (47 tests): tier
  boundaries/malformed input, _markout_for sign/negative/unknown side,
  _lookup_mid_at_or_after empty/malformed/none, record_fill negative/zero/
  missing fields, tick malformed fill ts and None mids, cycle_summary
  mixed/all-None, _flush permission errors, thread safety, large inventory.
- tests/test_gap46_12_gap46_markout_recorder_contract.py (19 tests): the
  markout math contract, disabled paths, T+0 recording.
- tests/test_markout_recorder.py (11 tests): basic record/tick/summary/JSONL.

This file pins only edges those suites left open. Every test is a
characterization of CURRENT behavior, reported to MemPalace and deliberately
NOT fixed (test-only task, no production edits):

  P1  Inventory is keyed by the RAW side string and the sign is chosen from
      the lowered side, so "YES" and "yes" are separate positions that never
      net, and a padded side ("yes ") gets a 0.0 inventory key and no markout
      at all (the fill is recorded with no markout_T+0s).
  P2  A single malformed book mid in tick() (e.g. a non-numeric string) raises
      ValueError out of tick BEFORE the flush, so every fill recorded earlier
      in the process - including one whose T+0 markout was already computed -
      never reaches the JSONL log. The summary still counts it.
  P3  Non-finite prices are accepted and written as non-standard JSON tokens
      (NaN / Infinity / -Infinity), and the summary mean becomes NaN, because
      neither record_fill nor _flush rejects non-finite floats.
  P4  Non-numeric numeric fields (size / fill_price / book_mid_at_fill as
      strings) raise ValueError out of record_fill with no rejection or skip
      signal; the failure leaves no partial record, but it crashes the
      caller instead of being handled.
  P5  _flush advances _WRITTEN BEFORE writing and swallows every Exception,
      so ONE non-JSON value in any recorded field (here a set in order_id)
      permanently drops that entry AND every entry appended before the next
      successful flush - the summary still counts them, and a later fill is
      the only line written.
  P6  Negative depth_ticks map to "unknown" (there is no negative tier), so
      a negative depth is indistinguishable from missing data.
  P7  _depth_tier's fallback hardcodes the ">5" label: with configured tiers
      that do not include ">5" (e.g. "0,1,2,3-5"), depth 6 returns ">5", a
      label that is not in the configured tier list.

Probed and NOT pinned: the undocumented 1000-entry per-market _book_mids cap
does not starve markouts under the configured offsets (<=30s) because a fill's
markouts are computed within a few ticks, long before a 1000-entry window
rolls; pinning it would assert a consequence that does not occur.

Fixtures reload the module with patched config and a tmp JSONL path (no
network, keys, or services); the module is at the repo root, not scripts/.
ASCII-only, compile-clean.
"""

from __future__ import annotations

import importlib
import json
import math
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import config  # noqa: E402
import markout_recorder  # noqa: E402

DEFAULT_TIERS = "0,1,2,3-5,>5"


def _reject_constant(token):
    raise ValueError("non-standard JSON constant: %s" % token)


def _raw_log(m) -> str:
    p = m._LOG_FILE
    return p.read_text(encoding="utf-8") if p.exists() else ""


def _log_lines(m) -> list:
    return [json.loads(line) for line in _raw_log(m).splitlines() if line.strip()]


@pytest.fixture
def make_mr(monkeypatch, tmp_path):
    """Reload markout_recorder with enabled recording and a tmp log path."""

    def _make(tiers: str | None = None):
        monkeypatch.setattr(config, "MAKER_DEPTH_ENABLED", True, raising=False)
        monkeypatch.setattr(config, "MAKER_DEPTH_MARKOUT_OFFSETS_S", "0,1,5,30", raising=False)
        monkeypatch.setattr(config, "MAKER_DEPTH_DEPTH_TIERS", tiers or DEFAULT_TIERS, raising=False)
        monkeypatch.setattr(config, "MAKER_DEPTH_LATENCY_TIER", "T1", raising=False)
        monkeypatch.setattr(config, "MARKOUT_LOG_FILE", str(tmp_path / "markout.jsonl"), raising=False)
        m = importlib.reload(markout_recorder)
        m._LOG_FILE = tmp_path / "markout.jsonl"
        m._LOG.clear()
        m._WRITTEN = 0
        m._book_mids.clear()
        m._inventory.clear()
        return m

    return _make


# ---------------------------------------------------------------------------
# P1: inventory keyed by the raw side; no case folding, no netting
# ---------------------------------------------------------------------------

def test_p1_inventory_is_keyed_by_raw_side_and_padded_side_is_invisible(make_mr):
    mr = make_mr()
    mr.record_fill(market_id="M1", side="YES", size=3, fill_price=0.5, book_mid_at_fill=0.6)
    mr.record_fill(market_id="M1", side="yes", size=1, fill_price=0.5, book_mid_at_fill=0.6)
    mr.record_fill(market_id="M1", side="yes ", size=5, fill_price=0.5)

    inv = mr.cycle_summary()["maker_depth"]["inventory"]

    # three case/whitespace variants of one market position -> three keys
    assert inv == {"M1|YES": 3.0, "M1|yes": 1.0, "M1|yes ": 0.0}
    # the two real sides never net: 3 and 1 sit in separate keys
    assert inv["M1|YES"] + inv["M1|yes"] == 4.0
    # the padded side is unknown to the sign logic: 0.0 inventory and no markout
    assert "markout_T+0s" not in mr._LOG[-1]
    assert "markout_T+0s" in mr._LOG[0]  # the "YES" fill does get one
    assert mr._LOG[-1]["side"] == "yes "


# ---------------------------------------------------------------------------
# P2: one malformed book mid crashes tick and loses every pending fill
# ---------------------------------------------------------------------------

def test_p2_malformed_book_mid_crashes_tick_and_drops_pending_fills(make_mr):
    mr = make_mr()
    mr.record_fill(market_id="M1", side="yes", size=1, fill_price=0.5, book_mid_at_fill=0.6)
    assert _raw_log(mr) == ""  # record_fill does not flush; tick does

    with pytest.raises(ValueError):
        mr.tick({"M1": "not-a-number"})

    # the exception happens before _flush, so the recorded fill never lands
    assert _raw_log(mr) == ""
    # ...while the summary still counts it: 0 log lines vs 1 fill
    assert mr.cycle_summary()["maker_depth"]["fills"] == 1


# ---------------------------------------------------------------------------
# P3: non-finite prices become non-standard JSON and poison the summary
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    "price,token",
    [
        (float("nan"), "NaN"),
        (float("inf"), "-Infinity"),
        (float("-inf"), "Infinity"),
    ],
)
def test_p3_non_finite_prices_write_non_standard_json(make_mr, price, token):
    mr = make_mr()
    mr.record_fill(market_id="M1", side="yes", size=1, fill_price=price, book_mid_at_fill=0.6)
    mr.tick({"M1": 0.6})

    raw = _raw_log(mr)
    assert token in raw
    # RFC 8259 has no NaN/Infinity tokens; Python's json accepts them by default
    with pytest.raises(ValueError):
        json.loads(raw, parse_constant=_reject_constant)
    # the summary aggregates the non-finite value instead of rejecting it
    mean = mr.cycle_summary()["maker_depth"]["markouts"]["markout_T+0s"]["mean_adverse_cents"]
    assert math.isnan(mean) if math.isnan(price) else math.isinf(mean)


# ---------------------------------------------------------------------------
# P4: non-numeric numeric fields raise unguarded out of record_fill
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    "field,value",
    [
        ("size", "abc"),
        ("fill_price", "abc"),
        ("book_mid_at_fill", "abc"),
    ],
)
def test_p4_non_numeric_numeric_fields_raise_unguarded(make_mr, field, value):
    mr = make_mr()
    kwargs = dict(market_id="M1", side="yes", size=1, fill_price=0.5)
    kwargs[field] = value

    with pytest.raises(ValueError):
        mr.record_fill(**kwargs)

    # no partial entry was appended, but the caller gets a raw ValueError
    assert mr.cycle_summary()["maker_depth"]["fills"] == 0
    assert _raw_log(mr) == ""


# ---------------------------------------------------------------------------
# P5: one non-JSON value permanently drops that entry and all pending entries
# ---------------------------------------------------------------------------

def test_p5_non_json_entry_permanently_drops_pending_log_entries(make_mr):
    mr = make_mr()
    mr.record_fill(market_id="M1", side="yes", size=1, fill_price=0.5,
                   book_mid_at_fill=0.6, order_id={"a", "b"})  # not JSON-serializable
    mr.record_fill(market_id="M2", side="no", size=2, fill_price=0.4,
                   book_mid_at_fill=0.5, order_id="good-2")

    mr.tick({"M1": 0.6, "M2": 0.5})

    # _WRITTEN advanced before the write and the TypeError was swallowed:
    # both recorded fills are gone from the log while the summary counts them
    assert _raw_log(mr) == ""
    summary = mr.cycle_summary()["maker_depth"]
    assert summary["fills"] == 2

    # a later fill is written, but entries 1-2 are never recovered
    mr.record_fill(market_id="M3", side="yes", size=3, fill_price=0.3,
                   book_mid_at_fill=0.4, order_id="good-3")
    mr.tick({"M3": 0.5})

    lines = _log_lines(mr)
    assert len(lines) == 1
    assert lines[0]["order_id"] == "good-3"
    assert mr.cycle_summary()["maker_depth"]["fills"] == 3
    assert {line["order_id"] for line in lines} == {"good-3"}


# ---------------------------------------------------------------------------
# P6: negative depth ticks fall into "unknown" (no negative tier)
# ---------------------------------------------------------------------------

def test_p6_negative_depth_ticks_map_to_unknown(make_mr):
    mr = make_mr()
    assert mr._depth_tier(-1) == "unknown"
    assert mr._depth_tier(-100) == "unknown"
    assert mr._depth_tier(0) == "0"  # the nearest non-negative bucket is unchanged


# ---------------------------------------------------------------------------
# P7: the ">5" fallback label is hardcoded and may not be a configured tier
# ---------------------------------------------------------------------------

def test_p7_hardcoded_greater_than_fallback_is_not_a_configured_tier(make_mr):
    mr = make_mr(tiers="0,1,2,3-5")
    assert ">5" not in mr._DEPTH_TIERS
    # depth 6 has no configured bucket, but the fallback still emits ">5"
    assert mr._depth_tier(6) == ">5"
    assert mr._depth_tier(6) not in mr._DEPTH_TIERS