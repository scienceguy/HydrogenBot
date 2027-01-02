#!/usr/bin/env python3
"""GAP113-02 deep edge audit: scripts/kalshi_paper_audit.py (read-only, tmp fixtures).

Existing coverage mapped (NOT restated here):
- tests/test_kalshi_paper_audit.py (5 tests): clean exit 0; epoch-reset gap
  detected; executed orders + exit ledger reported; no-write invariant;
  missing state/db fail cleanly (exit 1, no traceback).
- tests/test_gap60_18_gap60_kalshi_paper_audit.py (18 tests): _parse_ts
  None/""/invalid -> None, int/float epoch, Z suffix and naive->UTC;
  _load_state non-object/missing key/ledger-not-list -> ValueError;
  _aggregate_state skips non-dict and non-numeric pnl, ledger_count includes
  skipped, first/last or None; reconcile clean, gaps, tolerance 0.004 accept
  / 0.006 reject, pre_cutoff blocks (strict before), NULL pnl settled excluded,
  executed+exit counts, read-only, missing FileNotFoundError/OperationalError;
  main text/json/exit1/error.

NEW edges pinned here (measured 2027-01-02), each absent from both suites:
 1. _parse_ts bool True/False is an int subclass -> epoch+1s / epoch.
 2. _parse_ts non-finite (nan/inf) and out-of-range (1e19, +-10**19) -> None.
 3. _parse_ts non-UTC offset converted to UTC; padded whitespace accepted.
 4. _parse_ts lowercase 'z' and bytes -> None.
 5. _parse_ts date/datetime objects coerced via str (naive=UTC); aware/naive
    datetime -> UTC.
 6. _aggregate_state bool pnl True counts 1.0; numeric-string pnl '2.5'
    counts (lenient float() coercion).
 7. _aggregate_state non-finite pnl/state pnl/start_balance 'inf' propagate
    (nan/inf sums, no crash).
 8. reconcile with a state ledger holding only invalid ts -> first_dt None ->
    EVERY settled row counts as pre-cutoff -> ok False.
 9. pre_cutoff is strict (<): a settled row exactly == state first ts is NOT
    pre (ok True).
10. tolerance: a 0.005 gap passes (<=); the gap is round(...,4) BEFORE the
    check, so 0.00501 rounds to 0.005 and passes although the true gap is
    > 0.005 (silent widening), while 0.0054 fails.
11. fees and exit_pnl are reported but NOT gated: a fee mismatch (0.5 vs 0.0)
    and exit_pnl 999 vs an empty exit ledger still yield ok True.
12. executed_orders_count counts executed rows with NULL pnl (no pnl filter;
    settled excludes NULL pnl).
13. settled_at is preferred over ts; falsy settled_at ("" and 0) falls back
    to ts (mixed rows give earliest T1, latest T2).
14. a pnl_ledger row with NULL realized_pnl_dollars counts in the count and
    contributes 0 to the sum.
15. the exit ledger LIKE 'exit:%' is case-insensitive (EXIT:/Exit: counted)
    and matches the empty suffix 'exit:'.
16. settled rows with NULL/unparseable timestamps are counted in db_settled
    but escape pre_cutoff (dt None -> not pre), so ok can stay True.
17. errors: a state path that is a directory -> IsADirectoryError; a db path
    that is a directory -> sqlite3.OperationalError.
18. main: invalid JSON syntax -> exit 1 "ERROR:" with no traceback;
    non-object JSON ([1,2]/null/true/42) -> exit 1 "not a JSON object";
    an unknown argument -> SystemExit(2) (argparse, not caught).
19. JSON with NaN/Infinity literals is accepted by json.load (lenient) and
    propagates NaN; ok False; --json re-emits a non-standard NaN token.
"""

import contextlib
import io
import json
import math
import sqlite3
import sys
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))

import kalshi_paper_audit as k  # noqa: E402

T0 = "2024-01-02T00:00:00+00:00"
T1 = "2024-01-03T00:00:00+00:00"
T2 = "2024-01-04T00:00:00+00:00"


def _make_db(tmp_path, orders=(), ledger=()):
    db = tmp_path / "t.db"
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE orders (id TEXT, status TEXT, pnl_dollars REAL, "
                 "fees_dollars REAL, settled_at TEXT, ts TEXT)")
    conn.execute("CREATE TABLE pnl_ledger (id INTEGER PRIMARY KEY, applied_at TEXT, "
                 "realized_pnl_dollars REAL, fee_dollars REAL, idempotency_key TEXT)")
    for o in orders:
        conn.execute("INSERT INTO orders VALUES (?,?,?,?,?,?)", o)
    for l in ledger:
        conn.execute("INSERT INTO pnl_ledger (applied_at, realized_pnl_dollars, "
                     "fee_dollars, idempotency_key) VALUES (?,?,?,?)", l)
    conn.commit()
    conn.close()
    return db


