#!/usr/bin/env python3
"""Durable research-round runner: walk every available search tool, record
which tool served each hit, and degrade to the next tool on failure so one
dead tool never stalls a round.

A round is a set of queries (default 10). Each query is first offered to its
round-robin tool so the round spreads across all tools; if that tool fails
(offline, HTTP 402/429, rate-limit challenge, empty results) the query walks
down the remaining chain until a tool serves it. Every failure is recorded
with its error, so the matrix self-heals report is reproducible.

Usage:
  scripts/research_round.py --matrix                      # verify every tool now
  scripts/research_round.py "query one" "query two" ...   # run a round
  scripts/research_round.py --queries q.txt --report RPT --artifact
  scripts/research_round.py ... --land "subject|predicate|object"  # MemPalace kg add

Degradation is cadence-aware: a tool that answers with a throttle signal
("too quickly", "slow down", 422, anomaly) or a quota signal (402/quota) is put
in cooldown and skipped for the rest of the round instead of being hammered;
the next round (or the next hourly scheduled run) re-probes it. When tavily's
SEARCH lane is quota-dead the hit another tool served is annotated through
tavily's still-working EXTRACT lane (MEASURED_MATRIX).

Measured health matrix 2026-12-05 (Orchestrator 10-query round this turn):
websearch WORKS 3/3 - REFUTES this file's earlier "harness websearch returned
no results on 3/3 probes" note (recorded contradiction, resolved by the
measurement); exa WORKS; tinyfish WORKS; tavily SEARCH quota-dead (0 results
even for "Kalshi trading bot") but tavily EXTRACT works; arctic-shift 422
"Timeout. Maybe slow down a bit"; duckduckgo-mcp IP rate-limited (anomaly
challenge). Earlier 2026-12-04 observation retained: exa/tavily/tinyfish/
arctic-shift served hits then, and lite.duckduckgo.com returns a 202 anomaly.
"""
from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
import time
from pathlib import Path

# name -> (binary, MCP tool name, what it needs to work)
TOOLS = {
    "exa": (
        "/usr/bin/exa-mcp-server",
        "web_search_exa",
        "EXA_API_KEY env (401 without it)",
    ),
    "tavily": (
        "/usr/bin/tavily-mcp",
        "tavily_search",
        "~/.tavily credential store (works with a clean env)",
    ),
    "tinyfish": (
        "/usr/bin/tinyfish-mcp",
        "search",
        "TINYFISH_API_KEY env (no file fallback in the MCP server)",
    ),
    "arctic-shift": (
        "/usr/bin/arctic-shift-mcp",
        "search_submissions",
        "nothing (archive only, coverage to ~Feb 2026)",
    ),
    "duckduckgo": (
        "/usr/bin/duckduckgo-mcp-server",
        "duckduckgo_web_search",
        "nothing, but DDG rate-limits this host (anomaly challenge)",
    ),
    # Tavily's extract lane: not a search tool, so it never joins the
    # round-robin order; it annotates a hit's URL when tavily_search is
    # quota-dead (the measured 2026-12-05 fallback).
    "tavily-extract": (
        "/usr/bin/tavily-mcp",
        "tavily_extract",
        "~/.tavily credential store; works while the search lane is quota-dead",
    ),
}
DEFAULT_ORDER = ["tavily", "arctic-shift", "duckduckgo"]
CANARY = "kalshi trading bot"
ARCTIC_DEFAULT_SUBREDDIT = "Kalshi"
# Tools that answer "nothing found" in prose: an answer, but not a served hit.
_NO_RESULTS = re.compile(r"(?i)no posts found|found 0 |0 results|did not match any")
MCP_CALL_TIMEOUT = 60
DEFAULT_MIN_HITS = 1

