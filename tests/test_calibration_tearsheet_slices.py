"""Focused tests for epoch-scoped tearsheet slices (read-only, tmp_path only)."""
import importlib.util
import json
import os
import sqlite3
import subprocess
import sys
from datetime import datetime, timezone

import pytest

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_CT_PATH = os.path.join(REPO_ROOT, "scripts", "calibration_tearsheet.py")


def _load_tearsheet():
    # Load the scratch checkout's script by path so the tests cannot silently
    # exercise a different checkout already present in sys.modules.
    spec = importlib.util.spec_from_file_location("tearsheet_under_test", _CT_PATH)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


ct = _load_tearsheet()


def _make_db(path, rows):
    conn = sqlite3.connect(path)
    conn.execute("""CREATE TABLE orders (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        ts TEXT NOT NULL,
        ticker TEXT NOT NULL,
        side TEXT NOT NULL,
        action TEXT DEFAULT 'buy',
        contracts REAL NOT NULL,
        price_cents INTEGER NOT NULL,
        order_id TEXT,
        status TEXT,
        fees_dollars REAL,
        fill_price_cents INTEGER,
        outcome_won INTEGER,
        pnl_dollars REAL,
        settled_at TEXT,
        edge REAL,
        minutes_left REAL
    )""")
    for r in rows:
        conn.execute(
            "INSERT INTO orders (id, ts, ticker, side, action, contracts, price_cents, "
            "status, fees_dollars, fill_price_cents, outcome_won, pnl_dollars, "
            "settled_at, edge, minutes_left) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            r,
        )
    conn.commit()
    conn.close()


def _row(i, ts, settled_at, pnl, edge=None):
    return (i, ts, "K%d" % i, "yes", "buy", 1.0, 50, "settled", 0.0, 50,
            1 if pnl > 0 else 0, pnl, settled_at, edge, 10.0)


def _post_rows(start_id, count):
    rows = []
    for i in range(count):
        hour = i % 24
        rows.append(_row(start_id + i,
                        "2026-03-01T%02d:00:00+00:00" % hour,
                        "2026-03-02T%02d:00:00+00:00" % hour,
                        1.0))
    return rows


def _git(repo, *args):
    return subprocess.run(["git", "-C", repo, *args], check=True,
                          capture_output=True, text=True).stdout.strip()


def test_parse_iso_utc_normalizes_naive_and_offset():
    assert ct._parse_iso_utc("2026-01-01T05:00:00+05:00").timestamp() == 1767225600
    assert ct._parse_iso_utc("2026-01-01T00:00:00").timestamp() == 1767225600
    assert ct._parse_iso_utc("2026-01-01T00:00:00Z").timestamp() == 1767225600
    assert ct._parse_iso_utc("not-a-timestamp") is None


def test_since_ts_filters_cohort_and_keeps_all_time(tmp_path, capsys):
    kdb = str(tmp_path / "k.db")
    cutoff = "2026-01-03T00:00:00Z"
    _make_db(kdb, [
        # pre-cutoff on both timestamps
        _row(1, "2026-01-01T00:00:00+00:00", "2026-01-01T01:00:00+00:00", -1.0),
        _row(2, "2026-01-01T02:00:00+00:00", "2026-01-01T03:00:00+00:00", -1.0),
        # ts before cutoff, settled_at after -> included (settled_at wins)
        _row(3, "2026-01-02T23:00:00+00:00", "2026-01-03T01:00:00+00:00", 2.0),
        # ts after cutoff, settled_at before -> excluded (settled_at wins)
        _row(4, "2026-01-04T00:00:00+00:00", "2026-01-02T23:00:00+00:00", 0.5),
        # clearly after both
        _row(5, "2026-01-05T00:00:00+00:00", "2026-01-05T01:00:00+00:00", 1.5),
    ])
    rc = ct.main(["--kalshi-db", kdb, "--poly-db", str(tmp_path / "m.db"),
                  "--since-ts", cutoff, "--json"])
    assert rc == 0
    obj = json.loads(capsys.readouterr().out)
    assert obj["combined"]["n"] == 5  # all-time unchanged
    assert abs(obj["combined"]["net_pnl"] - 2.0) < 1e-9
    cohort = obj["cohort"]
    assert cohort["n"] == 2
    assert abs(cohort["net_pnl"] - 3.5) < 1e-9
    assert cohort["claim_ready"] is False
    assert cohort["excluded_undated"] == 0
    assert cohort["since_ts"] == "2026-01-03T00:00:00+00:00"
    assert cohort["since_commit"] is None
    assert cohort["commit_ts"] is None


def test_claim_ready_requires_50_cohort_rows(tmp_path, capsys):
    cutoff = "2026-02-01T00:00:00Z"
    pre = [_row(0, "2026-01-15T00:00:00+00:00",
               "2026-01-15T01:00:00+00:00", 1.0)]

    k49 = str(tmp_path / "k49.db")
    _make_db(k49, pre + _post_rows(1, 49))
    rc = ct.main(["--kalshi-db", k49, "--poly-db", str(tmp_path / "m49.db"),
                  "--since-ts", cutoff, "--json"])
    assert rc == 0
    o49 = json.loads(capsys.readouterr().out)
    assert o49["cohort"]["n"] == 49
    assert o49["cohort"]["claim_ready"] is False

    k50 = str(tmp_path / "k50.db")
    _make_db(k50, pre + _post_rows(1, 50))
    rc = ct.main(["--kalshi-db", k50, "--poly-db", str(tmp_path / "m50.db"),
                  "--since-ts", cutoff, "--json"])
    assert rc == 0
    o50 = json.loads(capsys.readouterr().out)
    assert o50["cohort"]["n"] == 50
    assert o50["cohort"]["claim_ready"] is True
    assert o50["combined"]["n"] == 51  # all-time unchanged