def _make_state(tmp_path, **over):
    state = {"start_balance": 1000.0, "pnl": 0.0, "settlement_pnl": 0.0,
             "exit_pnl": 0.0, "ledger": []}
    state.update(over)
    p = tmp_path / "s.json"
    p.write_text(json.dumps(state))
    return p


def _settled(oid, pnl, fee=0.0, settled_at=T0, ts=T0):
    return (oid, "settled", pnl, fee, settled_at, ts)


def _executed(oid, pnl, ts=T0):
    return (oid, "executed", pnl, 0.0, None, ts)


def _ledger(applied, pnl, fee, key):
    return (applied, pnl, fee, key)


def _run_main(argv):
    """Run k.main(argv) capturing streams; return (rc, out, err)."""
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        try:
            rc = k.main(argv)
        except SystemExit as exc:
            rc = ("SystemExit", exc.code)
    return rc, out.getvalue(), err.getvalue()


# ---------------------------------------------------------------- 1-5: _parse_ts


def test_parse_ts_bool_is_epoch():
    utc = __import__("datetime").timezone.utc
    import datetime as dt
    assert k._parse_ts(True) == dt.datetime(1970, 1, 1, 0, 0, 1, tzinfo=utc)
    assert k._parse_ts(False) == dt.datetime(1970, 1, 1, 0, 0, 0, tzinfo=utc)


def test_parse_ts_non_finite_and_out_of_range_return_none():
    assert k._parse_ts(float("nan")) is None
    assert k._parse_ts(float("inf")) is None
    assert k._parse_ts(float("-inf")) is None
    assert k._parse_ts(1e19) is None
    assert k._parse_ts(10 ** 19) is None
    assert k._parse_ts(-10 ** 19) is None


def test_parse_ts_offset_and_padded_whitespace():
    import datetime as dt
    utc = dt.timezone.utc
    assert k._parse_ts("2024-01-01T05:30:00+05:30") == dt.datetime(
        2024, 1, 1, tzinfo=utc)
    assert k._parse_ts("  2024-01-01T00:00:00Z  ") == dt.datetime(
        2024, 1, 1, tzinfo=utc)


def test_parse_ts_lowercase_z_and_bytes_return_none():
    assert k._parse_ts("2024-01-01T00:00:00z") is None
    assert k._parse_ts(b"2024-01-01T00:00:00Z") is None


def test_parse_ts_date_and_datetime_coerced_via_str():
    import datetime as dt
    utc = dt.timezone.utc
    assert k._parse_ts(dt.date(2024, 1, 1)) == dt.datetime(2024, 1, 1, tzinfo=utc)
    assert k._parse_ts(dt.datetime(2024, 1, 1, tzinfo=utc)) == dt.datetime(
        2024, 1, 1, tzinfo=utc)
    assert k._parse_ts(dt.datetime(2024, 1, 1)) == dt.datetime(2024, 1, 1, tzinfo=utc)


# ---------------------------------------------------------------- 6-7: _aggregate_state


def test_aggregate_state_bool_and_numeric_string_pnl_count():
    agg = k._aggregate_state({"start_balance": 0, "pnl": 0, "settlement_pnl": 0,
                             "exit_pnl": 0,
                             "ledger": [{"pnl": True, "ts": T0},
                                        {"pnl": "2.5", "ts": T0}]})
    assert agg["ledger_pnl_sum"] == 3.5


def test_aggregate_state_non_finite_propagate():
    nan_sum = k._aggregate_state({"start_balance": 0, "pnl": 0, "settlement_pnl": 0,
                                 "exit_pnl": 0,
                                 "ledger": [{"pnl": float("nan"), "ts": T0}]})
    assert math.isnan(nan_sum["ledger_pnl_sum"])
    inf_sum = k._aggregate_state({"start_balance": 0, "pnl": 0, "settlement_pnl": 0,
                                 "exit_pnl": 0,
                                 "ledger": [{"pnl": float("inf"), "ts": T0}]})
    assert inf_sum["ledger_pnl_sum"] == float("inf")
    nan_state = k._aggregate_state({"start_balance": 0, "pnl": float("nan"),
                                   "settlement_pnl": 0, "exit_pnl": 0, "ledger": []})
    assert math.isnan(nan_state["pnl"])
    inf_start = k._aggregate_state({"start_balance": "inf", "pnl": 0,
                                   "settlement_pnl": 0, "exit_pnl": 0, "ledger": []})
    assert inf_start["start_balance"] == float("inf")


# ---------------------------------------------------------------- 8-10: reconcile edges