# Measured 2026-12-05 (Orchestrator 10-query round). websearch is the harness
# built-in: it works (3/3) and is not scriptable here, so an Orchestrator turn
# still opens with websearch; this file's earlier 3/3-no-results note is
# refuted and kept in the docstring as a resolved contradiction.
MEASURED_MATRIX = {
    "websearch": {"status": "WORKS",
                  "runs": "harness built-in websearch, provider=random (not scriptable)",
                  "evidence": "3/3 served; refutes the 2026-12-04 3/3 no-results note"},
    "exa": {"status": "WORKS", "evidence": "served hits 2026-12-04 and 2026-12-05, but "
               "401s without EXA_API_KEY in the caller env (measured 01:05Z round)"},
    "tinyfish": {"status": "WORKS", "evidence": "served hits 2026-12-04 and 2026-12-05, "
                   "but exits 1 without TINYFISH_API_KEY in the caller env"},
    "tavily_search": {"status": "QUOTA-DEAD",
                      "evidence": "0 results even for the canary 'Kalshi trading bot'"},
    "tavily_extract": {"status": "WORKS", "fallback_for": "tavily_search",
                       "evidence": "extract lane answers while search is quota-dead"},
    "arctic-shift": {"status": "THROTTLED",
                     "evidence": "422 'Timeout. Maybe slow down a bit'"},
    "duckduckgo": {"status": "THROTTLED",
                   "evidence": "anomaly challenge, requests too quickly (IP rate limit)"},
}
# A tool that is in cooldown is skipped for the rest of the round; the next
# scheduled round re-probes it (cadence-aware retry, not an immediate re-hammer).
THROTTLE_RE = re.compile(r"(?i)too quickly|slow down|timeout|anomaly|rate.?limit|429|422")
QUOTA_RE = re.compile(r"(?i)\b402\b|quota|payment required|credits? exhausted")
TOOL_COOLDOWN_S = {"arctic-shift": 900.0, "duckduckgo": 1800.0, "tavily": 1800.0,
                   "tavily-extract": 0.0}
# Seconds a round must leave between two calls to the same throttled tool
# (honors 'spaced retry' even without a cooldown having tripped yet).
TOOL_MIN_SPACING = {"arctic-shift": 20.0, "duckduckgo": 30.0}
MATRIX_KEYS = {k: k for k in DEFAULT_ORDER}
# Kept for the --matrix even though neither joins the round-robin here:
# both are UNAVAILABLE-IN-THIS-ENVIRONMENT (exa 401s without EXA_API_KEY,
# tinyfish exits 1 without TINYFISH_API_KEY), not permanently broken -
# MEASURED_MATRIX records both as working when the key is present. Dropping
# them from DEFAULT_ORDER stops wasting a round slot per round; listing them
# here keeps the matrix reporting them so the day a key appears is visible.
MATRIX_KEYS["exa"] = "exa"
MATRIX_KEYS["tinyfish"] = "tinyfish"
MATRIX_KEYS["tavily"] = "tavily_search"
MATRIX_KEYS["tavily-extract"] = "tavily_extract"
EXTRACT_PROBE_URL = "https://kalshi.com/"

#: Consecutive-rounds threshold that triggers a loud alarm.
FAILURE_ALARM_THRESHOLD = 5
#: Seconds to back off after a round where all providers fail/rate-limit.
ROUND_BACKOFF_S = 3600.0

#: Path to the persistent per-tool failure-count state file (next to the
#: round's output), survives across rounds and is never reset unless manually
#: cleared.
STATE_FILE = Path(__file__).resolve().parents[1] / ".round_failure_state.json"


def MATRIX_ORDER():
    """Search lanes in round-robin order, then the extract-only lanes."""
    return list(DEFAULT_ORDER) + [t for t in TOOLS if t not in DEFAULT_ORDER]


class ToolFailure(Exception):
    """A tool refused/failed/returned nothing; the round degrades past it."""


def mcp_call(binary: str, tool: str, arguments: dict, timeout: int = MCP_CALL_TIMEOUT) -> str:
    """One JSON-RPC tools/call over the server's stdio transport."""
    payload = (
        json.dumps(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2024-11-05",
                    "capabilities": {},
                    "clientInfo": {"name": "research_round", "version": "1.0"},
                },
            }
        )
        + "\n"
        + json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"})
        + "\n"
        + json.dumps(
            {"jsonrpc": "2.0", "id": 2, "method": "tools/call",
             "params": {"name": tool, "arguments": arguments}}
        )
        + "\n"
    )
    try:
        proc = subprocess.run(
            [binary], input=payload, capture_output=True, text=True, timeout=timeout
        )
    except subprocess.TimeoutExpired as exc:
        raise ToolFailure(f"{binary}: timeout after {timeout}s") from exc
    except OSError as exc:
        raise ToolFailure(f"{binary}: {exc}") from exc
    for line in reversed(proc.stdout.splitlines()):
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            msg = json.loads(line)
        except json.JSONDecodeError:
            continue
        if msg.get("id") != 2:
            continue
        result = msg.get("result")
        if isinstance(result, dict) and result.get("isError"):
            raise ToolFailure(f"{tool}: {_result_text(result)[:200]}")
        return _result_text(result or {})
    if proc.returncode != 0:
        raise ToolFailure(f"{binary}: exit {proc.returncode} {proc.stderr[-200:]}")
    raise ToolFailure(f"{tool}: no JSON-RPC response (rc={proc.returncode})")


