#!/usr/bin/env python3
"""GAP109-11: DRY-only edge audit of tools/oak_circuit_monitor.py.

The existing suite (tests/test_oak_circuit_breaker_states.py) covers
load_state missing/invalid/not-dict/valid, summary healthy/halted/stale/
brier/wilson/config/reason truncation, audit empty/single/sorted/halted/
stale/total, and format basic/empty. This file adds only the edges those
leave open: non-finite and invalid inputs, strict boundary/EP cases, type
laxness, and the CLI main().

Filled gaps (each test names the edge):
  * load_state: str path (AttributeError), directory (IsADirectoryError),
    empty file (JSONDecodeError), JSON scalars (ValueError) - and why main()
    crashes for --provider (it passes a str into a Path-only loader).
  * circuit_breaker_summary: empty snapshot defaults; n=0/-1/0.9 fail open
    while True/10.5 are accepted as numbers; n="10"/None raise TypeError;
    rolling_brier nan fails open while inf halts; negative brier is not
    clamped; ""/None/"0.1" raise TypeError; invalid/empty/int/datetime
    halt_started_at is stale while None is not; halt_reason None/0 becomes
    "" while int raises TypeError; config None/snap None/list raise
    AttributeError; stale-threshold strict > boundary plus 0/-1/inf/nan
    semantics under a frozen clock.
  * audit_circuit_state: missing health is an empty report; health None/list
    or non-dict provider entries raise; provider {} uses defaults and counts
    as halted; n=True totals 1, n=nan makes total_records nan, n="10"
    raises TypeError; totals pass through bool/str; updated_at missing/0 is
    0.0, T+5 is -5.0, True is T-1, and str raises TypeError; halted_count
    uses truthiness ("false" -> 0, 0/None -> 1); mixed int/str provider keys
    raise TypeError on sort; stale_threshold inf/nan -> 0 stale; mono
    providers pass a list through.
  * format_text_report: a 60-char id and a 250-char reason (summary-capped
    to 200) are not truncated in the detail; nan/inf brier print literally;
    an integer provider id renders.
  * main/CLI: JSON default is sorted/valid with state_path/totals/stale;
    text default; empty object -> 0 providers; missing/non-dict default
    returns 1 with stderr; --provider is treated as a path and raises
    AttributeError (documented CLI defect, pinned); --provider "" falls back
    to the default; --stale-threshold 0/-1 mark the old halt stale while
    inf/nan do not; an invalid threshold exits 2; the subprocess form exits
    1 with the AttributeError traceback.

Pins of current behavior. No production edits, no live orders/network/keys.
"""

import json
import math
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

import tools.oak_circuit_monitor as m
from tools.oak_circuit_monitor import (
    audit_circuit_state,
    circuit_breaker_summary,
    format_text_report,
    load_state,
    main,
)

FROZEN_NOW = 1_800_000_000.0


class _FrozenClock:
    def __init__(self, now):
        self._now = now

    def time(self):
        return self._now


def _freeze_clock(monkeypatch, now=FROZEN_NOW):
    monkeypatch.setattr(m, "time", _FrozenClock(now))


def _iso(ts):
    return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat()


def _snap(**overrides):
    snap = {
        "n": 0,
        "rolling_brier": 0.0,
        "state": "HEALTHY",
        "halt_started_at": None,
        "halt_expired": True,
        "halt_reason": "",
        "probe_active": False,
        "probe_outcomes_since_hal": 0,
        "config": {},
    }
    snap.update(overrides)
    return snap


def _summary(threshold=300.0, **overrides):
    return circuit_breaker_summary(_snap(**overrides), threshold)


def _provider(**overrides):
    summary = _summary(**overrides)
    for key in ("is_stale", "brier_halts", "wilson_floor_halts"):
        if key in overrides:
            summary[key] = overrides[key]
    summary["provider_id"] = overrides.get("provider_id", "p")
    summary["open_until_ts"] = overrides.get("open_until_ts", 0.0)
    summary["total_requests"] = overrides.get("total_requests", 0)
    summary["total_successes"] = overrides.get("total_successes", 0)
    summary["total_errors"] = overrides.get("total_errors", 0)
    summary["total_429s"] = overrides.get("total_429s", 0)
    return summary


