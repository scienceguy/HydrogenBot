#!/usr/bin/env python3
"""Eta 2026-12-05: repo-vs-live n8n webhook parity check (D2/D3 guard).

Reads n8n/workflows/*.json and probes the LIVE n8n instance with a GET on
each declared webhook path. A GET never fires a webhook (n8n answers 404 for
a POST-only node) but the response body discriminates:

  "not registered for GET requests" -> the path IS registered live
  "is not registered"               -> the path is free

Invariants enforced (a failure is a repo/live divergence, not a warning):
  active:true  + registered  -> ok
  active:true  + free        -> FAIL, unless the path is in KNOWN_BLOCKED
  active:false + free        -> ok
  active:false + registered  -> FAIL (a repo-inactive workflow is serving live)

Exit 0 = parity, 1 = divergence, 3 = live instance unreachable (unverified).
Read-only: no credentials, no writes, no workflow execution.
"""

import json
import os
import sys
import urllib.error
import urllib.request
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parents[1]
WORKFLOWS_DIR = os.path.join(BASE_DIR, "n8n", "workflows")
N8N_BASE = os.environ.get("N8N_BASE_URL", "http://127.0.0.1:5678").rstrip("/")
PROBE_TIMEOUT = 5.0

# Measured 2026-12-05 against the live instance (Eta, action plane):
# n8n's in-memory webhook registry was loaded at its 2026-12-05T01:07:25Z start
# from webhook_entity rows that still belonged to the two workflows DELETED in
# d1f4f09 (SuperBot Backtest 6949f5d0674a4f309ce8a94fa499fe15, SuperBot Data
# Collect 47f2f8587ba845538f3d1bd2572cc6ff). Those orphan rows are deleted from
# webhook_entity, but the running process keeps the registrations in memory, so
# any save claiming POST /webhook/<path> is rejected with "There is a conflict
# with one of the webhooks". Proof: the same node parameters with a fresh path
# (superbot-backtest2-probe) saved successfully. Remediation: restart
# n8n.service, then re-point HydrogenBot Backtest/Data Collect from
# hydrogenbot-backtest/hydrogenbot-collect to these paths. This map may only
# SHRINK; it is the honest record of a live defect, not an escape hatch.
KNOWN_BLOCKED = {
    "superbot-backtest": (
        "stale in-memory n8n registration from the deleted legacy workflow "
        "6949f5d0674a4f309ce8a94fa499fe15 (needs n8n.service restart)"
    ),
    "superbot-collect": (
        "stale in-memory n8n registration from the deleted legacy workflow "
        "47f2f8587ba845538f3d1bd2572cc6ff (needs n8n.service restart)"
    ),
}


def probe(path):
    """Return 'registered', 'free' or 'unreachable' for one webhook path."""
    url = "%s/webhook/%s" % (N8N_BASE, path)
    try:
        with urllib.request.urlopen(url, timeout=PROBE_TIMEOUT) as resp:
            body = resp.read(2000).decode("utf-8", "replace")
            return "registered" if _is_registered(body, resp.status) else "free"
    except urllib.error.HTTPError as exc:
        body = exc.read(2000).decode("utf-8", "replace")
        if exc.code == 404:
            return "registered" if _is_registered(body, exc.code) else "free"
        return "registered"
    except Exception:
        return "unreachable"


def _is_registered(body, _status):
    # n8n's own wording, captured verbatim from the live instance:
    #   "This webhook is not registered for GET requests. Did you mean to make
    #    a POST request?"  -> the path exists, the method is wrong
    #   "The requested webhook ... is not registered." -> nothing serves it
    if "not registered for GET requests" in body:
        return True
    if "is not registered" in body:
        return False
    return True


def webhook_paths(workflow):
    out = []
    for node in workflow.get("nodes", []):
        if node.get("type") != "n8n-nodes-base.webhook":
            continue
        path = (node.get("parameters") or {}).get("path")
        if path:
            out.append(path)
    return out


def evaluate(rows, blocked=None):
    """Apply the parity rules to probed rows. Returns (rows, failures)."""
    blocked = blocked or {}
    failures = []
    for row in rows:
        path, active, live = row["path"], row["active"], row["live"]
        if active and live == "free":
            if path in blocked:
                row["verdict"] = "blocked-known"
                row["reason"] = blocked[path]
            else:
                row["verdict"] = "FAIL-active-but-free"
                failures.append(row)
        elif (not active) and live == "registered":
            row["verdict"] = "FAIL-inactive-but-live"
            failures.append(row)
        else:
            row["verdict"] = "ok"
    return rows, failures


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    # --json-only prints ONE json object on stdout, which scripts/run_job
    # (scheduled_jobs.py) requires; the default prints the human table.
    json_only = "--json-only" in argv
    if not os.path.isdir(WORKFLOWS_DIR):
        print("check_n8n_workflow_parity: no %s" % WORKFLOWS_DIR)
        return 3

    rows = []
    unreachable = False
    for fname in sorted(os.listdir(WORKFLOWS_DIR)):
        if not fname.endswith(".json"):
            continue
        with open(os.path.join(WORKFLOWS_DIR, fname), encoding="utf-8") as handle:
            workflow = json.load(handle)
        active = bool(workflow.get("active"))
        for path in webhook_paths(workflow):
            state = probe(path)
            if state == "unreachable":
                unreachable = True
                continue
            rows.append({"file": fname, "name": workflow.get("name"),
                         "active": active, "path": path, "live": state})

    if unreachable and not rows:
        print(json.dumps({"ok": False, "reason": "n8n unreachable at %s" % N8N_BASE,
                          "blocked": sorted(KNOWN_BLOCKED)}))
        return 3

    failures = []
    rows, failures = evaluate(rows, KNOWN_BLOCKED)

    stale_block = [p for p in KNOWN_BLOCKED
                   if not any(r["path"] == p for r in rows)]
    out = {"ok": not failures and not unreachable, "checked": len(rows),
           "failures": failures,
           "blocked": [r for r in rows if r["verdict"] == "blocked-known"],
           "stale_blocked_entries": stale_block,
           "unreachable": unreachable}
    if failures or unreachable:
        # run_job only raises an alert on a nonzero exit, so the flag has to be
        # in the payload for the scheduled-jobs layer to see it.
        out["alert"] = True
    if json_only:
        print(json.dumps(out))
    else:
        print(json.dumps(out, indent=1))
        for row in rows:
            print("%-34s active=%-5s live=%-10s %-40s %s"
                  % (row["file"], row["active"], row["live"], row["path"],
                     row["verdict"]))
    if unreachable:
        print("check_n8n_workflow_parity: PARTIAL - some paths unreachable")
        return 3
    return 0 if not failures else 1


if __name__ == "__main__":
    sys.exit(main())