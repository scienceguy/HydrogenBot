#!/usr/bin/env python3
"""GAP109-13 third-pass edge audit of tools/oak_provider_latency_probe.py.

DRY-only, pure/mocked fixtures: tmp files and in-memory dicts, no live
network, keys or services. No production edits.

Filled gaps (tests/test_oak_latency_probe.py leaves these open):
1. load_state: non-dict JSON roots beyond the list case (null, number, string,
   bool); empty and whitespace-only files; non-UTF-8 bytes (UnicodeDecodeError);
   a directory path (IsADirectoryError).
2. probe_providers: missing vs empty "health" key; non-dict "health" or provider
   entries (AttributeError, currently unguarded); numeric string coercion and
   float truncation for counts; non-numeric ewma/count strings (ValueError,
   unguarded); success_rate BVA (0 requests, 0 successes, successes == requests,
   successes > requests unclamped, negative requests); bool/string state
   coercion; last_error str() coercion and the 120-char off-by-one slice;
   non-finite ewma and open_until_ts pass-through; rounding of ewma (2dp),
   tokens (2dp) and success_rate (4dp); exact output schema key set.
3. cooldown boundaries: OPEN at exactly now, OPEN in the past, OPEN with ts 0,
   CLOSED with a future ts, string/float ts, sub-second rounding, and the
   nan/inf ts cases (nan stays 0.0 via the `> 0` guard, inf stays inf).
4. format_table: sort across ALL 7 CLI choices ascending (not just ewma),
   stable ties, unknown key falling back to stable input order, cooldown
   "-" vs numeric, last_error detail line only when non-empty plus the 120-char
   truncation shown there, a >28-char provider id not truncated, and the
   empty-table totals/average lines.
5. main: non-dict root and empty file exit 1, invalid --sort-by exits 2 via
   argparse, --json with empty health, --json schema plus 120-char truncation,
   --sort-by end-to-end ordering, and the unhandled directory path
   (IsADirectoryError, a finding not fixed).

Characterization tests pin current unguarded behavior for malformed inputs and
non-finite values; they are findings, not fixes.
"""

from __future__ import annotations

import json
import math
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "tools"))

import oak_provider_latency_probe as tool_mod
from oak_provider_latency_probe import (
    format_table,
    load_state,
    main,
    probe_providers,
)

FIXED_NOW = 1000.0


@pytest.fixture(autouse=True)
def _fixed_time(monkeypatch):
    """Freeze the clock so cooldown assertions are exact and deterministic."""
    monkeypatch.setattr(tool_mod.time, "time", lambda: FIXED_NOW)


def _provider(**overrides):
    """A full provider state entry with defaults, so overrides stay explicit."""
    base = {
        "ewma_latency_ms": 10.0,
        "state": "CLOSED",
        "total_429s": 0,
        "total_errors": 0,
        "total_requests": 0,
        "total_successes": 0,
        "tokens": 0.0,
        "consecutive_failures": 0,
        "open_until_ts": 0.0,
        "last_error": "",
    }
    base.update(overrides)
    return base


def _one(**overrides):
    return probe_providers({"health": {"p": _provider(**overrides)}})[0]


def _state(**providers):
    return {"health": providers}


def _rows(table):
    """Data rows of the human table, in order, without header/total/detail lines."""
    rows = []
    for line in table.splitlines():
        parts = line.split()
        if len(parts) == 9 and parts[0] != "Provider" and not parts[0].startswith(
            ("Total:", "Average")
        ):
            rows.append(parts[0])
    return rows


# ---------------------------------------------------------------------------
# 1. load_state: non-dict roots and malformed files
# ---------------------------------------------------------------------------


