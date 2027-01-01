"""DRY-only unit tests for tools/entry_timing_probe.py (GAP103-12).

Focus: the six named symbols - band_of_cents, Row, Funnel, load_quote_rows,
opening_reference, entry_rows - plus Band (the stats/verdict core the probe
publishes) and run (the end-to-end tape measurement).

Fixtures are pure/mocked: synthetic tape files under tmp_path, no live
network, keys, services, or production source edits. The tool's real
DEFAULT_DIR is never read.

Harness note: this module defines dataclasses, so it must be registered in
sys.modules before exec_module (dataclasses looks the module up there).

DOCSTRING DRIFT pinned as current behavior (not fixed - production edits are
out of scope): the docstring calls the top band "98c+" and says "the last is
inclusive", but band_of_cents returns "98-101c" and "out-of-range" at/above
101 (and below 0).
"""

import importlib.util
import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

TOOL_PATH = Path(__file__).resolve().parents[1] / "tools" / "entry_timing_probe.py"


def _load_tool():
    spec = importlib.util.spec_from_file_location("entry_timing_probe_gap103_12",
                                                  TOOL_PATH)
    mod = importlib.util.module_from_spec(spec)
    # dataclasses needs the module registered before exec_module
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


TOOL = _load_tool()

CLOSE = 2_000_000.0  # a fake window close; only the offsets matter


def _q(ticker, recv, close, spot, *, age=0.0, yes_ask=0.5, no_ask=0.5,
       yes_bid=0.5, result="", avg_value=None):
    d = {"record_type": "quote", "ticker": ticker, "recv_ts": recv,
         "close_ts": close, "yes_bid": yes_bid, "yes_ask": yes_ask,
         "no_ask": no_ask, "brti_value": spot, "brti_age": age,
         "result": result}
    if avg_value is not None:
        d["avg_60s_data"] = {"value": avg_value}
    return json.dumps(d)


def _tape(tmpdir, lines, name="2026-12-04.jsonl"):
    d = Path(tmpdir)
    d.mkdir(parents=True, exist_ok=True)
    (d / name).write_text("".join(l + "\n" for l in lines), encoding="utf-8")
    return d


def test_band_of_cents_boundaries():
    assert TOOL.band_of_cents(0) == "0-50c"
    assert TOOL.band_of_cents(49.999) == "0-50c"
    assert TOOL.band_of_cents(50) == "50-60c"
    assert TOOL.band_of_cents(59.999) == "50-60c"
    assert TOOL.band_of_cents(60) == "60-70c"
    assert TOOL.band_of_cents(70) == "70-80c"
    assert TOOL.band_of_cents(80) == "80-85c"
    assert TOOL.band_of_cents(85) == "85-98c"
    assert TOOL.band_of_cents(98) == "98-101c"
    assert TOOL.band_of_cents(100.999) == "98-101c"


def test_band_of_cents_out_of_range_is_documented_behavior():
    # docstring drift: the docstring says "98c+" and "the last is inclusive";
    # the code returns "98-101c" and "out-of-range" at/above 101 and below 0
    assert TOOL.band_of_cents(101) == "out-of-range"
    assert TOOL.band_of_cents(101.5) == "out-of-range"
    assert TOOL.band_of_cents(-1) == "out-of-range"


def test_row_dataclass_holds_all_fields():
    r = TOOL.Row("T", 1.5, 2.5, 0.4, 0.6, 0.45, 12345.0, 0.25, "yes")
    assert (r.ticker, r.recv_ts, r.close_ts) == ("T", 1.5, 2.5)
    assert (r.yes_bid, r.yes_ask, r.no_ask) == (0.4, 0.6, 0.45)
    assert (r.spot, r.age, r.result) == (12345.0, 0.25, "yes")


def test_funnel_defaults_and_as_dict_keys():
    f = TOOL.Funnel()
    assert f.lines_read == 0 and f.unparseable == 0 and f.quote_rows == 0
    assert f.rows == []
    d = f.as_dict()
    assert set(d) == {
        "lines_read", "unparseable_rows", "quote_rows", "distinct_windows",
        "windows_with_a_result", "rejected_quote_age_over_1.0s",
        "rows_considered",
    }
    assert "outcome_join" not in d  # omitted until a join exists


def test_funnel_as_dict_includes_outcome_join_when_set():
    f = TOOL.Funnel()
    f.outcome_join = {"requested": 1}
    assert f.as_dict()["outcome_join"] == {"requested": 1}


