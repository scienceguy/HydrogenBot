#!/usr/bin/env python3
"""J8 — the jobs n8n used to schedule, run from a systemd timer instead.

n8n's schedule triggers ran these through the Execute Command node, which
required re-enabling that node for the whole instance (arbitrary shell for
anyone with editor/API access). They now run here, from
superbot-jobs.timer (once a minute), and emit alerts through the durable
outbox (local_db.event_outbox + n8n_client sender threads).

Each job is due when ``(now - offset_s) % every_s < 60``: stateless, so a
missed tick costs one interval, never a replay. A job that returns
``alert: true`` is emitted as a critical/normal event (never telemetry) and
de-duplicated via local_db.alert_history so the operator is not spammed.

Per-job timeouts are configurable via SUPERBOT_JOB_TIMEOUT_SECONDS (default
300s) or per-job override in JOBS tuple (5th element).
"""

import hashlib
import json
import os
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

BASE_DIR = Path(__file__).resolve().parents[1]

# name, argv, every_s, offset_s, timeout_s (optional, None = global default)
# timeout_s overrides SUPERBOT_JOB_TIMEOUT_SECONDS for that job
JOBS = (
    ("daily-digest", ["scripts/daily_digest.py"], 86400, 600, 600),
    ("heartbeat-kalshi", ["scripts/heartbeat_watchdog.py", "--source", "kalshi",
                          "--max-age-s", "1200"], 300, 60, 120),
    ("heartbeat-poly", ["scripts/heartbeat_watchdog.py", "--source", "poly_us",
                        "--max-age-s", "1200"], 300, 240, 120),
    ("position-watchdog", ["scripts/position_watchdog.py", "--max-age-s", "7200"],
     3600, 840, 180),
    ("db-prune", ["scripts/prune_control_tables.py"], 86400, 300, 120),
    # Beta 2026-12-04: bounded CRSI dry round (AGENTS.md rule 11 - dry runs only,
    # no money-path changes reach live through this schedule).
    ("crsi-dry", ["scripts/rsi_loop.py", "--dry-run", "--max-rounds", "1"],
     900, 210, 300),
    # Beta 2026-12-27: refresh calibrated orch-rm reward weights periodically.
    # Read-only settled-trade GETs (Kalshi + Poly) plus an atomic write to
    # /var/lib/hydrogenbot/orch_rm_weights.json. One JSON summary on stdout,
    # no alert expected when weights are current. Fail-open: a missing/stale
    # weights file leaves the trader's base sort order unchanged.
    ("orch-rm-weights", ["scripts/orch_rm.py", "--write-weights"], 300, 180, 120),
    # Beta 2026-12-04: daily liquidity-program reward-surface snapshot. Read-only
    # public GETs (Kalshi incentive_programs/incentive_schedules, Polymarket
    # clob rewards), evidence plane only; the ranked scorer output is Alpha's
    # standing input (see NEXT_SIGNALS.md).
    ("lip-surface", ["scripts/lip_programs.py"], 86400, 420, 600),
    # Alpha 2026-12-04: Terabox L2 archive ship (operator-fixed design: LOCAL
    # recorder is the write path; this exports verified .zst segments only).
    # ROLLING cadence, not a daily batch (operator 2026-12-04): the local VPS
    # disk must never fill, so every newly-cold compressed segment moves to
    # the drive as soon as retention makes it shippable and the local raw is
    # pruned only after the archive copy is confirmed. Idempotent via the
    # local manifest, so a 1800s cadence costs one listing when there is
    # nothing new. Mount-down exits 2, per-file failure exits 1 with
    # {"alert": true}; stdout is ONE json object so a clean run never raises
    # a jobs alert.
    # Operator directive 2026-12-05: export compressed data at 300 MB. The
    # kalshi-depth recorder now rolls at RECORDER_ROLL_MB=300 (was 400), so a
    # segment is cold - and therefore shippable - at 300 MB, which at the
    # measured ~62 MB/min BTC ladder rate is every ~5 min. Cadence 1800 -> 300
    # so a rolled segment reaches the archive within ~5 min instead of up to 30:
    # the local disk is the in-flight window, not the store.
    # shortcut: offset 450 was valid at the old 1800s period; at the operator's
# 300s cadence it is 450 % 300 = 150, so pin 150 to keep the SAME slot and
# satisfy the registry's offset < period guard (18 rows now).
    ("l2-terabox-export", ["scripts/l2_terabox_export.py"], 300, 150, 1800),
    # Gamma 2026-12-05: hourly config-hash drift check. ALERT-ONLY: it
    # recomputes each row of deploy/config-hash.references and compares, so a
    # repo .env edit that moves the fingerprint is loud instead of silent. It
    # never edits .env, a unit or a drop-in. The three pid rows need root
    # (unit processes are non-dumpable) and report as "unverifiable" here, so
    # from this unit the live signal is the bridge row; docs/OPS_CONFIG_HASH.md
    # has the root re-verify and the G10 remediation.
    ("config-hash-drift", ["scripts/ops_env_hash_repro.py", "--check"],
     3600, 500, 180),
    # Orchestrator 2026-12-06 (S-11's item d): the RATCHETED per-environment
    # config fingerprint, on a cadence. The hash row above fingerprints the RESOLVED
    # config as one number; this one compares the individual tracked keys, so a
    # single key that moved LOOSER is loud even when the overall hash happens to
    # match, and a key that moved TIGHTER is reported with the reason it needs.
    # It is the mechanical gate AGENTS.md 11b(a)+(d) lacked: a dry-run lane may
    # change a tracked key, and this row makes that change visible the same hour
    # instead of waiting for a human to read a diff. Read-only: it never edits
    # .env, a unit, a drop-in or the reference - a moved key is a FAIL with the
    # direction named, and regeneration is a separate explicit action.
    ("config-fingerprint", ["tools/config_fingerprint.py", "--env", "dry",
                            "--check"], 3600, 560, 180),
    # Delta 2026-12-05: daily archive bit-rot detector. Byte-compares a
    # BOUNDED weighted sample of the manifest rows against the drive (the
    # recorded digest is the archive's claim; only the downloaded bytes can
    # falsify it). Read-only: it never deletes, re-uploads or rewrites the
    # manifest. Sizing is MEASURED, not guessed: the 23:11Z real run shipped 6
    # generations (48.5 MB of .zst) in 162 s = ~27 s/ship, and the detector's
    # 7-row full pass (62.6 MB) took 48 s, so sample=20 -> ~140 MB -> ~2 min;
    # the 900 s timeout keeps >4x headroom for a slow drive or a fat sample.
    # Offset 900 puts it 7.5 min after the export's slot, so the two never
    # contend for the drive. Exit 2 = digest mismatch (bit rot), exit 1 = the
    # archive is unreadable; both emit {"alert": true} as ONE json object.
    ("l2-archive-bitrot", ["scripts/l2_archive_bitrot.py", "--sample", "20"],
     86400, 900, 900),
    # Delta 2026-12-05: hourly watch for a crypto-15M liquidity program. The
    # maker thesis needs a reward to quote into and ZERO exist for the 15M
    # series (measured 2026-12-04), so each observation is appended to a durable
    # jsonl and an appearance raises {"alert": true}. Read-only: one public GET,
    # no auth, no orders. An unreadable surface exits 1 rather than recording a
    # silent zero.
    ("incentive-monitor", ["scripts/incentive_monitor.py"], 3600, 120, 300),
    # Epsilon 2026-12-05: the durable research round (goal research-to-implementation
    # mandate) so it no longer depends on a human turn. Each run walks every
    # available search tool over the standing query list, encodes the measured
    # health matrix (tavily search quota-dead -> tavily-extract fallback,
    # arctic-shift 422 + DDG IP throttling put the tool in cooldown instead of
    # hammering it), appends the round section to docs/RESEARCH_ROUNDS.md and
    # lands the round to MemPalace (artifact put). Cadence HOURLY, offset 300:
    # the throttled tools need the spacing and one round fits 900 s even with
    # cooldowns. Exit 1 (no tool served) is the alert case.
    # MEASURED CAVEAT (01:05Z round): this unit's env has no EXA/TAVILY/TINYFISH
    # keys, and the MCP servers are key-driven, so from this unit exa 401s,
    # tavily falls back keyless and tinyfish exits 1 until the keys are in
    # /etc/hydrogenbot/jobs.env (resolved from ~/.secrets/bw - Orchestrator's
    # system change, values never in the repo). The round still serves through
    # whichever lane holds a key; the recorded matrix shows the dependency.
    ("research-round",
     ["scripts/research_round.py", "--queries-file", "scripts/research_queries.txt",
      "--report", "docs/RESEARCH_ROUNDS.md", "--artifact"],
     3600, 300, 900),
    # Epsilon 2026-12-05: NICE-TO-HAVE 5 - the five one-shot tools the audit
    # named now have a scheduled caller. Each row measured before it landed:
    # its own argv was run by hand on this host (runtime + JSON stdout), and
    # every one keeps the dry-run/read-only posture of the jobs unit.
    # Hourly universe snapshot (cold path). --out pins the snapshot inside the
    # repo because the unit's ProtectSystem=strict only allows
    # ReadWritePaths=/tmp/opencode/HydrogenBot; the service's own DEFAULT_OUT
    # (/tmp/opencode/collected/...) is NOT writable from this unit, measured.
    # Measured 2026-12-05: one pass in 34s, snapshot 10 entries,
    # cross=4 single=6 dormant=43 unknown_idx=11.
    ("universe-discovery",
     ["scripts/universe_discovery.py", "--once",
      "--out", "local_data/universe/universe_snapshot.json"],
     3600, 660, 300),
    # Daily multi-region latency matrix, this node only. --no-peers skips the
    # BENCH_SSH_* peers (the unit holds no peer SSH config) and --json-only
    # prints this node's report as one JSON object instead of the human
    # ranking table run_job cannot parse. Measured 2026-12-05: 41s.
    ("bench-region-latency", ["scripts/bench_region_latency.py",
                              "--quick", "--no-peers", "--json-only"],
     86400, 780, 1800),
    # Daily KG single-valued boundary scan. Read-only (mode=ro) against the
    # hub DB, which the unit may write only under /var/lib/superbot/mempalace.
    # It ALERTS: the first scan on 2026-12-05 found real violations (two
    # poly_us_trader/measured_win_rate_92_99c rows current at once, plus two
    # expired-without-successor pairs), which the exit code alone would have
    # hidden from run_due.
    ("kg-boundary-scan", ["scripts/kg_boundary_check.py", "--scan"],
     86400, 1020, 300),
    # Daily logstream retention PLAN only - no --apply. The archive+prune is an
    # operator action; the scheduled row is the growth evidence (measured
    # 2026-12-05: 2,229,493 events, oldest 2026-11-09, would_delete 0 at the
    # 30-day window) and it takes 94s on that DB. Adding --apply here would put
    # a DELETE on a timer, which this repo does not do.
    ("logstream-retention-plan", ["scripts/logstream_retention.py"],
     86400, 1140, 900),
    # Eta 2026-12-05: repo-vs-live n8n webhook parity (D2/D3 guard). Read-only:
    # one GET per declared repo webhook path (a GET never fires a webhook - n8n
    # answers 404 for a POST-only node), no credentials, no writes, no workflow
    # execution. It FAILS when the repo declares active:true for a path the live
    # instance does not serve, or active:false for one it does - the two states
    # that diverged silently before. argv measured by hand first: exit 0 in
    # <2s, 9 paths checked, 7 ok, 2 reported as blocked-known with their
    # evidence (a stale in-memory n8n registration that needs an n8n.service
    # restart, see scripts/check_n8n_workflow_parity.py KNOWN_BLOCKED).
    ("n8n-workflow-parity",
     ["scripts/check_n8n_workflow_parity.py", "--json-only"],
     1800, 1260, 120),
)