class TestLoadStateRoots:
    @pytest.mark.parametrize(
        "content",
        ["null", "123", "3.5", "true", "false", '"just a string"'],
    )
    def test_non_dict_json_roots_raise_value_error(self, tmp_path, content):
        path = tmp_path / "state.json"
        path.write_text(content)
        with pytest.raises(ValueError, match="not a JSON object"):
            load_state(path)

    def test_empty_file_raises_json_decode_error(self, tmp_path):
        path = tmp_path / "empty.json"
        path.write_text("")
        with pytest.raises(json.JSONDecodeError):
            load_state(path)

    def test_whitespace_only_file_raises_json_decode_error(self, tmp_path):
        path = tmp_path / "ws.json"
        path.write_text("   \n\t\n")
        with pytest.raises(json.JSONDecodeError):
            load_state(path)

    def test_non_utf8_bytes_raise_unicode_decode_error(self, tmp_path):
        path = tmp_path / "binary.json"
        path.write_bytes(b"\xff\xfe\x00not utf-8")
        with pytest.raises(UnicodeDecodeError):
            load_state(path)

    def test_directory_path_raises_isadirectoryerror(self, tmp_path):
        with pytest.raises(IsADirectoryError):
            load_state(tmp_path)

    def test_valid_object_with_extra_keys_is_returned(self, tmp_path):
        path = tmp_path / "state.json"
        path.write_text(
            json.dumps({"health": {}, "schema_version": 3, "note": "keep me"})
        )
        data = load_state(path)
        assert data["schema_version"] == 3
        assert data["note"] == "keep me"
        assert data["health"] == {}


# ---------------------------------------------------------------------------
# 2. probe_providers: schema, coercion, rate BVA, errors, non-finite
# ---------------------------------------------------------------------------


class TestProbeProvidersSchemaAndErrors:
    def test_output_schema_exact_key_set(self):
        row = _one(ewma_latency_ms=1.0, extra="ignored")
        # The extra state key must not leak into the output row.
        assert set(row) == {
            "provider_id",
            "state",
            "ewma_latency_ms",
            "total_requests",
            "total_successes",
            "total_errors",
            "total_429s",
            "success_rate",
            "tokens",
            "consecutive_failures",
            "cooldown_remaining_sec",
            "last_error",
        }

    @pytest.mark.parametrize("state", [{}, {"health": {}}])
    def test_missing_or_empty_health_returns_empty(self, state):
        assert probe_providers(state) == []

    @pytest.mark.parametrize("health", [None, [], "text", 5])
    def test_non_dict_health_raises_attribute_error(self, health):
        # Finding: no type check before health.items(); malformed input
        # raises AttributeError instead of returning an empty table.
        with pytest.raises(AttributeError):
            probe_providers({"health": health})

    @pytest.mark.parametrize("entry", ["x", 5, None, [1]])
    def test_non_dict_provider_entry_raises_attribute_error(self, entry):
        # Finding: same unguarded h.get() on a malformed provider entry.
        with pytest.raises(AttributeError):
            probe_providers({"health": {"p": entry}})

    def test_non_numeric_ewma_string_raises_value_error(self):
        # Finding: float() is unguarded; a bad string aborts the whole probe.
        with pytest.raises(ValueError):
            probe_providers({"health": {"p": {"ewma_latency_ms": "abc"}}})

    def test_non_numeric_count_string_raises_value_error(self):
        with pytest.raises(ValueError):
            probe_providers({"health": {"p": {"total_requests": "many"}}})


