#!/usr/bin/env python3
"""Read-only Kalshi paper-vs-settled reconciliation audit.

Compares a paper state JSON file with the local SQLite ledger and reports
whether the state, settled orders, and pnl_ledger agree. It never writes the
state file or the database.

Usage:
    python scripts/kalshi_paper_audit.py [--state STATE] [--db DB] [--json]
"""

import argparse
import json
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path

DEFAULT_STATE = "/var/lib/hydrogenbot/kalshi-paper-state.json"
DEFAULT_DB = "/var/lib/hydrogenbot/kalshi_local_dry.db"
TOLERANCE = 0.005


def _parse_ts(value):
    """Parse an SQLite/JSON timestamp into an aware UTC datetime, or None."""
    if value is None or value == "":
        return None
    if isinstance(value, (int, float)):
        try:
            return datetime.fromtimestamp(float(value), tz=timezone.utc)
        except (OverflowError, OSError, ValueError):
            return None
    text = str(value).strip()
    if not text:
        return None
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _iso(dt):
    return dt.isoformat() if dt is not None else None


def _load_state(path):
    with open(path, "r", encoding="utf-8") as fh:
        data = json.load(fh)
    if not isinstance(data, dict):
        raise ValueError("state file is not a JSON object")
    for key in ("start_balance", "pnl", "settlement_pnl", "exit_pnl", "ledger"):
        if key not in data:
            raise ValueError("state file missing required key %r" % key)
    if not isinstance(data["ledger"], list):
        raise ValueError("state ledger must be a list")
    return data


def _aggregate_state(data):
    ledger = data["ledger"]
    pnl_sum = 0.0
    times = []
    for entry in ledger:
        if not isinstance(entry, dict):
            continue
        try:
            pnl_sum += float(entry.get("pnl", 0) or 0)
        except (TypeError, ValueError):
            pass
        dt = _parse_ts(entry.get("ts"))
        if dt is not None:
            times.append(dt)
    return {
        "start_balance": float(data.get("start_balance", 0) or 0),
        "pnl": float(data.get("pnl", 0) or 0),
        "settlement_pnl": float(data.get("settlement_pnl", 0) or 0),
        "exit_pnl": float(data.get("exit_pnl", 0) or 0),
        "ledger_count": len(ledger),
        "ledger_pnl_sum": round(pnl_sum, 4),
        "first_dt": min(times) if times else None,
        "last_dt": max(times) if times else None,
    }


def _open_ro(path):
    resolved = Path(path).resolve()
    uri = resolved.as_uri() + "?mode=ro"
    conn = sqlite3.connect(uri, uri=True)
    conn.execute("PRAGMA query_only = ON")
    return conn


def _aggregate_db(conn):
    settled_rows = conn.execute(
        "SELECT settled_at, ts, pnl_dollars, fees_dollars "
        "FROM orders WHERE status = 'settled' AND pnl_dollars IS NOT NULL"
    ).fetchall()
    settled_n = 0
    settled_pnl = 0.0
    settled_fees = 0.0
    settled_times = []
    rows = []
    for settled_at, ts, pnl, fee in settled_rows:
        settled_n += 1
        settled_pnl += float(pnl or 0)
        settled_fees += float(fee or 0)
        dt = _parse_ts(settled_at or ts)
        if dt is not None:
            settled_times.append(dt)
        rows.append((dt, float(pnl or 0)))

    ledger_rows = conn.execute(
        "SELECT applied_at, realized_pnl_dollars, fee_dollars FROM pnl_ledger"
    ).fetchall()
    ledger_n = len(ledger_rows)
    ledger_pnl = round(sum(float(r[1] or 0) for r in ledger_rows), 4)
    ledger_fees = round(sum(float(r[2] or 0) for r in ledger_rows), 4)
    ledger_times = [dt for dt in (_parse_ts(r[0]) for r in ledger_rows) if dt is not None]

    executed_count = int(conn.execute(
        "SELECT count(*) FROM orders WHERE status = 'executed'"
    ).fetchone()[0])
    exit_row = conn.execute(
        "SELECT count(*), sum(realized_pnl_dollars) FROM pnl_ledger "
        "WHERE idempotency_key LIKE 'exit:%'"
    ).fetchone()
    exit_count = int(exit_row[0] or 0)
    exit_pnl = round(float(exit_row[1] or 0), 4)

    return {
        "settled_count": settled_n,
        "settled_pnl": round(settled_pnl, 4),
        "settled_fees": round(settled_fees, 4),
        "settled_first_dt": min(settled_times) if settled_times else None,
        "settled_last_dt": max(settled_times) if settled_times else None,
        "settled_rows": rows,
        "pnl_ledger_count": ledger_n,
        "pnl_ledger_pnl": ledger_pnl,
        "pnl_ledger_fees": ledger_fees,
        "pnl_ledger_first_dt": min(ledger_times) if ledger_times else None,
        "pnl_ledger_last_dt": max(ledger_times) if ledger_times else None,
        "executed_orders_count": executed_count,
        "exit_ledger_rows_count": exit_count,
        "exit_ledger_pnl": exit_pnl,
    }