GLOBAL_TIMEOUT_SECONDS = float(os.environ.get("SUPERBOT_JOB_TIMEOUT_SECONDS", "300"))

# Alert de-dup window: don't re-send same alert within this many seconds
ALERT_DEDUP_WINDOW_S = float(os.environ.get("SUPERBOT_ALERT_DEDUP_WINDOW_S", "3600"))


def due(now_s: float, every_s: int, offset_s: int) -> bool:
    """True when this job's slot falls inside the current minute."""
    return (int(now_s) - offset_s) % every_s < 60


def job_outcome(name: str, result: dict) -> dict:
    """The one row the journal needs per job: its outcome, not just its name.

    S-44: run_due returned the NAMES that were started, so a job that shipped 1
    segment, a dry run that would ship 1, and a job whose upload leg raised all
    printed the identical {"ran": [...]} line. This row is deliberately small
    and bounded - a job's own dict may carry 800-char stderr blobs - and it
    carries the counts the export contract already defines. Counts a job does
    not report are 0, never invented: "shipped" is only ever a number the job
    itself printed.

    ``failed`` is the job's own count when it reports one (rsi_loop's failed
    tests), else 1 when the row carries an error (exception, timeout, non-JSON
    stdout, a nonzero exit, the exporter's EXPORT_FAIL) and 0 otherwise.
    """
    result = result if isinstance(result, dict) else {}
    err = result.get("error")
    row = {
        "name": name,
        "ok": bool(result.get("ok", not result.get("alert"))),
        "alert": bool(result.get("alert")),
        "shipped": int(result.get("shipped") or 0),
        "pending": int(result.get("pending") or 0),
        "failed": int(result.get("failed") or (1 if err else 0)),
        "dry": bool(result.get("dry")),
    }
    if err:
        row["error"] = str(err)[:200]
    return row