def test_resolve_since_commit_via_git(tmp_path):
    repo = str(tmp_path / "repo")
    os.makedirs(repo)
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test")
    with open(os.path.join(repo, "f.txt"), "w") as f:
        f.write("x\n")
    _git(repo, "add", "f.txt")
    _git(repo, "commit", "-q", "-m", "init")
    head_ts = int(_git(repo, "log", "-1", "--format=%ct"))

    epoch, iso = ct._resolve_since_commit("HEAD", repo)
    assert epoch == head_ts
    assert iso == datetime.fromtimestamp(head_ts, timezone.utc).isoformat()
    assert ct._resolve_since_commit("no-such-ref", repo) == (None, None)


def test_since_commit_cli_end_to_end(tmp_path, capsys):
    probe = subprocess.run(["git", "-C", REPO_ROOT, "rev-parse",
                           "--is-inside-work-tree"],
                          capture_output=True, text=True)
    if probe.returncode != 0 or probe.stdout.strip() != "true":
        pytest.skip("scratch checkout is not a git work tree")
    head_ts = int(_git(REPO_ROOT, "log", "-1", "--format=%ct"))
    kdb = str(tmp_path / "k.db")
    _make_db(kdb, [
        _row(1, "2026-01-01T00:00:00+00:00",
             "2026-01-01T01:00:00+00:00", 1.0),
        _row(2, "2030-01-01T00:00:00+00:00",
             datetime.fromtimestamp(head_ts + 3600, timezone.utc).isoformat(), 1.0),
    ])
    rc = ct.main(["--kalshi-db", kdb, "--poly-db", str(tmp_path / "m.db"),
                  "--since-commit", "HEAD", "--json"])
    assert rc == 0
    obj = json.loads(capsys.readouterr().out)
    assert obj["combined"]["n"] == 2
    assert obj["cohort"]["n"] == 1
    assert obj["cohort"]["since_commit"] == "HEAD"
    assert obj["cohort"]["commit_ts"] == head_ts


def test_json_check_uses_all_time_even_with_slice(tmp_path, capsys):
    kdb = str(tmp_path / "k.db")
    rows = []
    # 20 pre-cutoff losses: all-time is a ROLLBACK.
    for i in range(20):
        rows.append(_row(i + 1, "2026-01-01T00:00:00+00:00",
                         "2026-01-01T%02d:00:00+00:00" % (i % 24), -1.0))
    # 5 post-cutoff wins: the slice is positive but far below min_n.
    for i in range(5):
        rows.append(_row(21 + i, "2026-02-01T00:00:00+00:00",
                         "2026-02-01T%02d:00:00+00:00" % (i % 24), 1.0))
    _make_db(kdb, rows)
    rc = ct.main(["--kalshi-db", kdb, "--poly-db", str(tmp_path / "m.db"),
                  "--since-ts", "2026-02-01T00:00:00Z", "--json", "--check"])
    assert rc == 1  # all-time ROLLBACK, not the positive 5-row cohort
    obj = json.loads(capsys.readouterr().out)
    assert obj["check_status"] == "ROLLBACK"
    assert obj["cohort"]["n"] == 5
    assert abs(obj["cohort"]["net_pnl"] - 5.0) < 1e-9


def test_no_slice_omits_cohort_key(tmp_path, capsys):
    kdb = str(tmp_path / "k.db")
    _make_db(kdb, [_row(1, "2026-01-01T00:00:00+00:00",
                       "2026-01-01T01:00:00+00:00", 1.0)])
    rc = ct.main(["--kalshi-db", kdb, "--poly-db", str(tmp_path / "m.db"), "--json"])
    assert rc == 0
    obj = json.loads(capsys.readouterr().out)
    assert "cohort" not in obj
    assert obj["combined"]["n"] == 1


def test_since_ts_counts_undated_rows_as_excluded(tmp_path, capsys):
    kdb = str(tmp_path / "k.db")
    _make_db(kdb, [
        _row(1, "2026-01-01T00:00:00+00:00", "2026-01-01T01:00:00+00:00", 1.0),
        (2, "", "K2", "yes", "buy", 1.0, 50, "settled", 0.0, 50, 1, 1.0, "",
         None, 10.0),
    ])
    rc = ct.main(["--kalshi-db", kdb, "--poly-db", str(tmp_path / "m.db"),
                  "--since-ts", "2026-02-01T00:00:00Z", "--json"])
    assert rc == 0
    obj = json.loads(capsys.readouterr().out)
    assert obj["combined"]["n"] == 2  # all-time includes the undated row
    assert obj["cohort"]["n"] == 0
    assert obj["cohort"]["excluded_undated"] == 1


def test_cli_rejects_invalid_since_ts_and_both_options(tmp_path):
    kdb = str(tmp_path / "k.db")
    _make_db(kdb, [_row(1, "2026-01-01T00:00:00+00:00",
                       "2026-01-01T01:00:00+00:00", 1.0)])
    base = ["--kalshi-db", kdb, "--poly-db", str(tmp_path / "m.db")]
    assert ct.main(base + ["--since-ts", "not-a-date"]) == 2
    assert ct.main(base + ["--since-ts", "2026-01-01T00:00:00Z",
                          "--since-commit", "HEAD"]) == 2