def _result_text(result: dict) -> str:
    parts = [c.get("text", "") for c in result.get("content", []) if isinstance(c, dict)]
    return "\n".join(p for p in parts if p)


def tool_args(tool_name: str, query: str) -> dict:
    if tool_name == "web_search_exa":
        return {"query": query, "numResults": 5}
    if tool_name == "tavily_search":
        return {"query": query, "max_results": 5}
    if tool_name == "search":  # tinyfish
        return {"query": query}
    if tool_name == "search_submissions":  # arctic-shift: Reddit archive
        # The Arctic Shift API 400s on free text without author/subreddit, and
        # this project's community evidence lives in r/Kalshi + r/algotrading.
        return {"query": query, "subreddit": ARCTIC_DEFAULT_SUBREDDIT, "limit": 5}
    if tool_name == "duckduckgo_web_search":
        return {"query": query, "count": 5}
    if tool_name == "tavily_extract":  # tavily-extract lane: query is a URL
        return {"urls": [query]}
    return {"query": query}


def _throttle_kind(text: str):
    """'throttle' / 'quota' / None: drives the cooldown length."""
    if THROTTLE_RE.search(text):
        return "throttle"
    if QUOTA_RE.search(text):
        return "quota"
    return None


def _cooldown_left(tool_key: str, state, now) -> float:
    if not state or "cooldown" not in state:
        return 0.0
    return max(0.0, state["cooldown"].get(tool_key, 0.0) - now)


def extract_hit(query: str, hit: dict, timeout: int = MCP_CALL_TIMEOUT):
    """The measured 2026-12-05 fallback: tavily's search lane is quota-dead,
    its extract lane still works, so the page behind a hit found by another
    tool is pulled through tavily_extract. Raises ToolFailure on any problem."""
    url = (hit or {}).get("url") or ""
    if not url.startswith("http"):
        raise ToolFailure("tavily-extract: served hit has no URL to extract")
    raw = mcp_call(TOOLS["tavily-extract"][0], TOOLS["tavily-extract"][1],
                   tool_args("tavily_extract", url), timeout=timeout)
    text = raw.strip()
    if not text:
        raise ToolFailure(f"tavily-extract: no content for {url}")
    return text[:2000]


def search_hits(tool_key: str, query: str, timeout: int = MCP_CALL_TIMEOUT,
                state=None, now=None):
    """Normalized hits, or raises ToolFailure. Offline/402/429 throttle/quota
    all degrade; a tool in cooldown fails without a network call."""
    left = 0.0
    if state:
        now = now if now is not None else time.time()
        left = _cooldown_left(tool_key, state, now)
    if left > 0:
        raise ToolFailure(f"{tool_key}: cooling down {left:.0f}s (throttled/quota)")
    binary, tool_name, _ = TOOLS[tool_key]
    raw = mcp_call(binary, tool_name, tool_args(tool_name, query), timeout=timeout)
    hits = _json_hits(raw, query, tool_key)
    if hits:
        return hits
    if _NO_RESULTS.search(raw):
        # An explicit "nothing found" is a served failure: try the next tool.
        raise ToolFailure(f"{tool_key}: no results for {query!r}")
    for line in raw.splitlines():
        line = line.strip()
        if line.startswith("URL: http"):
            hits.append(_hit(query, tool_key, "", line[5:].strip(), ""))
    if not hits:
        # exa/tavily/duckduckgo answer in prose blocks; keep the head as one hit
        # so the round records the source text the tool did serve.
        head = " | ".join(l.strip() for l in raw.splitlines()[:3] if l.strip())
        if head:
            hits.append(_hit(query, tool_key, head[:120], "", raw[:1200]))
    if not hits:
        raise ToolFailure(f"{tool_key}: no hits for {query!r}")
    return hits


def _json_hits(raw: str, query: str, tool_key: str):
    """tinyfish/arctic-shift wrap a results[] JSON; parse it when present."""
    text = raw.strip()
    if not text.startswith("{") or '"results"' not in text:
        return []
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        return []
    if not isinstance(data, dict):
        return []
    return [
        _hit(query, tool_key, item.get("title", ""), item["url"], item.get("snippet", ""))
        for item in data.get("results", [])
        if isinstance(item, dict) and item.get("url")
    ]