def run_job(argv: list, timeout: float) -> dict:
    """Run one job and parse its JSON stdout. Never raises."""
    try:
        proc = subprocess.run(
            [sys.executable, *argv], cwd=str(BASE_DIR), capture_output=True,
            timeout=timeout, env={**os.environ, "PYTHONPATH": str(BASE_DIR)})
    except subprocess.TimeoutExpired:
        return {"alert": True, "error": f"{argv[0]} timed out after {timeout}s"}
    except Exception as e:
        return {"alert": True, "error": f"{argv[0]} failed to start: {e}"}
    out = proc.stdout.decode(errors="replace").strip()
    if proc.returncode != 0 and not out:
        return {"alert": True, "error": f"{argv[0]} exited {proc.returncode}",
                "stderr": proc.stderr.decode(errors="replace")[-800:]}
    try:
        parsed = json.loads(out)
    except ValueError:
        return {"alert": True, "error": f"{argv[0]} printed non-JSON",
                "stdout": out[-800:]}
    if not isinstance(parsed, dict):
        return {"alert": True, "error": f"{argv[0]} printed non-object JSON",
                "result": parsed, "exit_code": proc.returncode}
    if proc.returncode != 0 and not parsed.get("alert"):
        parsed["alert"] = True
        parsed.setdefault("error", f"{argv[0]} exited {proc.returncode}")
    return parsed