def test_load_quote_rows_parses_and_counts(tmp_path):
    d = _tape(tmp_path, [
        _q("A", 100.0, CLOSE, 1000.0),
        _q("B", 101.0, CLOSE, 2000.0),
        json.dumps({"record_type": "settlement", "ticker": "C"}),
        "not json",
        "",
    ])
    rows, fn = TOOL.load_quote_rows(d)
    assert [r.ticker for r in rows] == ["A", "B"]
    assert fn.lines_read == 4          # blank line not counted
    assert fn.unparseable == 1
    assert fn.quote_rows == 2
    assert rows[0].spot == 1000.0
    assert rows[0].age == 0.0
    assert rows[0].result == ""        # unsettled -> "" (blank/lowered)


def test_load_quote_rows_prefers_avg_60s_and_falls_back_to_brti(tmp_path):
    d = _tape(tmp_path, [
        _q("AVG", 1.0, CLOSE, 999.0, avg_value=1111.0),
        _q("FALLBACK", 2.0, CLOSE, 2222.0, avg_value=None),
        json.dumps({"record_type": "quote", "ticker": "EMPTYA",
                    "recv_ts": 3.0, "close_ts": CLOSE, "brti_value": 3333.0,
                    "avg_60s_data": {}, "yes_ask": 0.5, "no_ask": 0.5}),
    ])
    rows, fn = TOOL.load_quote_rows(d)
    by = {r.ticker: r for r in rows}
    assert by["AVG"].spot == 1111.0        # avg wins over brti
    assert by["FALLBACK"].spot == 2222.0   # no avg key -> brti
    assert by["EMPTYA"].spot == 3333.0     # empty avg dict -> brti fallback
    assert fn.quote_rows == 3


def test_load_quote_rows_skips_rows_without_spot_or_prices(tmp_path):
    d = _tape(tmp_path, [
        json.dumps({"record_type": "quote", "ticker": "NOP",
                    "recv_ts": 1.0, "close_ts": CLOSE, "yes_ask": 0.5,
                    "no_ask": 0.5}),                       # no spot anywhere
        json.dumps({"record_type": "quote", "ticker": "NOASK",
                    "recv_ts": 2.0, "close_ts": CLOSE, "brti_value": 5.0}),  # no asks
        _q("OK", 3.0, CLOSE, 5.0),
    ])
    rows, fn = TOOL.load_quote_rows(d)
    assert [r.ticker for r in rows] == ["OK"]
    # quote_rows counts quote RECORDS, not rows that survived parsing
    assert fn.quote_rows == 3


def test_load_quote_rows_zst_generation_and_corrupt(tmp_path):
    if shutil.which("zstd") is None:
        pytest.skip("zstd CLI not installed")
    d = tmp_path / "tape"
    d.mkdir()
    (d / "2026-12-04.jsonl").write_text(_q("A", 1.0, CLOSE, 100.0) + "\n",
                                        encoding="utf-8")
    plain = _q("B", 2.0, CLOSE, 200.0)
    subprocess.run(["zstd", "-q", "-c"], input=plain.encode(),
                   stdout=(d / "2026-12-04.jsonl.1.zst").open("wb"),
                   check=True)
    rows, fn = TOOL.load_quote_rows(d)
    assert {r.ticker for r in rows} == {"A", "B"}
    assert fn.quote_rows == 2 and fn.unparseable == 0

    (d / "broken.jsonl.zst").write_text("not zstd", encoding="utf-8")
    with pytest.raises(RuntimeError):
        TOOL.load_quote_rows(d)


def test_load_quote_rows_ignores_other_extensions_and_missing_dir(tmp_path):
    d = tmp_path / "tape"
    d.mkdir()
    (d / "notes.txt").write_text(_q("X", 1.0, CLOSE, 1.0), encoding="utf-8")
    rows, fn = TOOL.load_quote_rows(d)
    assert rows == [] and fn.lines_read == 0
    with pytest.raises(FileNotFoundError):
        TOOL.load_quote_rows(tmp_path / "nope")


def test_opening_reference_is_first_row_per_ticker_and_non_mutating():
    rows = [
        TOOL.Row("A", 300.0, CLOSE, 0, 0, 0, 300.0, 0, ""),
        TOOL.Row("B", 100.0, CLOSE, 0, 0, 0, 100.0, 0, ""),
        TOOL.Row("A", 200.0, CLOSE, 0, 0, 0, 200.0, 0, ""),
    ]
    refs = TOOL.opening_reference(rows)
    assert refs == {"A": 200.0, "B": 100.0}  # earliest recv_ts per ticker
    assert [r.recv_ts for r in rows] == [300.0, 100.0, 200.0]  # not sorted in place
    assert TOOL.opening_reference([]) == {}


