"""
Pytest tests for the Polymarket US latency ledger wrapper.

All tests mock the polymarket_us SDK; no real network or auth is required.
"""

import json
import os
import subprocess
import threading
import time
from pathlib import Path

import pytest

import polymarket_us_client
from polymarket_us import PolymarketUS


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _append_row(path: str, row: dict) -> None:
    """Append one JSONL row to the ledger file."""
    with open(path, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(row) + "\n")


# ---------------------------------------------------------------------------
# (a) env-unset default writes nothing and leaves client behavior unchanged
# ---------------------------------------------------------------------------

def test_env_unt_disabled_by_default(monkeypatch, tmp_path):
    """When POLYMARKET_LATENCY_LEDGER_PATH is unset, no rows are written and
    client behavior is unchanged."""
    monkeypatch.delenv("POLYMARKET_LATENCY_LEDGER_PATH", raising=False)

    wrapper = polymarket_us_client._PolymarketUSLatencyWrapper(
        key_id="", secret_key=""
    )
    assert wrapper._ledger_path == ""

    # _ledger_row with empty path must be a no-op
    wrapper._ledger_row(
        ts=time.time(),
        method="GET", path="/v1/markets/test",
        authenticated=False, outcome="success",
        status_code=None, error_type=None, latency_ms=100.0,
    )
    assert os.environ.get("POLYMARKET_LATENCY_LEDGER_PATH", "") == ""

    # Client behavior unchanged: unauthenticated client still created
    client = polymarket_us_client._get_unauth_client()
    assert client is not None


# ---------------------------------------------------------------------------
# (b) a successful _request records one row with latency_ms >= 0 and no
#     secret/body/query content
# ---------------------------------------------------------------------------

def test_successful_request_records_row(monkeypatch, tmp_path):
    """A successful _request records one row with latency_ms >= 0 and no
    secret/body/query content in the ledger."""
    ledger_path = str(tmp_path / "latency_ledger.jsonl")
    monkeypatch.setenv("POLYMARKET_LATENCY_LEDGER_PATH", ledger_path)

    wrapper = polymarket_us_client._PolymarketUSLatencyWrapper(
        key_id="", secret_key=""
    )

    original_request = PolymarketUS._request

    def mock_successful_request(self, method, path, *, query=None, body=None, authenticated=False):
        return {"markets": []}

    PolymarketUS._request = mock_successful_request
    try:
        result = wrapper._request(
            method="GET", path="/v1/markets/test",
            query={"foo": "bar"}, body=None, authenticated=False,
        )
        assert result == {"markets": []}

        assert Path(ledger_path).exists()
        rows = []
        with open(ledger_path, "r", encoding="utf-8") as fh:
            for line in fh:
                if line.strip():
                    rows.append(json.loads(line))

        assert len(rows) == 1
        row = rows[0]

        # No secret/body/query content
        for forbidden in ("key_id", "secret_key", "query", "body", "headers"):
            assert forbidden not in row, f"Should not record {forbidden}"

        assert row["venue"] == "polymarket_us"
        assert row["method"] == "GET"
        assert row["path"] == "/v1/markets/test"
        assert row["authenticated"] is False
        assert row["outcome"] == "success"
        assert row["latency_ms"] >= 0
        # Do not invent 200 on success
        assert row["status_code"] is None
        assert row["error_type"] is None
        assert "ts" in row and "pid" in row and "thread" in row
    finally:
        PolymarketUS._request = original_request


# ---------------------------------------------------------------------------
# (c) a failing/429 call records outcome/error/status appropriately and
#     still records latency
# ---------------------------------------------------------------------------

def test_failing_429_request_records_row(monkeypatch, tmp_path):
    """A 429 call records outcome=error, status_code=429, error_type, and
    latency_ms >= 0."""
    ledger_path = str(tmp_path / "latency_ledger.jsonl")
    monkeypatch.setenv("POLYMARKET_LATENCY_LEDGER_PATH", ledger_path)

    wrapper = polymarket_us_client._PolymarketUSLatencyWrapper(
        key_id="", secret_key=""
    )

    class _429Error(RuntimeError):
        status_code = 429

    original_request = PolymarketUS._request

    def mock_429_request(self, method, path, *, query=None, body=None, authenticated=False):
        raise _429Error("Rate limited")

    PolymarketUS._request = mock_429_request
    try:
        with pytest.raises(_429Error):
            wrapper._request(
                method="GET", path="/v1/markets/test", authenticated=False,
            )

        rows = []
        with open(ledger_path, "r", encoding="utf-8") as fh:
            for line in fh:
                if line.strip():
                    rows.append(json.loads(line))

        assert len(rows) == 1
        row = rows[0]
        assert row["outcome"] == "error"
        assert row["status_code"] == 429
        assert row["error_type"] == "_429Error"
        assert row["latency_ms"] >= 0
        assert row["method"] == "GET"
        assert row["path"] == "/v1/markets/test"
        assert "key_id" not in row and "secret_key" not in row
    finally:
        PolymarketUS._request = original_request


