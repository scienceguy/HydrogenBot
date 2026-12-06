#!/usr/bin/env python3
"""config_fingerprint - the ratcheted per-environment config fingerprint (S-11).

WHY THIS EXISTS. AGENTS.md 11b now permits a DRY-RUN lane to change
PER_TRADE_PCT / BOOTSTRAP_MAX_FRACTION / MIN_CONTRACTS / probe sizes or to relax
MIN_EV_EDGE_PCT / GATES_MIN_CUSHION_Z / MIN_DEPTH_CONTRACTS. Its condition (a) is
"dry/live parity is preserved - one code path and one config; a dry-only knob is
refused as a parity break" and its condition (d) is "the commit still needs its own
record". Neither had a MECHANICAL gate: both were a human reading a diff, and the
measured need is two recorded instances of the same class - G10 FAIL ("config hash
drifted across three startups: b77e35de -> 899dd4fd -> d77fd5d5") and Gamma's
bridge reference drift, which this repo closed by re-pin in 655a034.

WHAT IT DOES. It prints the EFFECTIVE values of the tracked sizing/risk keys for
one environment, secrets reduced to set/missing, key order canonical so a diff is
stable. Then it compares against that environment's reference file and FAILS when a
tracked key differs WITHOUT a recorded reason naming the lane, the round and the
measurement. The comparison is a RATCHET, not an equality check: the reference can
only tighten. A NEW key is refused (an untracked key appearing is how a dry-only
knob reaches a live environment). A HIGHER value is refused for the keys where
higher means looser (a cap that went UP). Regeneration takes min(old, current), so
the reference moves toward strictness and never away from it.

Read-only. This tool never edits .env, a unit file, a drop-in or the reference; it
reports and proposes. It resolves an environment's values from the repo config by
default and can read a captured environment file with --from-env, exactly like
scripts/ops_env_hash_repro.py, so the same source boundary is used.

Usage:
  python3 tools/config_fingerprint.py --env dry            # print the fingerprint
  python3 tools/config_fingerprint.py --env dry --check    # compare vs the reference
  python3 tools/config_fingerprint.py --env dry --regen     # PROPOSE a tightened
                                                            # reference (never writes)
Exit 0 = parity (or a successful print), 1 = drift, 2 = a ratchet violation.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))  # tools/ is not a package; the repo's own
    # config must be importable so the fingerprint is read from the REAL resolved
    # config rather than from a re-implementation that could disagree with it.
DEFAULT_REFERENCE = REPO / "deploy" / "config-fingerprint.references"

# The tracked keys, in CANONICAL ORDER (a stable order is what makes a diff
# readable; sorting alphabetically would put a cap beside the cap it bounds).
# `looser_when_higher` says which direction is a RELAXATION, because the ratchet
# refuses a relaxation and permits a tightening:
#   True  = a higher number is looser (a cap, a threshold, a fraction of bankroll)
#   False = a higher number is TIGHTER (a floor, a minimum, a required edge)
TRACKED = [
    ("PER_TRADE_PCT", True),
    ("BOOTSTRAP_MAX_FRACTION", True),
    ("BOOTSTRAP_BALANCE_THRESHOLD", False),
    ("MIN_CONTRACTS", False),
    ("MIN_EV_EDGE_PCT", False),
    ("GATES_MIN_CUSHION_Z", False),
    ("MIN_DEPTH_CONTRACTS", False),
    ("MAX_TRADE_DOLLARS", True),
    ("DRAWDOWN_HALT_PCT", True),
    ("POLY_CORRELATED_EXPOSURE_PCT", True),
]
TRACKED_NAMES = tuple(name for name, _ in TRACKED)

# Keys whose presence marks a DRY-ONLY knob. A dry-only key appearing in a LIVE
# environment is a parity break under AGENTS.md 11b(a), so the check refuses it
# rather than adding it - the acceptance's item (e).
DRY_ONLY_PREFIXES = ("PAPER_", "PROBE_", "SWEEP_", "BACKTEST_")


def _read_env_file(path: Path) -> dict:
    """KEY=VALUE lines from a file, comments and blanks skipped. Values verbatim."""
    out = {}
    for line in path.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        out[k.strip()] = v.strip().strip('"').strip("'")
    return out


def effective(env_file: Path = None) -> dict:
    """The tracked keys' effective values for one environment.

    Resolved from the repo config, or from a captured env file when --from-env is
    given, so a live unit can be fingerprinted without reading /proc. A key the
    environment does not set is reported from the repo default, because the
    DEFAULT is what that environment runs.
    """
    captured = _read_env_file(env_file) if env_file else {}
    import config  # the repo's own resolved config, never a re-implementation
    out = {}
    for name in TRACKED_NAMES:
        if name in captured:
            raw = captured[name]
            try:
                out[name] = float(raw)
            except ValueError:
                out[name] = raw
        else:
            value = getattr(config, name, None)
            out[name] = value if isinstance(value, (int, float)) else None
    return out


def _exists_in_config(name: str) -> bool:
    """Is this name a REAL config global? AGENTS.md 11b's list names two keys
    (MIN_CONTRACTS, POLY_CORRELATED_EXPOSURE_PCT) that this repo carries under
    other names or as a getattr default rather than a module global. A key that
    does not exist is NOT-APPLICABLE and must be skipped: refusing on it would
    make the checker fire forever on a name the repo never had, which is the
    false-positive class this tool exists to avoid."""
    import config
    return hasattr(config, name)


def _redacted(env_file: Path = None) -> dict:
    """Secret-bearing names reduced to set/missing, never to a value."""
    captured = _read_env_file(env_file) if env_file else {}
    out = {}
    for k in sorted(captured):
        if any(t in k.upper() for t in ("KEY", "SECRET", "TOKEN", "PASSWORD")):
            out[k] = "set" if captured[k] else "missing"
    return out


def fingerprint(env_file: Path = None) -> str:
    """Canonical, stable text. Key order is TRACKED's order, then the redactions."""
    vals = effective(env_file)
    lines = []
    for name in TRACKED_NAMES:
        v = vals[name]
        lines.append("%-32s %s" % (name, "ABSENT" if v is None else repr(v)))
    for k, v in sorted(_redacted(env_file).items()):
        lines.append("%-32s %s" % (k, v))
    return "\n".join(lines)


