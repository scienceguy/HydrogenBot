#!/usr/bin/env python3
"""GAP106-19: tools/gate_log_instrumentation.py second-pass edge audit.

The tool is a read-only (mode=ro) SQLite reporter: analyze() attributes
gate/order/fill loss points per series over a lookback window, render_report()
prints text, and main() is the CLI (--json, --output-file).

Grep for existing coverage found only an uncommitted GAP53-13 draft (not in
HEAD) that uses a narrow signals schema (ts, ticker, outcome) and hardcoded
old timestamps; against the current tool it cannot pass (the per-series query
needs the executed/blocked_reason/reason columns, and the hardcoded rows fall
outside any current window). This file therefore does not duplicate it. It
adds ONLY the edges that draft and any committed suite leave open:

  * analyze() window filtering: space-separated SQLite timestamps vs ISO 'T'/'Z'
    text (the tool compares ts TEXT against a space-format datetime() cutoff, so
    an ISO row on the cutoff's calendar date sorts above it and is wrongly
    included); hours=0 as a zero-width window; negative hours producing a
    malformed cutoff ("now - -1h") and an empty window instead of an error.
  * Exception matrix: missing signals/gate_log/orders/fills tables each raise
    sqlite3.OperationalError "no such table"; a signals table lacking the
    executed column raises "no such column: executed"; a nonexistent DB raises
    "unable to open database file" and creates no file. analyze() is read-only:
    the file bytes are unchanged after the call (sha256).
  * Counts: gate_log_rows is the WHOLE table, not the lookback window; fills_range
    is the table-wide MIN/MAX while totals.fills is window-scoped; an empty
    window yields zero totals and zero pcts (no division by zero).
  * blocked_reason uses the "<NULL>" sentinel; reason classes map NULL -> 'NULL',
    'LLM eval failed%' -> 'fail_open', everything else -> 'eval_ok'.
  * Loss points: LP2 aggregate drop can be negative (orders > gate-passed) and
    its pct uses abs(); LP3 with orders=0 gives drop -1 / total 0 / pct 0.0,
    and orders == fills gives a zero drop. The LP2 detail always contains the
    fixed sentence "Two series have orders but no gate-passed signal." and the
    LP3 detail always ends with the fixed "(all historical, none in last Nh)"
    clause, even when the data contradicts them - pinned as characterization,
    not fixed. series_table is built from signals only, so an order-only ticker
    is absent from it but counted in totals; its math and its
    (drop_gate desc, discovered desc) sort are pinned.
  * render_report(): all sections on a real analyze() result; the empty-fills
    "spans None to None" path; the per-series table is truncated to the top 20
    by discovered (T19 present, T20 absent); the gate_log-present clause; the
    empty-window pct lines.
  * CLI: --json matches analyze() totals and loss points; default stdout is the
    text report; --output-file writes the report and prints the path to stderr
    with empty stdout; invalid --hours exits 2; a missing DB exits 1 with
    sqlite3.OperationalError; --hours -1 is accepted by argparse but yields an
    empty window.

Pure/mocked fixtures (tmp_path SQLite files, subprocess CLI); no network, keys,
or live services. DRY-only, ASCII-only, no production source edits.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))

import gate_log_instrumentation as gl  # noqa: E402

TOOL = Path(gl.__file__).resolve()

SCHEMA = """
CREATE TABLE signals (ts TEXT, ticker TEXT, outcome INTEGER, executed INTEGER,
                     blocked_reason TEXT, reason TEXT);
