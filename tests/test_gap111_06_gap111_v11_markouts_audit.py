#!/usr/bin/env python3
"""GAP111-06 edge audit: tools/v11_markouts.py.

Existing coverage mapped first:
- tests/test_v11_markouts.py (26 tests): mid math, find_near_book
  (exact/within/outside/tie/empty), sign mapping, compute_markout computable
  and unmeasurable paths, aggregate counts/empty, CLI help (a no-op that never
  calls the CLI), build_book_index vs linear agreement, indexed vs linear
  compute_markout, label grouping.
- tests/test_gap57_14_gap57_v11_markouts.py (14 tests): the same surface in
  class form plus the exact tolerance boundary, median even count,
  unrecognized-label ignore, a basic loader test, and constants.

A repo-wide grep for 'v11_markouts' in tests/ finds only those two files, so
this audit targets edges they leave open. Every assertion pins behavior
measured on 2027-01-02. DRY-only; NO production edits.

1. compute_markout treats a falsy orderbook_ts (0 or "") as missing and falls
   back to trade["ts"] - the `or` in the fill-timestamp lookup.
2. orderbook_ts takes priority over ts when both are present and differ.
3. The unknown-side branch is the only unmeasurable path that still exposes
   mid_target_prob; the other unmeasurable branches return None. Pin the
   asymmetry.
4. compute_mid_cents accepts 0/0 as a valid mid of 0.0 (the check is
   `is not None`, not truthiness), and one zero with a positive other side.
5. aggregate_markouts silently drops results with an unrecognized horizon
   label: no bucket, no unmeasurable count, so totals undercount.
6. aggregate_markouts counts computable=True with adverse_cents=None as
   computable but excludes it from mean/median (internal inconsistency).
7. An uncomputable result missing "reason" buckets under the literal
   "unknown" key.
8. find_near_book with duplicate ts picks the first record in order (stable
   tie, both at-or-after).
9. build_book_index raises TypeError when ts values mix str and int.
10. compute_mid_cents raises TypeError when yes_bid/yes_ask are strings
    (concatenation, then division by float).
11. load_trade_records skips blank/malformed lines; load_book_records skips
    them too, omits keys for empty/malformed-only files, and the fixed
    "book_*.jsonl" glob ignores non-prefixed files (the loader's non-book_
    stem branch is unreachable through the glob).
12. CLI end-to-end on a tiny recorder dir writes both markdown and JSON,
    exits 0, and reports the computed +1s mean.
13. CLI on an empty directory exits 0 with zero totals and UNMEASURED
    placeholders instead of an error.
14. compute_markout's tolerance is inclusive at exactly +tolerance_ms and
    exclusive one millisecond beyond.
15. find_near_book with tolerance_ms=0 matches only exact timestamps.
"""

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, "/opt/HydrogenBot")
sys.path.insert(0, "/opt/HydrogenBot/tools")
from tools.v11_markouts import (  # noqa: E402
    aggregate_markouts,
    build_book_index,
    compute_markout,
    compute_mid_cents,
    find_near_book,
    load_book_records,
    load_trade_records,
)


def _book(ts: int, yes_bid: float, yes_ask: float) -> dict:
    return {"ts": ts, "yes_bid": yes_bid, "yes_ask": yes_ask}


# ---------- fill-timestamp resolution (1, 2, 3) ----------


@pytest.mark.parametrize("falsy_orderbook_ts", [0, ""])
def test_compute_markout_falsy_orderbook_ts_falls_back_to_ts(falsy_orderbook_ts):
    books = [_book(5000, 70, 70), _book(6000, 72, 72)]
    trade = {
        "mid_fill": 0.70,
        "orderbook_ts": falsy_orderbook_ts,
        "ts": 5000,
        "side": "yes",
    }
    result = compute_markout(books, trade, horizon_ms=1_000)
    assert result["computable"] is True
    assert result["mid_fill_prob"] == 0.70
    assert result["mid_target_prob"] == 0.72
    assert result["adverse_cents"] == pytest.approx(2.0)