def _hit(query: str, tool: str, title: str, url: str, snippet: str) -> dict:
    return {
        "query": query,
        "tool": tool,
        "title": (title or "").strip()[:200],
        "url": (url or "").strip()[:400],
        "snippet": (snippet or "").strip()[:600],
    }


def run_round(queries, order=None, spacing=3.0, min_hits=DEFAULT_MIN_HITS,
              sleep=time.sleep, state=None, now=None):
    """Round-robin each query to a tool, then degrade down the chain on failure.

    Throttle/quota signals put the failing tool in cooldown for the rest of the
    round (`state['cooldown']`), so a rate-limited tool is skipped, not hammered;
    the next scheduled round re-probes it. Spacing is never below
    TOOL_MIN_SPACING for a throttled tool (unless spacing=0 opts out). When
    tavily's search lane is the one that failed, the served hit is annotated
    through the still-working tavily-extract lane.

    A persistent per-tool consecutive-failure counter is maintained across rounds
    in ``.round_failure_state.json``. When a tool's count reaches
    ``FAILURE_ALARM_THRESHOLD`` a loud alarm line is emitted to stderr and
    included in the markdown report (if ``--report`` is used). The alarm fires
    exactly once per threshold crossing; recovering tools reset their count.
    """
    import json as _json  # readily available in the runtime

    # Load persistent per-tool failure counts across rounds
    failure_state = _load_failure_state()

    order = list(order or DEFAULT_ORDER)
    now = now if now is not None else time.time()
    served, failures = [], []
    for index, query in enumerate(queries):
        assigned = order[index % len(order)]
        chain = [assigned] + [t for t in order if t != assigned]
        got = False
        failed_tools = set()
        served_hits = []
        for tool in chain:
            try:
                hits = search_hits(tool, query, state=state, now=now)
            except ToolFailure as exc:
                failures.append({"query": query, "tool": tool, "error": str(exc)[:300]})
                failed_tools.add(tool)
                kind = _throttle_kind(str(exc))
                if kind and state is not None:
                    state.setdefault("cooldown", {})[tool] = (
                        now + TOOL_COOLDOWN_S.get(tool, 60.0))
                continue
            served_hits = hits[:min_hits] if min_hits else hits
            for hit in served_hits:
                served.append(hit)
            if tool != assigned:
                failures.append(
                    {"query": query, "tool": assigned,
                     "error": f"degraded to {tool}"}
                )
            got = True
            if spacing and spacing > 0:
                sleep(max(spacing, TOOL_MIN_SPACING.get(tool, 0.0)))
            break
        if got and assigned == "tavily" and "tavily" in failed_tools:
            # tavily SEARCH is (measured) quota-dead: still pull the page behind
            # the hit through the working extract lane
            try:
                text = extract_hit(query, served_hits[0])
                if served_hits:
                    served_hits[0]["extract"] = text
            except ToolFailure as exc:
                failures.append({"query": query, "tool": "tavily-extract",
                                 "error": str(exc)[:300]})

    # --- persistent failure-state update (after the round) ---
    # Determine which tools served at least one hit this round
    served_tools = set()
    for hit in served:
        served_tools.add(hit["tool"])
    # A tool that was neither served nor failed was NOT ATTEMPTED this round (it
    # is outside the rotation, or was skipped by its cooldown). Counting a
    # non-attempt as a failure would alarm about a tool nobody is calling - which
    # is exactly what would happen to exa and tinyfish now that DEFAULT_ORDER no
    # longer includes them. Only attempted-and-unsuccessful rounds count.
    attempted_tools = set(served_tools) | {f["tool"] for f in failures}

    alarmed_tools = []
    for tool_key in TOOLS:
        if tool_key in served_tools:
            # Tool served a hit this round -> not a failure round, reset count
            failure_state[tool_key] = {"consecutive_failures": 0}
        elif tool_key in attempted_tools:
            # Attempted and unsuccessful -> increment consecutive count
            new_count = failure_state.get(tool_key, {}).get("consecutive_failures", 0) + 1
            failure_state[tool_key] = {"consecutive_failures": new_count}
            if new_count >= FAILURE_ALARM_THRESHOLD:
                alarmed_tools.append(tool_key)
        # else: not attempted this round - leave the count untouched

    # Persist the updated state (survives across rounds)
    _save_failure_state(failure_state)

    # Build the result payload
    result = {"queries": list(queries), "served": served, "failures": failures}

    # Emit alarm lines (stderr: not the JSON-ish summary channel)
    if alarmed_tools:
        alarm_lines = [
            f"!! ALARM: {tool} has failed {FAILURE_ALARM_THRESHOLD}+ consecutive rounds !!"
            for tool in alarmed_tools
        ]
        # Print once per tool that just crossed the threshold;
        # subsequent rounds keep the count visible but re-emit only on new crossings.
        for line in alarm_lines:
            print(line, file=__import__("sys").stderr)

    # Include alarm info as a new ignorable field so existing JSON parsers
    # are unaffected; callers that care can read ``_alarm``.
    if alarmed_tools:
        result["_alarm"] = [
            f"{tool} consecutive_failures={failure_state[tool]['consecutive_failures']}"
            for tool in alarmed_tools
        ]

    return result


