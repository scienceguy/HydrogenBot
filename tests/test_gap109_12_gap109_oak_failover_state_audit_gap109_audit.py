#!/usr/bin/env python3
"""GAP109-12 third-pass edge audit: tools/oak_failover_state_audit.py.

Existing coverage mapped first (tests/test_oak_failover_sim_suite.py, 21 tests):
load_state missing file / invalid JSON / non-dict list / valid; audit_provider
healthy / stale-open / fresh-open / no open_until / zero requests / last_error
truncation at 300 / defaults; audit_state empty / single / sorted / stale count
/ totals / age; format_text_report basic / stale / empty; the 300s constant.

Gaps this file fills. All assertions pin behavior measured on 2027-01-02;
this is a DRY-only test file with NO production edits.

1. load_state on non-object JSON scalars (string / number / bool / null) raises
   ValueError("State file is not a JSON object") - the existing test only used
   a list.
2. load_state on malformed bytes: empty file and UTF-8 BOM raise JSONDecodeError
   (BOM is not read as utf-8-sig), invalid UTF-8 raises UnicodeDecodeError.
3. load_state on a directory path raises IsADirectoryError, not the clean
   FileNotFoundError the CLI reports for a missing file.
4. audit_provider with negative counts: rates are 0.0 (denominator guard) while
   hop_count is negative and total_errors is not reflected - inconsistent output.
5. audit_provider does not clamp rates: successes > requests yields success_rate
   > 1.0.
6. Huge counts (10**18) do not overflow; rates stay 1.0 and hop_count is huge.
7. Staleness boundary: OPEN with open_until_ts exactly now-threshold is NOT
   stale; one microsecond past it IS stale (strict >). Existing tests use a
   600s offset and never touch the boundary.
8. OPEN with a negative open_until_ts is stale via the open_until_ts <= 0 branch.
9. The state comparison is case-sensitive: lowercase "open" is never stale.
10. last_error truncation boundary: exactly 200 chars passes, 201 truncates
    (existing test used 300).
11. Non-finite ewma_latency_ms / tokens pass through round() unchanged (nan/inf
    survive), so a report can carry non-finite values.
12. audit_provider on wrong-typed numeric fields raises (ValueError for a bad
    string, TypeError for None) instead of a clean error.
13. audit_state with non-finite updated_at: NaN gives state_age_sec 0.0 (looks
    fresh) and Infinity gives a negative age (-inf).
14. audit_state with stale_threshold=NaN silently disables stale detection
    (nan comparisons are False), while 0.0 marks every past OPEN stale.
15. audit_state with health not a mapping (list / None) raises AttributeError
    instead of a clean error.
16. CLI: a valid JSON object with a wrong-typed numeric field raises ValueError
    out of main (traceback, non-zero exit, no clean error message).
17. CLI: a directory --state raises IsADirectoryError out of main the same way.
"""

import json
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, "/opt/HydrogenBot")
from tools.oak_failover_state_audit import (  # noqa: E402
    audit_provider,
    audit_state,
    load_state,
    main,
)


def _provider(**over):
    """A full-shaped provider health entry with over() applied."""
    health = {
        "state": "HEALTHY",
        "open_until_ts": 0.0,
        "total_429s": 0,
        "total_errors": 0,
        "total_requests": 0,
        "total_successes": 0,
        "ewma_latency_ms": 0.0,
        "consecutive_failures": 0,
        "tokens": 0.0,
        "last_error": "",
    }
    health.update(over)
    return health


def _write(tmp_path, text):
    p = tmp_path / "state.json"
    p.write_text(text, encoding="utf-8")
    return p


# ---------- load_state: non-object JSON and malformed bytes ----------


@pytest.mark.parametrize("payload", ['"hello"', "5", "true", "null"])
def test_load_state_non_object_json_scalars_raises_value_error(tmp_path, payload):
    p = _write(tmp_path, payload)
    with pytest.raises(ValueError, match="not a JSON object"):
        load_state(p)


@pytest.mark.parametrize(
    "payload, expected",
    [
        (b"", json.JSONDecodeError),
        (b"\xff\xfe\x00\x00", UnicodeDecodeError),
        (b"\xef\xbb\xbf{}", json.JSONDecodeError),  # BOM: not utf-8-sig
    ],
)
def test_load_state_malformed_bytes_raises(tmp_path, payload, expected):
    p = tmp_path / "state.json"
    p.write_bytes(payload)
    with pytest.raises(expected):
        load_state(p)


def test_load_state_directory_raises_isadirectoryerror(tmp_path):
    d = tmp_path / "adir"
    d.mkdir()
    with pytest.raises(IsADirectoryError):
        load_state(d)


# ---------- audit_provider: negative / huge / unclamped / boundary ----------