def test_compute_markout_orderbook_ts_takes_priority_over_ts():
    books = [_book(2000, 70, 70), _book(3000, 72, 72)]
    trade = {
        "mid_fill": 0.70,
        "orderbook_ts": 2000,
        "ts": 1000,
        "side": "yes",
    }
    result = compute_markout(books, trade, horizon_ms=1_000)
    assert result["computable"] is True
    assert result["mid_target_prob"] == 0.72
    assert result["adverse_cents"] == pytest.approx(2.0)


def test_compute_markout_unknown_side_exposes_target_mid():
    books = [_book(1000, 70, 70), _book(2000, 72, 72)]
    trade = {
        "mid_fill": 0.70,
        "orderbook_ts": 1000,
        "side": "maybe",
        "ts": 1000,
    }
    result = compute_markout(books, trade, horizon_ms=1_000)
    assert result["computable"] is False
    assert result["mid_target_prob"] == 0.72
    assert result["adverse_cents"] is None
    assert result["reason"] == "unmeasurable: unknown trade side"


# ---------- mid edges (4, 10) ----------


def test_compute_mid_cents_zero_prices_are_valid():
    assert compute_mid_cents({"yes_bid": 0, "yes_ask": 0}) == 0.0
    assert compute_mid_cents({"yes_bid": 0, "yes_ask": 100}) == 50.0


def test_compute_mid_cents_string_fields_raise_type_error():
    with pytest.raises(TypeError):
        compute_mid_cents({"yes_bid": "7200", "yes_ask": "7300"})
    with pytest.raises(TypeError):
        compute_mid_cents({"yes_bid": 7200, "yes_ask": "7300"})


# ---------- aggregation edges (5, 6, 7) ----------


def test_aggregate_markouts_unrecognized_horizon_label_dropped_silently():
    results = [
        {"horizon": "+1s", "computable": True, "adverse_cents": 1.0},
        {"horizon": "+5s", "computable": True, "adverse_cents": 5.0},
    ]
    agg = aggregate_markouts(results)
    assert agg["per_horizon"]["+1s"]["total"] == 1
    assert agg["per_horizon"]["+1s"]["computable"] == 1
    assert agg["per_horizon"]["+1s"]["mean_adverse_cents"] == 1.0
    assert "+5s" not in agg["per_horizon"]
    assert sum(v["total"] for v in agg["per_horizon"].values()) == 1
    assert len(results) == 2  # one result vanished with no bucket or reason


def test_aggregate_markouts_computable_with_none_adverse_counted_but_excluded():
    results = [
        {"horizon": "+1s", "computable": True, "adverse_cents": None},
        {"horizon": "+1s", "computable": True, "adverse_cents": 5.0},
    ]
    agg = aggregate_markouts(results)
    ph = agg["per_horizon"]["+1s"]
    assert ph["total"] == 2
    assert ph["computable"] == 2
    assert ph["mean_adverse_cents"] == 5.0
    assert ph["median_adverse_cents"] == 5.0


def test_aggregate_markouts_missing_reason_buckets_as_unknown():
    agg = aggregate_markouts([{"horizon": "+1s", "computable": False}])
    assert agg["per_horizon"]["+1s"]["total"] == 1
    assert agg["per_horizon"]["+1s"]["computable"] == 0
    assert agg["unmeasurable_counts"].get("unknown") == 1


# ---------- nearest-book ordering and index edges (8, 9, 15, 14) ----------


def test_find_near_book_duplicate_ts_picks_first_record():
    books = [_book(2000, 100, 100), _book(2000, 0, 0)]
    rec, found = find_near_book(books, 2000)
    assert found is True
    assert rec is books[0]


def test_build_book_index_non_numeric_ts_raises_type_error():
    with pytest.raises(TypeError):
        build_book_index([{"ts": "1000"}, {"ts": 2000}])


def test_find_near_book_zero_tolerance_matches_only_exact():
    books = [_book(1000, 70, 70), _book(1001, 71, 71)]
    rec, found = find_near_book(books, 1000, tolerance_ms=0)
    assert found is True
    assert rec is books[0]
    rec2, found2 = find_near_book(books, 1002, tolerance_ms=0)
    assert found2 is False
    assert rec2 is None


