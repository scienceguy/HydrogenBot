#!/usr/bin/env python3
"""GAP113-05 deep edge audit: tools/oak_failover_state_audit.py.

Prior coverage mapped first:
- tests/test_oak_failover_sim_suite.py (21 tests): load missing/invalid/
  not-dict/valid; audit_provider healthy/open-stale/open-no-open-until/
  open-fresh/zero-requests/last-error-truncated-300/defaults; audit_state
  empty/single/sorted/stale-count/totals/age; format_text_report basic/
  stale/empty; the 300s constant.
- tests/test_gap109_12_..._audit.py (17 tests): non-object JSON scalars;
  malformed bytes (empty/BOM/invalid UTF-8); directory load; negative
  counts; unclamped success rate; huge counts; exact staleness boundary;
  negative open_until; lowercase "open"; 200/201 truncation; non-finite
  ewma/tokens pass-through; wrong-typed numerics raise; non-finite
  updated_at ages; NaN threshold; health not a mapping; CLI wrong-typed
  numerics and directory escape.

NEW edges this file fills (all pinned against measured behavior on
2027-01-02; every assertion below was probe-verified before writing).
DRY-only test file, NO production edits.

1. load_state on a dangling symlink reports FileNotFoundError (exists()
   follows links), same as a missing file.
2. load_state on a Path containing a NUL byte reports FileNotFoundError
   (Path.exists() returns False for the invalid path) - the invalid-path
   case is indistinguishable from "not found".
3. load_state keeps the LAST of duplicate JSON keys (silent overwrite).
4. load_state on deeply nested JSON (depth 20000) raises RecursionError;
   depth 5000 still parses. json.loads recursion is NOT bounded by any
   depth check in load_state.
5. main() does NOT catch RecursionError for that same deeply nested
   file: it escapes as a traceback although the CLI's except tuple
   claims to handle parse errors cleanly (JSONDecodeError/ValueError
   only).
6. int() coercion matrix for counts: numeric strings are silently
   accepted ("12" -> 12), floats are silently truncated toward zero
   (2.9 -> 2), bools coerce (True -> 1), while a decimal string
   ("12.5") raises ValueError - three different silent coercions and
   one crash in the same field.
7. Negative float request counts collapse to 0 (int(-0.5) == 0): the
   report shows 1 success against 0 requests with 0.0 rates and hop
   count 0 - self-contradictory output that no error flags.
8. open_until_ts as a numeric string is silently coerced by float()
   ("1e3" -> 1000.0) and the stale logic then operates on it.
9. last_error of None / 0 / False is str()-coerced into the truthy
   strings "None" / "0" / "False", which pass the truncation guard and
   render in the report as if they were real error messages.
10. Sub-precision rates silently collapse to 0.0 through round(..., 4):
    1 error or 429 in 60000 requests reports rate 0.0 (silent clamp).
11. A negative stale_threshold moves the staleness boundary BEFORE
    expiry: an OPEN state that has not yet expired is flagged stale.
12. Whitespace-padded state " OPEN" is never stale (same
    case/whitespace sensitivity as lowercase "open").
13. Mixed-type provider ids (int 1 + str "a") crash audit_state's sort
    with TypeError; same-type int ids sort numerically without error.
14. audit_state does not mutate its input (read-only/DRY contract).
15. updated_at as a string raises TypeError from audit_state (float -
    str), not a clean error.
16. format_text_report on an empty/partial report dict raises KeyError
    (fragile direct-key contract).
17. A provider id longer than 28 chars is NOT truncated by the table
    row format: the row exceeds the 76-char header width, silently
    breaking column alignment.
18. Non-finite ewma_latency_ms/tokens render as "nan"/"inf" in the text
    report without crashing.
19. main() clean error paths (never CLI-tested before): missing file
    and empty file both exit 1 with a clean stderr message and no
    stdout.
20. main() happy path with --json exits 0 and emits state_path
    (audit_state leaves it None; only the caller fills it).
21. main() --json emits the NON-STANDARD literals NaN/Infinity when the
    state carries non-finite values (invalid strict JSON; Python's
    json.loads still round-trips it).
"""