CREATE TABLE gate_log (ts TEXT, ticker TEXT, gate TEXT);
CREATE TABLE orders (ts TEXT, ticker TEXT);
CREATE TABLE fills (ts TEXT, ticker TEXT);
"""


def _space(moment: datetime) -> str:
    return moment.strftime("%Y-%m-%d %H:%M:%S")


def _iso(moment: datetime) -> str:
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


def _db(tmp_path: Path, name: str = "gate.db") -> Path:
    path = tmp_path / name
    conn = sqlite3.connect(path)
    conn.executescript(SCHEMA)
    conn.commit()
    conn.close()
    return path


def _signal(path: Path, ts: str, ticker: str, executed: int = 0,
            blocked_reason=None, reason=None) -> None:
    conn = sqlite3.connect(path)
    conn.execute(
        "INSERT INTO signals (ts, ticker, outcome, executed, blocked_reason, reason) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        (ts, ticker, 1 if executed else 0, executed, blocked_reason, reason),
    )
    conn.commit()
    conn.close()


def _bulk_signals(path: Path, rows: list[tuple[str, str, int]]) -> None:
    conn = sqlite3.connect(path)
    conn.executemany(
        "INSERT INTO signals (ts, ticker, outcome, executed, blocked_reason, reason) "
        "VALUES (?, ?, ?, ?, NULL, NULL)",
        [(ts, ticker, 1 if executed else 0, executed) for ts, ticker, executed in rows],
    )
    conn.commit()
    conn.close()


def _gate(path: Path, ts: str, ticker: str, gate: str = "gate_x") -> None:
    conn = sqlite3.connect(path)
    conn.execute("INSERT INTO gate_log (ts, ticker, gate) VALUES (?, ?, ?)",
                 (ts, ticker, gate))
    conn.commit()
    conn.close()


def _order(path: Path, ts: str, ticker: str) -> None:
    conn = sqlite3.connect(path)
    conn.execute("INSERT INTO orders (ts, ticker) VALUES (?, ?)", (ts, ticker))
    conn.commit()
    conn.close()


def _fill(path: Path, ts: str, ticker: str) -> None:
    conn = sqlite3.connect(path)
    conn.execute("INSERT INTO fills (ts, ticker) VALUES (?, ?)", (ts, ticker))
    conn.commit()
    conn.close()


def _run_cli(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run([sys.executable, str(TOOL), *args],
                         capture_output=True, text=True)


# --- analyze(): window filtering -------------------------------------------


def test_analyze_window_filters_space_timestamp_rows(tmp_path: Path) -> None:
    path = _db(tmp_path)
    now = datetime.now(timezone.utc)
    _signal(path, _space(now - timedelta(hours=2)), "KOLD", executed=1)
    _signal(path, _space(now - timedelta(minutes=5)), "KNEW", executed=1)
    result = gl.analyze(str(path), hours=1)
    assert result["totals"]["signals"] == 1
    assert [row["ticker"] for row in result["series_table"]] == ["KNEW"]
    assert result["cutoff"] == "now - 1h"


def test_analyze_iso_t_timestamp_is_included_when_it_should_not_be(tmp_path: Path) -> None:
    # Characterization: analyze() compares ts TEXT against SQLite's space-separated
    # datetime('now', ...) cutoff. On the cutoff's calendar date the ISO 'T'
    # separator (0x54) sorts above the space (0x20), so the earliest second of
    # that date is counted even though it is before the cutoff. Only bites if
    # rows are written with 'T'/'Z' (local_db.py uses datetime('now'), space).
    # Not fixed by this test.
    path = _db(tmp_path)
    cutoff_date = (datetime.now(timezone.utc) - timedelta(hours=1)).date().isoformat()
    _signal(path, f"{cutoff_date}T00:00:00Z", "KXISO", executed=1)
    _signal(path, f"{cutoff_date} 00:00:00", "Kxspace", executed=1)
    result = gl.analyze(str(path), hours=1)
    assert result["totals"]["signals"] == 1
    assert [row["ticker"] for row in result["series_table"]] == ["KXISO"]


def test_analyze_hours_zero_is_a_zero_width_window(tmp_path: Path) -> None:
    path = _db(tmp_path)
    now = datetime.now(timezone.utc)
    _signal(path, _space(now - timedelta(seconds=5)), "KFIRST", executed=1)
    _signal(path, _space(now - timedelta(hours=1)), "KOLD", executed=1)
    assert gl.analyze(str(path), hours=0)["totals"]["signals"] == 0


def test_analyze_negative_hours_yields_empty_window_and_malformed_cutoff(tmp_path: Path) -> None:
    path = _db(tmp_path)
    now = datetime.now(timezone.utc)
    _signal(path, _space(now - timedelta(seconds=5)), "KRECENT", executed=1)
    _signal(path, _space(now + timedelta(hours=2)), "KFUTURE", executed=1)
    result = gl.analyze(str(path), hours=-1)
    assert result["totals"]["signals"] == 0
    assert result["cutoff"] == "now - -1h"


def test_window_clause_truncates_float_and_passes_negative_through() -> None:
    assert gl._window_clause(2.9) == "datetime('now', '-2 hours')"
    assert gl._window_clause(0) == "datetime('now', '-0 hours')"
    assert gl._window_clause(-1) == "datetime('now', '--1 hours')"
    with pytest.raises(ValueError):
        gl._window_clause("abc")


# --- analyze() exception matrix ----------------------------------------------


@pytest.mark.parametrize("missing", ["signals", "gate_log", "orders", "fills"])
def test_analyze_missing_table_raises(tmp_path: Path, missing: str) -> None:
    path = _db(tmp_path)
    conn = sqlite3.connect(path)
    conn.execute(f"DROP TABLE {missing}")
    conn.commit()
    conn.close()
    with pytest.raises(sqlite3.OperationalError, match=f"no such table: {missing}"):
        gl.analyze(str(path), hours=6)


def test_analyze_signals_without_executed_column_raises(tmp_path: Path) -> None:
    path = _db(tmp_path)
    conn = sqlite3.connect(path)
    conn.execute("DROP TABLE signals")
    conn.execute("CREATE TABLE signals (ts TEXT, ticker TEXT, outcome INTEGER)")
    conn.execute(
        "INSERT INTO signals VALUES (?, ?, 1)",
        (_space(datetime.now(timezone.utc)), "KNARROW"),
    )
    conn.commit()
    conn.close()
    with pytest.raises(sqlite3.OperationalError, match="no such column: executed"):
        gl.analyze(str(path), hours=6)


def test_analyze_nonexistent_db_raises_and_creates_no_file(tmp_path: Path) -> None:
    path = tmp_path / "missing.db"
    with pytest.raises(sqlite3.OperationalError,
                       match="unable to open database file"):
        gl.analyze(str(path), hours=6)
    assert not path.exists()


def test_analyze_does_not_modify_database_file(tmp_path: Path) -> None:
    path = _db(tmp_path)
    ts = _space(datetime.now(timezone.utc) - timedelta(minutes=1))
    _signal(path, ts, "KRO", executed=1)
    before = hashlib.sha256(path.read_bytes()).hexdigest()
    result = gl.analyze(str(path), hours=6)
    after = hashlib.sha256(path.read_bytes()).hexdigest()
    assert before == after
    assert result["totals"]["signals"] == 1


# --- analyze() counts and sentinels -------------------------------------------


def test_analyze_gate_log_rows_counts_whole_table_not_window(tmp_path: Path) -> None:
    path = _db(tmp_path)
    now = datetime.now(timezone.utc)
    _signal(path, _space(now - timedelta(minutes=1)), "KNEW", executed=1)
    _gate(path, _space(now - timedelta(hours=3)), "KOLD", "gate_old")
    _gate(path, _space(now - timedelta(minutes=1)), "KNEW", "gate_new")
    result = gl.analyze(str(path), hours=1)
    assert result["totals"]["signals"] == 1
    assert result["totals"]["gate_log_rows"] == 2  # whole table, not the 1h window


def test_analyze_blocked_reason_null_sentinel_and_counts(tmp_path: Path) -> None:
    path = _db(tmp_path)
    now = datetime.now(timezone.utc)
    _signal(path, _space(now - timedelta(minutes=1)), "KA", executed=0,
            blocked_reason="eval_timeout")
    _signal(path, _space(now - timedelta(minutes=2)), "KB", executed=0,
            blocked_reason="eval_timeout")
    _signal(path, _space(now - timedelta(minutes=3)), "KC", executed=0,
            blocked_reason=None)
    _signal(path, _space(now - timedelta(minutes=4)), "KD", executed=0,
            blocked_reason="eval_ok")
    counts = dict(gl.analyze(str(path), hours=6)["blocked_reasons"])
    assert counts["eval_timeout"] == 2
    assert counts["<NULL>"] == 1
    assert counts["eval_ok"] == 1


def test_analyze_reason_classes_map_null_fail_open_and_ok(tmp_path: Path) -> None:
    path = _db(tmp_path)
    now = datetime.now(timezone.utc)
    _signal(path, _space(now - timedelta(minutes=1)), "KA", executed=1, reason=None)
    _signal(path, _space(now - timedelta(minutes=2)), "KB", executed=0,
            reason="LLM eval failed: timeout")
    _signal(path, _space(now - timedelta(minutes=3)), "KC", executed=1, reason="ok")
    counts = dict(gl.analyze(str(path), hours=6)["reason_classes"])
    assert counts == {"NULL": 1, "fail_open": 1, "eval_ok": 1}


def test_analyze_empty_window_has_zero_totals_and_zero_pcts(tmp_path: Path) -> None:
    path = _db(tmp_path)
    ts = _space(datetime.now(timezone.utc) - timedelta(hours=3))
    _signal(path, ts, "KOLD", executed=1)
    _order(path, ts, "KOLD")
    _fill(path, ts, "KOLD")
    result = gl.analyze(str(path), hours=1)
    assert result["totals"] == {
        "signals": 0,
        "distinct_series_signals": 0,
        "gate_passed": 0,
        "orders": 0,
        "distinct_series_orders": 0,
        "fills": 0,
        "distinct_series_fills": 0,
        "gate_log_rows": 0,
    }
    assert [(lp["drop"], lp["total"], lp["pct"]) for lp in result["loss_points"]] == [
        (0, 0, 0.0),
        (0, 0, 0.0),
        (0, 0, 0.0),
    ]


def test_fills_range_is_table_wide_min_max(tmp_path: Path) -> None:
    path = _db(tmp_path)
    old = _space(datetime.now(timezone.utc) - timedelta(hours=3))
    new = _space(datetime.now(timezone.utc) - timedelta(minutes=1))
    _fill(path, old, "KOLD")
    _fill(path, new, "KNEW")
    result = gl.analyze(str(path), hours=1)
    assert result["fills_range"] == (old, new)  # table-wide, not window-scoped
    assert result["totals"]["fills"] == 1


# --- loss points ---------------------------------------------------------------


def test_loss_point_two_aggregate_drop_can_be_negative(tmp_path: Path) -> None:
    path = _db(tmp_path)
    ts = _space(datetime.now(timezone.utc) - timedelta(minutes=1))
    _signal(path, ts, "KGA", executed=1)
    _signal(path, ts, "KGB", executed=0)
    _order(path, ts, "KGA")
    _order(path, ts, "KGA")
    _order(path, ts, "KGB")
    result = gl.analyze(str(path), hours=6)
    lp1, lp2, lp3 = result["loss_points"]
    assert (lp1["drop"], lp1["total"], lp1["pct"]) == (1, 2, 50.0)
    assert (lp2["drop"], lp2["total"], lp2["pct"]) == (-2, 1, 200.0)
    assert (lp3["drop"], lp3["total"], lp3["pct"]) == (3, 3, 100.0)


def test_loss_point_two_detail_is_hardcoded_when_no_order_only_series(tmp_path: Path) -> None:
    # Characterization: the LP2 detail always contains the fixed sentence
    # "Two series have orders but no gate-passed signal." even when both series
    # have gate-passed signals and orders. Not fixed by this test.
    path = _db(tmp_path)
    ts = _space(datetime.now(timezone.utc) - timedelta(minutes=1))
    _signal(path, ts, "KGA", executed=1)
    _signal(path, ts, "KGB", executed=1)
    _order(path, ts, "KGA")
    _order(path, ts, "KGB")
    lp2 = gl.analyze(str(path), hours=6)["loss_points"][1]
    assert lp2["drop"] == 0
    assert "Two series have orders but no gate-passed signal." in lp2["detail"]


def test_loss_point_three_fills_without_orders_negative_drop(tmp_path: Path) -> None:
    path = _db(tmp_path)
    ts = _space(datetime.now(timezone.utc) - timedelta(minutes=1))
    _fill(path, ts, "KXF")
    lp3 = gl.analyze(str(path), hours=6)["loss_points"][2]
    assert (lp3["drop"], lp3["total"], lp3["pct"]) == (-1, 0, 0.0)
    assert lp3["detail"].startswith("orders=0, fills=1.")
    assert "spans" in lp3["detail"]


def test_loss_point_three_orders_equal_fills_zero_drop(tmp_path: Path) -> None:
    path = _db(tmp_path)
    ts = _space(datetime.now(timezone.utc) - timedelta(minutes=1))
    _order(path, ts, "KXO")
    _fill(path, ts, "KXO")
    lp3 = gl.analyze(str(path), hours=6)["loss_points"][2]
    assert (lp3["drop"], lp3["total"], lp3["pct"]) == (0, 1, 0.0)


def test_loss_point_three_detail_parenthetical_is_hardcoded(tmp_path: Path) -> None:
    # Characterization: the LP3 detail always ends with the fixed clause
    # "(all historical, none in last Nh)" even when the fill is inside the window.
    path = _db(tmp_path)
    ts = _space(datetime.now(timezone.utc) - timedelta(minutes=1))
    _order(path, ts, "KXO")
    _fill(path, ts, "KXO")
    result = gl.analyze(str(path), hours=1)
    detail = result["loss_points"][2]["detail"]
    assert "orders=1, fills=1." in detail
    assert "(all historical, none in last 1h)" in detail
    assert result["fills_range"] == (ts, ts)


def test_series_table_omits_order_only_series(tmp_path: Path) -> None:
    path = _db(tmp_path)
    ts = _space(datetime.now(timezone.utc) - timedelta(minutes=1))
    _signal(path, ts, "KSIG", executed=1)
    _order(path, ts, "KSIG")
    _order(path, ts, "KORDERONLY")
    result = gl.analyze(str(path), hours=6)
    assert [row["ticker"] for row in result["series_table"]] == ["KSIG"]
    assert result["totals"]["orders"] == 2
    assert result["loss_points"][1]["drop"] == -1


def test_series_table_math_and_sort_order(tmp_path: Path) -> None:
    path = _db(tmp_path)
    ts = _space(datetime.now(timezone.utc) - timedelta(minutes=1))
    for i in range(5):
        _signal(path, ts, "KA", executed=1 if i < 3 else 0)
    for _ in range(2):
        _signal(path, ts, "KB", executed=0)
    _order(path, ts, "KA")
    _order(path, ts, "KA")
    series = gl.analyze(str(path), hours=6)["series_table"]
    assert [row["ticker"] for row in series] == ["KA", "KB"]
    assert series[0] == {
        "ticker": "KA", "discovered": 5, "gate_passed": 3,
        "orders": 2, "drop_gate": 2, "drop_order": 1,
    }
    assert series[1] == {
        "ticker": "KB", "discovered": 2, "gate_passed": 0,
        "orders": 0, "drop_gate": 2, "drop_order": 0,
    }


# --- render_report -------------------------------------------------------------


def test_render_report_real_result_has_all_sections(tmp_path: Path) -> None:
    path = _db(tmp_path)
    ts = _space(datetime.now(timezone.utc) - timedelta(minutes=1))
    _signal(path, ts, "KGA", executed=1, reason="ok")
    _order(path, ts, "KGA")
    _fill(path, ts, "KGA")
    text = gl.render_report(gl.analyze(str(path), hours=6))
    for needle in (
        "GATE-LOG LOSS ATTRIBUTION REPORT",
        "--- BRACKET COVERAGE ---",
        "--- LOSS POINTS (ranked) ---",
        "--- BLOCKED REASON DISTRIBUTION ---",
        "--- REASON CLASS DISTRIBUTION ---",
        "--- PER-SERIES BRACKET TABLE (top 20 by discovered) ---",
        "--- GATE INSTRUMENTATION STATUS ---",
        "gate_log table is EMPTY (0 rows).",
        "KGA",
    ):
        assert needle in text


def test_render_report_empty_analyze_prints_none_span_and_empty_gate_clause(
    tmp_path: Path,
) -> None:
    path = _db(tmp_path)
    text = gl.render_report(gl.analyze(str(path), hours=6))
    assert "spans None to None" in text
    assert "gate_log table is EMPTY (0 rows)." in text
    assert "  (none)" in text
    assert "top 20 by discovered" in text
    assert "#1 discovered -> gate-passed: drop=0/0 (0.0%)" in text


def test_render_report_truncates_series_table_to_top20(tmp_path: Path) -> None:
    path = _db(tmp_path)
    ts = _space(datetime.now(timezone.utc) - timedelta(minutes=1))
    rows = [(ts, f"T{i:02d}", 0) for i in range(20) for _ in range(100 + i)]
    rows += [(ts, f"T{i:02d}", 0) for i in range(20, 25)]
    _bulk_signals(path, rows)
    text = gl.render_report(gl.analyze(str(path), hours=6))
    assert "top 20 by discovered" in text
    assert "T19" in text
    assert "T20" not in text


def test_render_report_gate_log_present_clause(tmp_path: Path) -> None:
    path = _db(tmp_path)
    ts = _space(datetime.now(timezone.utc) - timedelta(minutes=1))
    for i in range(3):
        _gate(path, ts, "KGA", f"gate_{i}")
    text = gl.render_report(gl.analyze(str(path), hours=6))
    assert "gate_log has 3 rows" in text
    assert "instrumentation present" in text


# --- CLI -----------------------------------------------------------------------


def test_cli_json_output_matches_analyze(tmp_path: Path) -> None:
    path = _db(tmp_path)
    ts = _space(datetime.now(timezone.utc) - timedelta(minutes=1))
    _signal(path, ts, "KCLI", executed=1, reason="ok")
    _order(path, ts, "KCLI")
    _fill(path, ts, "KCLI")
    direct = gl.analyze(str(path), hours=6)
    proc = _run_cli("--db", str(path), "--hours", "6", "--json")
    assert proc.returncode == 0
    assert proc.stderr == ""
    data = json.loads(proc.stdout)
    assert data["totals"] == direct["totals"]
    got = [(lp["rank"], lp["drop"], lp["total"], lp["pct"])
           for lp in data["loss_points"]]
    want = [(lp["rank"], lp["drop"], lp["total"], lp["pct"])
            for lp in direct["loss_points"]]
    assert got == want


def test_cli_default_stdout_is_text_report(tmp_path: Path) -> None:
    path = _db(tmp_path)
    ts = _space(datetime.now(timezone.utc) - timedelta(minutes=1))
    _signal(path, ts, "KCLI", executed=1)
    proc = _run_cli("--db", str(path), "--hours", "6")
    assert proc.returncode == 0
    assert "GATE-LOG LOSS ATTRIBUTION REPORT" in proc.stdout


def test_cli_output_file_writes_json_and_reports_path_on_stderr(tmp_path: Path) -> None:
    path = _db(tmp_path)
    ts = _space(datetime.now(timezone.utc) - timedelta(minutes=1))
    _signal(path, ts, "KCLI", executed=1)
    out = tmp_path / "report.json"
    proc = _run_cli("--db", str(path), "--hours", "6",
                    "--output-file", str(out), "--json")
    assert proc.returncode == 0
    assert proc.stdout == ""
    assert f"Report written to {out}" in proc.stderr
    assert json.loads(out.read_text())["totals"]["signals"] == 1


def test_cli_invalid_hours_exits_2(tmp_path: Path) -> None:
    path = _db(tmp_path)
    proc = _run_cli("--db", str(path), "--hours", "abc")
    assert proc.returncode == 2
    assert "invalid int value: 'abc'" in proc.stderr


def test_cli_missing_db_exits_1_with_operational_error(tmp_path: Path) -> None:
    proc = _run_cli("--db", str(tmp_path / "missing.db"), "--hours", "6")
    assert proc.returncode == 1
    assert "unable to open database file" in proc.stderr
    assert "OperationalError" in proc.stderr


def test_cli_negative_hours_accepted_but_empty_window(tmp_path: Path) -> None:
    path = _db(tmp_path)
    ts = _space(datetime.now(timezone.utc) - timedelta(seconds=5))
    _signal(path, ts, "KCLI", executed=1)
    proc = _run_cli("--db", str(path), "--hours", "-1", "--json")
    assert proc.returncode == 0
    assert json.loads(proc.stdout)["totals"]["signals"] == 0