def test_compute_markout_tolerance_boundary_is_inclusive():
    trade = {"mid_fill": 0.72, "orderbook_ts": 2000, "side": "yes", "ts": 2000}
    at_boundary = compute_markout([_book(5000, 72, 72)], trade, horizon_ms=1_000)
    assert at_boundary["computable"] is True
    beyond = compute_markout([_book(5001, 72, 72)], trade, horizon_ms=1_000)
    assert beyond["computable"] is False
    assert "no book record within" in beyond["reason"]


# ---------- loaders (11) ----------


def test_load_trade_records_skips_malformed_and_blank_lines(tmp_path):
    d = tmp_path / "recorder"
    d.mkdir()
    (d / "trade_a.jsonl").write_text(
        '{"ts": 1, "ok": true}\n\n{broken json\n{"ts": 2, "ok": true}\n',
        encoding="utf-8",
    )
    trades = load_trade_records(str(d))
    assert len(trades) == 2
    assert all("ok" in t for t in trades)


def test_load_book_records_skips_malformed_lines_and_empty_files(tmp_path):
    d = tmp_path / "recorder"
    d.mkdir()
    (d / "book_kxbtc15m.jsonl").write_text(
        '{"ts": 10, "yes_bid": 1, "yes_ask": 2}\n\nnot json\n'
        '{"ts": 11, "yes_bid": 3, "yes_ask": 4}\n',
        encoding="utf-8",
    )
    (d / "book_empty.jsonl").write_text("", encoding="utf-8")
    (d / "book_onlymal.jsonl").write_text("not json\n", encoding="utf-8")
    books = load_book_records(str(d))
    assert len(books["KXBTC15M"]) == 2
    assert "EMPTY" not in books
    assert "ONLYMAL" not in books


def test_load_book_records_ignores_non_prefixed_jsonl(tmp_path):
    d = tmp_path / "recorder"
    d.mkdir()
    (d / "kxbtc15m.jsonl").write_text(
        '{"ts": 30, "yes_bid": 3, "yes_ask": 4}\n', encoding="utf-8"
    )
    assert load_book_records(str(d)) == {}


# ---------- CLI end-to-end (12, 13) ----------


def _write_recorder(d: Path) -> None:
    (d / "book_kxbtc15m.jsonl").write_text(
        '{"ts": 1000, "yes_bid": 70, "yes_ask": 70}\n'
        '{"ts": 2000, "yes_bid": 72, "yes_ask": 72}\n',
        encoding="utf-8",
    )
    (d / "trade_kxbtc15m.jsonl").write_text(
        '{"ticker": "KXBTC15M-26DEC180245-45", "side": "yes", '
        '"mid_fill": 0.70, "orderbook_ts": 1000, "ts": 1000}\n',
        encoding="utf-8",
    )


def test_cli_end_to_end_writes_markdown_and_json(tmp_path, monkeypatch, capsys):
    d = tmp_path / "recorder"
    d.mkdir()
    _write_recorder(d)
    out_md = tmp_path / "out" / "m.md"
    out_json = tmp_path / "out" / "m.json"
    monkeypatch.setattr(
        sys,
        "argv",
        ["v11_markouts.py", str(d), "--out", str(out_md), "--json-out", str(out_json)],
    )
    from tools.v11_markouts import _main_cli

    rc = _main_cli()
    captured = capsys.readouterr()
    assert rc == 0
    assert "v11 Maker-Fill Markout Results" in captured.out
    assert out_md.exists() and out_json.exists()
    assert "# v11 Maker-Fill Markout Results" in out_md.read_text(encoding="utf-8")
    report = json.loads(out_json.read_text(encoding="utf-8"))
    assert report["per_horizon"]["+1s"]["computable"] == 1
    assert report["per_horizon"]["+1s"]["mean_adverse_cents"] == pytest.approx(2.0)


def test_cli_empty_directory_reports_zero_totals_and_unmeasured(
    tmp_path, monkeypatch, capsys
):
    d = tmp_path / "empty"
    d.mkdir()
    out_md = tmp_path / "o.md"
    out_json = tmp_path / "o.json"
    monkeypatch.setattr(
        sys,
        "argv",
        ["v11_markouts.py", str(d), "--out", str(out_md), "--json-out", str(out_json)],
    )
    from tools.v11_markouts import _main_cli

    rc = _main_cli()
    captured = capsys.readouterr()
    assert rc == 0
    assert "Total trades processed: 0" in captured.out
    assert "UNMEASURED" in captured.out