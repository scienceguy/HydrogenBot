#!/usr/bin/env python3
"""Run HydrogenBot's CRSI loop from the superbot job runner.

HydrogenBot keeps the canonical CRSI implementation and its own venv, so this
wrapper executes it there and forwards the JSON result unchanged. The loop
does not emit patches unless --apply is passed; the timer therefore only
records verification evidence.
"""

import json
import os
import subprocess
import sys
from pathlib import Path

HB_ROOT = Path(os.environ.get("HYDROGENBOT_ROOT", "/tmp/opencode/HydrogenBot"))
HB_PY = HB_ROOT / ".venv" / "bin" / "python3"
HB_SCRIPT = HB_ROOT / "scripts" / "rsi_loop.py"


def main() -> int:
    if not (HB_PY.exists() and HB_SCRIPT.exists()):
        print(json.dumps({"alert": True, "error": "hydrogenbot checkout missing"}))
        return 0
    # Bounded default scope: the full suite exceeds the job budget. Set
    # HYDROGENBOT_CRSI_PYTEST (space separated) to choose another scope.
    default_scope = [
        "tests/test_config.py", "tests/test_config_consistency.py",
        "tests/test_decision.py", "tests/test_dry_live_parity.py",
        "tests/test_fees.py", "tests/test_gates.py",
        "tests/test_risk.py", "tests/test_signals.py",
    ]
    scope = (os.environ.get("HYDROGENBOT_CRSI_PYTEST")
             or " ".join(default_scope)).split()
    argv = [str(HB_PY), str(HB_SCRIPT), "--auto", "--topic", "hydrogenbot", "--json"]
    if scope:
        argv += ["--pytest", *scope]
    try:
        proc = subprocess.run(
            argv, cwd=str(HB_ROOT), capture_output=True, text=True, timeout=600)
    except subprocess.TimeoutExpired:
        print(json.dumps({"alert": True, "error": "hydrogenbot CRSI timed out"}))
        return 0
    out = proc.stdout.strip()
    try:
        parsed = json.loads(out)
    except ValueError:
        print(json.dumps({"alert": True,
                          "error": f"non-JSON rc={proc.returncode}",
                          "stderr": proc.stderr[-500:]}))
        return 0
    print(json.dumps(parsed))
    return 0


if __name__ == "__main__":
    sys.exit(main())
