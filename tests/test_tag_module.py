"""Tests for the tagged-order probe's tag module and band extraction.

The lane that built tools/tag_module.py and tools/extract_band.py verified
them with functions embedded in the tool and run under __main__, so pytest
never collected them. These tests are the repo-native version of those four
claims, written against the public API so a regression in either tool fails
here rather than in a manual run.

The claim under test matters: AGENTS.md section 14 says a maker fill model
must reproduce a loser/winner asymmetry before its P&L is reported, and the
honest simulator currently reproduces 0.0 on the only both-outcomes
recorded window. The planted-asymmetry test below proves the extractor
RECOVERS a known asymmetry, which is what makes a future 0.0 result on real
data meaningful instead of ambiguous.
"""

import json
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "tools"))

import tag_module as tm  # noqa: E402
import extract_band as eb  # noqa: E402


def _row(**kw):
    base = {
        "ticker": "KXBTC15M-TEST",
        "ts_ms": 1_700_000_000_000,
        "price_dollars": "0.80",
        "side": "yes",
        "client_order_id": "coid-1",
    }
    base.update(kw)
    return base


def test_tag_roundtrip_byte_for_byte():
    """A tag survives a JSONL round-trip unchanged, and the row is otherwise intact."""
    tags = {}
    rec = _row()
    tag = tm.assign_tag_to_order(rec, tags)
    assert tag.startswith("tag:")
    line = json.dumps({**rec, "tag": tag})
    back = json.loads(line)
    assert back["tag"] == tag
    assert back["client_order_id"] == "coid-1"
    assert back["price_dollars"] == "0.80"


def test_tag_is_stable_for_the_same_order_across_snapshots():
    """The same client_order_id keeps ONE tag across snapshots (propagation)."""
    tags = {}
    first = tm.assign_tag_to_order(_row(ts_ms=1), tags)
    second = tm.assign_tag_to_order(_row(ts_ms=2), tags)
    third = tm.assign_tag_to_order(_row(ts_ms=3), tags)
    assert first == second == third


def test_distinct_orders_get_distinct_tags():
    tags = {}
    a = tm.assign_tag_to_order(_row(client_order_id="coid-a"), tags)
    b = tm.assign_tag_to_order(_row(client_order_id="coid-b"), tags)
    assert a != b


def test_tag_overhead_matches_the_design_estimate():
    """The design's claim is ~0.23 MB/min at 200 ops/s and a 20-byte tag."""
    out = tm.compute_tag_overhead(num_rows=1_000_000)
    assert out["bytes_per_row"] == 20
    mb_per_min = out["bytes_per_minute"] / (1024 * 1024)
    assert 0.20 < mb_per_min < 0.26, mb_per_min


def _trade_row(i, outcome, filled, tag):
    """A row in the extractor's documented contract: type=trade, a tag, a
    top-level price in cents, the outcome under raw.taker_outcome_side, and
    the filled flag."""
    return json.dumps(
        {
            "type": "trade",
            "ticker": "KXBTC15M-TEST",
            "ts_ms": 1_700_000_000_000 + i,
            "price": 80,
            "tag": tag,
            "filled": filled,
            "raw": {"taker_outcome_side": outcome},
        }
    )


def _tape_with_planted_asymmetry(loser_fill=0.96, winner_fill=0.84, n=40):
    """Build a tape where the LOSER side fills more often than the WINNER side."""
    lines = []
    n_loser_filled = int(round(n * loser_fill))
    n_winner_filled = int(round(n * winner_fill))
    for i in range(n):
        loser_filled = i < n_loser_filled
        winner_filled = i < n_winner_filled
        lines.append(_trade_row(i, "no", loser_filled, "tag:fixed-%d" % i))
        lines.append(_trade_row(i, "yes", winner_filled, "tag:fixed-w-%d" % i))
    return lines


def test_extractor_recovers_a_planted_asymmetry():
    """A planted fill|LOSER > fill|WINNER must come back out of the extractor."""
    tape = _tape_with_planted_asymmetry(loser_fill=0.96, winner_fill=0.84)
    result = eb.extract_maker_fill_band(tape)
    assert result["resolvable"] > 0, result
    buckets = result["buckets"]
    assert buckets, "no buckets produced"
    b = buckets[0]
    assert abs(b["fill_rate_loser"] - 0.96) < 0.03, b
    assert abs(b["fill_rate_winner"] - 0.84) < 0.03, b
    assert b["asymmetry"] > 0.05, b


def test_extractor_reports_zero_asymmetry_on_a_symmetric_tape():
    """A tape where both sides fill equally must yield asymmetry 0.0, not a fabricated edge."""
    tape = _tape_with_planted_asymmetry(loser_fill=0.90, winner_fill=0.90)
    result = eb.extract_maker_fill_band(tape)
    assert result["resolvable"] > 0, result
    b = result["buckets"][0]
    assert abs(b["fill_rate_loser"] - 0.90) < 0.03, b
    assert abs(b["fill_rate_winner"] - 0.90) < 0.03, b
    assert abs(b["asymmetry"]) < 1e-9, b
    assert abs(result["overall_asymmetry"]) < 1e-9, result