#!/usr/bin/env python3
"""OAK Failover State Audit — read-only diagnostic of oak_failover_state.json.

Reports per-provider state, 429 count, EWMA latency, hop count, and stale OPEN
states. DRY only — no state mutation.

Usage:
    python tools/oak_failover_state_audit.py [--state PATH] [--json] [--stale-threshold SECS]
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

DEFAULT_STATE_PATH = Path(os.environ.get("HBOT_OAK_STATE", "/run/hydrogenbot/oak_failover_state.json"))
STALE_OPEN_THRESHOLD_SEC = 300.0  # OPEN states older than this are "stale"


def load_state(path: Path) -> Dict[str, Any]:
    """Load and parse the OAK failover state JSON."""
    if not path.exists():
        raise FileNotFoundError(f"State file not found: {path}")
    raw = path.read_text(encoding="utf-8")
    data = json.loads(raw)
    if not isinstance(data, dict):
        raise ValueError("State file is not a JSON object")
    return data


def audit_provider(pid: str, health: Dict[str, Any], now: float, stale_threshold: float) -> Dict[str, Any]:
    """Audit a single provider's health entry."""
    state = health.get("state", "UNKNOWN")
    open_until_ts = float(health.get("open_until_ts", 0.0))
    total_429s = int(health.get("total_429s", 0))
    total_errors = int(health.get("total_errors", 0))
    total_requests = int(health.get("total_requests", 0))
    total_successes = int(health.get("total_successes", 0))
    ewma_latency_ms = float(health.get("ewma_latency_ms", 0.0))
    consecutive_failures = int(health.get("consecutive_failures", 0))
    tokens = float(health.get("tokens", 0.0))
    last_error = str(health.get("last_error", ""))

    # Stale OPEN: state is OPEN and open_until_ts is in the past by more than threshold
    is_stale_open = False
    if state == "OPEN":
        if open_until_ts > 0 and now > open_until_ts + stale_threshold:
            is_stale_open = True
        elif open_until_ts <= 0:
            is_stale_open = True

    # Hop count: total requests as proxy for hops through this provider
    hop_count = total_requests

    # Success rate
    success_rate = (total_successes / total_requests) if total_requests > 0 else 0.0

    # Error rate
    error_rate = (total_errors / total_requests) if total_requests > 0 else 0.0

    # 429 rate
    rate_429 = (total_429s / total_requests) if total_requests > 0 else 0.0

    return {
        "provider_id": pid,
        "state": state,
        "consecutive_failures": consecutive_failures,
        "total_requests": total_requests,
        "total_successes": total_successes,
        "total_errors": total_errors,
        "total_429s": total_429s,
        "success_rate": round(success_rate, 4),
        "error_rate": round(error_rate, 4),
        "rate_429": round(rate_429, 4),
        "ewma_latency_ms": round(ewma_latency_ms, 2),
        "tokens": round(tokens, 2),
        "open_until_ts": open_until_ts,
        "last_error": last_error[:200] if last_error else "",
        "hop_count": hop_count,
        "is_stale_open": is_stale_open,
    }


def audit_state(state: Dict[str, Any], stale_threshold: float = STALE_OPEN_THRESHOLD_SEC) -> Dict[str, Any]:
    """Audit the full OAK failover state."""
    now = time.time()
    health = state.get("health", {})
    updated_at = state.get("updated_at", 0.0)
    cursor = state.get("cursor", 0)
    mono_providers = state.get("permanent_mono_providers", {})

    providers = []
    stale_open_count = 0
    total_429s_all = 0
    total_requests_all = 0
    total_errors_all = 0

    for pid, h in health.items():
        audit = audit_provider(pid, h, now, stale_threshold)
        providers.append(audit)
        if audit["is_stale_open"]:
            stale_open_count += 1
        total_429s_all += audit["total_429s"]
        total_requests_all += audit["total_requests"]
        total_errors_all += audit["total_errors"]

    # Sort by provider_id for deterministic output
    providers.sort(key=lambda p: p["provider_id"])

    # State age
    state_age_sec = (now - updated_at) if updated_at > 0 else 0.0

    return {
        "state_path": None,  # filled by caller
        "audited_at": now,
        "state_updated_at": updated_at,
        "state_age_sec": round(state_age_sec, 2),
        "cursor": cursor,
        "permanent_mono_providers": mono_providers,
        "provider_count": len(providers),
        "stale_open_count": stale_open_count,
        "total_requests_all": total_requests_all,
        "total_errors_all": total_errors_all,
        "total_429s_all": total_429s_all,
        "providers": providers,
    }