def test_entry_rows_picks_nearest_per_ticker():
    rows = [
        TOOL.Row("X", CLOSE - 200.0, CLOSE, 0, 0, 0, 1.0, 0, ""),
        TOOL.Row("X", CLOSE - 180.0, CLOSE, 0, 0, 0, 1.0, 0, ""),
        TOOL.Row("X", CLOSE - 160.0, CLOSE, 0, 0, 0, 1.0, 0, ""),
        TOOL.Row("Y", CLOSE - 1000.0, CLOSE, 0, 0, 0, 1.0, 0, ""),
        TOOL.Row("ZERO", 5.0, 0.0, 0, 0, 0, 1.0, 0, ""),  # close_ts <= 0 -> skipped
    ]
    at180 = {r.ticker: r.recv_ts for r in TOOL.entry_rows(rows, 180)}
    assert at180 == {"X": CLOSE - 180.0, "Y": CLOSE - 1000.0}
    at60 = {r.ticker: r.recv_ts for r in TOOL.entry_rows(rows, 60)}
    assert at60["X"] == CLOSE - 160.0   # nearest to T-60
    assert TOOL.entry_rows([], 180) == []


def test_band_add_and_empty_as_dict():
    b = TOOL.Band()
    assert b.as_dict() == {"n": 0}
    b.add(True, 0.5)
    b.add(False, 0.5)
    b.add(True, 0.5)
    d = b.as_dict()
    assert d["n"] == 3 and d["avg_cost"] == 0.5
    assert d["win_rate"] == round(2 / 3, 4)
    assert d["verdict"] == "too_few_rows_n=3"


def test_band_math_small_case():
    b = TOOL.Band()
    for win in (True, True, True, False):
        b.add(win, 0.5)
    d = b.as_dict()
    assert d["n"] == 4
    assert d["avg_cost"] == 0.5
    assert d["win_rate"] == 0.75
    assert d["edge_pp"] == 25.0            # (0.75 - 0.5) * 100
    assert d["roi_pct"] == 50.0            # 0.25 / 0.5 * 100
    assert d["significant_95"] is False
    assert d["verdict"] == "too_few_rows_n=4"


def test_band_min_n_guard_blocks_significance_on_29_wins():
    # the documented artifact: n<30 must never be significant even at z=+-inf
    b = TOOL.Band()
    for _ in range(29):
        b.add(True, 0.85)
    d = b.as_dict()
    assert d["n"] == 29
    assert d["win_rate"] == 1.0
    assert d["verdict"] == "too_few_rows_n=29"
    assert d["significant_95"] is False


def test_band_significance_at_min_n_30():
    b = TOOL.Band()
    for _ in range(30):
        b.add(True, 0.85)
    d = b.as_dict()
    assert d["n"] == 30
    assert d["verdict"] == "significant"
    assert d["significant_95"] is True
    assert d["edge_pp"] == 15.0            # (1.0 - 0.85) * 100
    assert d["roi_pct"] == round(0.15 / 0.85 * 100, 3)


def _synthetic_tape(tmpdir, tickers):
    """tickers: list of (name, spot_ref, entry_spot, yes_ask, no_ask, result)."""
    lines = []
    for name, ref, entry_spot, yes_ask, no_ask, result in tickers:
        lines.append(_q(name, CLOSE - 1000.0, CLOSE, ref))          # opening ref
        for off in (180, 60, 30):                                   # entry quotes
            lines.append(_q(name, CLOSE - off, CLOSE, entry_spot,
                            yes_ask=yes_ask, no_ask=no_ask, result=result))
    return _tape(tmpdir, lines)