class TestProbeProvidersCoercionAndRounding:
    def test_numeric_strings_coerce_for_counts_and_tokens(self):
        row = _one(
            ewma_latency_ms="42.5",
            total_requests="100",
            total_successes="96",
            total_429s="3",
            total_errors="1",
            tokens="10.5",
        )
        assert row["ewma_latency_ms"] == 42.5
        assert row["total_requests"] == 100
        assert row["total_successes"] == 96
        assert row["total_429s"] == 3
        assert row["total_errors"] == 1
        assert row["tokens"] == 10.5
        assert row["success_rate"] == 0.96

    def test_zero_padded_string_count_is_parsed(self):
        assert _one(total_requests="007", total_successes="7")["total_requests"] == 7

    def test_float_counts_truncate_toward_zero(self):
        row = _one(total_requests=100.9, total_successes=99.9)
        assert row["total_requests"] == 100
        assert row["total_successes"] == 99
        assert row["success_rate"] == 0.99

    @pytest.mark.parametrize(
        "overrides,expected",
        [
            ({"total_requests": 0, "total_successes": 0}, 0.0),
            ({"total_requests": 100, "total_successes": 0}, 0.0),
            ({"total_requests": 100, "total_successes": 100}, 1.0),
            ({"total_requests": 100, "total_successes": 200}, 2.0),
            ({"total_requests": -5, "total_successes": 1}, 0.0),
            ({"total_requests": 10 ** 18, "total_successes": 10 ** 18}, 1.0),
        ],
    )
    def test_success_rate_boundaries_and_unclamped_overcount(self, overrides, expected):
        # Findings: successes > requests yields 2.0 and negative requests fall
        # to the 0.0 guard; neither is clamped or rejected.
        assert _one(**overrides)["success_rate"] == expected

    def test_success_rate_rounds_to_four_decimals(self):
        assert _one(total_requests=3, total_successes=1)["success_rate"] == 0.3333
        assert _one(total_requests=8, total_successes=1)["success_rate"] == 0.125

    def test_ewma_rounds_to_two_decimals(self):
        assert _one(ewma_latency_ms=12.3456)["ewma_latency_ms"] == 12.35
        assert _one(ewma_latency_ms=0.001)["ewma_latency_ms"] == 0.0

    def test_tokens_round_to_two_decimals(self):
        assert _one(tokens=1.23456)["tokens"] == 1.23
        assert _one(tokens=0.001)["tokens"] == 0.0

    def test_negative_tokens_preserved(self):
        assert _one(tokens=-2.5)["tokens"] == -2.5

    def test_non_finite_ewma_passthrough(self):
        nan_row = _one(ewma_latency_ms=float("nan"))
        inf_row = _one(ewma_latency_ms=float("inf"))
        neg_inf_row = _one(ewma_latency_ms=float("-inf"))
        assert math.isnan(nan_row["ewma_latency_ms"])
        assert inf_row["ewma_latency_ms"] == float("inf")
        assert neg_inf_row["ewma_latency_ms"] == float("-inf")

    def test_state_non_string_is_coerced(self):
        # str() conversion: an integer state becomes "3", so it is not OPEN.
        assert _one(state=3)["state"] == "3"

    def test_last_error_non_string_is_stringified(self):
        assert _one(last_error=123)["last_error"] == "123"

    @pytest.mark.parametrize("length", [0, 1, 119, 120, 121, 130])
    def test_last_error_truncation_off_by_one(self, length):
        text = "e" * length
        row = _one(last_error=text)
        assert len(row["last_error"]) == min(length, 120)
        assert row["last_error"] == text[:120]


class TestProbeProvidersCooldownBoundaries:
    @pytest.mark.parametrize(
        "overrides,expected",
        [
            ({"state": "OPEN", "open_until_ts": 1030}, 30.0),
            ({"state": "OPEN", "open_until_ts": 1000}, 0.0),
            ({"state": "OPEN", "open_until_ts": 999}, 0.0),
            ({"state": "OPEN", "open_until_ts": 0}, 0.0),
            ({"state": "CLOSED", "open_until_ts": 1030}, 0.0),
            ({"state": "OPEN", "open_until_ts": "1030"}, 30.0),
            ({"state": "OPEN", "open_until_ts": 1030.5}, 30.5),
            ({"state": "OPEN", "open_until_ts": 1029.999}, 30.0),
        ],
    )
    def test_cooldown_boundaries(self, overrides, expected):
        row = _one(**overrides)
        assert row["cooldown_remaining_sec"] == expected

    def test_cooldown_non_finite_open_until(self):
        # nan fails the `> 0` guard and collapses to 0.0; inf stays inf.
        nan_row = _one(state="OPEN", open_until_ts=float("nan"))
        inf_row = _one(state="OPEN", open_until_ts=float("inf"))
        assert nan_row["cooldown_remaining_sec"] == 0.0
        assert inf_row["cooldown_remaining_sec"] == float("inf")


# ---------------------------------------------------------------------------
# 3. format_table: all sort keys, ties, unknown keys, details, display
# ---------------------------------------------------------------------------


