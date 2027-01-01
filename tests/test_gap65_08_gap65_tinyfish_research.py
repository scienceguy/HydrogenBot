#!/usr/bin/env python3
"""Unit tests for scripts/tinyfish_research.py (GAP65-08).

Focus: the public symbols the end-to-end test_tinyfish_research.py never calls
directly - build_queries, collect, api_key and search - plus run()'s boundaries
(delivery cap, seen-URL trim/dedupe, no-state-write on total failure, log
snippet truncation, corrupt/missing state) and main()'s exit paths.

Everything is pure/mocked: fetch is a stub, urlopen is a stub, sleep is a spy,
and no network, key, service or production source edit is involved.

Pinned behaviors (current production semantics, including two unguarded paths
reported in comments rather than fixed):
  * build_queries: offset = slot % len(pool); the block does not repeat the
    previous slot when (slot-1, offset) matches; pool shorter than
    QUERIES_PER_SLOT wraps and repeats queries; an empty pool raises
    ZeroDivisionError (no guard).
  * collect: one retry after RETRY_GAP_SECONDS, then a FAILED log line; a
    falsy/missing "results" counts as repeated (not failed); blank/duplicate
    URLs are skipped within and across queries; candidates carry exactly
    query/title/url/snippet with stripped values; sleep is called once per
    successful query (GAP_SECONDS) and once per first-attempt failure
    (RETRY_GAP_SECONDS), never after a query that exhausted its retries.
  * api_key: env value is stripped and wins; a blank/whitespace-only env falls
    through to KEY_FILE (strip happens before the emptiness check); neither
    configured returns "".
  * search: GET f"{API}?<urlencode>" with X-API-Key/Accept headers and the
    timeout passed through; returns the parsed JSON body.
  * run: delivery is capped at MAX_NEW_SOURCES (3); URLs already in
    state.seenUrls are filtered before delivery and the kept list is trimmed
    to the LAST MAX_SEEN_URLS (600); state is written only when at least one
    query succeeded; the log is appended whenever log_path is set (even with
    zero successes) and truncates each snippet to 400 chars.
  * run/missing or corrupt state raise json.JSONDecodeError /
    FileNotFoundError (current behavior; no guard - reported, not fixed).
  * main: returns 1 and explains on stderr without a key; prints run()'s
    report and returns 0 with one.
"""
from __future__ import annotations

import importlib.util
import io
import json
import sys
import time
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import pytest

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "tinyfish_research.py"