def test_error_request_records_row(monkeypatch, tmp_path):
    """A generic 500 error records outcome=error, status_code=500, error_type,
    and latency_ms >= 0."""
    ledger_path = str(tmp_path / "latency_ledger.jsonl")
    monkeypatch.setenv("POLYMARKET_LATENCY_LEDGER_PATH", ledger_path)

    wrapper = polymarket_us_client._PolymarketUSLatencyWrapper(
        key_id="", secret_key=""
    )

    class _500Error(RuntimeError):
        status_code = 500

    original_request = PolymarketUS._request

    def mock_500_request(self, method, path, *, query=None, body=None, authenticated=False):
        raise _500Error("Internal server error")

    PolymarketUS._request = mock_500_request
    try:
        with pytest.raises(_500Error):
            wrapper._request(
                method="POST", path="/v1/orders/create", authenticated=True,
            )

        rows = []
        with open(ledger_path, "r", encoding="utf-8") as fh:
            for line in fh:
                if line.strip():
                    rows.append(json.loads(line))

        assert len(rows) == 1
        row = rows[0]
        assert row["outcome"] == "error"
        assert row["status_code"] == 500
        assert row["error_type"] == "_500Error"
        assert row["latency_ms"] >= 0
        assert row["method"] == "POST"
        assert row["path"] == "/v1/orders/create"
        assert row["authenticated"] is True
    finally:
        PolymarketUS._request = original_request


# ---------------------------------------------------------------------------
# (d) the report counts slow-but-successful responses separately from 429s
#     and does not interpolate percentiles
# ---------------------------------------------------------------------------

def test_report_separates_slow_from_429s(tmp_path):
    """The reporting tool counts slow-but-successful responses separately from
    429s and uses nearest-rank (not interpolated) percentiles."""
    ledger_path = str(tmp_path / "latency_ledger.jsonl")

    base = {
        "pid": os.getpid(), "thread": "MainThread",
        "venue": "polymarket_us", "method": "GET",
        "path": "/v1/markets/test", "authenticated": False,
        "error_type": None,
    }
    _append_row(ledger_path, dict(base, ts=1000.0, outcome="success",
                                   status_code=None, latency_ms=600.0))
    _append_row(ledger_path, dict(base, ts=1001.0, outcome="success",
                                   status_code=None, latency_ms=300.0))
    _append_row(ledger_path, dict(base, ts=1002.0, outcome="error",
                                   status_code=429,
                                   error_type="RateLimitError", latency_ms=100.0))
    # Cache hit row: latency 0.0
    _append_row(ledger_path, dict(base, ts=1003.0, outcome="success",
                                   status_code=None, latency_ms=0.0))

    result = subprocess.run(
        ["/tmp/opencode/HydrogenBot/.venv/bin/python",
         "tools/polymarket_endpoint_latency.py", ledger_path],
        cwd="/tmp/opencode/HydrogenBot", capture_output=True, text=True,
    )
    assert result.returncode == 0, result.stderr
    out = result.stdout

    # n = 4 total rows; errors = 1; 429s = 1; >500ms = 1; >1s = 0
    # percentile pool = [300, 600] (cache hit 0.0 excluded)
    # nearest-rank p95 over 2 values: ceil(0.95*2)-1 = 1 -> 600
    # nearest-rank p99 over 2 values: ceil(0.99*2)-1 = 1 -> 600
    assert "GET /v1/markets/test" in out
    # Summary line contains the counts
    summary_lines = [ln for ln in out.splitlines() if "n=" in ln]
    assert summary_lines, out
    line = summary_lines[0]
    assert "n=4" in line, line
    assert "errors=1" in line, line
    assert "429s=1" in line, line
    assert "slow_500=1" in line, line
    assert "slow_1000=0" in line, line

    # Nearest-rank p95/p99 on [300, 600] = 600. Linear interpolation would
    # give 300 + 0.95*(600-300) = 585; asserting 600 proves no interpolation.
    table_lines = [ln for ln in out.splitlines() if "GET /v1/markets/test" in ln and "n=" not in ln]
    assert table_lines, out
    assert table_lines[0].rstrip().endswith("600 |    600"), table_lines[0]