def _audit_state(providers, updated_at=None, mono=None):
    state = {"health": providers}
    if updated_at is not None:
        state["updated_at"] = updated_at
    if mono is not None:
        state["permanent_mono_providers"] = mono
    return state


def _run_main(monkeypatch, capsys, argv, default_path):
    monkeypatch.setattr(m, "DEFAULT_STATE_PATH", Path(default_path))
    monkeypatch.setattr(sys, "argv", ["oak_circuit_monitor.py", *argv])
    try:
        rc = main()
    except SystemExit as exc:
        rc = exc.code
    out, err = capsys.readouterr()
    return rc, out, err


@pytest.fixture
def state_file(tmp_path):
    path = tmp_path / "state.json"
    path.write_text(json.dumps({
        "health": {
            "zeta": {
                "circuit_breaker_snapshot": _snap(
                    n=3,
                    rolling_brier=0.2,
                    state="HALTED",
                    halt_expired=False,
                    halt_reason="z",
                    halt_started_at="2024-01-01T00:00:00+00:00",
                ),
                "open_until_ts": 0.0,
                "total_requests": 10,
                "total_successes": 7,
                "total_errors": 3,
                "total_429s": 0,
            },
            "alpha": {
                "circuit_breaker_snapshot": _snap(n=1),
                "open_until_ts": 0.0,
                "total_requests": 1,
                "total_successes": 1,
                "total_errors": 0,
                "total_429s": 0,
            },
        },
        "cursor": 9,
        "updated_at": time.time(),
        "permanent_mono_providers": {"k": "v"},
    }))
    return path


class TestLoadStateEdges:
    def test_load_state_string_path_raises_attribute_error(self, tmp_path):
        # main() passes a str here for --provider; load_state is Path-only.
        path = tmp_path / "state.json"
        path.write_text("{}")
        with pytest.raises(AttributeError):
            load_state(str(path))

    def test_load_state_directory_raises_isadirectory_error(self, tmp_path):
        with pytest.raises(IsADirectoryError):
            load_state(tmp_path)

    def test_load_state_empty_file_raises_json_decode_error(self, tmp_path):
        path = tmp_path / "empty.json"
        path.write_text("")
        with pytest.raises(json.JSONDecodeError):
            load_state(path)

    @pytest.mark.parametrize("payload", ["null", "5", "true", '"x"'])
    def test_load_state_json_scalar_raises_value_error(self, tmp_path, payload):
        path = tmp_path / "scalar.json"
        path.write_text(payload)
        with pytest.raises(ValueError):
            load_state(path)


