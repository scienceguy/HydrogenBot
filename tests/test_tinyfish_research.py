"""Tests for scripts/tinyfish_research.py (offline, no network)."""
import importlib.util
import json
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "tinyfish_research.py"


@pytest.fixture(scope="module")
def mod():
    spec = importlib.util.spec_from_file_location("tinyfish_research", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _state(path: Path, pool, slot, offset, seen):
    path.write_text(json.dumps({"slot": slot, "offset": offset, "seenUrls": seen, "pool": pool}))
    return path


def test_run_retries_once_dedupes_and_advances_state(mod, tmp_path):
    pool = [f"query-{i}" for i in range(30)]
    state_path = _state(tmp_path / "state.json", pool, slot=479000, offset=0, seen=[])
    log_path = tmp_path / "log.md"
    calls = []

    def fetch(query, key):
        calls.append((query, key))
        if query == "query-1" and calls.count((query, key)) == 1:
            raise RuntimeError("boom")
        return {
            "results": [
                {"url": "https://a.example/1", "title": "A", "snippet": "s"},
                {"url": "https://a.example/1", "title": "A dup", "snippet": "s"},
                {"url": "https://b.example/2", "title": "B", "snippet": "s"},
            ]
        }

    now_ms = 480_000 * 3_600_000
    report = mod.run(
        now_ms, "key", fetch=fetch, sleep=lambda _s: None,
        state_path=state_path, log_path=log_path,
    )

    # 10 queries + 1 retry for the failing one
    assert len(calls) == 11
    assert "attempted=10 succeeded=10 failed=0" in report
    assert "newSources=2" in report  # duplicate URL in one response collapses
    assert "slot=480000 offset=0" in report

    saved = json.loads(state_path.read_text())
    assert saved["slot"] == 480_000
    assert saved["seenUrls"] == ["https://a.example/1", "https://b.example/2"]
    assert "https://a.example/1" in log_path.read_text()


def test_failed_queries_do_not_advance_slot(mod, tmp_path):
    state_path = _state(tmp_path / "state.json", ["q0", "q1"], slot=1, offset=1, seen=["u"])

    def fetch(query, key):
        raise RuntimeError("down")

    report = mod.run(
        100 * 3_600_000, "key", fetch=fetch, sleep=lambda _s: None,
        state_path=state_path, log_path=None,
    )
    assert "succeeded=0 failed=10" in report
    assert json.loads(state_path.read_text())["slot"] == 1


def test_previous_slot_query_block_is_not_repeated(mod, tmp_path):
    pool = [f"q{i}" for i in range(10)]
    offset = 7 % len(pool)
    state_path = _state(tmp_path / "state.json", pool, slot=6, offset=offset, seen=[])
    report = mod.run(
        7 * 3_600_000, "key",
        fetch=lambda q, k: {"results": []}, sleep=lambda _s: None,
        state_path=state_path, log_path=None,
    )
    assert f"offset={(offset + 1) % len(pool)}" in report