def test_reconcile_first_dt_none_makes_all_settled_pre_cutoff(tmp_path):
    db = _make_db(tmp_path, orders=[_settled("o1", 8.0)],
                  ledger=[_ledger(T0, 8.0, 0.0, "fill:o1")])
    state = _make_state(tmp_path, pnl=8.0, ledger=[{"pnl": 8.0, "ts": "bad"}])
    r = k.reconcile_paper_vs_settled(state, db)
    assert r["pre_cutoff"]["settled_count"] == 1
    assert r["pre_cutoff"]["pnl"] == 8.0
    assert r["ok"] is False


def test_pre_cutoff_strict_equal_first_ts_not_pre(tmp_path):
    db = _make_db(tmp_path, orders=[_settled("o1", 8.0)],
                  ledger=[_ledger(T0, 8.0, 0.0, "fill:o1")])
    state = _make_state(tmp_path, pnl=8.0, ledger=[{"pnl": 8.0, "ts": T0}])
    r = k.reconcile_paper_vs_settled(state, db)
    assert r["pre_cutoff"]["settled_count"] == 0
    assert r["ok"] is True


def test_tolerance_boundary_and_rounding_widening(tmp_path):
    db = _make_db(tmp_path, orders=[_settled("o1", 8.0)],
                  ledger=[_ledger(T0, 8.0, 0.0, "fill:o1")])
    # exactly at tolerance: passes (<=)
    s_eq = _make_state(tmp_path, pnl=8.005, ledger=[{"pnl": 8.005, "ts": T0}])
    r_eq = k.reconcile_paper_vs_settled(s_eq, db)
    assert r_eq["gaps"]["state_vs_settled_gap"] == 0.005
    assert r_eq["gaps"]["state_matches_settled"] is True
    assert r_eq["ok"] is True
    # just past tolerance, but the 4dp rounding hides it: 0.00501 -> 0.005
    s_wide = _make_state(tmp_path, pnl=8.00501,
                         ledger=[{"pnl": 8.00501, "ts": T0}])
    r_wide = k.reconcile_paper_vs_settled(s_wide, db)
    assert r_wide["gaps"]["state_vs_settled_gap"] == 0.005
    assert r_wide["ok"] is True  # silent widening: true gap 0.00501 > 0.005
    # clearly past tolerance: 0.0054 fails
    s_far = _make_state(tmp_path, pnl=8.0054, ledger=[{"pnl": 8.0054, "ts": T0}])
    r_far = k.reconcile_paper_vs_settled(s_far, db)
    assert r_far["gaps"]["state_vs_settled_gap"] == 0.0054
    assert r_far["gaps"]["state_matches_settled"] is False
    assert r_far["ok"] is False


def test_fees_and_exit_pnl_reported_but_ungated(tmp_path):
    db = _make_db(tmp_path, orders=[_settled("o1", 8.0, fee=0.50)],
                  ledger=[_ledger(T0, 8.0, 0.0, "fill:o1")])
    state = _make_state(tmp_path, pnl=8.0, exit_pnl=999.0,
                       ledger=[{"pnl": 8.0, "ts": T0}])
    r = k.reconcile_paper_vs_settled(state, db)
    assert r["ok"] is True  # fees and exit_pnl are not gated
    assert r["db_settled"]["fees"] == 0.50
    assert r["pnl_ledger"]["fees"] == 0.0
    assert r["exit_ledger_rows"] == {"count": 0, "pnl": 0.0}
    assert r["state"]["exit_pnl"] == 999.0


def test_executed_null_pnl_counted(tmp_path):
    db = _make_db(tmp_path,
                  orders=[_settled("o1", 8.0), _executed("o2", None)],
                  ledger=[_ledger(T0, 8.0, 0.0, "fill:o1")])
    state = _make_state(tmp_path, pnl=8.0, ledger=[{"pnl": 8.0, "ts": T0}])
    r = k.reconcile_paper_vs_settled(state, db)
    assert r["executed_orders_count"] == 1  # NULL-pnl executed still counted
    assert r["db_settled"]["count"] == 1     # NULL-pnl settled would be excluded


def test_settled_at_preferred_and_falsy_fallback(tmp_path):
    db = _make_db(tmp_path,
                  orders=[_settled("oA", 1.0, settled_at=T2, ts=T0),
                          _settled("oB", 2.0, settled_at="", ts=T1),
                          _settled("oC", 4.0, settled_at=0, ts=T2)],
                  ledger=[_ledger(T0, 7.0, 0.0, "fill:x")])
    state = _make_state(tmp_path, pnl=7.0, ledger=[{"pnl": 7.0, "ts": T2}])
    r = k.reconcile_paper_vs_settled(state, db)
    assert r["db_settled"]["count"] == 3
    assert r["db_settled"]["pnl"] == 7.0
    # settled_at wins when truthy (oA -> T2); "" and 0 fall back to ts (oB -> T1, oC -> T2)
    assert r["db_settled"]["earliest_ts"] == T1
    assert r["db_settled"]["latest_ts"] == T2