class TestSummaryNonFiniteAndTypeEdges:
    def test_empty_snapshot_defaults(self):
        result = circuit_breaker_summary({}, 300.0)
        assert result["n"] == 0
        assert result["rolling_brier"] == 0.0
        assert result["state"] == "HEALTHY"
        assert result["halt_started_at"] is None
        assert result["halt_expired"] is False
        assert result["halt_reason"] == ""
        assert result["probe_active"] is False
        assert result["probe_outcomes_since_hal"] == 0
        assert result["is_stale"] is False
        assert result["brier_halts"] is False
        assert result["wilson_floor_halts"] is False
        assert result["config_snapshot"] == {
            "BRIER_HALT_THRESHOLD": 0.1,
            "CAL_BRIER_MIN_SAMPLES": 1,
            "WR_FLOOR": 0.3,
            "WR_MIN_SAMPLES": 5,
            "CAL_HALT_MINUTES": 60,
        }

    def test_zero_negative_and_sub_one_samples_fail_open(self):
        config = {"CAL_BRIER_MIN_SAMPLES": 1}
        for n in (0, -1, 0.9):
            assert _summary(n=n, rolling_brier=0.25, config=config)[
                "brier_halts"] is False

    def test_bool_and_float_sample_counts_are_treated_as_numbers(self):
        config = {"CAL_BRIER_MIN_SAMPLES": 1}
        assert _summary(n=True, rolling_brier=0.25, config=config)[
            "brier_halts"] is True
        assert _summary(n=10.5, rolling_brier=0.25, config=config)[
            "brier_halts"] is True

    @pytest.mark.parametrize("n", ["10", None])
    def test_non_numeric_sample_count_raises_type_error(self, n):
        with pytest.raises(TypeError):
            _summary(n=n, rolling_brier=0.25,
                     config={"CAL_BRIER_MIN_SAMPLES": 1})

    def test_nan_rolling_brier_fails_open_but_infinite_triggers_halt(self):
        nan_result = _summary(n=10, rolling_brier=float("nan"),
                             config={"CAL_BRIER_MIN_SAMPLES": 1})
        assert nan_result["brier_halts"] is False
        assert math.isnan(nan_result["rolling_brier"])
        inf_result = _summary(n=10, rolling_brier=float("inf"),
                             config={"CAL_BRIER_MIN_SAMPLES": 1})
        assert inf_result["brier_halts"] is True
        assert math.isinf(inf_result["rolling_brier"])

    def test_negative_rolling_brier_is_not_clamped(self):
        result = _summary(n=10, rolling_brier=-0.5,
                         config={"CAL_BRIER_MIN_SAMPLES": 1})
        assert result["rolling_brier"] == pytest.approx(-0.5)
        assert result["brier_halts"] is False

    @pytest.mark.parametrize("brier", ["", None, "0.1"])
    def test_non_string_rolling_brier_raises_type_error(self, brier):
        with pytest.raises(TypeError):
            _summary(n=10, rolling_brier=brier,
                     config={"CAL_BRIER_MIN_SAMPLES": 1})

    @pytest.mark.parametrize(
        "started",
        ["not-a-date", 123, "", datetime(2020, 1, 1, tzinfo=timezone.utc)],
    )
    def test_invalid_or_empty_halt_start_is_treated_as_stale(self, started):
        result = _summary(state="HALTED", halt_started_at=started,
                         halt_expired=False, halt_reason="x")
        assert result["is_stale"] is True

    def test_missing_halt_start_is_not_stale(self):
        result = _summary(state="HALTED", halt_started_at=None,
                         halt_expired=False, halt_reason="x")
        assert result["is_stale"] is False

    @pytest.mark.parametrize("reason", [None, 0])
    def test_falsy_halt_reason_becomes_empty_string(self, reason):
        assert _summary(halt_reason=reason)["halt_reason"] == ""

    def test_non_string_halt_reason_raises_type_error(self):
        with pytest.raises(TypeError):
            _summary(halt_reason=123)

    def test_non_dict_config_or_snapshot_raises_attribute_error(self):
        with pytest.raises(AttributeError):
            _summary(config=None)
        with pytest.raises(AttributeError):
            circuit_breaker_summary(None, 300.0)
        with pytest.raises(AttributeError):
            circuit_breaker_summary([], 300.0)


class TestStaleThresholdEdges:
    def test_stale_boundary_is_strictly_greater_than(self, monkeypatch):
        _freeze_clock(monkeypatch)
        assert _summary(
            threshold=300.0, state="HALTED",
            halt_started_at=_iso(FROZEN_NOW - 300.0),
            halt_expired=False, halt_reason="x",
        )["is_stale"] is False
        assert _summary(
            threshold=300.0, state="HALTED",
            halt_started_at=_iso(FROZEN_NOW - 300.001),
            halt_expired=False, halt_reason="x",
        )["is_stale"] is True

    def test_stale_threshold_zero_and_negative(self, monkeypatch):
        _freeze_clock(monkeypatch)
        assert _summary(
            threshold=0.0, state="HALTED",
            halt_started_at=_iso(FROZEN_NOW),
            halt_expired=False, halt_reason="x",
        )["is_stale"] is False
        assert _summary(
            threshold=0.0, state="HALTED",
            halt_started_at=_iso(FROZEN_NOW - 0.5),
            halt_expired=False, halt_reason="x",
        )["is_stale"] is True
        assert _summary(
            threshold=-1.0, state="HALTED",
            halt_started_at=_iso(FROZEN_NOW),
            halt_expired=False, halt_reason="x",
        )["is_stale"] is True

    def test_stale_threshold_inf_and_nan_never_mark_stale(self, monkeypatch):
        _freeze_clock(monkeypatch)
        old = _iso(FROZEN_NOW - 10_000.0)
        for threshold in (float("inf"), float("nan")):
            assert _summary(
                threshold=threshold, state="HALTED",
                halt_started_at=old, halt_expired=False, halt_reason="x",
            )["is_stale"] is False