def test_audit_provider_negative_counts_zero_rates_but_negative_hops():
    r = audit_provider(
        "p",
        _provider(total_requests=-5, total_successes=3, total_errors=1),
        1_000_000.0,
        300.0,
    )
    assert r["total_requests"] == -5
    assert r["hop_count"] == -5
    assert r["success_rate"] == 0.0
    assert r["error_rate"] == 0.0
    assert r["rate_429"] == 0.0


def test_audit_provider_success_rate_not_clamped_above_one():
    r = audit_provider(
        "p", _provider(total_requests=100, total_successes=150), 1_000_000.0, 300.0
    )
    assert r["success_rate"] == 1.5


def test_audit_provider_huge_counts_do_not_overflow():
    big = 10 ** 18
    r = audit_provider(
        "p", _provider(total_requests=big, total_successes=big), 1_000_000.0, 300.0
    )
    assert r["total_requests"] == big
    assert r["hop_count"] == big
    assert r["success_rate"] == 1.0


def test_audit_provider_exact_staleness_boundary():
    open_until, threshold = 1_000_000.0, 300.0
    now = open_until + threshold  # exactly at the boundary
    open_health = _provider(state="OPEN", open_until_ts=open_until)
    assert audit_provider("p", open_health, now, threshold)["is_stale_open"] is False
    assert (
        audit_provider("p", open_health, now + 0.001, threshold)["is_stale_open"]
        is True
    )


def test_audit_provider_negative_open_until_is_stale():
    r = audit_provider(
        "p", _provider(state="OPEN", open_until_ts=-1.0), 1_000_000.0, 300.0
    )
    assert r["is_stale_open"] is True


def test_audit_provider_lowercase_open_state_is_not_stale():
    r = audit_provider(
        "p", _provider(state="open", open_until_ts=-1.0), 1_000_000.0, 300.0
    )
    assert r["is_stale_open"] is False


@pytest.mark.parametrize("length, expected", [(200, 200), (201, 200)])
def test_audit_provider_last_error_truncation_boundary(length, expected):
    r = audit_provider("p", _provider(last_error="x" * length), 1_000_000.0, 300.0)
    assert len(r["last_error"]) == expected


def test_audit_provider_non_finite_ewma_and_tokens_pass_through():
    r = audit_provider(
        "p",
        _provider(ewma_latency_ms=float("nan"), tokens=float("inf")),
        1_000_000.0,
        300.0,
    )
    assert r["ewma_latency_ms"] != r["ewma_latency_ms"]  # NaN
    assert r["tokens"] == float("inf")


@pytest.mark.parametrize(
    "health_over, expected",
    [
        ({"total_requests": "abc"}, ValueError),
        ({"open_until_ts": None}, TypeError),
    ],
)
def test_audit_provider_malformed_numeric_types_raise(health_over, expected):
    with pytest.raises(expected):
        audit_provider("p", _provider(**health_over), 1_000_000.0, 300.0)


# ---------- audit_state: non-finite ages / threshold / malformed health ----------


@pytest.mark.parametrize(
    "updated_at, expected_age",
    [(float("nan"), 0.0), (float("inf"), float("-inf"))],
)
def test_audit_state_non_finite_updated_at_yields_misleading_age(
    updated_at, expected_age
):
    r = audit_state({"health": {}, "updated_at": updated_at}, 300.0)
    assert r["state_age_sec"] == expected_age


def test_audit_state_nan_threshold_disables_stale_detection():
    state = {
        "health": {"p": {"state": "OPEN", "open_until_ts": time.time() - 1000}},
        "updated_at": time.time(),
    }
    assert audit_state(state, float("nan"))["stale_open_count"] == 0
    assert audit_state(state, 0.0)["stale_open_count"] == 1


@pytest.mark.parametrize("health", [[], None])
def test_audit_state_health_not_mapping_raises_attribute_error(health):
    with pytest.raises(AttributeError):
        audit_state({"health": health, "updated_at": time.time()}, 300.0)


# ---------- CLI: wrong-typed numerics and a directory path escape ----------


def test_cli_malformed_numeric_state_raises_value_error(tmp_path, monkeypatch, capsys):
    p = _write(
        tmp_path,
        json.dumps(
            {
                "health": {"p": {"state": "HEALTHY", "total_requests": "abc"}},
                "updated_at": time.time(),
            }
        ),
    )
    monkeypatch.setattr(
        sys, "argv", ["oak_failover_state_audit.py", "--state", str(p)]
    )
    with pytest.raises(ValueError):
        main()
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == ""


def test_cli_directory_state_raises_isadirectoryerror(tmp_path, monkeypatch):
    d = tmp_path / "adir"
    d.mkdir()
    monkeypatch.setattr(sys, "argv", ["oak_failover_state_audit.py", "--state", str(d)])
    with pytest.raises(IsADirectoryError):
        main()