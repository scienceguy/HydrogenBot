#!/usr/bin/env python3
"""Hot-reloadable OAK failover provider config diff calculator.

Computes mtime/SIGHUP reload diffs for the OAK Tier-2 Failover Loop Chain
router. DRY only — no live service restart.

Usage:
    python tools/oak_config_reload.py [--config PATH] [--state PATH] [--dry-run]
    python tools/oak_config_reload.py --check   # print reload diff without applying

When invoked with --sighup-reload, writes a reload request marker that the
running router polls for (mtime-based or explicit SIGHUP).
"""
from __future__ import annotations

import argparse
import json
import os
import signal
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

DEFAULT_CONFIG_PATH = Path(__file__).resolve().parent.parent / "scheduler" / "oak_providers.json"
DEFAULT_STATE_PATH = Path("/run/hydrogenbot/oak_failover_state.json")
RELOAD_MARKER = Path("/run/hydrogenbot/oak_reload_request.json")

PROVIDER_KEYS = [
    "provider_id",
    "model",
    "kind",
    "base_cooldown_sec",
    "max_cooldown_sec",
    "failure_threshold",
    "rpm_limit",
    "weight",
]


def load_config(path: Path) -> Dict[str, Any]:
    """Load and validate the OAK provider config JSON."""
    if not path.exists():
        raise FileNotFoundError(f"config not found: {path}")
    raw = json.loads(path.read_text(encoding="utf-8"))
    if "chain" not in raw:
        raise ValueError("config missing 'chain' key")
    return raw


def config_mtime(path: Path) -> float:
    """Return the file mtime (epoch seconds) or 0.0 if missing."""
    try:
        return path.stat().st_mtime
    except OSError:
        return 0.0


def diff_providers(old: List[Dict[str, Any]], new: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Compute a structured diff between two provider chain lists."""
    old_map = {p["provider_id"]: p for p in old}
    new_map = {p["provider_id"]: p for p in new}

    added = [pid for pid in new_map if pid not in old_map]
    removed = [pid for pid in old_map if pid not in new_map]
    changed: Dict[str, Dict[str, Tuple[Any, Any]]] = {}
    unchanged: List[str] = []

    for pid in new_map:
        if pid in old_map:
            field_diffs = {}
            for key in PROVIDER_KEYS:
                if key == "provider_id":
                    continue
                old_val = old_map[pid].get(key)
                new_val = new_map[pid].get(key)
                if old_val != new_val:
                    field_diffs[key] = (old_val, new_val)
            if field_diffs:
                changed[pid] = field_diffs
            else:
                unchanged.append(pid)

    return {
        "added": added,
        "removed": removed,
        "changed": changed,
        "unchanged": unchanged,
        "total_old": len(old),
        "total_new": len(new),
    }


def compute_reload_diff(
    config_path: Path = DEFAULT_CONFIG_PATH,
    state_path: Path = DEFAULT_STATE_PATH,
) -> Dict[str, Any]:
    """Compute the reload diff: compare current config to last loaded state.

    Returns a dict with keys: mtime, config_changed, diff, last_load_mtime.
    """
    current_mtime = config_mtime(config_path)
    config = load_config(config_path)
    new_chain = config.get("chain", [])

    # Read last-loaded mtime from state if available
    last_load_mtime = 0.0
    old_chain: List[Dict[str, Any]] = []
    if state_path.exists():
        try:
            state = json.loads(state_path.read_text(encoding="utf-8"))
            last_load_mtime = state.get("config_mtime", 0.0)
            old_chain = state.get("config_chain", [])
        except (json.JSONDecodeError, OSError):
            pass

    # If no old chain recorded, try to read from a sidecar
    sidecar = state_path.with_suffix(".config.json")
    if not old_chain and sidecar.exists():
        try:
            old_chain = json.loads(sidecar.read_text(encoding="utf-8")).get("chain", [])
        except (json.JSONDecodeError, OSError):
            pass

    changed = current_mtime != last_load_mtime
    diff = diff_providers(old_chain, new_chain) if old_chain else {"note": "no_previous_config"}

    return {
        "config_path": str(config_path),
        "state_path": str(state_path),
        "current_mtime": current_mtime,
        "last_load_mtime": last_load_mtime,
        "config_changed": changed,
        "diff": diff,
        "version": config.get("version", 1),
    }


def write_reload_marker(config_path: Path = DEFAULT_CONFIG_PATH) -> Path:
    """Write a SIGHUP-style reload request marker for the running router."""
    RELOAD_MARKER.parent.mkdir(parents=True, exist_ok=True)
    marker = {
        "requested_at": time.time(),
        "config_path": str(config_path),
        "config_mtime": config_mtime(config_path),
        "pid": os.getpid(),
    }
    RELOAD_MARKER.write_text(json.dumps(marker, indent=2), encoding="utf-8")
    return RELOAD_MARKER


def apply_reload_marker_check(marker_path: Path = RELOAD_MARKER) -> Optional[Dict[str, Any]]:
    """Check if a reload marker exists and return its contents (for router polling)."""
    if not marker_path.exists():
        return None
    try:
        return json.loads(marker_path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return None


def clear_reload_marker(marker_path: Path = RELOAD_MARKER) -> None:
    """Remove the reload marker after processing."""
    try:
        marker_path.unlink(missing_ok=True)
    except OSError:
        pass


def sighup_handler(signum, frame):
    """Signal handler for SIGHUP-triggered reload."""
    write_reload_marker()


def install_sighup_handler() -> None:
    """Install SIGHUP handler (call once at router startup)."""
    signal.signal(signal.SIGHUP, sighup_handler)


def main() -> int:
    parser = argparse.ArgumentParser(description="OAK config reload diff calculator")
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG_PATH, help="Path to oak_providers.json")
    parser.add_argument("--state", type=Path, default=DEFAULT_STATE_PATH, help="Path to oak_failover_state.json")
    parser.add_argument("--check", action="store_true", help="Print reload diff without applying")
    parser.add_argument("--dry-run", action="store_true", help="Compute diff but do not write marker")
    parser.add_argument("--write-marker", action="store_true", help="Write a reload request marker")
    parser.add_argument("--clear-marker", action="store_true", help="Clear the reload marker")
    args = parser.parse_args()

    if args.clear_marker:
        clear_reload_marker()
        print("Reload marker cleared.")
        return 0

    if args.write_marker:
        if args.dry_run:
            print(f"DRY-RUN: would write marker to {RELOAD_MARKER}")
            return 0
        marker = write_reload_marker(args.config)
        print(f"Reload marker written: {marker}")
        return 0

    result = compute_reload_diff(args.config, args.state)
    print(json.dumps(result, indent=2, default=str))

    if args.check:
        print("\n--- Diff Summary ---")
        d = result["diff"]
        if "note" in d:
            print(f"  {d['note']}")
        else:
            print(f"  Added: {d['added']}")
            print(f"  Removed: {d['removed']}")
            print(f"  Changed: {list(d['changed'].keys())}")
            for pid, fields in d["changed"].items():
                for field, (old, new) in fields.items():
                    print(f"    {pid}.{field}: {old} -> {new}")
            print(f"  Unchanged: {d['unchanged']}")

    return 0


if __name__ == "__main__":
    sys.exit(main())