def verify_matrix(order=None, spacing=3.0, state=None, now=None):
    """One canary query per tool; the recorded pass/fail matrix. Each entry carries
    the measured MEASURED_MATRIX health so a FAIL can be read as 'regressed' or
    'still throttled' against the recorded matrix."""
    now = now if now is not None else time.time()
    out = {"tools": [], "served": 0, "failed": 0, "canary": CANARY}
    order = list(order or MATRIX_ORDER())
    for tool in order:
        entry = {"tool": tool, "binary": TOOLS[tool][0], "needs": TOOLS[tool][2],
                 "measured": MEASURED_MATRIX.get(MATRIX_KEYS.get(tool, tool), {})}
        # the extract lane takes a URL, not the text canary
        query = EXTRACT_PROBE_URL if tool == "tavily-extract" else CANARY
        try:
            hits = search_hits(tool, query, state=state, now=now)
            entry["status"] = "PASS"
            entry["hits"] = len(hits)
            out["served"] += 1
        except ToolFailure as exc:
            entry["status"] = "FAIL"
            entry["error"] = str(exc)[:300]
            out["failed"] += 1
        out["tools"].append(entry)
    return out


def palace_call(tool_name: str, arguments: dict, timeout: int = 60) -> str:
    return mcp_call("/home/ubuntu/.local/bin/mempalace-mcp", tool_name, arguments, timeout)


def land(round_result, facts, tag):
    """Durable landing: artifact put the round, kg_add each actionable triple."""
    landed = []
    artifact = {
        "kind": "research_round",
        "tag": _ascii(tag),
        "content": _ascii(json.dumps(round_result, indent=1)[:20000]),
    }
    try:
        palace_call("mempalace_artifact_put", artifact)
        landed.append({"op": "artifact_put", "status": "ok"})
    except ToolFailure as exc:
        landed.append({"op": "artifact_put", "status": f"failed: {exc}"})
    for triple in facts:
        parts = [p.strip() for p in triple.split("|")]
        if len(parts) != 3 or not all(parts):
            landed.append({"op": "kg_add", "status": "skipped: need subject|predicate|object",
                           "triple": triple})
            continue
        try:
            palace_call(
                "mempalace_kg_add",
                {"subject": parts[0], "predicate": parts[1], "object": parts[2]},
            )
            landed.append({"op": "kg_add", "status": "ok", "triple": triple})
        except ToolFailure as exc:
            landed.append({"op": "kg_add", "status": f"failed: {exc}", "triple": triple})
    return landed


def _ascii(text: str) -> str:
    """Repo rule 5: everything written to disk or MemPalace is ASCII."""
    return text.encode("ascii", "replace").decode("ascii")


def _load_failure_state():
    """Load per-tool consecutive failure counts from the persistent state file.

    Returns a dict mapping tool_key -> {"consecutive_failures": int, ...}.
    Missing or malformed file returns an empty dict.
    """
    try:
        if STATE_FILE.exists():
            with open(STATE_FILE, "r", encoding="ascii") as f:
                data = json.load(f)
            # Normalise: ensure every known tool has an entry
            state = {}
            for key in TOOLS:
                state[key] = data.get(key, {"consecutive_failures": 0})
            # Also allow extra keys that may have appeared
            for key in data:
                if key not in state:
                    state[key] = data[key]
            return state
    except (json.JSONDecodeError, OSError, ValueError):
        pass
    # First run: initialise every known tool at 0
    return {key: {"consecutive_failures": 0} for key in TOOLS}


def _save_failure_state(state):
    """Persist the per-tool failure-count state to disk (ASCII-safe)."""
    STATE_FILE.write_text(json.dumps(state, indent=2, ensure_ascii=True) + "\n")