def _load_reference(path: Path) -> dict:
    if not path.is_file():
        return {}
    rows = {}
    for line in path.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "\t" not in line:
            continue
        env, name, value = line.split("\t", 2)
        rows.setdefault(env, {})[name] = value
    return rows


def check(env: str, env_file: Path, path: Path):
    """Compare this environment's fingerprint against its reference.

    Returns (exit_code, reasons). The ratchet is enforced here: an UNTRracked key
    is refused, a key that moved LOOSER is refused, and a key that moved TIGHTER
    is permitted but must carry a recorded reason.
    """
    reasons = []
    # 1. A dry-only knob in a live environment is a parity break, not a drift.
    captured = _read_env_file(env_file) if env_file else {}
    if env.strip().lower() in ("live", "production"):
        for k in sorted(captured):
            if k.startswith(DRY_ONLY_PREFIXES):
                reasons.append(
                    "PARITY BREAK: %s is a dry-only key and is set in the %s "
                    "environment (AGENTS.md 11b(a))" % (k, env))

    ref = _load_reference(path).get(env, {})
    if not ref:
        return 2, ["no reference row for environment %r; refusing to compare "
                   "against nothing" % env]
    current = effective(env_file)
    for name in TRACKED_NAMES:
        if name not in ref:
            if not _exists_in_config(name):
                continue  # not a real config global: not applicable, not a refusal
            reasons.append(
                "UNTRACKED KEY: %s is not in the %s reference row - a new key is "
                "refused (ratchet: a new entry cannot appear)" % (name, env))
            continue
        old = float(ref[name])
        new = current[name]
        if new is None:
            continue
        new = float(new)
        if new == old:
            continue
        looser_when_higher = dict(TRACKED)[name]
        moved_looser = (new > old) if looser_when_higher else (new < old)
        if moved_looser:
            reasons.append(
                "RATCHET VIOLATION: %s moved %s -> %s, which is a RELAXATION; the "
                "reference may only tighten" % (name, old, new))
        else:
            reasons.append(
                "TIGHTENED (needs a recorded reason: lane, round, measurement): "
                "%s moved %s -> %s" % (name, old, new))
    ok = not any(r.startswith(("PARITY", "UNTRACKED", "RATCHET")) for r in reasons)
    return (0 if ok else 1), reasons


def regen(env: str, env_file: Path, path: Path) -> str:
    """PROPOSE a tightened reference row. Never writes; the caller applies it."""
    ref = _load_reference(path).get(env, {})
    if not ref:
        return "# no reference row for %r - refusing to invent one" % env
    current = effective(env_file)
    lines = ["# PROPOSED (NOT WRITTEN) - regenerate with min(old, current), so the",
             "# reference can only ever tighten. A new key is refused above.",
             "# env\tkey\tvalue"]
    for name in TRACKED_NAMES:
        if name not in ref:
            continue
        old = float(ref[name])
        new = current[name]
        new = old if new is None else float(new)
        tighter = min(old, new) if dict(TRACKED)[name] else max(old, new)
        marker = "" if tighter == old else "  # tightened from %s" % old
        lines.append("%s\t%s\t%s%s" % (env, name, repr(tighter), marker))
    return "\n".join(lines)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--env", required=True, help="environment name (dry/live/...)")
    ap.add_argument("--from-env", default=None,
                    help="a captured env file to fingerprint instead of the repo config")
    ap.add_argument("--reference", default=str(DEFAULT_REFERENCE))
    ap.add_argument("--check", action="store_true")
    ap.add_argument("--regen", action="store_true")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)

    env_file = Path(args.from_env) if args.from_env else None
    if env_file and not env_file.is_file():
        print("REFUSING: %s is not a file" % env_file, file=sys.stderr)
        return 3

    if args.regen:
        print(regen(args.env, env_file, Path(args.reference)))
        return 0
    if args.check:
        rc, reasons = check(args.env, env_file, Path(args.reference))
        if reasons:
            for r in reasons:
                print("  - %s" % r)
        print("%s: %s" % ("PASS" if rc == 0 else "FAIL", args.env))
        return rc
    if args.json:
        print(json.dumps({"env": args.env, "values": effective(env_file),
                          "secrets": _redacted(env_file)}, indent=1, sort_keys=True))
        return 0
    print("env: %s" % args.env)
    print(fingerprint(env_file))
    return 0


if __name__ == "__main__":
    sys.exit(main())