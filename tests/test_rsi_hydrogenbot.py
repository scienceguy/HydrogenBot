"""Self-check for scripts/rsi_hydrogenbot.py (GH-merge 2026-12-04).

The wrapper reports an alert JSON and exits 0 when the HydrogenBot
checkout is missing, so a scheduler never sees a hard failure for a
missing tree. Never runs the real CRSI loop.
"""

import json
import subprocess
import sys
from pathlib import Path


def test_missing_checkout_alerts_without_failing(tmp_path):
    proc = subprocess.run(
        [sys.executable, str(Path(__file__).parents[1] / "scripts" / "rsi_hydrogenbot.py")],
        env={"HYDROGENBOT_ROOT": str(tmp_path), "PATH": "/usr/bin:/bin"},
        capture_output=True, text=True, timeout=60,
    )
    assert proc.returncode == 0
    payload = json.loads(proc.stdout.strip())
    assert payload["alert"] is True