def _alert_key(result: dict) -> str:
    """Deterministic key for de-duplication from alert content."""
    # Use relevant fields that define the alert's identity
    key_parts = []
    if "trader" in result:
        key_parts.append(f"trader:{result['trader']}")
    if "reason" in result:
        key_parts.append(f"reason:{result['reason']}")
    if "age_s" in result and result["age_s"] is not None:
        # Round age to nearest 60s for dedup stability
        key_parts.append(f"age:{int(result['age_s'] // 60) * 60}")
    if "unsettled_count" in result:
        key_parts.append(f"unsettled:{result['unsettled_count']}")
    if "digest_text" in result:
        # For digest, use date prefix
        key_parts.append(f"digest:{result.get('since_utc', '')[:10]}")
    if "error" in result and result["error"] is not None:
        key_parts.append(f"error:{result['error']}")
    if "drift" in result:
        key_parts.append(f"drift:{','.join(result.get('drift') or [])}")
    if "moved" in result:
        key_parts.append(f"moved:{','.join(result.get('moved') or [])}")
    if "tag" in result and result["tag"] is not None:
        key_parts.append(f"tag:{result['tag']}")
    if not key_parts:
        key_parts.append("generic")
    raw = "|".join(key_parts).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()[:16]


def _alert_type_from_job(name: str, result: dict) -> str:
    """Map job name to alert type for tracking."""
    if name == "daily-digest":
        return "digest"
    if name.startswith("heartbeat"):
        return "heartbeat"
    if name == "position-watchdog":
        return "position"
    if name == "db-prune":
        return "prune"
    if name == "crsi-dry":
        return "crsi"
    if name == "research-round":
        return "research"
    if name == "config-hash-drift":
        return "config-hash"
    if name == "l2-archive-bitrot":
        return "archive-bitrot"
    return "unknown"


