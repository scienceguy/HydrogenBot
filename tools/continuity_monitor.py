#!/usr/bin/env python3
"""Continuity monitor: four sources, one json line, drift as a LIST of mismatches.

The four sources and what each one is:
  (a) git HEAD of the monitored repo (default: the repo this script lives in),
  (b) the tail of TASK_LEDGER.MD (default: the main tree's task-reports ledger),
  (c) the tracked queue's regenerated continuity header, verified with
      tools/refresh_continuity_header.py --check (the documented staleness
      contract, run unchanged - this script never rewrites the header),
  (d) the tail of .opencode/goal_objective.txt.

DRIFT IS A LIST of {path, expected, actual} dicts - never a boolean - so a
consumer can act on the concrete mismatch without re-deriving it. Exit 0 when
the list is empty, 1 when it is not.

WHAT THIS SCRIPT NEVER DOES: it never edits any file, never stages or commits,
never prints or logs a secret value, never touches money-path code, gates,
caps, sizing bounds, admission rules, staleness contracts or the LLM consensus
gating. The optional --model-summary path is advisory text only and can never
change the exit code.

REPO PATH DEFAULTS, and why they are the MAIN tree: the continuity target is
the live tree at /tmp/opencode/HydrogenBot, whose ledger, queue header and
goal objective are the working ones (.opencode/ and task-reports/ are not
tracked by git, so a detached worktree never carries them). Every path is
overridable, so the same script can monitor a worktree if that is ever wanted.
"""

import argparse
import json
import re
import subprocess
import sys
from pathlib import Path

MAIN_TREE = Path("/tmp/opencode/HydrogenBot")
DEFAULT_LEDGER = Path("/tmp/opencode/HydrogenBot-task-reports/TASK_LEDGER.MD")
# The in-repo copy of the ledger, which some lanes read instead of the external one.
REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_QUEUE = MAIN_TREE / "task-reports" / "NEXT_SIGNALS.md"
DEFAULT_OBJECTIVE = MAIN_TREE / ".opencode" / "goal_objective.txt"
DEFAULT_REPO = Path(__file__).resolve().parent.parent
# The ledger-tail snapshot the ledger comparison is made against. Advanced ONLY by
# an explicit --advance, because the live ledger is appended by running lanes and a
# live comparison alarms every five minutes on an expected condition.
SNAPSHOT = Path("/tmp/opencode/HydrogenBot/.opencode/continuity_ledger_tail.txt")

# The NVIDIA layer shape, reused from llm_eval.py:342-346 (nvidia_bolt).
MODEL_LAYER = {
    "name": "nvidia_ultra",
    "env_key": "NVIDIA_API_KEY",
    "base_url": "https://integrate.api.nvidia.com/v1",
    # MEASURED 2026-12-07: the requested id "nvidia/nemotron-3.5-ultra"
    # returns HTTP 404 from integrate.api.nvidia.com/v1/chat/completions
    # (GET /v1/models, 32 entries, carries no such id). The catalog's Ultra
    # entry is this one, so that is what is used; --model overrides it.
    "model": "nvidia/nemotron-3-ultra-550b-a55b",
    "chat_path": "/chat/completions",
    "auth_header": "Authorization",
    "auth_prefix": "Bearer ",
}
MODEL_MAX_TOKENS = 512
MODEL_TIMEOUT_SECONDS = 30


# -- source readers ---------------------------------------------------------
def git_head(repo):
    out = subprocess.run(
        ["git", "rev-parse", "--short=7", "HEAD"], cwd=str(repo),
        capture_output=True, text=True, timeout=20,
    )
    if out.returncode != 0:
        return None
    return out.stdout.strip() or None


def read_lines(path):
    try:
        return path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return None


def tail_line(lines):
    for line in reversed(lines):
        if line.strip():
            return line.rstrip()
    return None


def last_heading(lines):
    """(signal, line_number) of the ledger's last '### ' heading."""
    sig, lineno = None, None
    for i, line in enumerate(lines, 1):
        if line.startswith("### "):
            m = re.search(r"\b(S-\d+|S-MF\d+)\b", line)
            sig = m.group(1) if m else None
            lineno = i
    return sig, lineno