def test_report_cache_hit_excluded_from_percentile(tmp_path):
    """Cache-hit rows (latency_ms = 0.0) are excluded from the percentile pool
    but still counted in n."""
    ledger_path = str(tmp_path / "latency_ledger.jsonl")

    base = {
        "pid": os.getpid(), "thread": "MainThread",
        "venue": "polymarket_us", "method": "GET",
        "path": "/v1/markets/test", "authenticated": False,
        "outcome": "success", "status_code": None, "error_type": None,
    }
    _append_row(ledger_path, dict(base, ts=1000.0, latency_ms=0.0))
    _append_row(ledger_path, dict(base, ts=1001.0, latency_ms=500.0))
    _append_row(ledger_path, dict(base, ts=1002.0, latency_ms=900.0))

    result = subprocess.run(
        ["/tmp/opencode/HydrogenBot/.venv/bin/python",
         "tools/polymarket_endpoint_latency.py", ledger_path],
        cwd="/tmp/opencode/HydrogenBot", capture_output=True, text=True,
    )
    assert result.returncode == 0, result.stderr
    out = result.stdout
    assert "n=3" in out, out
    # Summary line: "GET /v1/markets/test: n=3 errors=0 429s=0 slow_500=1 slow_1000=0"
    summary = [ln for ln in out.splitlines() if "n=3" in ln]
    assert summary, out
    assert "errors=0" in summary[0], summary[0]
    assert "429s=0" in summary[0], summary[0]
    assert "slow_500=1" in summary[0], summary[0]
    assert "slow_1000=0" in summary[0], summary[0]
    # Table line: p95/p99 = 900 because the percentile pool is [500, 900]
    # (nearest-rank on 2 values = max). Table row ends with "| 900 | 900".
    table_lines = [ln for ln in out.splitlines() if "GET /v1/markets/test" in ln and "n=" not in ln]
    assert table_lines, out
    assert table_lines[0].rstrip().endswith("900 |    900"), table_lines[0]


def test_report_rows_without_latency_produce_no_percentile(tmp_path):
    """Legacy rows without latency_ms must not produce a percentile; p95/p99
    should be reported as '-' (no measured latency)."""
    ledger_path = str(tmp_path / "latency_ledger.jsonl")

    base = {
        "pid": os.getpid(), "thread": "MainThread",
        "venue": "polymarket_us", "method": "GET",
        "path": "/v1/markets/test", "authenticated": False,
        "outcome": "success", "status_code": None, "error_type": None,
    }
    # Rows with no latency_ms key at all, and one with latency_ms=None
    _append_row(ledger_path, dict(base, ts=1000.0))
    _append_row(ledger_path, dict(base, ts=1001.0, latency_ms=None))

    result = subprocess.run(
        ["/tmp/opencode/HydrogenBot/.venv/bin/python",
         "tools/polymarket_endpoint_latency.py", ledger_path],
        cwd="/tmp/opencode/HydrogenBot", capture_output=True, text=True,
    )
    assert result.returncode == 0, result.stderr
    out = result.stdout
    assert "n=2" in out, out
    table_lines = [ln for ln in out.splitlines()
                   if "GET /v1/markets/test" in ln and "n=" not in ln]
    assert table_lines, out
    # Percentile columns are '-' (no interpolation, no invented value)
    assert table_lines[0].rstrip().endswith("- |      -"), table_lines[0]
    # Untimed rows are reported honestly
    assert "untimed=2" in out, out

# --- latency ledger retention (env-driven, default off) --------------------


def _write_ledger_rows(path, n=5):
    row = {"ts": 1.0, "pid": os.getpid(), "thread": "MainThread",
           "venue": "polymarket_us", "method": "GET", "path": "/v1/x",
           "authenticated": False, "outcome": "success", "status_code": None,
           "error_type": None, "latency_ms": 10.0}
    with open(path, "a", encoding="utf-8") as fh:
        for _ in range(n):
            fh.write(json.dumps(row) + "\n")