def reconcile_paper_vs_settled(state_path, db_path):
    """Return a read-only reconciliation report; raises on unreadable input."""
    state_raw = _load_state(state_path)
    state = _aggregate_state(state_raw)
    conn = _open_ro(db_path)
    try:
        db = _aggregate_db(conn)
    finally:
        conn.close()

    first_dt = state["first_dt"]
    pre_count = 0
    pre_pnl = 0.0
    for dt, pnl in db["settled_rows"]:
        if first_dt is None or (dt is not None and dt < first_dt):
            pre_count += 1
            pre_pnl += pnl
    pre_pnl = round(pre_pnl, 4)

    state_gap = round(state["pnl"] - db["settled_pnl"], 4)
    ledger_state_gap = round(state["ledger_pnl_sum"] - state["pnl"], 4)
    ledger_settled_gap = round(db["pnl_ledger_pnl"] - db["settled_pnl"], 4)
    state_matches = abs(state_gap) <= TOLERANCE
    state_ledger_matches = abs(ledger_state_gap) <= TOLERANCE
    ledger_matches = abs(ledger_settled_gap) <= TOLERANCE
    ok = state_matches and state_ledger_matches and ledger_matches and pre_count == 0

    return {
        "state_path": str(state_path),
        "db_path": str(db_path),
        "state": {
            "start_balance": state["start_balance"],
            "pnl": state["pnl"],
            "settlement_pnl": state["settlement_pnl"],
            "exit_pnl": state["exit_pnl"],
            "ledger_count": state["ledger_count"],
            "ledger_pnl_sum": state["ledger_pnl_sum"],
            "first_ts": _iso(state["first_dt"]),
            "last_ts": _iso(state["last_dt"]),
        },
        "db_settled": {
            "count": db["settled_count"],
            "pnl": db["settled_pnl"],
            "fees": db["settled_fees"],
            "earliest_ts": _iso(db["settled_first_dt"]),
            "latest_ts": _iso(db["settled_last_dt"]),
        },
        "pnl_ledger": {
            "count": db["pnl_ledger_count"],
            "pnl": db["pnl_ledger_pnl"],
            "fees": db["pnl_ledger_fees"],
            "earliest_ts": _iso(db["pnl_ledger_first_dt"]),
            "latest_ts": _iso(db["pnl_ledger_last_dt"]),
        },
        "executed_orders_count": db["executed_orders_count"],
        "exit_ledger_rows": {
            "count": db["exit_ledger_rows_count"],
            "pnl": db["exit_ledger_pnl"],
        },
        "pre_cutoff": {
            "settled_count": pre_count,
            "pnl": pre_pnl,
        },
        "gaps": {
            "state_vs_settled_gap": state_gap,
            "state_matches_settled": state_matches,
            "state_ledger_vs_pnl_gap": ledger_state_gap,
            "state_ledger_matches_pnl": state_ledger_matches,
            "pnl_ledger_vs_settled_gap": ledger_settled_gap,
            "pnl_ledger_matches_settled": ledger_matches,
        },
        "ok": ok,
    }


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Read-only Kalshi paper-vs-settled reconciliation audit"
    )
    parser.add_argument("--state", default=DEFAULT_STATE)
    parser.add_argument("--db", default=DEFAULT_DB)
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)

    try:
        report = reconcile_paper_vs_settled(args.state, args.db)
    except Exception as exc:
        print("ERROR: Kalshi paper audit failed: %s" % exc, file=sys.stderr)
        return 1

    if args.json:
        print(json.dumps(report, sort_keys=True))
    else:
        print("=== Kalshi paper-vs-settled audit ===")
        print("State pnl          : %.4f" % report["state"]["pnl"])
        print("State ledger sum   : %.4f (n=%d)" % (
            report["state"]["ledger_pnl_sum"], report["state"]["ledger_count"]))
        print("State first_ts     : %s" % report["state"]["first_ts"])
        print("DB settled         : pnl=%.4f (n=%d, fees=%.4f)" % (
            report["db_settled"]["pnl"], report["db_settled"]["count"],
            report["db_settled"]["fees"]))
        print("DB pnl_ledger      : pnl=%.4f (n=%d, fees=%.4f)" % (
            report["pnl_ledger"]["pnl"], report["pnl_ledger"]["count"],
            report["pnl_ledger"]["fees"]))
        print("Pre-cutoff settled : count=%d pnl=%.4f" % (
            report["pre_cutoff"]["settled_count"],
            report["pre_cutoff"]["pnl"]))
        print("Executed orders    : %d" % report["executed_orders_count"])
        print("Exit-ledger rows   : count=%d pnl=%.4f" % (
            report["exit_ledger_rows"]["count"], report["exit_ledger_rows"]["pnl"]))
        print("Gaps               : %s" % json.dumps(
            report["gaps"], sort_keys=True))
        print("overall_ok         : %s" % report["ok"])
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