@pytest.fixture(scope="module")
def mod():
    spec = importlib.util.spec_from_file_location("tinyfish_research_gap65", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _state(path: Path, pool, slot, offset, seen) -> Path:
    path.write_text(
        json.dumps({"slot": slot, "offset": offset, "seenUrls": seen, "pool": pool})
    )
    return path


def _ok(query, urls):
    """A fetch stub returning one result per url (deduped later by collect)."""
    return lambda q, key: {
        "results": [
            {"url": u, "title": f"T-{u}", "snippet": f"S-{u}"} for u in urls
        ]
    }


# ---------------------------------------------------------------- build_queries


def test_build_queries_offset_and_ten_queries_from_pool(mod):
    pool = [f"q{i}" for i in range(30)]
    state = {"slot": 480000, "offset": 0, "pool": pool}
    offset, queries = mod.build_queries(state, 480000)
    assert offset == 0
    assert queries == pool[:10]


def test_build_queries_advances_offset_when_previous_slot_matched(mod):
    pool = [f"q{i}" for i in range(10)]
    state = {"slot": 6, "offset": 7, "pool": pool}
    offset, queries = mod.build_queries(state, 7)
    assert offset == 8
    assert queries == pool[8:10] + pool[0:8]


def test_build_queries_does_not_advance_when_offset_differs(mod):
    pool = [f"q{i}" for i in range(10)]
    state = {"slot": 6, "offset": 0, "pool": pool}
    offset, queries = mod.build_queries(state, 7)
    assert offset == 7
    assert queries == [pool[(7 + i) % len(pool)] for i in range(10)]


def test_build_queries_pool_shorter_than_ten_wraps_and_repeats(mod):
    pool = ["a", "b", "c"]
    state = {"slot": 5, "offset": 0, "pool": pool}
    offset, queries = mod.build_queries(state, 5)
    assert offset == 2
    assert len(queries) == 10
    assert queries == ["c", "a", "b", "c", "a", "b", "c", "a", "b", "c"]


def test_build_queries_empty_pool_raises_zero_division_error(mod):
    # Current behavior: no empty-pool guard, so a malformed state crashes here.
    # Pinned as-is; a guard would change this test and is a separate decision.
    with pytest.raises(ZeroDivisionError):
        mod.build_queries({"slot": 1, "offset": 0, "pool": []}, 1)


# ---------------------------------------------------------------------- collect


def test_collect_success_counts_candidates_and_sleeps_gap(mod):
    sleeps = []
    attempted, succeeded, failed, candidates, repeated, lines = mod.collect(
        ["q0", "q1"], "k",
        fetch=lambda q, k: _ok(q, [f"u1-{q}", f"u2-{q}"])(q, k),
        sleep=sleeps.append,
    )
    assert (attempted, succeeded, failed) == (2, 2, 0)
    assert repeated == 0 and lines == []
    assert len(candidates) == 4
    assert sleeps == [mod.GAP_SECONDS, mod.GAP_SECONDS]
    assert candidates[0]["query"] == "q0"
    assert set(candidates[0]) == {"query", "title", "url", "snippet"}
    assert candidates[0]["title"] == "T-u1-q0"


def test_collect_retries_once_with_retry_gap_then_succeeds(mod):
    sleeps = []
    calls = {"n": 0}

    def fetch(query, key):
        calls["n"] += 1
        if query == "q0" and calls["n"] == 1:
            raise RuntimeError("boom")
        return {"results": [{"url": f"u-{query}", "title": "T", "snippet": "S"}]}

    attempted, succeeded, failed, candidates, repeated, lines = mod.collect(
        ["q0", "q1"], "k", fetch=fetch, sleep=sleeps.append
    )
    assert (attempted, succeeded, failed) == (2, 2, 0)
    assert calls["n"] == 3  # q0 twice, q1 once
    assert lines == []
    # retry gap for the failed first attempt, then the per-query gap
    assert sleeps == [mod.RETRY_GAP_SECONDS, mod.GAP_SECONDS, mod.GAP_SECONDS]


def test_collect_logs_failure_after_both_attempts_and_does_not_sleep_twice(mod):
    sleeps = []

    def fetch(query, key):
        if query == "q0":
            raise RuntimeError("boom")
        return {"results": [{"url": "u1", "title": "T", "snippet": "S"}]}

    attempted, succeeded, failed, candidates, repeated, lines = mod.collect(
        ["q0", "q1"], "k", fetch=fetch, sleep=sleeps.append
    )
    assert (attempted, succeeded, failed) == (2, 1, 1)
    assert lines == ["- FAILED 'q0': boom"]
    # one retry gap for q0, no second gap (the query exhausted its retries),
    # then the success gap for q1
    assert sleeps == [mod.RETRY_GAP_SECONDS, mod.GAP_SECONDS]


def test_collect_treats_missing_or_null_results_as_empty_repeated(mod):
    def fetch(query, key):
        return {} if query == "q0" else {"results": None}

    attempted, succeeded, failed, candidates, repeated, lines = mod.collect(
        ["q0", "q1"], "k", fetch=fetch, sleep=lambda _s: None
    )
    assert (attempted, succeeded, failed) == (2, 2, 0)  # not failures
    assert candidates == [] and repeated == 2 and lines == []


def test_collect_skips_blank_urls_and_dedupes_within_and_across_queries(mod):
    def fetch(query, key):
        if query == "q0":
            return {
                "results": [
                    {"url": "  u1  ", "title": " T1 ", "snippet": " S1 "},
                    {"url": "u1", "title": "dup", "snippet": "dup"},
                    {"title": "no url"},
                    {"url": "   ", "title": "blank"},
                ]
            }
        return {
            "results": [
                {"url": "u1", "title": "again", "snippet": "again"},
                {"url": "u2", "title": "T2", "snippet": "S2"},
            ]
        }

    attempted, succeeded, failed, candidates, repeated, lines = mod.collect(
        ["q0", "q1"], "k", fetch=fetch, sleep=lambda _s: None
    )
    assert (attempted, succeeded, failed) == (2, 2, 0)
    # u1 deduped within q0 and again in q1; the no-url/blank rows are skipped
    assert [c["url"] for c in candidates] == ["u1", "u2"]
    assert candidates[0] == {
        "query": "q0",
        "title": "T1",
        "url": "u1",
        "snippet": "S1",
    }
    assert repeated == 0  # both queries yielded at least one fresh URL


def test_collect_empty_queries_returns_zeros_without_sleeping(mod):
    sleeps = []

    def forbidden(query, key):
        raise AssertionError("must not fetch")

    out = mod.collect([], "k", fetch=forbidden, sleep=sleeps.append)
    assert out == (0, 0, 0, [], 0, [])
    assert sleeps == []


# ----------------------------------------------------------------------- api_key


def test_api_key_prefers_stripped_env_over_key_file(mod, monkeypatch, tmp_path):
    monkeypatch.setenv("TINYFISH_API_KEY", "  env-key  ")
    monkeypatch.setattr(mod, "KEY_FILE", tmp_path / "key")
    (tmp_path / "key").write_text("file-key\n")
    assert mod.api_key() == "env-key"


def test_api_key_blank_env_falls_through_to_key_file(mod, monkeypatch, tmp_path):
    monkeypatch.setenv("TINYFISH_API_KEY", "   ")
    monkeypatch.setattr(mod, "KEY_FILE", tmp_path / "key")
    (tmp_path / "key").write_text("file-key\n")
    assert mod.api_key() == "file-key"


def test_api_key_reads_key_file_when_env_missing(mod, monkeypatch, tmp_path):
    monkeypatch.delenv("TINYFISH_API_KEY", raising=False)
    monkeypatch.setattr(mod, "KEY_FILE", tmp_path / "key")
    (tmp_path / "key").write_text("file-key\n")
    assert mod.api_key() == "file-key"


def test_api_key_empty_when_nothing_configured(mod, monkeypatch, tmp_path):
    monkeypatch.delenv("TINYFISH_API_KEY", raising=False)
    monkeypatch.setattr(mod, "KEY_FILE", tmp_path / "absent")
    assert mod.api_key() == ""


# ----------------------------------------------------------------------- search


def _fake_urlopen(calls, payload):
    def fake_urlopen(req, timeout=None):
        calls.append((req, timeout))
        return io.BytesIO(json.dumps(payload).encode())

    return fake_urlopen


def test_search_builds_url_headers_and_timeout(mod, monkeypatch):
    calls = []
    monkeypatch.setattr(
        mod.urllib.request, "urlopen", _fake_urlopen(calls, {"results": []})
    )
    payload = mod.search("BTC above 100k?", "k1")
    assert payload == {"results": []}
    (req, timeout), = calls
    assert timeout == 45  # default
    parts = urlparse(req.full_url)
    assert parts.scheme == "https" and parts.netloc == "api.search.tinyfish.ai"
    assert parts.path == ""
    params = parse_qs(parts.query)
    assert params["query"] == ["BTC above 100k?"]
    assert params["purpose"] == [mod.PURPOSE]
    assert params["location"] == ["US"]
    assert params["language"] == ["en"]
    headers = {k.lower(): v for k, v in req.headers.items()}
    assert headers["x-api-key"] == "k1"
    assert headers["accept"] == "application/json"


def test_search_passes_custom_timeout(mod, monkeypatch):
    calls = []
    monkeypatch.setattr(
        mod.urllib.request, "urlopen", _fake_urlopen(calls, {"results": []})
    )
    mod.search("q", "k", timeout=7)
    assert calls[0][1] == 7


# -------------------------------------------------------------------------- run


def test_run_caps_delivery_at_three_new_sources(mod, tmp_path):
    state_path = _state(
        tmp_path / "state.json", ["q0", "q1"], 100, 0, []
    )
    log_path = tmp_path / "log.md"

    def fetch(query, key):
        return {
            "results": [
                {"url": f"u{i}", "title": f"T{i}", "snippet": "S"}
                for i in range(5)
            ]
        }

    report = mod.run(
        100 * 3_600_000, "k", fetch=fetch, sleep=lambda _s: None,
        state_path=state_path, log_path=log_path,
    )
    assert "newSources=3" in report
    assert "attempted=10 succeeded=10 failed=0" in report
    log = log_path.read_text()
    assert log.count("\n- T") == 3
    saved = json.loads(state_path.read_text())
    assert saved["seenUrls"] == ["u0", "u1", "u2"]
    assert saved["slot"] == 100 and saved["offset"] == 0


def test_run_drops_seen_urls_and_trims_history_to_max(mod, tmp_path):
    seed = [f"old{i}" for i in range(700)]
    state_path = _state(tmp_path / "state.json", ["q0"], 200, 0, seed)
    log_path = tmp_path / "log.md"

    def fetch(query, key):
        return {
            "results": [
                {"url": "old1", "title": "old", "snippet": "old"},
                {"url": "new1", "title": "N1", "snippet": "s1"},
                {"url": "new2", "title": "N2", "snippet": "s2"},
            ]
        }

    report = mod.run(
        200 * 3_600_000, "k", fetch=fetch, sleep=lambda _s: None,
        state_path=state_path, log_path=log_path,
    )
    assert "newSources=2" in report  # old1 was already delivered
    saved = json.loads(state_path.read_text())
    assert len(saved["seenUrls"]) == mod.MAX_SEEN_URLS  # 700 + 2 trimmed to 600
    assert saved["seenUrls"][-2:] == ["new1", "new2"]
    assert "old1" not in saved["seenUrls"]
    assert "old0" not in saved["seenUrls"]  # oldest evicted
    log = log_path.read_text()
    assert "old1" not in log  # not re-listed


def test_run_does_not_write_state_on_total_failure_but_appends_log(mod, tmp_path):
    state_path = _state(tmp_path / "state.json", ["q0"], 5, 0, ["old"])
    before = state_path.read_text()
    log_path = tmp_path / "log.md"

    def fetch(query, key):
        raise RuntimeError("down")

    report = mod.run(
        5 * 3_600_000, "k", fetch=fetch, sleep=lambda _s: None,
        state_path=state_path, log_path=log_path,
    )
    assert "succeeded=0 failed=10" in report
    assert state_path.read_text() == before  # untouched, no partial write
    log = log_path.read_text()
    assert "- FAILED 'q0'" in log  # the FAILED lines ride in the report block
    assert "<old>" not in log  # nothing delivered, so no old bullet


def test_run_skips_log_when_log_path_is_none(mod, tmp_path):
    state_path = _state(tmp_path / "state.json", ["q0"], 9, 0, [])
    report = mod.run(
        9 * 3_600_000, "k", fetch=_ok("q0", ["u1"]), sleep=lambda _s: None,
        state_path=state_path, log_path=None,
    )
    assert "newSources=1" in report
    assert not (tmp_path / "log.md").exists()
    assert json.loads(state_path.read_text())["seenUrls"] == ["u1"]


def test_run_log_truncates_snippet_and_includes_stamp(mod, tmp_path):
    state_path = _state(tmp_path / "state.json", ["q0"], 300, 0, [])
    long_snippet = "x" * 400 + "UNIQUE-TAIL-" + "y" * 90
    log_path = tmp_path / "log.md"
    now_ms = 300 * 3_600_000

    def fetch(query, key):
        return {"results": [{"url": "u1", "title": "T", "snippet": long_snippet}]}

    mod.run(
        now_ms, "k", fetch=fetch, sleep=lambda _s: None,
        state_path=state_path, log_path=log_path,
    )
    stamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now_ms / 1000))
    log = log_path.read_text()
    assert f"\n## {stamp}\n\n" in log
    lines = log.splitlines()
    bullet = next(i for i, line in enumerate(lines) if line == "- T <u1>")
    # The bullet truncates the snippet to 400 chars; the report JSON above it
    # still carries the full snippet, so pin the bullet line, not the whole log.
    assert lines[bullet + 1] == "  " + long_snippet[:400]
    assert long_snippet[400:] not in lines[bullet + 1]


