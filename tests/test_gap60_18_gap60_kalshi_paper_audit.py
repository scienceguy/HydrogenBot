"""Unit tests for scripts/kalshi_paper_audit.py (DRY, read-only, tmp fixtures).

Uses a throwaway SQLite DB and JSON state in tmp_path; the tool opens the DB
read-only (mode=ro + query_only) and never writes. No network/keys/services.

Pinned behaviors:
  * _parse_ts: None/"" -> None; int/float epoch -> aware UTC; trailing Z and
    naive strings -> aware UTC (naive assumed UTC); invalid -> None.
  * _load_state: non-object -> ValueError; missing any required key
    (start_balance/pnl/settlement_pnl/exit_pnl/ledger) -> ValueError; ledger
    not a list -> ValueError.
  * _aggregate_state: skips non-dict ledger entries and non-numeric pnl, sums
    numeric pnl, defaults numeric fields to 0, first/last parsed ts or None.
  * reconcile_paper_vs_settled: settled excludes NULL pnl; counts executed
    orders; counts exit:% ledger rows separately; pre_cutoff = settled rows
    before the state's first ts; ok = all three gaps within TOLERANCE (0.005)
    AND pre_cutoff == 0; read-only (files unchanged).
  * main: text/json output, exit 0 iff ok, exit 1 with "ERROR: ..." on stderr
    when reconciliation raises.
"""

import json
import sqlite3
import sys
from datetime import datetime, timezone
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


# ---------------------------------------------------------------- _parse_ts


def test_parse_ts_none_empty_invalid_return_none():
    assert k._parse_ts(None) is None
    assert k._parse_ts("") is None
    assert k._parse_ts("notadate") is None


def test_parse_ts_epoch_int_and_float_are_utc_aware():
    assert k._parse_ts(0) == datetime(1970, 1, 1, tzinfo=timezone.utc)
    assert k._parse_ts(1704067200) == datetime(2024, 1, 1, tzinfo=timezone.utc)
    assert k._parse_ts(1704067200.0) == datetime(2024, 1, 1, tzinfo=timezone.utc)


def test_parse_ts_z_suffix_and_naive_are_utc_aware():
    assert k._parse_ts("2024-01-01T00:00:00Z") == datetime(2024, 1, 1, tzinfo=timezone.utc)
    # naive is assumed UTC
    assert k._parse_ts("2024-01-01T00:00:00") == datetime(2024, 1, 1, tzinfo=timezone.utc)


# ---------------------------------------------------------------- _load_state


def test_load_state_rejects_non_object(tmp_path):
    p = tmp_path / "s.json"
    p.write_text(json.dumps([1, 2, 3]))
    with pytest.raises(ValueError, match="not a JSON object"):
        k._load_state(p)


@pytest.mark.parametrize("missing", ["start_balance", "pnl", "settlement_pnl",
                                    "exit_pnl", "ledger"])
def test_load_state_missing_required_key(tmp_path, missing):
    state = {"start_balance": 1.0, "pnl": 0.0, "settlement_pnl": 0.0,
             "exit_pnl": 0.0, "ledger": []}
    del state[missing]
    p = tmp_path / "s.json"
    p.write_text(json.dumps(state))
    with pytest.raises(ValueError, match=f"missing required key {missing!r}"):
        k._load_state(p)


def test_load_state_ledger_not_list(tmp_path):
    p = tmp_path / "s.json"
    p.write_text(json.dumps({"start_balance": 1.0, "pnl": 0.0, "settlement_pnl": 0.0,
                            "exit_pnl": 0.0, "ledger": {}}))
    with pytest.raises(ValueError, match="state ledger must be a list"):
        k._load_state(p)


# ---------------------------------------------------------------- _aggregate_state


def test_aggregate_state_skips_bad_entries_and_defaults():
    agg = k._aggregate_state({
        "start_balance": "5",
        "pnl": None,
        "settlement_pnl": 0,
        "exit_pnl": 0,
        "ledger": [
            123,                                  # non-dict: skipped
            {"pnl": "bad", "ts": "badts"},         # non-numeric pnl: skipped
            {"pnl": 2.5, "ts": None},              # no ts
            {"pnl": 3.0, "ts": "2024-01-01T00:00:00+00:00"},
        ],
    })
    assert agg["start_balance"] == 5.0
    assert agg["pnl"] == 0.0
    assert agg["ledger_count"] == 4            # len(ledger), includes skipped
    assert agg["ledger_pnl_sum"] == 5.5        # 2.5 + 3.0
    assert agg["first_dt"] == datetime(2024, 1, 1, tzinfo=timezone.utc)
    assert agg["last_dt"] == datetime(2024, 1, 1, tzinfo=timezone.utc)