class TestAuditEdges:
    def test_missing_health_key_is_empty_report(self):
        result = audit_circuit_state({}, 300.0)
        assert result["provider_count"] == 0
        assert result["providers"] == []
        assert result["state_age_sec"] == 0.0

    @pytest.mark.parametrize("health", [None, []])
    def test_non_dict_health_raises_attribute_error(self, health):
        with pytest.raises(AttributeError):
            audit_circuit_state({"health": health}, 300.0)

    @pytest.mark.parametrize("entry", ["x", 5])
    def test_non_dict_provider_entry_raises_attribute_error(self, entry):
        with pytest.raises(AttributeError):
            audit_circuit_state(
                {"health": {"p": entry}, "updated_at": 0}, 300.0)

    def test_provider_missing_snapshot_uses_defaults_and_counts_as_halted(self):
        result = audit_circuit_state({"health": {"p": {}}, "updated_at": 0},
                                     300.0)
        provider = result["providers"][0]
        assert provider["n"] == 0
        assert provider["state"] == "HEALTHY"
        assert provider["halt_expired"] is False
        assert provider["is_stale"] is False
        assert provider["total_requests"] == 0
        assert result["halted_providers"] == 1
        assert result["total_records"] == 0

    def test_sample_counts_and_totals_pass_through_laxly(self):
        result = audit_circuit_state(_audit_state({
            "bool_n": {"circuit_breaker_snapshot": _snap(n=True)},
            "nan_n": {"circuit_breaker_snapshot": _snap(n=float("nan"))},
            "str_totals": {
                "circuit_breaker_snapshot": _snap(),
                "total_requests": "100",
                "total_successes": True,
            },
        }, updated_at=0), 300.0)
        by_id = {p["provider_id"]: p for p in result["providers"]}
        assert math.isnan(result["total_records"])
        assert by_id["bool_n"]["n"] is True
        assert by_id["str_totals"]["total_requests"] == "100"
        assert by_id["str_totals"]["total_successes"] is True

    def test_string_sample_count_raises_type_error(self):
        with pytest.raises(TypeError):
            audit_circuit_state(_audit_state({
                "p": {"circuit_breaker_snapshot": _snap(n="10")},
            }, updated_at=0), 300.0)

    def test_updated_at_age_rules(self, monkeypatch):
        _freeze_clock(monkeypatch)
        assert audit_circuit_state(
            {"health": {}, "updated_at": FROZEN_NOW - 100.0},
            300.0,
        )["state_age_sec"] == pytest.approx(100.0)
        assert audit_circuit_state(
            {"health": {}, "updated_at": FROZEN_NOW + 5.0},
            300.0,
        )["state_age_sec"] == pytest.approx(-5.0)
        assert audit_circuit_state({"health": {}}, 300.0)["state_age_sec"] == 0.0
        assert audit_circuit_state(
            {"health": {}, "updated_at": 0}, 300.0,
        )["state_age_sec"] == 0.0
        assert audit_circuit_state(
            {"health": {}, "updated_at": True}, 300.0,
        )["state_age_sec"] == pytest.approx(FROZEN_NOW - 1.0)

    def test_string_updated_at_raises_type_error(self, monkeypatch):
        _freeze_clock(monkeypatch)
        with pytest.raises(TypeError):
            audit_circuit_state(
                {"health": {}, "updated_at": "0"}, 300.0)

    def test_halted_count_uses_truthiness_of_halt_expired(self):
        def halted_count(value):
            result = audit_circuit_state(_audit_state({
                "p": {"circuit_breaker_snapshot": _snap(
                    state="HALTED", halt_expired=value, halt_started_at=None)},
            }, updated_at=0), 300.0)
            return result["halted_providers"]

        assert halted_count("false") == 0
        assert halted_count(0) == 1
        assert halted_count(None) == 1

    def test_mixed_provider_key_types_raise_type_error_on_sort(self):
        with pytest.raises(TypeError):
            audit_circuit_state(_audit_state({
                1: {"circuit_breaker_snapshot": _snap()},
                "a": {"circuit_breaker_snapshot": _snap()},
            }, updated_at=0), 300.0)

    def test_stale_threshold_inf_or_nan_counts_zero_stale(self, monkeypatch):
        _freeze_clock(monkeypatch)
        state = _audit_state({
            "p": {"circuit_breaker_snapshot": _snap(
                state="HALTED",
                halt_started_at=_iso(FROZEN_NOW - 10_000.0),
                halt_expired=False,
            )},
        }, updated_at=FROZEN_NOW)
        for threshold in (float("inf"), float("nan")):
            assert audit_circuit_state(state, threshold)["stale_halts"] == 0

    def test_permanent_mono_providers_pass_through_non_dict(self):
        result = audit_circuit_state(_audit_state(
            {}, updated_at=0, mono=["a"]), 300.0)
        assert result["permanent_mono_providers"] == ["a"]


