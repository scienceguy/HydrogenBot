"""GAP113-13 NEW-edge audit: tools/oak_provider_latency_probe.py (146 lines).

Recon first: grepped every suite touching this module. Existing coverage is
tests/test_gap109_13_gap109_oak_provider_latency_probe_gap109_audit.py (41
tests: load_state roots/errors incl. non-UTF8 bytes/empty/whitespace/directory/
extra keys; probe_providers coercion/rounding/success-rate/cooldowns (numeric
open_until_ts strings and boundaries)/non-finite EWMA passthrough/last_error
120-char off-by-one/non-string state; format_table all 7 CLI sort choices
ascending/ties/unknown key fallback/details/empty list; argparse and --json).
This file adds ONLY edges that file leaves open, each verified by direct
execution before writing:

1. UTF-8 BOM preamble -> json.loads raises JSONDecodeError from load_state. The
   gap109-13 file covers non-UTF8 bytes but NOT a BOM prefix: a valid UTF-8
   file whose first bytes are EF BB BF is rejected by json.loads.
2. main() on a BOM file -> clean "Error parsing state" exit 1 (JSONDecodeError
   is caught in main's handler), pairing the raw load_state error with the CLI
   clean exit.
3. open_until_ts non-numeric STRING "abc" -> ValueError from float() escapes
   probe_providers uncaught. gap109-13 covers numeric strings ("1030") and
   boundaries, and non-numeric EWMA/counts, but not open_until_ts.
4. main() with open_until_ts="abc" -> unhandled ValueError traceback (no clean
   error path), contrast with the clean exits in 2 and the JSON root errors.
5. open_until_ts nan -> silent cooldown_remaining_sec 0.0: nan > 0 is False so
   the OPEN branch computes max(0.0, nan - now) -> 0.0 with no warning. gap109-
   13 covers non-finite EWMA passthrough but not the cooldown arithmetic.
6. format_table on a PARTIAL provider dict (missing key) -> KeyError at the row
   format. gap109-13 covers a non-dict entry in probe_providers, not a partial
   dict reaching format_table.
7. format_table with MIXED-type totals (str total_requests beside int) ->
   uncaught TypeError at sum() AFTER the sort fallback: the sort step tolerates
   a mixed key, the totals sum does not.
8. main() with health as a LIST -> unhandled AttributeError traceback exit 1
   (no clean "Error parsing state"), unlike the clean exits in 2 and the JSON
   root errors in gap109-13.

Pure/mocked fixtures: tmp_path files only, no network, no keys, no live
services, no real API calls. DRY only. ASCII only. No production edits.
"""

from __future__ import annotations

import json
import sys

import pytest

import tools.oak_provider_latency_probe as lp


# ---------------------------------------------------------------------------
# 1/2. UTF-8 BOM preamble: raw load_state raises, main exits clean
# ---------------------------------------------------------------------------

def test_load_state_bom_prefix_raises_json_decode_error(tmp_path):
    """A BOM-prefixed file is valid UTF-8 but json.loads rejects the leading
    U+FEFF with JSONDecodeError - the gap109-13 file does not pin this."""
    p = tmp_path / "bom.json"
    p.write_text("\ufeff" + json.dumps({"health": {"p": {"ewma_latency_ms": 1}}}),
                 encoding="utf-8")
    with pytest.raises(json.JSONDecodeError):
        lp.load_state(p)


def test_main_bom_file_exits_clean_1_with_parsing_error(tmp_path, monkeypatch, capsys):
    """At the CLI level the JSONDecodeError is caught and reported cleanly
    (exit 1, stderr 'Error parsing state'), unlike the unhandled crashes in
    tests 4 and 8 - the contrast is the point."""
    p = tmp_path / "bom.json"
    p.write_text("\ufeff" + json.dumps({"health": {}}), encoding="utf-8")
    monkeypatch.setattr(sys, "argv", ["oak_provider_latency_probe.py", "--state", str(p)])
    assert lp.main() == 1
    err = capsys.readouterr().err
    assert "Error parsing state" in err


# ---------------------------------------------------------------------------
# 3/4. open_until_ts non-numeric STRING: ValueError uncaught at both levels
# ---------------------------------------------------------------------------