def format_text_report(report: Dict[str, Any]) -> str:
    """Format the audit report as human-readable text."""
    lines = []
    lines.append("=" * 72)
    lines.append("OAK Failover State Audit")
    lines.append("=" * 72)
    lines.append(f"State updated: {report['state_updated_at']} ({report['state_age_sec']}s ago)")
    lines.append(f"Cursor: {report['cursor']}")
    lines.append(f"Mono providers: {report['permanent_mono_providers']}")
    lines.append(f"Providers: {report['provider_count']}")
    lines.append(f"Total requests: {report['total_requests_all']}")
    lines.append(f"Total errors: {report['total_errors_all']}")
    lines.append(f"Total 429s: {report['total_429s_all']}")
    lines.append(f"Stale OPEN states: {report['stale_open_count']}")
    lines.append("-" * 72)
    lines.append(f"{'Provider':<28} {'State':<10} {'Reqs':>6} {'429s':>5} {'EWMA ms':>9} {'Hops':>6} {'Stale?':>6}")
    lines.append("-" * 72)
    for p in report["providers"]:
        stale = "YES" if p["is_stale_open"] else "no"
        lines.append(
            f"{p['provider_id']:<28} {p['state']:<10} {p['total_requests']:>6} "
            f"{p['total_429s']:>5} {p['ewma_latency_ms']:>9.1f} {p['hop_count']:>6} {stale:>6}"
        )
    lines.append("-" * 72)
    # Detail per provider
    for p in report["providers"]:
        lines.append(f"\n{p['provider_id']}:")
        lines.append(f"  state: {p['state']}")
        lines.append(f"  consecutive_failures: {p['consecutive_failures']}")
        lines.append(f"  total_requests: {p['total_requests']}")
        lines.append(f"  total_successes: {p['total_successes']}")
        lines.append(f"  total_errors: {p['total_errors']}")
        lines.append(f"  total_429s: {p['total_429s']}")
        lines.append(f"  success_rate: {p['success_rate']}")
        lines.append(f"  error_rate: {p['error_rate']}")
        lines.append(f"  429_rate: {p['rate_429']}")
        lines.append(f"  ewma_latency_ms: {p['ewma_latency_ms']}")
        lines.append(f"  tokens: {p['tokens']}")
        lines.append(f"  open_until_ts: {p['open_until_ts']}")
        if p["last_error"]:
            lines.append(f"  last_error: {p['last_error']}")
        if p["is_stale_open"]:
            lines.append(f"  *** STALE OPEN STATE DETECTED ***")
    lines.append("=" * 72)
    return "\n".join(lines)


def main() -> int:
    parser = argparse.ArgumentParser(description="OAK Failover State Audit (DRY, read-only)")
    parser.add_argument("--state", type=Path, default=DEFAULT_STATE_PATH, help="Path to oak_failover_state.json")
    parser.add_argument("--json", action="store_true", help="Output as JSON")
    parser.add_argument("--stale-threshold", type=float, default=STALE_OPEN_THRESHOLD_SEC,
                        help="Seconds after open_until_ts to consider an OPEN state stale")
    args = parser.parse_args()

    try:
        state = load_state(args.state)
    except FileNotFoundError as e:
        print(f"Error: {e}", file=sys.stderr)
        return 1
    except (json.JSONDecodeError, ValueError) as e:
        print(f"Error parsing state: {e}", file=sys.stderr)
        return 1

    report = audit_state(state, args.stale_threshold)
    report["state_path"] = str(args.state)

    if args.json:
        print(json.dumps(report, indent=2, default=str))
    else:
        print(format_text_report(report))

    return 0


if __name__ == "__main__":
    sys.exit(main())