def _sort_providers():
    """Five providers with distinct values on every sortable column."""
    state = {
        "health": {
            "p1": _provider(ewma_latency_ms=30, total_requests=100, total_successes=90,
                            total_429s=5, total_errors=2, tokens=1.5),
            "p2": _provider(ewma_latency_ms=10, total_requests=200, total_successes=40,
                            total_429s=1, total_errors=7, tokens=9.5),
            "p3": _provider(ewma_latency_ms=20, total_requests=300, total_successes=150,
                            total_429s=3, total_errors=4, tokens=5.5),
            "p4": _provider(ewma_latency_ms=40, total_requests=400, total_successes=400,
                            total_429s=2, total_errors=1, tokens=0.5),
            "p5": _provider(ewma_latency_ms=50, total_requests=4, total_successes=3,
                            total_429s=9, total_errors=0, tokens=7.5),
        }
    }
    return probe_providers(state)


class TestFormatTableSorting:
    @pytest.mark.parametrize(
        "sort_by,expected",
        [
            ("provider_id", ["p1", "p2", "p3", "p4", "p5"]),
            ("ewma_latency_ms", ["p2", "p3", "p1", "p4", "p5"]),
            ("total_requests", ["p5", "p1", "p2", "p3", "p4"]),
            ("total_429s", ["p2", "p4", "p3", "p1", "p5"]),
            ("total_errors", ["p5", "p4", "p1", "p3", "p2"]),
            ("tokens", ["p4", "p1", "p3", "p5", "p2"]),
            ("success_rate", ["p2", "p3", "p5", "p1", "p4"]),
        ],
    )
    def test_sort_by_each_cli_choice_is_ascending(self, sort_by, expected):
        rows = _rows(format_table(_sort_providers(), sort_by=sort_by))
        assert rows == expected

    def test_ties_are_stable_in_input_order(self):
        providers = probe_providers(
            _state(
                p_z=_provider(ewma_latency_ms=5),
                p_a=_provider(ewma_latency_ms=5),
                p_m=_provider(ewma_latency_ms=5),
            )
        )
        assert _rows(format_table(providers)) == ["p_z", "p_a", "p_m"]

    def test_unknown_sort_key_falls_back_to_stable_input_order(self):
        providers = _sort_providers()
        assert _rows(format_table(providers, sort_by="nonexistent")) == [
            "p1",
            "p2",
            "p3",
            "p4",
            "p5",
        ]


class TestFormatTableDisplayAndDetails:
    def test_cooldown_dash_vs_numeric(self):
        providers = probe_providers(
            _state(
                zero=_provider(state="CLOSED", open_until_ts=0),
                open=_provider(state="OPEN", open_until_ts=1030),
            )
        )
        table = format_table(providers)
        by_id = {}
        for line in table.splitlines():
            parts = line.split()
            if len(parts) == 9 and parts[0] in ("zero", "open"):
                by_id[parts[0]] = parts[-1]
        assert by_id["zero"] == "-"
        assert by_id["open"] == "30.0"

    def test_last_error_detail_only_when_non_empty(self):
        clean = format_table(probe_providers(_state(clean=_provider())))
        assert "last_error:" not in clean

        mixed = format_table(
            probe_providers(
                _state(clean=_provider(), dirty=_provider(last_error="boom"))
            )
        )
        assert "\ndirty last_error: boom" in mixed
        # The clean provider still has no detail line of its own.
        assert "\nclean last_error:" not in mixed

    def test_last_error_detail_shows_truncated_120_chars(self):
        providers = probe_providers(
            _state(p1=_provider(last_error="e" * 150))
        )
        table = format_table(providers)
        detail = [ln for ln in table.splitlines() if ln.startswith("p1 last_error:")]
        assert len(detail) == 1
        assert len(detail[0]) == len("p1 last_error: ") + 120
        assert detail[0].endswith("e" * 120)

    def test_long_provider_id_not_truncated(self):
        long_id = "x" * 40
        table = format_table(probe_providers(_state(**{long_id: _provider()})))
        assert long_id in table
        # The 28-wide column does not truncate; the id overflows the row.
        assert any(ln.split()[0] == long_id for ln in table.splitlines() if len(ln.split()) == 9)

    def test_empty_table_totals_and_average(self):
        table = format_table([])
        assert "Total: 0 providers, 0 requests, 0 429s, 0 errors" in table
        assert "Average EWMA latency: 0.0 ms" in table