def run_due(now_s: float = 0.0, runner=run_job, outcomes=None) -> list:
    """Run every due job, emit alerts via durable outbox. Returns the job names run.

    ``outcomes`` is an optional list the caller passes to receive one
    job_outcome() row per job run (S-44); the return value stays the job NAMES
    so every existing caller keeps working.
    """
    import config
    from local_db import get_local_db
    from emit import emit_event

    ran = []
    now_s = now_s or time.time()
    db = get_local_db()
    mode = "dry" if config.DRY_RUN else "live"

    for job in JOBS:
        # Unpack with optional timeout
        if len(job) == 5:
            name, argv, every_s, offset_s, timeout_s = job
        else:
            name, argv, every_s, offset_s = job
            timeout_s = None

        if not due(now_s, every_s, offset_s):
            continue

        ran.append(name)
        timeout = timeout_s if timeout_s is not None else GLOBAL_TIMEOUT_SECONDS
        try:
            result = runner(argv, timeout=timeout)
        except Exception as e:  # a raising job must not kill the whole tick
            result = {"alert": True, "error": f"{argv[0]} raised: {e!r}"[:200]}
        if outcomes is not None:
            outcomes.append(job_outcome(name, result))

        if not result.get("alert"):
            continue

        # De-duplication check - record FIRST to claim ownership, then emit
        alert_key = _alert_key(result)
        alert_type = _alert_type_from_job(name, result)
        
        # Try to record - if already sent (returns False), skip
        # Use a small summary payload, not the full result
        summary_payload = _alert_summary(name, result, alert_type)
        try:
            sent = db.record_alert_sent(name, alert_key, alert_type, summary_payload)
        except sqlite3.OperationalError as e:
            # DB write failure (e.g. readonly database): this is NOT a dedup
            # hit; the alert was not durably recorded. Record the failure as
            # this job's outcome row - the module's own reporting convention is
            # the outcomes list and the one JSON object main() prints, there is
            # no logger here - and let the next cycle retry rather than
            # permanently suppressing the alert.
            if outcomes is not None:
                outcomes.append({
                    "job": name, "alert": True, "failed": 1,
                    "error": "alert_not_durably_recorded: %r" % (str(e)[:120],),
                })
            continue
        if not sent:
            # Already sent recently - skip
            continue

        # Build event payload
        if name == "daily-digest":
            subject = "[SuperBot] daily digest"
            text = result.get("digest_text") or json.dumps(result)
            event_type = "daily.summary"
            severity = "info"
        else:
            state = "ALERT" if result.get("alert") else "ok"
            subject = f"[SuperBot] {state}: {result.get('trader') or result.get('reason') or name}"
            text = json.dumps(summary_payload)[:800]
            event_type = "operational.alert"  # normal lane, goes to superbot-trade
            severity = "warning"

        payload = {
            "subject": subject,
            "text": text,
            "job_name": name,
            "alert_type": alert_type,
            **summary_payload,
        }

        # Emit through durable outbox (N2/N3)
        # The key ensures deterministic event_id for replay safety
        emit_event(
            source="scheduled_jobs",
            event_type=event_type,
            payload=payload,
            key=f"alert:{name}:{alert_key}",
            severity=severity,
            mode=mode,
        )

    return ran


def _alert_summary(name: str, result: dict, alert_type: str) -> dict:
    """Extract small summary for alert_history and event payload."""
    summary = {"alert_type": alert_type}
    if name == "daily-digest":
        summary["since_utc"] = result.get("since_utc", "")
        summary["markets"] = result.get("markets", 0)
        summary["fills"] = result.get("fills", 0)
        summary["pnl"] = result.get("pnl", 0.0)
    elif name.startswith("heartbeat"):
        summary["trader"] = result.get("trader", "")
        summary["reason"] = result.get("reason", "")
        summary["age_s"] = result.get("age_s", 0.0)
    elif name == "position-watchdog":
        summary["trader"] = result.get("trader", "")
        summary["reason"] = result.get("reason", "")
        summary["unsettled_count"] = result.get("unsettled_count", 0)
        summary["age_s"] = result.get("age_s", 0.0)
    elif name == "config-fingerprint":
        # the moved KEY NAMES are the alert identity, so a different key is a new
        # alert and the same one de-duplicates - the same rule as the hash drift
        # row above, applied to keys instead of rows
        summary["reason"] = ",".join(result.get("moved") or []) or "config fingerprint"
    elif name == "config-hash-drift":
        # the drifted row names are the alert identity, so a different drifted
        # row is a new alert and the same one de-duplicates
        summary["reason"] = ",".join(result.get("drift") or []) or "config hash drift"
    elif name == "l2-archive-bitrot":
        # the verdict text IS the alert identity (BITROT n rows / UNREADABLE n
        # rows), so a new finding is a new alert and a repeat de-duplicates
        summary["reason"] = result.get("error") or "archive bitrot"
        summary["checked"] = result.get("checked", 0)
        summary["mismatch"] = result.get("mismatch", 0)
    elif name == "research-round":
        # the served/queried counts ARE the alert identity: a round with zero
        # served hits is the alert, and the tag field makes each failed round
        # distinguishable from the previous one
        summary["reason"] = "no research tool served this round"
        summary["served"] = len(result.get("served") or [])
        summary["queries"] = len(result.get("queries") or [])
        summary["tag"] = result.get("tag", "")
    return summary


def main(argv=None, runner=run_job) -> int:
    # runner is the test seam run_due already has; the unit calls main() with no
    # arguments, so the real run_job is the default and nothing else changes.
    outcomes = []
    ran = run_due(outcomes=outcomes, runner=runner)
    # S-44: the line the journal stamps each minute must say what HAPPENED, not
    # only what started - a shipped=1 run, a dry run and a job whose upload leg
    # raised all used to print the same {"ran": [...]}.
    print(json.dumps({"ran": ran, "outcomes": outcomes}))
    return 0


if __name__ == "__main__":
    sys.exit(main())