class TestFormatTextReportEdges:
    def _report(self, providers):
        return {
            "audited_at": 1700000000.0,
            "state_age_sec": 0.0,
            "cursor": 0,
            "permanent_mono_providers": {},
            "provider_count": len(providers),
            "halted_providers": 0,
            "stale_halts": 0,
            "total_records": len(providers),
            "providers": providers,
        }

    def test_long_id_and_reason_are_not_truncated_in_detail(self):
        long_id = "x" * 60
        provider = _provider(
            provider_id=long_id,
            state="HALTED",
            n=3,
            rolling_brier=0.2,
            halt_expired=False,
            halt_reason="y" * 250,
            is_stale=True,
            brier_halts=True,
        )
        text = format_text_report(self._report([provider]))
        assert long_id in text
        assert "y" * 200 in text  # summary caps at 200; detail shows it fully
        assert "y" * 15 in text   # table column

    def test_nan_and_infinite_brier_print_literally(self):
        providers = [
            _provider(provider_id="nan", rolling_brier=float("nan"), n=10),
            _provider(provider_id="inf", rolling_brier=float("inf"), n=10),
        ]
        text = format_text_report(self._report(providers))
        assert "rolling_brier: nan" in text
        assert "rolling_brier: inf" in text

    def test_integer_provider_id_renders(self):
        text = format_text_report(self._report([
            _provider(provider_id=123, n=1, rolling_brier=0.1),
        ]))
        assert "123" in text