def test_run_corrupt_state_raises_json_decode_error(mod, tmp_path):
    # Current behavior: no guard on a malformed state file; the exception
    # propagates out of run() to the hourly caller. Pinned, not fixed.
    state_path = tmp_path / "state.json"
    state_path.write_text("{not json")
    with pytest.raises(json.JSONDecodeError):
        mod.run(
            1000, "k", fetch=_ok("q0", ["u1"]), sleep=lambda _s: None,
            state_path=state_path, log_path=None,
        )


def test_run_missing_state_raises_file_not_found_error(mod, tmp_path):
    # Same unguarded boundary: a missing state file is a hard error today.
    with pytest.raises(FileNotFoundError):
        mod.run(
            1000, "k", fetch=_ok("q0", ["u1"]), sleep=lambda _s: None,
            state_path=tmp_path / "absent.json", log_path=None,
        )


# ------------------------------------------------------------------------ main


def test_main_returns_1_and_explains_without_a_key(mod, monkeypatch, capsys):
    monkeypatch.setattr(mod, "api_key", lambda: "")
    called = []

    def boom(*args, **kwargs):
        called.append(args)
        raise AssertionError("run must not be called without a key")

    monkeypatch.setattr(mod, "run", boom)
    assert mod.main() == 1
    err = capsys.readouterr().err
    assert "ERROR: no TinyFish API key" in err
    assert str(mod.KEY_FILE) in err
    assert called == []


def test_main_prints_report_and_returns_zero_with_a_key(mod, monkeypatch, capsys):
    monkeypatch.setattr(mod, "api_key", lambda: "k")
    seen = {}

    def fake_run(now_ms, key):
        seen["now_ms"] = now_ms
        seen["key"] = key
        return "REPORT"

    monkeypatch.setattr(mod, "run", fake_run)
    assert mod.main() == 0
    assert capsys.readouterr().out == "REPORT\n"
    assert seen["key"] == "k"
    assert isinstance(seen["now_ms"], int)