def test_probe_providers_open_until_ts_non_numeric_string_raises_value_error():
    """float('abc') raises ValueError and only ValueError/TypeError-style
    guards on ewma/counts exist in the callers - none here, so it escapes
    probe_providers. Numeric strings ("1030") are pinned in gap109-13."""
    with pytest.raises(ValueError):
        lp.probe_providers({"health": {"p": {"open_until_ts": "abc"}}})


def test_main_open_until_ts_non_numeric_string_unhandled_traceback(monkeypatch, capsys, tmp_path):
    """CLI-level, the ValueError is NOT caught (main only wraps load_state),
    so it propagates with a traceback instead of a clean 'Error parsing
    state' exit 1."""
    p = tmp_path / "opu_ts_abc.json"
    p.write_text(json.dumps({"health": {"p": {"open_until_ts": "abc"}}}),
                 encoding="utf-8")
    monkeypatch.setattr(sys, "argv",
                        ["oak_provider_latency_probe.py", "--state", str(p)])
    with pytest.raises(ValueError):
        lp.main()
    captured = capsys.readouterr()
    assert "Error parsing state" not in captured.out + captured.err


# ---------------------------------------------------------------------------
# 5. open_until_ts nan: silent cooldown 0.0, no warning, no crash
# ---------------------------------------------------------------------------

def test_probe_providers_open_until_ts_nan_silent_zero_cooldown():
    """OPEN with nan open_until_ts: nan > 0 is False so the cooldown branch
    runs, max(0.0, nan - now) is 0.0 (nan never wins a max comparison), and
    the result is rounded to 0.0 - silently 'not in cooldown' with no warning.
    gap109-13 pins non-finite EWMA passthrough but not this arithmetic."""
    row = lp.probe_providers(
        {"health": {"p": {"state": "OPEN", "open_until_ts": float("nan")}}})[0]
    assert row["cooldown_remaining_sec"] == 0.0
    assert row["state"] == "OPEN"


# ---------------------------------------------------------------------------
# 6/7. format_table partial dict KeyError and mixed-type totals TypeError
# ---------------------------------------------------------------------------

def _full_provider(**overrides):
    row = {
        "provider_id": "p", "state": "OPEN", "ewma_latency_ms": 1.0,
        "total_requests": 1, "total_successes": 1, "total_errors": 0,
        "total_429s": 0, "success_rate": 1.0, "tokens": 1.0,
        "consecutive_failures": 0, "cooldown_remaining_sec": 0.0, "last_error": "",
    }
    row.update(overrides)
    return row


def test_format_table_partial_dict_missing_key_raises_key_error():
    """A provider dict missing a row-formatted key (e.g. total_requests) raises
    KeyError at the row format - gap109-13 only feeds full dicts or a non-dict
    to probe_providers, never a partial dict to format_table."""
    with pytest.raises(KeyError):
        lp.format_table([{"provider_id": "x"}])


def test_format_table_mixed_type_totals_raises_uncaught_type_error():
    """Mixed str/int total_requests: the sort step (sort_by default
    ewma_latency_ms, homogeneous floats) succeeds, then sum() at the totals
    line raises uncaught TypeError - the sort tolerates mixed keys, the totals
    sum does not. probe_providers coerces counts via int(), so this needs a
    direct format_table call with raw dicts."""
    mixed = [
        _full_provider(provider_id="x", total_requests="10"),
        _full_provider(provider_id="y", total_requests=9),
    ]
    with pytest.raises(TypeError):
        lp.format_table(mixed, sort_by="ewma_latency_ms")


# ---------------------------------------------------------------------------
# 8. main() with health as a LIST: unhandled AttributeError, exit 1 via traceback
# ---------------------------------------------------------------------------

def test_main_health_list_unhandled_attribute_error(monkeypatch, capsys, tmp_path):
    """health is a JSON list, not an object: probe_providers calls .items() on
    it and AttributeError escapes main (only load_state is wrapped), so the CLI
    dies with a raw traceback rather than a clean exit - the gap109-13
    non-dict-health test calls probe_providers directly, not main."""
    p = tmp_path / "health_list.json"
    p.write_text(json.dumps({"health": ["not", "a", "dict"]}), encoding="utf-8")
    monkeypatch.setattr(sys, "argv", ["oak_provider_latency_probe.py", "--state", str(p)])
    with pytest.raises(AttributeError):
        lp.main()
    captured = capsys.readouterr()
    assert "Error parsing state" not in captured.out + captured.err