class TestCliMainEdges:
    def test_main_json_default_state_outputs_sorted_valid_json(
        self, monkeypatch, capsys, state_file,
    ):
        rc, out, err = _run_main(monkeypatch, capsys, ["--json"], state_file)
        assert rc == 0
        assert err == ""
        report = json.loads(out)
        assert report["state_path"] == str(state_file)
        assert report["cursor"] == 9
        assert report["provider_count"] == 2
        assert report["total_records"] == 4
        assert report["stale_halts"] == 1
        assert report["halted_providers"] == 1
        assert [p["provider_id"] for p in report["providers"]] == [
            "alpha", "zeta",
        ]
        zeta = report["providers"][1]
        assert zeta["is_stale"] is True
        assert zeta["brier_halts"] is True
        assert zeta["halt_expired"] is False

    def test_main_text_default_state_contains_summary(
        self, monkeypatch, capsys, state_file,
    ):
        rc, out, err = _run_main(monkeypatch, capsys, [], state_file)
        assert rc == 0
        assert "OAK Circuit Monitor Audit" in out
        assert "Providers: 2" in out
        assert "Cursor: 9" in out
        assert "alpha" in out and "zeta" in out
        assert "HALTED" in out

    def test_main_empty_object_state_reports_zero_providers(
        self, monkeypatch, capsys, tmp_path,
    ):
        path = tmp_path / "empty.json"
        path.write_text("{}")
        rc, out, err = _run_main(monkeypatch, capsys, ["--json"], path)
        assert rc == 0
        report = json.loads(out)
        assert report["provider_count"] == 0
        assert report["providers"] == []
        assert report["total_records"] == 0
        assert report["state_age_sec"] == 0.0
        assert report["state_path"] == str(path)

    def test_main_missing_state_returns_1_with_error(
        self, monkeypatch, capsys, tmp_path,
    ):
        rc, out, err = _run_main(
            monkeypatch, capsys, ["--json"], tmp_path / "missing.json",
        )
        assert rc == 1
        assert out == ""
        assert err.startswith("Error: State file not found:")

    def test_main_non_dict_state_returns_1_with_error(
        self, monkeypatch, capsys, tmp_path,
    ):
        path = tmp_path / "list.json"
        path.write_text("[1]")
        rc, out, err = _run_main(monkeypatch, capsys, ["--json"], path)
        assert rc == 1
        assert out == ""
        assert err.strip() == "Error: State file is not a JSON object"

    def test_main_provider_option_is_treated_as_path_and_raises_attribute_error(
        self, monkeypatch, capsys, state_file,
    ):
        # Documented defect: --provider is a str but load_state wants a Path,
        # so any provider id crashes instead of filtering. Pinned as-is.
        monkeypatch.setattr(m, "DEFAULT_STATE_PATH", state_file)
        monkeypatch.setattr(
            sys, "argv", ["oak_circuit_monitor.py", "--json", "--provider", "alpha"],
        )
        with pytest.raises(AttributeError, match="has no attribute 'exists'"):
            main()
        assert capsys.readouterr().err == ""

    def test_main_provider_empty_string_falls_back_to_default_state(
        self, monkeypatch, capsys, state_file,
    ):
        rc, out, err = _run_main(
            monkeypatch, capsys, ["--json", "--provider", ""], state_file,
        )
        assert rc == 0
        assert err == ""
        report = json.loads(out)
        assert report["state_path"] == str(state_file)
        assert report["provider_count"] == 2

    @pytest.mark.parametrize(
        ("threshold", "expected_stale"),
        [("0", True), ("-1", True), ("inf", False), ("nan", False)],
    )
    def test_main_stale_threshold_zero_inf_nan_change_stale_flags(
        self, monkeypatch, capsys, state_file, threshold, expected_stale,
    ):
        rc, out, err = _run_main(
            monkeypatch, capsys,
            ["--json", "--stale-threshold", threshold], state_file,
        )
        assert rc == 0
        assert err == ""
        report = json.loads(out)
        zeta = next(
            p for p in report["providers"] if p["provider_id"] == "zeta")
        assert zeta["is_stale"] is expected_stale
        assert report["stale_halts"] == (1 if expected_stale else 0)

    def test_main_invalid_stale_threshold_exits_2(
        self, monkeypatch, capsys, state_file,
    ):
        monkeypatch.setattr(m, "DEFAULT_STATE_PATH", state_file)
        monkeypatch.setattr(
            sys, "argv",
            ["oak_circuit_monitor.py", "--json", "--stale-threshold", "abc"],
        )
        with pytest.raises(SystemExit) as excinfo:
            main()
        assert excinfo.value.code == 2
        assert "invalid float value: 'abc'" in capsys.readouterr().err


def test_cli_subprocess_provider_option_exits_1_with_attribute_error():
    script = REPO_ROOT / "tools" / "oak_circuit_monitor.py"
    result = subprocess.run(
        [sys.executable, str(script), "--json", "--provider", "alpha"],
        capture_output=True,
        text=True,
        cwd=str(REPO_ROOT),
    )
    assert result.returncode == 1
    assert "AttributeError" in result.stderr
    assert "has no attribute 'exists'" in result.stderr
