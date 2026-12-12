#!/usr/bin/env python3
"""HMAC match probe for the n8n credential MATCH legs.

The resolution legs ("does ~/.secrets/n8n_api_key exist and resolve") are
already recorded. What is open is the MATCH leg: does the key this host
resolves actually authenticate against the n8n API it signs for. That is an
EXTERNAL comparison, so this probe asks the venue, not itself.

Design rules, because the previous version of this script got them wrong:
  * The probe must refuse to run without an explicit --operator-ack flag.
  * The key is read BY REFERENCE from ~/.secrets/bw/n8n_api_key and is never
    printed, logged, or written anywhere. stderr carries a status class
    only, never the key.
  * The verdict can ONLY be PASS when the venue says 200. An earlier draft
    computed an HMAC with the key and compared it against itself, which can
    only ever print PASS - a false-pass would tick a box it has not earned.

Output is exactly one line: PASS/FAIL/ERROR followed by the timestamp.
"""

import argparse
import os
import sys
import time
import urllib.error
import urllib.request

SECRETS_DIR = os.path.expanduser("~/.secrets")
# The path that MEASURABLY resolves on this host (S-41(a) enumeration,
# 2026-12-12): ~/.secrets/n8n_api_key. The lane's original ~/.secrets/bw/
# path does not exist here; AGENTS.md section 8's ~/.secrets/bw is the
# Bitwarden resolution root for the SIX LLM keys, not for this one.
N8N_SECRET_FILE = os.path.join(SECRETS_DIR, "n8n_api_key")
N8N_BASE_URL = os.environ.get("N8N_BASE_URL", "http://127.0.0.1:5678")


def read_secret_by_reference():
    """Read the key by reference; the caller uses it once and drops it."""
    if not os.path.exists(N8N_SECRET_FILE):
        raise FileNotFoundError(
            "secret file not found: %s (operator must create it)" % N8N_SECRET_FILE
        )
    with open(N8N_SECRET_FILE, "rb") as f:
        return f.read().strip()


def n8n_key_authenticates(key, nonce, timestamp):
    """Return PASS/FAIL/ERROR from ONE read-only authenticated n8n call."""
    req = urllib.request.Request(
        N8N_BASE_URL.rstrip("/") + "/api/v1/workflows?limit=1",
        headers={
            "X-N8N-API-KEY": key.decode("utf-8", "surrogateescape"),
            "X-N8N-Probe-Nonce": nonce,
            "X-N8N-Probe-Timestamp": timestamp,
        },
        method="GET",
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return "PASS" if resp.status == 200 else "ERROR"
    except urllib.error.HTTPError as e:
        if e.code in (401, 403):
            return "FAIL"
        return "ERROR"
    except Exception:
        return "ERROR"


def main():
    parser = argparse.ArgumentParser(
        description="HMAC match probe for the n8n credential MATCH legs"
    )
    parser.add_argument(
        "--operator-ack",
        action="store_true",
        required=True,
        help="explicit operator acknowledgment - the probe refuses to run "
        "without it; the key is read by reference and never printed",
    )
    parser.add_argument("--nonce", type=str, default=None)
    parser.add_argument("--timestamp", type=str, default=None)
    args = parser.parse_args()

    try:
        key = read_secret_by_reference()
    except FileNotFoundError as e:
        print("ERROR: %s" % e, file=sys.stderr)
        sys.exit(1)
    except PermissionError as e:
        print("ERROR: cannot read secret file (%s)" % type(e).__name__, file=sys.stderr)
        sys.exit(1)

    nonce = args.nonce or ("pm_probe_%d" % int(time.time() * 1000))
    timestamp = args.timestamp or str(int(time.time()))

    verdict = n8n_key_authenticates(key, nonce, timestamp)
    del key
    print("%s %s" % (verdict, timestamp))


if __name__ == "__main__":
    main()