import json
import math
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, "/opt/HydrogenBot")
from tools.oak_failover_state_audit import (  # noqa: E402
    audit_provider,
    audit_state,
    format_text_report,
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


# ---------- load_state: symlinks, NUL paths, duplicate keys, nesting ----------


def test_load_state_dangling_symlink_reports_missing(tmp_path):
    link = tmp_path / "dangling.json"
    link.symlink_to(tmp_path / "nope.json")
    with pytest.raises(FileNotFoundError):
        load_state(link)


def test_load_state_path_with_nul_reports_missing(tmp_path):
    # Path.exists() returns False for a path with an embedded NUL, so the
    # invalid path is reported exactly like a missing file.
    with pytest.raises(FileNotFoundError):
        load_state(tmp_path / "bad\x00name.json")


def test_load_state_duplicate_keys_last_wins(tmp_path):
    p = _write(tmp_path, '{"a": 1, "a": 2}')
    assert load_state(p) == {"a": 2}


def test_load_state_deeply_nested_json_raises_recursionerror(tmp_path):
    # Depth 5000 still parses (then fails the object check); depth 20000
    # blows the json scanner's recursion budget.
    p = _write(tmp_path, "[" * 20000 + "]" * 20000)
    with pytest.raises(RecursionError):
        load_state(p)


def test_cli_deeply_nested_json_escapes_as_recursionerror(
    tmp_path, monkeypatch
):
    # The CLI catches (FileNotFoundError, JSONDecodeError, ValueError) only;
    # RecursionError from a pathologically nested file escapes as a traceback.
    p = _write(tmp_path, "[" * 20000 + "]" * 20000)
    monkeypatch.setattr(sys, "argv", ["oak.py", "--state", str(p)])
    with pytest.raises(RecursionError):
        main()


# ---------- audit_provider: int coercion matrix and silent truncation ----------


@pytest.mark.parametrize(
    "raw, expected",
    [
        ("12", 12),  # numeric string silently accepted
        (2.9, 2),  # float truncated toward zero
        (True, 1),  # bool coerced
        (0.9999, 0),  # sub-1 float truncated to zero
    ],
)
def test_audit_provider_int_coercion_matrix(raw, expected):
    r = audit_provider("p", _provider(total_requests=raw), 1_000_000.0, 300.0)
    assert r["total_requests"] == expected
    assert r["hop_count"] == expected


def test_audit_provider_decimal_string_count_raises():
    with pytest.raises(ValueError):
        audit_provider("p", _provider(total_requests="12.5"), 1_000_000.0, 300.0)


def test_audit_provider_negative_float_requests_collapse_to_zero():
    # int(-0.5) == 0: 1 success against 0 requests, 0.0 rates, hop 0.
    r = audit_provider(
        "p",
        _provider(total_requests=-0.5, total_successes=1),
        1_000_000.0,
        300.0,
    )
    assert r["total_requests"] == 0
    assert r["total_successes"] == 1
    assert r["success_rate"] == 0.0
    assert r["hop_count"] == 0


def test_audit_provider_string_open_until_coerced():
    # float("1e3") == 1000.0: a string open_until_ts silently drives the
    # stale logic (now=1e6 is far past 1000 + 300).
    r = audit_provider(
        "p", _provider(state="OPEN", open_until_ts="1e3"), 1_000_000.0, 300.0
    )
    assert r["open_until_ts"] == 1000.0
    assert r["is_stale_open"] is True


@pytest.mark.parametrize(
    "raw, rendered", [(None, "None"), (0, "0"), (False, "False")]
)
def test_audit_provider_falsy_last_error_becomes_string(raw, rendered):
    # str() coercion turns a null/zero/false last_error into a truthy
    # string that passes the guard and renders like a real message.
    r = audit_provider("p", _provider(last_error=raw), 1_000_000.0, 300.0)
    assert r["last_error"] == rendered


def test_audit_provider_subprecision_rates_collapse_to_zero():
    # round(x, 4) silently clamps 1/60000 to 0.0 for every rate field.
    r429 = audit_provider(
        "p", _provider(total_requests=60000, total_429s=1), 1_000_000.0, 300.0
    )
    rerr = audit_provider(
        "p", _provider(total_requests=60000, total_errors=1), 1_000_000.0, 300.0
    )
    rsucc = audit_provider(
        "p",
        _provider(total_requests=60000, total_successes=1),
        1_000_000.0,
        300.0,
    )
    assert r429["rate_429"] == 0.0
    assert rerr["error_rate"] == 0.0
    assert rsucc["success_rate"] == 0.0
    assert r429["total_429s"] == 1  # the underlying count survives


# ---------- audit_provider: threshold/state-string boundaries ----------


def test_audit_provider_negative_threshold_flags_fresh_open():
    # threshold=-100 moves the boundary to open_until_ts - 100, so an OPEN
    # state that has NOT expired yet (now = open_until - 50) is flagged stale.
    r = audit_provider(
        "p", _provider(state="OPEN", open_until_ts=1_000_000.0), 999_950.0, -100.0
    )
    assert r["is_stale_open"] is True


def test_audit_provider_whitespace_padded_state_not_stale():
    r = audit_provider(
        "p", _provider(state=" OPEN", open_until_ts=-1.0), 1_000_000.0, 300.0
    )
    assert r["is_stale_open"] is False


# ---------- audit_state: sort crashes, purity, type errors ----------


def test_audit_state_mixed_type_provider_ids_crash_sort():
    state = {
        "health": {1: _provider(), "a": _provider()},
        "updated_at": time.time(),
    }
    with pytest.raises(TypeError):
        audit_state(state, 300.0)


def test_audit_state_same_type_int_ids_sort_numerically():
    state = {
        "health": {10: _provider(), 2: _provider(), 1: _provider()},
        "updated_at": time.time(),
    }
    r = audit_state(state, 300.0)
    assert [p["provider_id"] for p in r["providers"]] == [1, 2, 10]


def test_audit_state_does_not_mutate_input():
    # Read-only/DRY contract: the audited state dict is unchanged.
    src = {
        "health": {"z": _provider(state="OPEN", open_until_ts=1.0)},
        "updated_at": 123.0,
        "cursor": 3,
    }
    before = json.dumps(src, sort_keys=True)
    audit_state(src, 300.0)
    assert json.dumps(src, sort_keys=True) == before


def test_audit_state_string_updated_at_raises_typeerror():
    with pytest.raises(TypeError):
        audit_state({"health": {}, "updated_at": "123"}, 300.0)


# ---------- format_text_report: fragile contract and layout ----------


def test_format_text_report_partial_report_raises_keyerror():
    # Every key is read directly; an empty report dict crashes on the
    # first access instead of degrading.
    with pytest.raises(KeyError):
        format_text_report({})


def test_format_text_report_long_provider_id_breaks_alignment():
    # The 28-char column is a minimum width, not a cap: a 40-char id
    # pushes its row past the 76-char header width, silently misaligning
    # the table (id is never truncated).
    rep = audit_state(
        {"health": {"p" * 40: _provider()}, "updated_at": 1.0}, 300.0
    )
    out = format_text_report(rep)
    rows = [ln for ln in out.splitlines() if "HEALTHY" in ln and "p" in ln]
    assert rows, "expected the provider row in the table"
    assert "p" * 40 in rows[0]
    assert len(rows[0]) > 76  # header width


def test_format_text_report_renders_non_finite():
    rep = audit_state(
        {
            "health": {
                "p": _provider(ewma_latency_ms=float("nan"), tokens=float("inf"))
            },
            "updated_at": 1.0,
        },
        300.0,
    )
    out = format_text_report(rep)
    assert "nan" in out
    assert "inf" in out


# ---------- CLI: clean error paths, happy path, non-standard JSON ----------


@pytest.mark.parametrize("payload", [None, ""])
def test_main_clean_error_paths(tmp_path, monkeypatch, capsys, payload):
    if payload is None:
        target = tmp_path / "missing.json"
    else:
        target = _write(tmp_path, payload)
    monkeypatch.setattr(sys, "argv", ["oak.py", "--state", str(target)])
    assert main() == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "Error" in captured.err


def test_main_happy_path_json(tmp_path, monkeypatch, capsys):
    p = _write(
        tmp_path,
        json.dumps({"health": {"p": _provider()}, "updated_at": time.time()}),
    )
    monkeypatch.setattr(sys, "argv", ["oak.py", "--state", str(p), "--json"])
    assert main() == 0
    captured = capsys.readouterr()
    assert captured.err == ""
    parsed = json.loads(captured.out)
    # audit_state leaves state_path None; only the caller (main) fills it.
    assert parsed["state_path"] == str(p)
    assert parsed["provider_count"] == 1


def test_main_json_emits_nonstandard_nan_literal(tmp_path, monkeypatch, capsys):
    # json.dumps default allow_nan=True emits the bare literal NaN, which
    # is invalid strict JSON (RFC 8259); Python's json.loads round-trips it.
    p = _write(
        tmp_path,
        json.dumps(
            {
                "health": {"p": _provider(ewma_latency_ms=float("nan"))},
                "updated_at": time.time(),
            }
        ),
    )
    monkeypatch.setattr(sys, "argv", ["oak.py", "--state", str(p), "--json"])
    assert main() == 0
    out = capsys.readouterr().out
    assert "NaN" in out
    assert math.isnan(json.loads(out)["providers"][0]["ewma_latency_ms"])