def test_aggregate_state_no_valid_times_is_none():
    agg = k._aggregate_state({"start_balance": 0, "pnl": 0, "settlement_pnl": 0,
                             "exit_pnl": 0, "ledger": [{"pnl": 1, "ts": "bad"}]})
    assert agg["first_dt"] is None
    assert agg["last_dt"] is None


# ---------------------------------------------------------------- reconcile


def _clean(tmp_path):
    """One settled order, one ledger fill, consistent state -> ok True."""
    db = _make_db(tmp_path,
                  orders=[("o1", "settled", 8.0, 0.0, T0, T0)],
                  ledger=[(T0, 8.0, 0.0, "fill:o1")])
    state = _make_state(tmp_path, pnl=8.0, settlement_pnl=8.0,
                        ledger=[{"pnl": 8.0, "ts": T0}])
    return db, state


def test_reconcile_clean_is_ok(tmp_path):
    db, state = _clean(tmp_path)
    r = k.reconcile_paper_vs_settled(state, db)
    assert r["ok"] is True
    assert r["gaps"]["state_vs_settled_gap"] == 0.0
    assert r["gaps"]["state_ledger_vs_pnl_gap"] == 0.0
    assert r["gaps"]["pnl_ledger_vs_settled_gap"] == 0.0
    assert r["pre_cutoff"] == {"settled_count": 0, "pnl": 0.0}
    assert r["db_settled"]["count"] == 1
    assert r["db_settled"]["pnl"] == 8.0
    assert r["pnl_ledger"]["count"] == 1
    assert r["executed_orders_count"] == 0
    assert r["exit_ledger_rows"] == {"count": 0, "pnl": 0.0}


def test_reconcile_state_vs_settled_gap(tmp_path):
    db, state = _clean(tmp_path)
    state.write_text(json.dumps({**json.loads(state.read_text()), "pnl": 9.0}))
    r = k.reconcile_paper_vs_settled(state, db)
    assert r["ok"] is False
    assert r["gaps"]["state_vs_settled_gap"] == 1.0
    assert r["gaps"]["state_matches_settled"] is False


def test_reconcile_tolerance_accepts_small_gap(tmp_path):
    db, state = _clean(tmp_path)
    state.write_text(json.dumps({**json.loads(state.read_text()), "pnl": 8.004}))
    r = k.reconcile_paper_vs_settled(state, db)
    assert r["gaps"]["state_vs_settled_gap"] == 0.004
    assert r["gaps"]["state_matches_settled"] is True
    assert r["ok"] is True


def test_reconcile_tolerance_rejects_large_gap(tmp_path):
    db, state = _clean(tmp_path)
    state.write_text(json.dumps({**json.loads(state.read_text()), "pnl": 8.006}))
    r = k.reconcile_paper_vs_settled(state, db)
    assert r["gaps"]["state_matches_settled"] is False
    assert r["ok"] is False


def test_reconcile_pre_cutoff_blocks_ok(tmp_path):
    # a settled order BEFORE the state's first ts -> pre_cutoff non-empty -> ok False
    # (state first ts is T1, after o0; ledger still sums to the settled total so
    #  all three gaps are 0 - ok is blocked solely by pre_cutoff)
    db = _make_db(tmp_path,
                  orders=[("o0", "settled", 3.0, 0.0, "2024-01-01T00:00:00+00:00", "x"),
                          ("o1", "settled", 5.0, 0.0, T1, T1)],
                  ledger=[("2024-01-01T00:00:00+00:00", 3.0, 0.0, "fill:o0"),
                          (T1, 5.0, 0.0, "fill:o1")])
    state = _make_state(tmp_path, pnl=8.0, settlement_pnl=8.0, ledger=[
        {"pnl": 5.0, "ts": T1},
        {"pnl": 3.0, "ts": T2},
    ])
    r = k.reconcile_paper_vs_settled(state, db)
    assert r["pre_cutoff"]["settled_count"] == 1
    assert r["pre_cutoff"]["pnl"] == 3.0
    assert r["gaps"]["state_vs_settled_gap"] == 0.0
    assert r["gaps"]["state_ledger_vs_pnl_gap"] == 0.0
    assert r["gaps"]["pnl_ledger_vs_settled_gap"] == 0.0
    assert r["ok"] is False