def test_pnl_ledger_null_realized_counted_as_zero(tmp_path):
    db = _make_db(tmp_path, orders=[_settled("o1", 8.0)],
                  ledger=[_ledger(T0, None, 0.0, "fill:o1")])
    state = _make_state(tmp_path, pnl=8.0, ledger=[{"pnl": 8.0, "ts": T0}])
    r = k.reconcile_paper_vs_settled(state, db)
    assert r["pnl_ledger"]["count"] == 1
    assert r["pnl_ledger"]["pnl"] == 0.0


def test_exit_like_case_insensitive_and_empty_suffix(tmp_path):
    db = _make_db(tmp_path,
                  orders=[_settled("o1", 8.0)],
                  ledger=[_ledger(T0, 8.0, 0.0, "EXIT:1"),
                          _ledger(T1, 5.0, 0.0, "exit:"),
                          _ledger(T2, 1.0, 0.0, "Exit:x")])
    state = _make_state(tmp_path, pnl=14.0, ledger=[
        {"pnl": 8.0, "ts": T0}, {"pnl": 5.0, "ts": T1}, {"pnl": 1.0, "ts": T2}])
    r = k.reconcile_paper_vs_settled(state, db)
    assert r["exit_ledger_rows"] == {"count": 3, "pnl": 14.0}


def test_undated_settled_escapes_pre_cutoff(tmp_path):
    db = _make_db(tmp_path,
                  orders=[_settled("o1", 8.0),
                          _settled("o2", 2.0, settled_at=None, ts="bad-ts")],
                  ledger=[_ledger(T0, 10.0, 0.0, "fill:x")])
    state = _make_state(tmp_path, pnl=10.0, ledger=[{"pnl": 10.0, "ts": T0}])
    r = k.reconcile_paper_vs_settled(state, db)
    assert r["db_settled"]["count"] == 2
    assert r["pre_cutoff"]["settled_count"] == 0  # dt None -> never pre
    assert r["ok"] is True


# ---------------------------------------------------------------- 17: directory paths


def test_directory_paths_raise(tmp_path):
    valid_db = _make_db(tmp_path, orders=[_settled("o1", 8.0)],
                       ledger=[_ledger(T0, 8.0, 0.0, "fill:o1")])
    good_state = _make_state(tmp_path, pnl=8.0, ledger=[{"pnl": 8.0, "ts": T0}])
    state_dir = tmp_path / "statedir"
    state_dir.mkdir()
    db_dir = tmp_path / "dbdir"
    db_dir.mkdir()
    with pytest.raises(IsADirectoryError):
        k.reconcile_paper_vs_settled(state_dir, valid_db)
    with pytest.raises(sqlite3.OperationalError):
        k.reconcile_paper_vs_settled(good_state, db_dir)


# ---------------------------------------------------------------- 18-19: main()


def test_main_invalid_json_and_non_object_exit_one(tmp_path):
    db = _make_db(tmp_path, orders=[_settled("o1", 8.0)],
                  ledger=[_ledger(T0, 8.0, 0.0, "fill:o1")])
    bad_json = tmp_path / "bad.json"
    bad_json.write_text("{not json", encoding="utf-8")
    rc, out, err = _run_main(["--state", str(bad_json), "--db", str(db)])
    assert rc == 1
    assert err.startswith("ERROR: Kalshi paper audit failed:")
    assert "Traceback" not in err
    for text in ["[1,2]", "null", "true", "42"]:
        p = tmp_path / ("nonobj_%s.json" % text)
        p.write_text(text, encoding="utf-8")
        rc2, _, err2 = _run_main(["--state", str(p), "--db", str(db)])
        assert rc2 == 1
        assert "not a JSON object" in err2


def test_main_unknown_arg_systemexit_two(tmp_path):
    rc, out, err = _run_main(["--bogus"])
    assert rc == ("SystemExit", 2)
    assert "unrecognized arguments" in err


def test_state_json_nan_literal_propagates_and_json_emits_nan(tmp_path):
    db = _make_db(tmp_path, orders=[_settled("o1", 8.0)],
                  ledger=[_ledger(T0, 8.0, 0.0, "fill:o1")])
    nan_state = tmp_path / "nan.json"
    nan_state.write_text(json.dumps({
        "start_balance": 100.0, "pnl": float("nan"), "settlement_pnl": 0.0,
        "exit_pnl": 0.0, "ledger": []}))
    r = k.reconcile_paper_vs_settled(nan_state, db)
    assert r["ok"] is False
    assert math.isnan(r["gaps"]["state_vs_settled_gap"])
    rc, out, _ = _run_main(["--state", str(nan_state), "--db", str(db), "--json"])
    assert rc == 1
    assert "NaN" in out  # non-standard JSON token re-emitted by --json