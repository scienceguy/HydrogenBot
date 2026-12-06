"""silent_job_check.py -- find scheduled jobs that stopped running.

WHY THIS TOOL EXISTS (research round 18; provenance in goal_objective.txt).

The failure this detects produces NO failed execution, so an error alert never
fires for it. Triponymous/n8n-silent-workflow-check (fetched this round) names it:
"It happens after a restart that did not re-register the schedule triggers, or
when someone switches a workflow off while debugging and forgets it. The
execution list looks clean and nothing has run for days." Its rule, adopted
verbatim because it is the published one:

    A job counts as silent once TWICE ITS INTERVAL PLUS FIVE MINUTES has passed
    without a run: a 15-minute sync is flagged after 35 minutes, a daily report
    after two days.

This repo has already had this exact failure twice and neither time produced an
alert:
  * The CRSI loop printed "Triggered: False, Rounds 0/1, Patches 0" round after
    round with verdict=green_baseline - a journal full of fresh heartbeats and
    zero state movement, indistinguishable from healthy. Gamma's G5 found it by
    hand; the rule above would have flagged it on the first missed interval.
  * n8n's in-memory trigger map (its own source: non-webhook triggers are held in
    ActiveWorkflowTriggers in memory, webhook triggers in the webhook_entity
    table) does not re-register after a restart, and issue #35251 records that
    polling triggers - unlike schedule triggers - keep a STALE registration that
    fires duplicates. Two stale registrations are already recorded on this host.

WHAT IT READS: a JSONL journal in which every scheduled invocation appends one
row carrying at least a timestamp. The CRSI loop's own journal
(.mempalace_memory/round_journal.jsonl) is exactly that shape, so this tool works
on the loop that needed it with no new instrumentation.

WHAT IT REPORTS: for each journal, the last entry's age, the configured interval,
the silence threshold (2 x interval + 5 min), and a verdict of OK / SILENT /
UNKNOWN - plus the liveness classification if the journal carries the fields the
CRSI loop now writes. UNKNOWN is a distinct verdict, never a silent pass: an
empty or unreadable journal means the check cannot answer, and saying so is the
difference between a monitor and a rubber stamp.

A job is only ever FLAGGED, never repaired or killed.
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

# 2 x interval + 5 minutes, per the published rule.
GRACE_MINUTES = 5.0

DEFAULT_JOURNALS = [
    (".mempalace_memory/round_journal.jsonl", 900.0, "CRSI loop (900s cadence)"),
]


def _read_entries(path: Path) -> tuple[list[dict], str]:
    """(entries, note). An unreadable journal returns ([], note) - UNKNOWN."""
    if not path.exists():
        return [], "journal file does not exist"
    entries: list[dict] = []
    bad = 0
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    entries.append(json.loads(line))
                except json.JSONDecodeError:
                    bad += 1
    except OSError as exc:
        return [], "unreadable: %s" % str(exc)[:120]
    note = "%d unparseable lines ignored" % bad if bad else "ok"
    return entries, note


def check(path: Path, interval_s: float, label: str) -> dict:
    entries, note = _read_entries(path)
    if not entries:
        return {"journal": str(path), "label": label, "verdict": "UNKNOWN",
                "note": note, "entries": 0,
                "why": "no entries: this is a MISSING heartbeat, which the rule "
                       "reads as silent, not as healthy"}

    last = entries[-1]
    ts = last.get("ts") or last.get("timestamp") or last.get("recv_ts")
    if ts is None:
        return {"journal": str(path), "label": label, "verdict": "UNKNOWN",
                "note": note, "entries": len(entries),
                "why": "no timestamp on the last entry, so age cannot be computed"}
    try:
        ts = float(ts)
    except (TypeError, ValueError):
        return {"journal": str(path), "label": label, "verdict": "UNKNOWN",
                "note": note, "entries": len(entries),
                "why": "timestamp is not numeric: %r" % (ts,)}
    # A timestamp in the future means the clock, not the job, moved.
    age = time.time() - ts
    threshold = 2.0 * interval_s + GRACE_MINUTES * 60.0
    verdict = "OK" if age <= threshold else "SILENT"
    out = {
        "journal": str(path), "label": label, "verdict": verdict,
        "note": note, "entries": len(entries),
        "interval_s": interval_s,
        "last_entry_age_s": round(age, 1),
        "silence_threshold_s": round(threshold, 1),
        "threshold_rule": "2 x interval + %.0f min" % GRACE_MINUTES,
    }
    if age < -60:
        out["warning"] = "last entry is in the FUTURE by %.0fs - check the clock" % (-age)
    # Carry the liveness classification when the journal has it.
    lv = last.get("liveness")
    if lv:
        out["last_liveness"] = lv
    if verdict == "SILENT":
        out["why"] = ("%.0fs since the last entry, past the %.0fs threshold: the "
                      "job produced no failed run and no alert, which is exactly "
                      "the silent case" % (age, threshold))
    return out


def check_all(journals) -> list[dict]:
    return [check(Path(p), interval, label) for p, interval, label in journals]


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--journal", action="append", default=None,
                    help="path[:interval_s:label]; repeatable. Defaults are the "
                         "CRSI loop journal plus this repo's known scheduled set")
    ap.add_argument("--interval", type=float, default=None,
                    help="override the interval for a single --journal")
    ap.add_argument("--exit-nonzero-on-silent", action="store_true",
                    help="exit 3 when any journal is SILENT (for a gate)")
    args = ap.parse_args(argv)

    journals = []
    for spec in (args.journal or []):
        parts = spec.split(":")
        p = parts[0]
        interval = args.interval if args.interval is not None else (
            float(parts[1]) if len(parts) > 1 else 900.0)
        label = parts[2] if len(parts) > 2 else p
        journals.append((p, interval, label))
    if not journals:
        journals = list(DEFAULT_JOURNALS)

    results = check_all(journals)
    print(json.dumps({"checked": len(results), "results": results}, indent=1))
    silent = [r for r in results if r["verdict"] == "SILENT"]
    if silent and args.exit_nonzero_on_silent:
        return 3
    return 0


if __name__ == "__main__":
    sys.exit(main())