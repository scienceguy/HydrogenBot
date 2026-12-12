#!/usr/bin/env python3
"""Classify one test's failure family without a 20-minute full-gate run.

WHY THIS EXISTS (research landed 2026-12-12, two searches, sequential with
failover after the built-in provider returned HTTP 402): this wake ran the
full fast gate four times at pre-run loadavg 6.79 / 9.15 / 9.62 / unrecorded
and still could not separate "real defect" from "load artifact" from "order
artifact", because load was varied PASSIVELY - whatever the lanes happened
to be doing. The literature's instrument is deliberate: repeat ONE test
enough times to get a sample, and drive the load up on purpose so the
load-sensitive family has a reason to appear. A fixed sleep that is long
enough on an idle machine and short under contention is the dominant
family, and a burner loop finds it; the same loop says nothing about a
deterministic ordering bug, which needs re-ordering instead.

USAGE:
    .venv/bin/python scripts/gate_flake_classify.py <test-id> [--runs N]
        [--burners N] [--json]

VERDICTS (facts, not judgements):
    broken         fails in every idle run -> a real defect; repetition
                   tells you nothing more, fix it
    load-sensitive fails only while the CPU burners run
    intermittent   fails in SOME idle runs -> an ordering/state artifact;
                   re-order or isolate it (see conftest's shared-DB note)
    clean          passes in every run, idle and loaded

The burners are plain CPU spinners in child processes, released before the
script exits. Nothing is killed, no unit is touched, and no test is run with
--live.
"""

import argparse
import json
import os
import subprocess
import sys
import time

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _run_once(test_id):
    """One pytest run of one test id. Returns True when it passed."""
    proc = subprocess.run(
        [sys.executable, "-m", "pytest", test_id, "-q", "--no-header",
         "-p", "no:cacheprovider"],
        cwd=REPO, capture_output=True, text=True, timeout=900,
    )
    return proc.returncode == 0


def _spawn_burners(n):
    """n CPU spinners; returns the list of Popen handles."""
    out = []
    for _ in range(n):
        out.append(subprocess.Popen(
            [sys.executable, "-c", "while True: pass"]))
    return out


def _release(burners):
    for p in burners:
        p.terminate()
    for p in burners:
        try:
            p.wait(timeout=10)
        except Exception:
            p.kill()


def classify(test_id, runs=3, burners=None):
    if burners is None:
        burners = max(1, (os.cpu_count() or 2) - 1)
    idle = []
    for _ in range(runs):
        idle.append(_run_once(test_id))
    procs = _spawn_burners(burners)
    loaded = []
    try:
        time.sleep(2)  # let the burners actually contend
        for _ in range(runs):
            loaded.append(_run_once(test_id))
    finally:
        _release(procs)

    if all(idle) and all(loaded):
        verdict = "clean"
    elif not any(idle) and not any(loaded):
        verdict = "broken"
    elif not any(idle) and all(loaded):
        verdict = "broken"          # load cannot fix a real defect
    elif all(idle) and not any(loaded):
        verdict = "load-sensitive"
    else:
        verdict = "intermittent"
    return {
        "test": test_id,
        "idle": idle,
        "loaded": loaded,
        "burners": burners,
        "runs": runs,
        "verdict": verdict,
    }


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("test_id")
    ap.add_argument("--runs", type=int, default=3)
    ap.add_argument("--burners", type=int, default=None)
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args()
    result = classify(args.test_id, runs=args.runs, burners=args.burners)
    if args.json:
        print(json.dumps(result))
    else:
        print("%-16s idle=%s loaded=%s burners=%d -> %s"
              % (result["verdict"], result["idle"], result["loaded"],
                 result["burners"], result["test"]))
    return 0 if result["verdict"] == "clean" else 1


if __name__ == "__main__":
    sys.exit(main())