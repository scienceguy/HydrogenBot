#!/usr/bin/env python3
"""Recompute a HydrogenBot config hash from an environment source.

Why this exists: the DRY_REFERENCE_HASH pins live in root-only systemd
drop-ins (/etc/systemd/system/hydrogenbot-*.service.d/), and the values that
reproduce them come from /etc/hydrogenbot/llm.env, which is 0640 root:root.
A non-root repro from the repo alone therefore cannot rebuild the dry pins.
Measured 2026-12-05: the live dry units' resolved config is the repo .env
baseline plus exactly 5 hash-moving keys - 3 of them from llm.env, 2 from the
live base unit (see deploy/config-hash.references), so this script offers the
two honest sources instead of guessing:

  --from-env FILE  parse FILE with config._load_env's own rules, then hash
  --from-pid PID   read /proc/PID/environ (needs root: every HydrogenBot unit
                   process is non-dumpable, so even same-uid reads are denied)

Read-only by construction: this script never edits .env, a unit, a drop-in or
the DB. It prints ONE json object on stdout so scripts/scheduled_jobs.py can
alert on drift, and exits 1 only when a recomputed hash disagrees with its
reference.

Usage:
    .venv/bin/python scripts/ops_env_hash_repro.py --from-env .env
    sudo -n .venv/bin/python scripts/ops_env_hash_repro.py --check
"""

import argparse
import json
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
REFERENCES = ROOT / "deploy" / "config-hash.references"


class SourceError(Exception):
    """The source itself is unavailable (permission, missing, unit not running).

    Distinct from a fingerprint failure: an unavailable root-only source is a
    permission fact and must never be reported as config drift.
    """


# The driver shell needs these to resolve config's defaults and the
# ~/.secrets/bw key fallback; nothing else, so the caller's environment
# cannot rename itself into someone else's hash.
_BASE_ENV_KEYS = ("PATH", "HOME", "LANG")

# Import config the way trader.py does, then fingerprint it. sys.argv is
# pinned because tests/test_config_hash.py established that argv-dependent
# import-time code must not vary between repro runs.
_DRIVER = (
    "import json,sys; sys.argv=['trader.py']; import config;"
    "print(json.dumps({'hash': config.config_hash(), 'dry_run': config.DRY_RUN}))"
)


def _parse_env_file(path: Path) -> dict:
    """KEY=VALUE with config._load_env's rules.

    Empty values are skipped on purpose: config._load_env skips them too, so
    an empty line in llm.env means "fall back to the default or the bw file",
    never "override with empty". derive_poly_creds.read_env_file keeps empty
    values, which is why this parser is its own copy.
    """
    out = {}
    if not path.exists():
        raise SourceError(f"env file not found: {path}")
    for line in path.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        if line.startswith("export "):
            line = line[len("export "):]
        k, _, v = line.partition("=")
        k, v = k.strip(), v.strip().strip('"').strip("'")
        if not k or not v:
            continue
        out.setdefault(k, v)
    return out


def _parse_proc_environ(pid: int) -> dict:
    """NUL-separated KEY=VALUE from /proc/<pid>/environ."""
    path = Path(f"/proc/{pid}/environ")
    try:
        raw = path.read_bytes()
    except PermissionError:
        raise SourceError(
            f"permission denied reading {path}: the HydrogenBot unit processes are "
            "non-dumpable, so even same-uid reads are denied. Unblock: sudo -n "
            f"{sys.executable} scripts/ops_env_hash_repro.py --from-pid {pid}")
    except FileNotFoundError:
        raise SourceError(f"no such process: {pid}")
    out = {}
    for item in raw.split(b"\0"):
        if b"=" not in item:
            continue
        k, _, v = item.partition(b"=")
        k = k.decode(errors="replace").strip()
        v = v.decode(errors="replace")
        if not k or not v:
            continue
        out.setdefault(k, v)
    return out


def _resolve_pid(token: str) -> int:
    """A bare integer is a PID; anything else is a unit name."""
    if token.isdigit():
        return int(token)
    try:
        proc = subprocess.run(
            ["systemctl", "show", "-p", "MainPID", "--value", token],
            capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.SubprocessError) as exc:
        raise SourceError(f"cannot resolve unit {token} without systemctl: {exc}")
    if proc.returncode != 0:
        raise SourceError(
            f"cannot resolve unit {token}: systemctl exited {proc.returncode}")
    try:
        pid = int((proc.stdout or "0").strip() or 0)
    except ValueError as exc:
        raise SourceError(
            f"cannot resolve unit {token}: systemctl returned an invalid MainPID") from exc
    if pid <= 0:
        raise SourceError(f"unit {token} has no MainPID (not running?)")
    return pid