def test_reconcile_excludes_null_pnl_settled(tmp_path):
    db = _make_db(tmp_path,
                  orders=[("o1", "settled", 8.0, 0.0, T0, T0),
                          ("o2", "settled", None, 0.0, T1, T1)],
                  ledger=[(T0, 8.0, 0.0, "fill:o1")])
    state = _make_state(tmp_path, pnl=8.0, settlement_pnl=8.0, ledger=[{"pnl": 8.0, "ts": T0}])
    r = k.reconcile_paper_vs_settled(state, db)
    assert r["db_settled"]["count"] == 1     # the NULL-pnl settled row is excluded
    assert r["db_settled"]["pnl"] == 8.0


def test_reconcile_executed_and_exit_counts(tmp_path):
    db = _make_db(tmp_path,
                  orders=[("o1", "settled", 8.0, 0.0, T0, T0),
                          ("o2", "executed", 999.0, 0.0, None, T0)],
                  ledger=[(T0, 8.0, 0.0, "fill:o1"),
                          (T2, 5.0, 0.0, "exit:o1")])
    state = _make_state(tmp_path, pnl=13.0, settlement_pnl=8.0, exit_pnl=5.0, ledger=[
        {"pnl": 8.0, "ts": T0}, {"pnl": 5.0, "ts": T2}])
    r = k.reconcile_paper_vs_settled(state, db)
    assert r["executed_orders_count"] == 1
    assert r["exit_ledger_rows"] == {"count": 1, "pnl": 5.0}
    assert r["pnl_ledger"]["count"] == 2
    assert r["pnl_ledger"]["pnl"] == 13.0
    assert r["db_settled"]["count"] == 1
    assert r["db_settled"]["pnl"] == 8.0


def test_reconcile_is_read_only(tmp_path):
    db, state = _clean(tmp_path)
    before_state = state.read_bytes()
    before_db = db.read_bytes()
    k.reconcile_paper_vs_settled(state, db)
    assert state.read_bytes() == before_state
    assert db.read_bytes() == before_db


def test_reconcile_missing_state_raises_file_not_found(tmp_path):
    db, _ = _clean(tmp_path)
    with pytest.raises(FileNotFoundError):
        k.reconcile_paper_vs_settled(tmp_path / "nope.json", db)


def test_reconcile_missing_db_raises_operational_error(tmp_path):
    _, state = _clean(tmp_path)
    with pytest.raises(sqlite3.OperationalError):
        k.reconcile_paper_vs_settled(state, tmp_path / "nope.db")


# ---------------------------------------------------------------- main()


def _clean_paths(tmp_path):
    return _clean(tmp_path)


def test_main_text_ok_exit_zero(capsys, tmp_path):
    db, state = _clean_paths(tmp_path)
    assert k.main(["--state", str(state), "--db", str(db)]) == 0
    out = capsys.readouterr().out
    assert "overall_ok         : True" in out
    assert "State pnl" in out
    assert "DB settled" in out
    assert "Pre-cutoff settled" in out
    assert "Executed orders" in out
    assert "Exit-ledger rows" in out
    assert "Gaps" in out


def test_main_json_parseable_and_exit(capsys, tmp_path):
    db, state = _clean_paths(tmp_path)
    assert k.main(["--state", str(state), "--db", str(db), "--json"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["ok"] is True
    assert set(report) >= {"state", "db_settled", "pnl_ledger",
                          "executed_orders_count", "exit_ledger_rows",
                          "pre_cutoff", "gaps"}


def test_main_exit_one_when_not_ok(capsys, tmp_path):
    db, state = _clean_paths(tmp_path)
    state.write_text(json.dumps({**json.loads(state.read_text()), "pnl": 99.0}))
    assert k.main(["--state", str(state), "--db", str(db)]) == 1
    assert "overall_ok         : False" in capsys.readouterr().out


def test_main_error_on_bad_state_exits_one(capsys, tmp_path):
    db, _ = _clean_paths(tmp_path)
    bad = tmp_path / "bad.json"
    bad.write_text(json.dumps({"start_balance": 1.0}))   # missing keys
    assert k.main(["--state", str(bad), "--db", str(db)]) == 1
    err = capsys.readouterr().err
    assert err.startswith("ERROR: Kalshi paper audit failed:")
    assert "missing required key" in err