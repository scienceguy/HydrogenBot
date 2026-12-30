#!/usr/bin/env python3
"""OAK Provider Latency Probe — read-only diagnostic of provider EWMA latency.

Reads /run/hydrogenbot/oak_failover_state.json and prints a provider health
table including EWMA latency, state, 429 count, error count, and token bucket.
No secrets. DRY only.

Usage:
    python tools/oak_provider_latency_probe.py [--state PATH] [--json] [--sort-by FIELD]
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


def load_state(path: Path) -> Dict[str, Any]:
    """Load the OAK failover state JSON."""
    if not path.exists():
        raise FileNotFoundError(f"State file not found: {path}")
    raw = path.read_text(encoding="utf-8")
    data = json.loads(raw)
    if not isinstance(data, dict):
        raise ValueError("State file is not a JSON object")
    return data


def probe_providers(state: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Extract per-provider latency and health info from state."""
    health = state.get("health", {})
    now = time.time()
    providers = []

    for pid, h in health.items():
        ewma = float(h.get("ewma_latency_ms", 0.0))
        state_val = str(h.get("state", "UNKNOWN"))
        total_429s = int(h.get("total_429s", 0))
        total_errors = int(h.get("total_errors", 0))
        total_requests = int(h.get("total_requests", 0))
        total_successes = int(h.get("total_successes", 0))
        tokens = float(h.get("tokens", 0.0))
        consecutive_failures = int(h.get("consecutive_failures", 0))
        open_until_ts = float(h.get("open_until_ts", 0.0))
        last_error = str(h.get("last_error", ""))

        # Compute cooldown remaining
        cooldown_remaining = 0.0
        if state_val == "OPEN" and open_until_ts > 0:
            cooldown_remaining = max(0.0, open_until_ts - now)

        # Success rate
        success_rate = (total_successes / total_requests) if total_requests > 0 else 0.0

        providers.append({
            "provider_id": pid,
            "state": state_val,
            "ewma_latency_ms": round(ewma, 2),
            "total_requests": total_requests,
            "total_successes": total_successes,
            "total_errors": total_errors,
            "total_429s": total_429s,
            "success_rate": round(success_rate, 4),
            "tokens": round(tokens, 2),
            "consecutive_failures": consecutive_failures,
            "cooldown_remaining_sec": round(cooldown_remaining, 2),
            "last_error": last_error[:120] if last_error else "",
        })

    return providers


def format_table(providers: List[Dict[str, Any]], sort_by: str = "ewma_latency_ms") -> str:
    """Format providers as a human-readable table."""
    # Sort
    try:
        providers = sorted(providers, key=lambda p: p.get(sort_by, 0), reverse=False)
    except (KeyError, TypeError):
        pass

    lines = []
    lines.append("=" * 88)
    lines.append("OAK Provider Latency Probe")
    lines.append("=" * 88)
    lines.append(f"{'Provider':<28} {'State':<10} {'EWMA(ms)':>9} {'Reqs':>6} {'429s':>5} {'Errs':>5} {'Succ%':>7} {'Tokens':>7} {'CD(sec)':>8}")
    lines.append("-" * 88)
    for p in providers:
        cd = f"{p['cooldown_remaining_sec']:.1f}" if p["cooldown_remaining_sec"] > 0 else "-"
        lines.append(
            f"{p['provider_id']:<28} {p['state']:<10} {p['ewma_latency_ms']:>9.1f} "
            f"{p['total_requests']:>6} {p['total_429s']:>5} {p['total_errors']:>5} "
            f"{p['success_rate'] * 100:>6.1f}% {p['tokens']:>7.1f} {cd:>8}"
        )
    lines.append("-" * 88)
    # Summary
    total_reqs = sum(p["total_requests"] for p in providers)
    total_429s = sum(p["total_429s"] for p in providers)
    total_errs = sum(p["total_errors"] for p in providers)
    avg_ewma = (sum(p["ewma_latency_ms"] for p in providers) / len(providers)) if providers else 0.0
    lines.append(f"Total: {len(providers)} providers, {total_reqs} requests, {total_429s} 429s, {total_errs} errors")
    lines.append(f"Average EWMA latency: {avg_ewma:.1f} ms")
    lines.append("=" * 88)
    # Per-provider detail for those with errors
    for p in providers:
        if p["last_error"]:
            lines.append(f"\n{p['provider_id']} last_error: {p['last_error']}")
    return "\n".join(lines)


def main() -> int:
    parser = argparse.ArgumentParser(description="OAK Provider Latency Probe (DRY, read-only)")
    parser.add_argument("--state", type=Path, default=DEFAULT_STATE_PATH, help="Path to oak_failover_state.json")
    parser.add_argument("--json", action="store_true", help="Output as JSON")
    parser.add_argument("--sort-by", type=str, default="ewma_latency_ms",
                        choices=["provider_id", "ewma_latency_ms", "total_requests", "total_429s",
                                 "total_errors", "tokens", "success_rate"],
                        help="Sort column")
    args = parser.parse_args()

    try:
        state = load_state(args.state)
    except FileNotFoundError as e:
        print(f"Error: {e}", file=sys.stderr)
        return 1
    except (json.JSONDecodeError, ValueError) as e:
        print(f"Error parsing state: {e}", file=sys.stderr)
        return 1

    providers = probe_providers(state)

    if args.json:
        print(json.dumps({"providers": providers, "count": len(providers)}, indent=2, default=str))
    else:
        print(format_table(providers, args.sort_by))

    return 0


if __name__ == "__main__":
    sys.exit(main())