def _merge(sources: list) -> dict:
    """First source wins, mirroring "existing environment wins over .env"."""
    out = {}
    for src in sources:
        for k, v in src.items():
            out.setdefault(k, v)
    return out


def recompute(variables: dict) -> dict:
    """Run the fingerprint in a clean subprocess so this process cannot pollute it."""
    env = {k: os.environ[k] for k in _BASE_ENV_KEYS if os.environ.get(k)}
    env["PYTHONPATH"] = str(ROOT)
    env.update(variables)
    try:
        proc = subprocess.run([sys.executable, "-c", _DRIVER], cwd=str(ROOT),
                              env=env, capture_output=True, timeout=180)
    except subprocess.TimeoutExpired:
        raise SystemExit("config import timed out after 180s")
    if proc.returncode != 0:
        raise SystemExit("config import failed: "
                         + proc.stderr.decode(errors="replace")[-400:])
    return json.loads(proc.stdout.decode().strip().splitlines()[-1])


def _source_token(token: str) -> dict:
    if token.startswith("env:"):
        # relative to the repo root, so --check works from any cwd
        given = Path(token[4:])
        return _parse_env_file(given if given.is_absolute() else ROOT / given)
    if token.startswith("pid:"):
        return _parse_proc_environ(_resolve_pid(token[4:]))
    raise SourceError(f"unknown source {token!r}: use env:<path> or pid:<pid|unit>")


def check() -> int:
    """Recompute every reference row; alert only on a real mismatch."""
    if not REFERENCES.exists():
        print(json.dumps({"alert": True, "error": f"missing {REFERENCES}"}))
        return 1
    rows = []
    for line in REFERENCES.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        parts = line.split()
        if len(parts) < 3:
            print(json.dumps({"alert": True, "error": f"bad references line: {line}"}))
            return 1
        name, reference, token = parts[0], parts[1], parts[2]
        try:
            variables = _source_token(token)
        except SourceError as exc:
            # root-only rows are a permission fact, not drift: never alert on them.
            rows.append({"name": name, "reference": reference, "actual": None,
                         "status": "unverifiable", "detail": str(exc)})
            continue
        actual = recompute(variables)["hash"]
        rows.append({
            "name": name, "reference": reference, "actual": actual,
            "status": "match" if actual == reference else "drift",
            "detail": "" if actual == reference else
                      f"expected {reference}, recomputed {actual}",
        })
    drift = [r["name"] for r in rows if r["status"] == "drift"]
    unverifiable = [r["name"] for r in rows if r["status"] == "unverifiable"]
    print(json.dumps({
        "rows": rows, "drift": drift, "unverifiable": unverifiable,
        "alert": bool(drift),
        # scheduled_jobs._alert_key() de-duplicates on the raw result's "reason",
        # so each distinct drifted-row set must be its own alert
        "reason": ",".join(drift),
        # never edited, only compared
        "action": "none",
    }))
    return 1 if drift else 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--from-env", action="append", default=[], metavar="FILE",
                    help="env file to resolve from (repeatable, first wins)")
    ap.add_argument("--from-pid", action="append", default=[], metavar="PID",
                    help="live PID to resolve from (repeatable, first wins)")
    ap.add_argument("--check", action="store_true",
                    help=f"recompute every row in {REFERENCES.name}")
    args = ap.parse_args(argv)
    if args.check:
        if args.from_env or args.from_pid:
            ap.error("--check takes no source flags; edit the references file instead")
        try:
            return check()
        except SourceError as exc:
            print(json.dumps({"alert": True, "error": str(exc)}))
            return 1
    if not args.from_env and not args.from_pid:
        ap.error("give --from-env FILE, --from-pid PID, or --check")
    tokens = [f"env:{f}" for f in args.from_env] + [f"pid:{p}" for p in args.from_pid]
    result = recompute(_merge([_source_token(t) for t in tokens]))
    result["source"] = tokens
    print(json.dumps(result))
    return 0


if __name__ == "__main__":
    sys.exit(main())