def test_run_signal_and_control_on_synthetic_tape(tmp_path):
    d = _synthetic_tape(tmp_path, [
        ("AAA", 100000.0, 100200.0, 0.85, 0.15, "yes"),   # +20 bps, wins
        ("BBB", 200000.0, 200200.0, 0.60, 0.40, "no"),    # +10 bps, loses
    ])
    out = TOOL.run(d, results={"AAA": "yes", "BBB": "no"})
    assert set(out["signal"]) == {180, 60, 30}
    assert set(out["control"]) == {180, 60, 30}
    s180 = out["signal"][180]
    assert s180["n"] == 2
    assert s180["win_rate"] == 0.5
    assert s180["avg_cost"] == 0.725               # (0.85 + 0.60) / 2
    assert s180["edge_pp"] == -22.5                # (0.5 - 0.725) * 100
    assert s180["verdict"] == "too_few_rows_n=2"
    # per-entry-cost bands: AAA .85 -> 85-98c, BBB .60 -> 60-70c
    assert set(out["signal_by_band"][180]) == {"60-70c", "85-98c"}
    assert out["signal_by_band"][180]["85-98c"]["n"] == 1
    # control buys the favourite (yes, quoted higher) for both: AAA win, BBB loss
    c180 = out["control"][180]
    assert c180["n"] == 2 and c180["win_rate"] == 0.5
    # funnel: 2 windows with a result; 2 entry rows per offset x 3 offsets
    assert out["funnel"]["distinct_windows"] == 2
    assert out["funnel"]["windows_with_a_result"] == 2
    assert out["funnel"]["rows_considered"] == 6


def test_run_without_results_has_no_eligible_rows(tmp_path):
    d = _synthetic_tape(tmp_path, [("AAA", 100000.0, 100200.0, 0.85, 0.15, "yes")])
    out = TOOL.run(d, results={})
    assert out["funnel"]["windows_with_a_result"] == 0
    for off in (180, 60, 30):
        assert out["signal"][off]["n"] == 0
        assert out["control"][off]["n"] == 0
    assert out["funnel"]["distinct_windows"] == 1


def test_run_counts_stale_quote_as_rejected_not_dropped(tmp_path):
    # a single ticker whose only entry quote is 5s old: rejected per offset,
    # counted in the funnel, and it must not appear in the signal cell
    d = _tape(tmp_path, [
        _q("OLD", CLOSE - 1000.0, CLOSE, 100000.0),
        _q("OLD", CLOSE - 180.0, CLOSE, 100500.0, age=5.0, yes_ask=0.85,
           no_ask=0.15, result="yes"),
    ])
    out = TOOL.run(d, results={"OLD": "yes"})
    assert out["funnel"]["rejected_quote_age_over_1.0s"] == 3  # once per offset
    assert out["signal"][180]["n"] == 0
    # an empty band serialises as {"n": 0} with no verdict/key beyond n
    assert out["signal"][180] == {"n": 0}


def test_run_min_n_guard_through_the_pipeline_29_vs_30(tmp_path):
    def tape_with(n, name):
        tickers = [("T%03d" % i, 100000.0, 100200.0, 0.85, 0.15, "yes")
                   for i in range(n)]
        return _synthetic_tape(tmp_path / name, tickers)

    out29 = TOOL.run(tape_with(29, "d29"),
                     results={"T%03d" % i: "yes" for i in range(29)})
    assert out29["signal"][180]["n"] == 29
    assert out29["signal"][180]["verdict"] == "too_few_rows_n=29"
    assert out29["signal"][180]["significant_95"] is False

    out30 = TOOL.run(tape_with(30, "d30"),
                     results={"T%03d" % i: "yes" for i in range(30)})
    assert out30["signal"][180]["n"] == 30
    assert out30["signal"][180]["verdict"] == "significant"
    assert out30["signal"][180]["significant_95"] is True


def test_run_signal_bps_threshold_is_inclusive(tmp_path):
    # exactly 10 bps moves qualifies (>= SIGNAL_BPS); 9 bps does not
    d = _tape(tmp_path, [
        _q("EXACT", CLOSE - 1000.0, CLOSE, 100000.0),
        _q("EXACT", CLOSE - 180.0, CLOSE, 100100.0, yes_ask=0.5, no_ask=0.5,
           result="yes"),
        _q("LOW", CLOSE - 1000.0, CLOSE, 200000.0),
        _q("LOW", CLOSE - 180.0, CLOSE, 200180.0, yes_ask=0.5, no_ask=0.5,
           result="yes"),
    ])
    out = TOOL.run(d, results={"EXACT": "yes", "LOW": "yes"})
    # EXACT at exactly +10 bps qualifies (>= SIGNAL_BPS); LOW at +9 bps does not
    assert out["signal"][180]["n"] == 1
    # both tickers still count as considered (they pass age + ref); each has
    # one entry row near every offset, so 2 tickers x 3 offsets = 6
    assert out["funnel"]["rows_considered"] == 6