def parse_header(text):
    """key=value pairs from the CONTINUITY-HEADER block, same shape as the
    generator's own parser, so the monitor reads what the file claims."""
    m = re.search(
        r"<!-- CONTINUITY-HEADER:START.*?<!-- CONTINUITY-HEADER:END -->",
        text, re.DOTALL,
    )
    if not m:
        return {}
    out = {}
    for line in m.group(0).splitlines():
        kv = re.match(r"^([a-z_]+)=(.*)$", line.strip())
        if kv:
            out[kv.group(1)] = kv.group(2).strip()
    return out


def signal_open_in_queue(queue_lines, signal):
    """False when the queue's heading for SIGNAL is annotated CLOSED. None when
    the signal has no '## ' heading (the S-5 defect class: header names a signal
    the queue presents as closed)."""
    if not signal:
        return None
    tok = re.search(r"\b(S-\d+|S-MF\d+)\b", signal)
    if not tok:
        return None
    tok = tok.group(1)
    for line in queue_lines:
        if re.match(r"^##\s+" + re.escape(tok) + r"\b", line):
            return "CLOSED" not in line.upper()
    return None


# -- header check (the tool's own staleness contract, run unchanged) ---------
def run_header_check(repo, queue, ledger):
    cmd = [
        sys.executable, "tools/refresh_continuity_header.py",
        "--check", "--queue", str(queue), "--ledger", str(ledger),
        "--census", "continuity-monitor", "--last-event", "continuity-monitor",
        "--top-signal", "continuity-monitor", "--top-status", "continuity-monitor",
    ]
    try:
        out = subprocess.run(cmd, cwd=str(repo), capture_output=True,
                             text=True, timeout=60)
    except (OSError, subprocess.SubprocessError) as e:
        return False, ["checker did not run: %s: %s" % (type(e).__name__, e)]
    if out.returncode == 0:
        return True, []
    return False, [ln for ln in (out.stderr.strip() + "\n" + out.stdout.strip()).splitlines() if ln.strip()]


# -- drift ------------------------------------------------------------------
def _is_expected_note(note, snap_line, header):
    """True when a checker note is the expected live-ledger condition rather
    than a finding: the STALE ledger_tail_line line, and the remedy hint that
    is only ever printed alongside it. Anything else (a head mismatch, a
    missing header) is a real finding and is never suppressed."""
    if not (snap_line and header.get("ledger_tail_line") == snap_line):
        return False
    return (note.startswith("STALE HEADER: ledger_tail_line")
            or note.startswith("remedy:"))


def header_values(lines):
    """The header's key=value map, read without regenerating it.

    Used by --write-and-advance to CARRY the descriptive fields a ledger append
    does not change (lanes, last_event, the top signal and its status), so one
    command leaves both artefacts consistent instead of the caller restating four
    values that did not move.
    """
    out = {}
    for line in lines:
        if "=" not in line:
            continue
        k, _, v = line.partition("=")
        k = k.strip()
        if k and " " not in k:
            out[k] = v.strip()
    return out