# ---------------------------------------------------------------------------
# 4. main / CLI: exit codes, JSON schema, sorting end to end
# ---------------------------------------------------------------------------


def _write(tmp_path, name, payload):
    path = tmp_path / name
    path.write_text(payload)
    return path


class TestMainExitCodesAndJson:
    @pytest.mark.parametrize("payload", ["[1,2,3]", '"str"', "123", "null", "true"])
    def test_non_dict_json_root_exits_1(self, tmp_path, monkeypatch, capsys, payload):
        path = _write(tmp_path, "state.json", payload)
        monkeypatch.setattr(sys, "argv", ["probe", "--state", str(path)])
        assert main() == 1
        assert "Error parsing state" in capsys.readouterr().err

    def test_empty_file_exits_1(self, tmp_path, monkeypatch, capsys):
        path = _write(tmp_path, "empty.json", "")
        monkeypatch.setattr(sys, "argv", ["probe", "--state", str(path)])
        assert main() == 1
        assert "Error parsing state" in capsys.readouterr().err

    def test_invalid_sort_by_exits_2(self, tmp_path, monkeypatch, capsys):
        path = _write(tmp_path, "state.json", json.dumps({"health": {}}))
        monkeypatch.setattr(
            sys, "argv", ["probe", "--state", str(path), "--sort-by", "bogus"]
        )
        with pytest.raises(SystemExit) as exc:
            main()
        assert exc.value.code == 2
        assert "invalid choice" in capsys.readouterr().err

    def test_json_empty_health(self, tmp_path, monkeypatch, capsys):
        path = _write(tmp_path, "state.json", json.dumps({"health": {}}))
        monkeypatch.setattr(
            sys, "argv", ["probe", "--state", str(path), "--json"]
        )
        assert main() == 0
        assert json.loads(capsys.readouterr().out) == {
            "providers": [],
            "count": 0,
        }

    def test_json_schema_and_last_error_truncation(self, tmp_path, monkeypatch, capsys):
        path = _write(
            tmp_path,
            "state.json",
            json.dumps({"health": {"p1": _provider(last_error="e" * 150)}}),
        )
        monkeypatch.setattr(
            sys, "argv", ["probe", "--state", str(path), "--json"]
        )
        assert main() == 0
        data = json.loads(capsys.readouterr().out)
        assert data["count"] == 1
        assert len(data["providers"]) == 1
        row = data["providers"][0]
        assert set(row) == {
            "provider_id",
            "state",
            "ewma_latency_ms",
            "total_requests",
            "total_successes",
            "total_errors",
            "total_429s",
            "success_rate",
            "tokens",
            "consecutive_failures",
            "cooldown_remaining_sec",
            "last_error",
        }
        assert len(row["last_error"]) == 120

    def test_sort_by_total_requests_end_to_end(self, tmp_path, monkeypatch, capsys):
        path = _write(
            tmp_path,
            "state.json",
            json.dumps(
                {
                    "health": {
                        "p_a": _provider(total_requests=300),
                        "p_b": _provider(total_requests=10),
                        "p_c": _provider(total_requests=20),
                    }
                }
            ),
        )
        monkeypatch.setattr(
            sys,
            "argv",
            ["probe", "--state", str(path), "--sort-by", "total_requests"],
        )
        assert main() == 0
        assert _rows(capsys.readouterr().out) == ["p_b", "p_c", "p_a"]

    def test_directory_state_path_unhandled_raises(self, tmp_path, monkeypatch):
        # Finding: main does not catch IsADirectoryError (an OSError, not
        # FileNotFoundError/ValueError), so a directory exits with a traceback.
        monkeypatch.setattr(sys, "argv", ["probe", "--state", str(tmp_path)])
        with pytest.raises(IsADirectoryError):
            main()