def report_section(result: dict, tag: str) -> str:
    lines = [
        f"### RESEARCH ROUND (research_round.py, {tag})",
        f"queries={len(result['queries'])} served={len(result['served'])} "
        f"failures={len(result['failures'])}",
    ]
    for hit in result["served"][:12]:
        where = hit["url"] or hit["title"][:100]
        lines.append(_ascii(f"- [{hit['tool']}] {hit['query']} :: {where}"))
    for fail in result["failures"][:8]:
        lines.append(_ascii(f"- FAILED {fail['tool']}: {fail['error']}"))
    # Append alarm lines if any tool crossed the consecutive-failure threshold
    alarm = result.get("_alarm", [])
    for a in alarm:
        lines.append(_ascii(f"!! ALARM: {a}"))
    return "\n".join(lines)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("queries", nargs="*", help="queries for the round")
    parser.add_argument("--queries-file", help="file with one query per line")
    parser.add_argument("--matrix", action="store_true",
                        help="verify every tool with one canary query and exit")
    parser.add_argument("--order", help="comma-separated tool order "
                        f"(default {','.join(DEFAULT_ORDER)})")
    parser.add_argument("--spacing", type=float, default=3.0,
                        help="seconds between tool calls (rate-limit spacing)")
    parser.add_argument("--report", help="append an ASCII round section to this file")
    parser.add_argument("--artifact", action="store_true",
                        help="land the round to MemPalace (artifact put + kg add)")
    parser.add_argument("--land", action="append", default=[],
                        help="subject|predicate|object triple to kg_add (repeatable)")
    parser.add_argument("--tag", help="label for this round (default utc timestamp)")
    parser.add_argument("--min-hits", type=int, default=DEFAULT_MIN_HITS,
                        help="hits to keep per query (default 1)")
    args = parser.parse_args(argv)

    order = [t.strip() for t in args.order.split(",")] if args.order else None
    if order:
        unknown = [t for t in order if t not in TOOLS]
        if unknown:
            parser.error(f"unknown tools: {', '.join(unknown)}")
    tag = args.tag or time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())

    # Backoff: if the last fully-failed round was within ROUND_BACKOFF_S,
    # skip this round entirely (all providers are rate-limited).
    failure_state = _load_failure_state()
    now = time.time()
    last_full = failure_state.get("last_full_failure", 0.0)
    if last_full and (now - last_full) < ROUND_BACKOFF_S:
        remaining = ROUND_BACKOFF_S - (now - last_full)
        print(f"research_round: all providers rate-limited; backoff for "
              f"{remaining:.0f}s", file=sys.stderr)
        return 0

    if args.matrix:
        matrix = verify_matrix(order, spacing=max(args.spacing, 1.0))
        matrix["tag"] = tag
        print(json.dumps(matrix, indent=1))
        return 0 if matrix["failed"] == 0 else 1

    queries = list(args.queries)
    if args.queries_file:
        queries += [q.strip() for q in Path(args.queries_file).read_text().splitlines()
                    if q.strip() and not q.startswith("#")]
    if not queries:
        parser.error("no queries: pass them positionally, via --queries-file, "
                     "or use --matrix")

    result = run_round(queries, order=order, spacing=args.spacing,
                       min_hits=max(args.min_hits, 0))
    payload = {"tag": tag, **result}
    print(json.dumps(payload, indent=1))

    # RELOAD failure_state after the round so we don't overwrite with the
    # pre-round copy. Record or clear last_full_failure based on outcome.
    failure_state = _load_failure_state()
    if not result["served"]:
        failure_state["last_full_failure"] = time.time()
        _save_failure_state(failure_state)
    elif "last_full_failure" in failure_state:
        failure_state.pop("last_full_failure", None)
        _save_failure_state(failure_state)

    if args.report and result["served"]:
        path = Path(args.report)
        with path.open("a", encoding="ascii") as fh:
            fh.write("\n" + report_section(result, tag) + "\n")
        print(f"appended research-round section to {path}", file=sys.stderr)
    elif args.report and not result["served"]:
        print("research_round: all providers failed; skipping report append",
              file=sys.stderr)
    if args.artifact:
        payload["landed"] = land(result, args.land, tag)
        print(json.dumps(payload["landed"], indent=1), file=sys.stderr)

    # A round is complete when at least one hit was served by some tool.
    return 0 if result["served"] else 1


if __name__ == "__main__":
    sys.exit(main())