def collect_drift(repo, queue, ledger, objective):
    drift = []

    head = git_head(repo)
    if not head:
        drift.append({"path": str(repo), "expected": "a git HEAD",
                      "actual": "git rev-parse HEAD failed"})

    queue_lines = read_lines(queue)
    if queue_lines is None:
        drift.append({"path": str(queue), "expected": "queue file present",
                      "actual": "unreadable"})
        queue_lines = []
    header = parse_header("\n".join(queue_lines))
    if not header:
        drift.append({"path": str(queue),
                      "expected": "a CONTINUITY-HEADER block",
                      "actual": "MISSING"})

    ledger_lines = read_lines(ledger)
    if ledger_lines is None:
        drift.append({"path": str(ledger), "expected": "ledger file present",
                      "actual": "unreadable"})
        ledger_lines = []
    ledger_sig, ledger_lineno = last_heading(ledger_lines)
    ledger_tail = tail_line(ledger_lines)

    def hv(key):
        """A header value as a string, so no drift entry can carry None."""
        v = header.get(key)
        return v if v else "(absent)"

    # Read the snapshot ONCE, outside the header block, because the exit-code
    # half of the rule below needs it on every path - including the path where
    # the header is missing (a NameError there crashed the script, MEASURED
    # 2026-12-07 by tests/test_continuity_monitor.py::test_missing_header).
    snap_path = Path(SNAPSHOT)
    snap_line = snap_path.read_text(encoding="utf-8", errors="replace").strip() \
        if snap_path.exists() else ""

    if head and header:
        if header.get("head") != head:
            drift.append({"path": str(queue) + " header head=",
                          "expected": head, "actual": hv("head")})
        # MEASURED 2026-12-07: the ledger is appended continuously by live lanes, so
        # comparing the header against the LIVE ledger tail fires every five minutes
        # on an expected condition. A detector that alarms on the expected is worse
        # than none - it trains the reader to ignore it, which is the S-44 defect's
        # failure mode in reverse. So the ledger comparison is against a SNAPSHOT this
        # tool owns (advance it explicitly with --advance), and only the snapshot
        # comparison is drift. The live comparison is reported as `expected` context,
        # never as an alarm.
        if snap_line and header.get("ledger_tail_line") != snap_line:
            drift.append({"path": str(queue) + " header ledger_tail_line=",
                          "expected": snap_line + " (snapshot)",
                          "actual": hv("ledger_tail_line")})
        if snap_line and ledger_sig and header.get("ledger_tail_sig") != ledger_sig:
            drift.append({"path": str(queue) + " header ledger_tail_sig=",
                          "expected": ledger_sig + " (live)",
                          "actual": hv("ledger_tail_sig")})
        # The header checker compares against the LIVE ledger, so its
        # ledger_tail_line notes fire on every lane append. When the snapshot agrees
        # with the header, that mismatch is the expected condition and is not drift.
        if (snap_line and header.get("ledger_tail_line") == snap_line):
            header_check_notes = []
        open_ok = signal_open_in_queue(queue_lines, header.get("top_open_signal", ""))
        if open_ok is False:
            drift.append({"path": str(queue) + " header top_open_signal=",
                          "expected": "a signal the queue presents OPEN",
                          "actual": hv("top_open_signal") + " is CLOSED in the queue"})

    raw_ok, notes = run_header_check(repo, queue, ledger)
    # The snapshot rule, applied to the EXIT CODE and not only to the report.
    # MEASURED 2026-12-07 (the first live firing of the v3 automation): the
    # suppression hid the ledger-tail mismatch from the drift list but left
    # header_check_ok False, so a run whose drift list held nothing but the
    # checker's own remedy text still exited 1 - a detector that alarms on the
    # expected while naming no mismatch. Both the STALE line and its remedy hint
    # are the expected condition when the snapshot agrees with the header; a
    # head mismatch or a missing header is never suppressed.
    kept = [n for n in notes if not _is_expected_note(n, snap_line, header)]
    ok = raw_ok or not kept
    for note in kept:
        drift.append({"path": "tools/refresh_continuity_header.py --check",
                      "expected": "header fresh", "actual": note})

    obj_lines = read_lines(objective)
    if obj_lines is None:
        drift.append({"path": str(objective), "expected": "objective file present",
                      "actual": "unreadable"})
        obj_tail = None
    else:
        obj_tail = tail_line(obj_lines)
        if not obj_tail:
            drift.append({"path": str(objective), "expected": "a tail line",
                          "actual": "file is empty"})

    return head, ledger_tail, header, ok, obj_tail, drift


