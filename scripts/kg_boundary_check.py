#!/usr/bin/env python3
"""KG single-valued boundary check - the practice that must follow every
kg_supersede / kg_invalidate: at t-1ms and t+1ms of the transition there is
EXACTLY ONE current value for that subject+predicate.

Single-valued means one row is current at a time: current(t) is the row whose
valid_from <= t and whose valid_to is NULL or >= t (the closed interval, so the
boundary instant itself is unambiguous in both directions).

Usage:
  scripts/kg_boundary_check.py --subject poly_us_trader --predicate measured_win_rate_92_99c
  scripts/kg_boundary_check.py --scan            # every subject+predicate pair
  scripts/kg_boundary_check.py --scan --db PATH  # a copy, never the live hub DB
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import sqlite3
import sys

DEFAULT_DB = "/var/lib/superbot/mempalace/knowledge_graph.sqlite3"


def _to_ms(ts):
    """KG timestamps are second-granularity '...Z' strings; millisecond
    suffixes do not compare correctly against them as text, so compare epoch ms."""
    if not ts:
        return None
    text = str(ts).strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        stamp = dt.datetime.fromisoformat(text)
    except ValueError:
        return None
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=dt.timezone.utc)
    return int(stamp.timestamp() * 1000)


def _rows(conn, subject, predicate):
    """Rows for one subject+predicate.

    The KG stores subjects percent-encoded ("poly%5Fus%5Ftrader") while the
    MCP surface decodes them for display, so a --subject passed as the decoded
    form must match the stored encoded row (and vice versa). Both forms are
    tried; a set keeps a row from being returned twice when they coincide.
    """
    seen = set()
    forms = {subject}
    try:
        from urllib.parse import unquote
        # The KG encodes "_" as "%5F" (a non-standard choice: "_" is an
        # unreserved character, so quote() would leave it alone). Encode and
        # decode both ways so either CLI form matches the stored row.
        forms.add(subject.replace("_", "%5F"))
        forms.add(unquote(subject))
    except Exception:
        pass
    out = []
    for form in forms:
        for row in conn.execute(
                "SELECT object, valid_from, valid_to FROM triples "
                "WHERE subject = ? AND predicate = ? AND valid_from IS NOT NULL",
                (form, predicate)).fetchall():
            key = (row[0], row[1], row[2])
            if key not in seen:
                seen.add(key)
                out.append(row)
    return out


def current_count(conn, subject, predicate, at):
    """Rows that are the single current value at instant `at` (closed interval)."""
    at_ms = _to_ms(at)
    return sum(
        1 for _obj, frm, to in _rows(conn, subject, predicate)
        if _to_ms(frm) is not None and _to_ms(frm) <= at_ms
        and (to is None or (_to_ms(to) is not None and _to_ms(to) >= at_ms)))


def value_at(conn, subject, predicate, at):
    at_ms = _to_ms(at)
    best = None
    for obj, frm, to in _rows(conn, subject, predicate):
        if _to_ms(frm) is None or _to_ms(frm) > at_ms:
            continue
        if to is not None and (_to_ms(to) is None or _to_ms(to) < at_ms):
            continue
        if best is None or _to_ms(frm) >= _to_ms(best[1]):
            best = (obj, frm)
    return [best[0]] if best else None


def shift(ts, millis):
    """Millisecond-accurate: the check is about t-1ms and t+1ms, and a
    second-granularity shift would collapse both onto the transition instant."""
    stamp = dt.datetime.strptime(ts, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=dt.timezone.utc)
    stamp += dt.timedelta(milliseconds=millis)
    return stamp.strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def check_fact(conn, subject, predicate):
    """For every transition of this fact, verify exactly one value each side.

    A transition is a row's valid_to: the instant that value stopped being the
    single current one. The row's valid_from is a start, not a transition.
    """
    problems = []
    transitions = conn.execute(
        "SELECT DISTINCT valid_to FROM triples WHERE subject = ? AND predicate = ? "
        "AND valid_to IS NOT NULL ORDER BY valid_to",
        (subject, predicate)).fetchall()
    for (ts,) in transitions:
        minus, plus = shift(ts, -1), shift(ts, 1)
        before, after = current_count(conn, subject, predicate, minus), \
            current_count(conn, subject, predicate, plus)
        if before != 1 or after != 1:
            problems.append({
                "transition": ts, "at_minus_1ms": before, "at_plus_1ms": after,
                "value_before": value_at(conn, subject, predicate, minus),
                "value_after": value_at(conn, subject, predicate, plus)})
    now = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    live = current_count(conn, subject, predicate, now)
    return {"subject": subject, "predicate": predicate, "transitions": len(transitions),
            "live_current": live, "problems": problems,
            "ok": live == 1 and not problems}


def scan(db):
    """Temporal single-valuedness: at no instant may two rows of the same
    subject+predicate both be current, and no interval may end without a
    successor starting at that same instant."""
    conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    try:
        overlaps = []
        for s, p in conn.execute(
                "SELECT DISTINCT subject, predicate FROM triples").fetchall():
            rows = [(o, _to_ms(f), _to_ms(t)) for o, f, t in
                    _rows(conn, s, p)]
            rows.sort(key=lambda r: r[1])
            for i in range(len(rows) - 1):
                for j in range(i + 1, len(rows)):
                    if rows[i][2] is None or rows[j][1] < rows[i][2]:
                        overlaps.append(
                            {"subject": s, "predicate": p,
                             "object_a": rows[i][0], "object_b": rows[j][0]})
        dangling = conn.execute(
            "SELECT subject, predicate, valid_to FROM triples "
            "WHERE valid_to IS NOT NULL AND NOT EXISTS ("
            "  SELECT 1 FROM triples t2 WHERE t2.subject = triples.subject "
            "  AND t2.predicate = triples.predicate AND t2.valid_from = triples.valid_to)"
        ).fetchall()
        return {"db": db, "overlapping_intervals": overlaps,
                "expired_without_successor": [
                    {"subject": s, "predicate": p, "valid_to": v}
                    for s, p, v in dangling],
                "ok": not overlaps and not dangling,
                # a boundary violation is the operator's problem, not just a
                # non-zero exit: scheduled_jobs.run_due alerts on this key
                "alert": bool(overlaps or dangling)}
    finally:
        conn.close()


def main(argv=None):
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--db", default=DEFAULT_DB)
    parser.add_argument("--scan", action="store_true", help="check every fact pair")
    parser.add_argument("--subject")
    parser.add_argument("--predicate")
    args = parser.parse_args(argv)

    if args.scan:
        result = scan(args.db)
        print(json.dumps(result, indent=1))
        return 0 if result["ok"] else 1
    if not (args.subject and args.predicate):
        parser.error("--subject and --predicate (or --scan)")
    conn = sqlite3.connect(f"file:{args.db}?mode=ro", uri=True)
    try:
        result = check_fact(conn, args.subject, args.predicate)
    finally:
        conn.close()
    print(json.dumps(result, indent=1))
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())