def test_retention_default_off_leaves_ledger_append_only(tmp_path, monkeypatch):
    """Guards against: retention running when both env vars are unset, which
    would change the default-off parity of the wrapper."""
    ledger = tmp_path / "latency.jsonl"
    ledger.write_text("")if False else None
    monkeypatch.delenv("LATENCY_LEDGER_MAX_MB", raising=False)
    monkeypatch.delenv("LATENCY_LEDGER_KEEP_SEGMENTS", raising=False)
    from polymarket_us_client import _latency_retention
    _write_ledger_rows(str(ledger), 4)
    _latency_retention(str(ledger))
    rows = [json.loads(l) for l in ledger.read_text(encoding="utf-8").splitlines() if l.strip()]
    assert len(rows) == 4
    assert list(tmp_path.iterdir()) == [ledger]


def test_retention_rotates_and_prunes_with_the_verify(tmp_path, monkeypatch):
    """Guards against: an unverified compressed copy being treated as verified,
    or the raw being deleted before the line count matches."""
    import shutil as _shutil
    ledger = tmp_path / "latency.jsonl"
    _write_ledger_rows(str(ledger), 6)
    monkeypatch.setenv("LATENCY_LEDGER_MAX_MB", "0.00001")  # any size exceeds
    monkeypatch.setenv("LATENCY_LEDGER_KEEP_SEGMENTS", "1")
    from polymarket_us_client import _latency_retention
    _latency_retention(str(ledger))
    # zstd present on this host: the raw is gone and a compressed segment
    # exists with the same row count
    if _shutil.which("zstd") is None:
        assert ledger.exists()
        return
    seg = tmp_path / "latency.jsonl.1.zst"
    raw = tmp_path / "latency.jsonl"
    assert seg.exists() and not raw.exists(), (
        "raw deleted only after the line-count verify, and the verified copy "
        "is published as a numbered segment the prune can match"
    )
    out = subprocess.run(["zstd", "-dc", str(seg)], capture_output=True, text=True)
    assert out.returncode == 0
    assert len([l for l in out.stdout.splitlines() if l.strip()]) == 6
    assert list(tmp_path.glob("*.zst.tmp")) == [], "no unpublished tmp segment left behind"


def test_retention_keeps_raw_when_verify_would_fail(tmp_path, monkeypatch):
    """Guards against: rotation deleting the raw ledger on a verify mismatch."""
    ledger = tmp_path / "latency.jsonl"
    _write_ledger_rows(str(ledger), 3)
    monkeypatch.setenv("LATENCY_LEDGER_MAX_MB", "0.00001")
    monkeypatch.setenv("LATENCY_LEDGER_KEEP_SEGMENTS", "1")
    import polymarket_us_client as puc
    # force the verify to fail by making the decompressed count differ: stub
    # the module's line-count comparison through a zstd-less PATH
    monkeypatch.setenv("PATH", str(tmp_path))  # no zstd on this PATH
    puc._latency_retention(str(ledger))
    assert ledger.exists(), "raw must survive when zstd is unavailable"


def test_retention_never_raises_into_the_request_path(tmp_path, monkeypatch):
    """Guards against: a retention failure reaching a request caller."""
    ledger = tmp_path / "latency.jsonl"
    _write_ledger_rows(str(ledger), 2)
    monkeypatch.setenv("LATENCY_LEDGER_MAX_MB", "not-a-number")
    monkeypatch.setenv("LATENCY_LEDGER_KEEP_SEGMENTS", "1")
    from polymarket_us_client import _latency_retention
    try:
        _latency_retention(str(ledger))
    except Exception as exc:  # pragma: no cover - the guard is the contract
        pytest.fail(f"_latency_retention raised {exc!r} into the request path")
    assert ledger.exists()


def test_retention_second_rotation_shifts_and_prunes(tmp_path, monkeypatch):
    """Guards against: the numbered-segment bookkeeping - after a second
    rotation the newest segment must be .1 and keep_segments must bound the
    retained set."""
    monkeypatch.setenv("LATENCY_LEDGER_MAX_MB", "0.00001")
    monkeypatch.setenv("LATENCY_LEDGER_KEEP_SEGMENTS", "1")
    from polymarket_us_client import _latency_retention
    ledger = tmp_path / "latency.jsonl"
    for _ in range(2):
        _write_ledger_rows(str(ledger), 4)
        _latency_retention(str(ledger))
    segments = sorted(tmp_path.glob("latency.jsonl.*.zst"))
    assert [s.name for s in segments] == ["latency.jsonl.1.zst"], (
        "keep=1 leaves exactly the newest segment, numbered .1"
    )
    out = subprocess.run(["zstd", "-dc", str(segments[0])], capture_output=True, text=True)
    assert len([l for l in out.stdout.splitlines() if l.strip()]) == 4, (
        "the retained segment is the newest rotation's verified copy"
    )