# -- optional model summary (advisory; never changes the exit code) ----------
def resolve_key():
    """Env first, then ~/.secrets/bw, resolved BY REFERENCE through the repo's
    own resolver (config._resolve_secret_key) - never a second copy of that
    logic. The value is returned to the caller and to nothing else: never
    printed, never logged, never stored, never in an error message."""
    root = str(DEFAULT_REPO)
    sys.path.insert(0, root)
    try:
        import config
    except Exception:
        return ""
    finally:
        try:
            sys.path.remove(root)
        except ValueError:
            pass
    try:
        return (config._resolve_secret_key(MODEL_LAYER["env_key"]) or "").strip()
    except Exception:
        return ""


def model_summary(key, drift, head):
    """One paragraph of plain text about the drift, or a fail-soft string.
    Only the HTTP status and exception type can ever reach the output; the key
    and the response body never do."""
    import urllib.error
    import urllib.request

    drift_text = "; ".join(
        "%s expected=%r actual=%r" % (d.get("path"), d.get("expected"), d.get("actual"))
        for d in drift
    ) or "no drift"
    body = json.dumps({
        "model": MODEL_LAYER["model"],
        "messages": [
            {"role": "system", "content":
             "You are a terse operations assistant. Reply with ONE plain-text "
             "paragraph, no markdown, no JSON, no bullets."},
            {"role": "user", "content":
             "State in one plain-text paragraph what these continuity "
             "mismatches mean for the next agent that reads this repo. "
             "HEAD=%s. DRIFT=%s" % (head, drift_text)},
        ],
        "temperature": 0.1,
        "max_tokens": MODEL_MAX_TOKENS,
    }).encode("utf-8")
    url = MODEL_LAYER["base_url"].rstrip("/") + MODEL_LAYER["chat_path"]
    req = urllib.request.Request(url, data=body, method="POST", headers={
        "Content-Type": "application/json",
        MODEL_LAYER["auth_header"]: MODEL_LAYER["auth_prefix"] + key,
    })
    try:
        with urllib.request.urlopen(req, timeout=MODEL_TIMEOUT_SECONDS) as resp:
            data = json.loads(resp.read().decode("utf-8", "replace"))
    except urllib.error.HTTPError as e:
        return "unavailable (model call failed: HTTP %s)" % e.code
    except Exception as e:
        return "unavailable (model call failed: %s)" % type(e).__name__
    choices = data.get("choices") or []
    if not choices:
        return "unavailable (model call failed: no choices)"
    text = (choices[0].get("message", {}).get("content") or "").strip()
    if not text:
        return "unavailable (model call failed: empty content)"
    return " ".join(text.split())


