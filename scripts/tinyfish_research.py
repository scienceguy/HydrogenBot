#!/usr/bin/env python3
"""Hourly HydrogenBot research report via the TinyFish Search API.

No model in the loop: run it from the hourly automation shell action (or by hand)
and it prints the standard report line, appends it to .opencode/research_log.md,
and advances .opencode/research_state.json.
"""
import json
import os
import sys
import time
import urllib.parse
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
STATE = ROOT / ".opencode" / "research_state.json"
LOG = ROOT / ".opencode" / "research_log.md"
KEY_FILE = Path.home() / ".secrets" / "tinyfish_api_key"

API = "https://api.search.tinyfish.ai"
PURPOSE = (
    "HydrogenBot prediction-market trading system: execution fidelity, risk controls, "
    "data integrity, and engineering research"
)
QUERIES_PER_SLOT = 10
GAP_SECONDS = 2.0
RETRY_GAP_SECONDS = 5.0
MAX_NEW_SOURCES = 3
MAX_SEEN_URLS = 600


def api_key():
    key = os.environ.get("TINYFISH_API_KEY", "").strip()
    if not key and KEY_FILE.exists():
        key = KEY_FILE.read_text().strip()
    return key


def search(query, key, timeout=45):
    params = urllib.parse.urlencode(
        {"query": query, "purpose": PURPOSE, "location": "US", "language": "en"}
    )
    req = urllib.request.Request(
        f"{API}?{params}", headers={"X-API-Key": key, "Accept": "application/json"}
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.load(resp)


def build_queries(state, slot):
    pool = state["pool"]
    offset = slot % len(pool)
    # Do not repeat the previous slot's exact query block.
    if state.get("slot") == slot - 1 and state.get("offset") == offset:
        offset = (offset + 1) % len(pool)
    return offset, [pool[(offset + i) % len(pool)] for i in range(QUERIES_PER_SLOT)]


def collect(queries, key, fetch, sleep):
    """Run queries sequentially; returns (attempted, succeeded, failed, candidates, repeated, log)."""
    seen_new = set()
    candidates = []
    succeeded = failed = repeated = 0
    lines = []
    for query in queries:
        results = None
        for attempt in range(2):
            try:
                results = fetch(query, key).get("results") or []
                break
            except Exception as exc:  # noqa: BLE001 - retry once, then record the failure
                if attempt == 0:
                    sleep(RETRY_GAP_SECONDS)
                else:
                    lines.append(f"- FAILED {query!r}: {exc}")
        if results is None:
            failed += 1
            continue
        succeeded += 1
        fresh = 0
        for item in results:
            url = (item.get("url") or "").strip()
            if not url or url in seen_new:
                continue
            seen_new.add(url)
            fresh += 1
            candidates.append(
                {
                    "query": query,
                    "title": (item.get("title") or "").strip(),
                    "url": url,
                    "snippet": (item.get("snippet") or "").strip(),
                }
            )
        if not fresh:
            repeated += 1
        sleep(GAP_SECONDS)
    return len(queries), succeeded, failed, candidates, repeated, lines


def run(now_ms, key, fetch=search, sleep=time.sleep, state_path=STATE, log_path=LOG):
    state = json.loads(Path(state_path).read_text())
    slot = now_ms // 3_600_000
    offset, queries = build_queries(state, slot)
    delivered_before = set(state.get("seenUrls", []))
    attempted, succeeded, failed, candidates, repeated, lines = collect(
        queries, key, fetch, sleep
    )
    candidates = [c for c in candidates if c["url"] not in delivered_before]
    delivered = candidates[:MAX_NEW_SOURCES]

    report = (
        f"HydrogenBot hourly task-focused research: slot={slot} offset={offset} "
        f"attempted={attempted} succeeded={succeeded} failed={failed} "
        f"newSources={len(delivered)} repeatedQueries={repeated}. Only previously "
        "undelivered URLs are listed; do not reroute old sources. Review and route "
        f"actionable NEW findings: {json.dumps(delivered, separators=(',', ':'))}"
    )
    if lines:
        report += "\n" + "\n".join(lines)

    if succeeded:
        seen = (state.get("seenUrls", []) + [c["url"] for c in delivered])[-MAX_SEEN_URLS:]
        state.update({"slot": slot, "offset": offset, "seenUrls": seen})
        Path(state_path).write_text(json.dumps(state, indent=2) + "\n")

    if log_path:
        stamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now_ms / 1000))
        with open(log_path, "a", encoding="ascii") as fh:
            fh.write(f"\n## {stamp}\n\n{report}\n")
            for c in delivered:
                fh.write(f"\n- {c['title']} <{c['url']}>\n  {c['snippet'][:400]}\n")

    return report


def main():
    key = api_key()
    if not key:
        print(
            "ERROR: no TinyFish API key. Set TINYFISH_API_KEY or write "
            f"{KEY_FILE} (chmod 600). Create one at https://agent.tinyfish.ai/api-keys",
            file=sys.stderr,
        )
        return 1
    print(run(int(time.time() * 1000), key))
    return 0


if __name__ == "__main__":
    sys.exit(main())