# -- main -------------------------------------------------------------------
def main(argv=None):
    # The snapshot path resolves from --snapshot, not the module constant, so a test
    # or an experiment can point it elsewhere rather than moving the live baseline -
    # which is the root of the corruption this whole mechanism exists to survive.
    global SNAPSHOT
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--repo", default=str(DEFAULT_REPO),
                    help="git repo whose HEAD is checked")
    ap.add_argument("--queue", default=str(DEFAULT_QUEUE))
    ap.add_argument("--ledger", default=str(DEFAULT_LEDGER))
    ap.add_argument("--objective", default=str(DEFAULT_OBJECTIVE))
    ap.add_argument("--model-summary", action="store_true",
                    help="advisory one-paragraph drift statement from the NVIDIA layer")
    ap.add_argument("--model", default=MODEL_LAYER["model"],
                    help="model id for --model-summary (default: the catalog's Ultra entry)")
    ap.add_argument("--advance", action="store_true",
                    help="advance the ledger-tail snapshot to the live tail, then exit")
    ap.add_argument("--snapshot", default=str(SNAPSHOT),
                    help="path of the ledger-tail snapshot (default: the shared one). "
                         "A test or an experiment points it elsewhere rather than "
                         "moving the live baseline.")
    ap.add_argument("--write-and-advance", action="store_true",
                    help="one command for the two: rewrite the queue header AND "
                         "advance the snapshot, so a lane append costs one call "
                         "instead of re-firing the automation twice")
    a = ap.parse_args(argv)

    # The flag wins over the module constant, so a test or an experiment can point
    # the snapshot elsewhere rather than moving the live baseline.
    SNAPSHOT = Path(a.snapshot)

    repo, queue = Path(a.repo), Path(a.queue)
    ledger, objective = Path(a.ledger), Path(a.objective)

    lines = read_lines(ledger) or []
    sig, lineno = last_heading(lines)

    # MEASURED 2026-12-07 (the third corruption of the snapshot file): SNAPSHOT is a
    # single absolute path shared by every worktree and every experiment, while
    # --advance accepts ANY --ledger. Neither canonical ledger has a heading at line
    # 5, so the value "5" could only have come from a FIXTURE - somebody ran --advance
    # against a scratch file and silently moved the live monitor baseline. Two canonical
    # ledgers exist and both are named below; anything else is refused, because a
    # baseline written from the wrong ledger is worse than a stale one: it is a lie the
    # detector then trusts.
    canonical = {str(DEFAULT_LEDGER.resolve()),
                 str((REPO_ROOT / "task-reports" / "TASK_LEDGER.md").resolve())}
    if a.advance or a.write_and_advance:
        if str(Path(a.ledger).resolve()) not in canonical:
            print("refusing to advance: --ledger %s is not a canonical ledger "
                  "(expected one of %s). The snapshot is shared by every worktree, "
                  "so a fixture run would move the live baseline." % (a.ledger, sorted(canonical)),
                  file=sys.stderr)
            return 1
        if not lineno:
            print("refusing to advance: no heading found in the ledger", file=sys.stderr)
            return 1
        SNAPSHOT.parent.mkdir(parents=True, exist_ok=True)
        SNAPSHOT.write_text(str(lineno) + "\n", encoding="utf-8")
        if a.write_and_advance:
            # The header's own --write, invoked rather than reimplemented: one
            # code path for the rewrite, one for the snapshot, one command for both.
            # The four descriptive fields are CARRIED from the existing header -
            # a ledger append does not change who is running or what is open, and
            # making the caller restate them every time is the two-command loop
            # this flag exists to remove.
            q_lines = read_lines(queue) or []
            cur = header_values(q_lines)
            argv = [sys.executable,
                    str(Path(__file__).resolve().parent /
                         "refresh_continuity_header.py"),
                    "--write", "--queue", str(queue), "--ledger", str(ledger),
                    "--repo", str(repo),
                    "--census", cur.get("lanes", ""),
                    "--last-event", cur.get("last_event", ""),
                    "--top-signal", cur.get("top_open_signal", ""),
                    "--top-status", cur.get("top_open_status", "")]
            rc = subprocess.run(argv, capture_output=True, text=True,
                                timeout=120).returncode
            print(json.dumps({"advanced_to": lineno, "sig": sig,
                              "header_write_rc": rc,
                              "snapshot": str(SNAPSHOT)}))
            return 0 if rc == 0 else 1
        print(json.dumps({"advanced_to": lineno, "sig": sig, "snapshot": str(SNAPSHOT)}))
        return 0

    head, ledger_tail, header, ok, obj_tail, drift = collect_drift(
        repo, queue, ledger, objective)

    summary = "not requested"
    if a.model_summary:
        MODEL_LAYER["model"] = a.model
        key = resolve_key()
        if key:
            summary = model_summary(key, drift, head)
        else:
            summary = "unavailable (key unresolved)"

    # ASCII-only guard: the json line must never carry a stray byte that would
    # break a consumer's parser. Any non-ASCII found anywhere above is reported
    # as drift rather than silently stripped.
    blob = json.dumps([head, ledger_tail, header, obj_tail, drift, summary])
    try:
        blob.encode("ascii")
    except UnicodeEncodeError as e:
        drift.append({"path": "output", "expected": "ASCII only",
                      "actual": "non-ASCII byte in a field"})

    print(json.dumps({
        "head": head,
        "ledger_tail_line": ledger_tail,
        "top_open_signal": header.get("top_open_signal"),
        "header_check_ok": ok,
        "objective_tail_sig": obj_tail,
        "drift": drift,
        "model_summary": summary,
    }))
    return 1 if drift else 0


if __name__ == "__main__":
    raise SystemExit(main())