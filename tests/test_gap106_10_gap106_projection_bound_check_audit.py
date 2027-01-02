"""GAP106-10 second-pass edge audit for tools/projection_bound_check.py.

Fills the edges tests/test_projection_bound_check.py and
tests/test_gap55_17_gap55_projection_bound_check.py leave open:

  * the --json output flag (ok/reasons/effective_per_trade_pct keys and its
    exit code 0 vs 3) - NOT covered by either existing file;
  * the stdin path `--claim -` (both a publishable and a refused claim);
  * the alternate key aliases `per_trade_bound` and `ratio_to_effective`;
  * the TOL boundary (a bound inside 1e-12 of the effective value is the
    production bound; just outside it is not, and refuses without a ratio);
  * malformed inputs: a non-numeric bound string, a non-numeric ratio string,
    and an empty claim object;
  * fail-closed CLI exit codes: a missing claim file and a malformed JSON claim
    must NOT exit 0.

Existing coverage that these do NOT duplicate: the five core fails() branches
(production publishable, relaxed-without-ratio refused, no-bound refused,
recomputes-and-flagged publishable, wrong-ratio refused) and the single
file-path exit-3 case in tests/test_projection_bound_check.py.

Pure/mocked fixtures. No live network, no keys, no services, no production
source edits. Effective per-trade value is pinned to 0.0018 (the production
value named in the tool docstring) for in-process assertions; subprocess pass
cases derive the effective from the subprocess itself so they cannot couple to
ambient config.

ASCII only.
"""
from __future__ import annotations

import io
import json
import subprocess
import sys
from pathlib import Path

import pytest

TOOL = Path(__file__).resolve().parents[1] / "tools" / "projection_bound_check.py"
sys.path.insert(0, str(TOOL.parent))

import projection_bound_check as pbc  # noqa: E402

EFFECTIVE = 0.0018  # production per-trade pct named in the tool docstring
TOL = 1e-12


@pytest.fixture(autouse=True)
def _pin_effective(monkeypatch):
    """Pin the in-process effective bound so TOL/alias assertions are exact."""
    import config
    monkeypatch.setattr(config, "PER_TRADE_PCT", EFFECTIVE)


def _run_main(claim, extra_args=()):
    """Run pbc.main in-process with the claim on stdin; return the exit code."""
    old = sys.stdin
    sys.stdin = io.StringIO(json.dumps(claim))
    try:
        return pbc.main(["--json", "--claim", "-", *extra_args])
    finally:
        sys.stdin = old


def _subprocess_effective() -> float:
    """Read the effective bound from the subprocess itself (never ambient).

    The probe refuses (exit 3) but still prints effective_per_trade_pct on
    stdout, so check=False and parse stdout; do not let the non-zero exit mask
    the value we need.
    """
    r = subprocess.run(
        [sys.executable, str(TOOL), "--json", "--claim", "-"],
        input="{}", capture_output=True, text=True,
    )
    return float(json.loads(r.stdout)["effective_per_trade_pct"])


# --- --json output contract -------------------------------------------------

def test_json_publishable_exit_0_via_main(capsys):
    assert _run_main({"per_trade_pct": EFFECTIVE}) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is True
    assert payload["reasons"] == []
    assert payload["effective_per_trade_pct"] == EFFECTIVE


def test_json_refused_exit_3_and_reports_reasons(capsys):
    assert _run_main({"per_trade_pct": 0.05}) == 3
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is False
    assert payload["reasons"] and payload["reasons"][0].startswith("MISSING bound_ratio")
    assert payload["effective_per_trade_pct"] == EFFECTIVE


def test_json_pass_non_json_mode_still_prints_pass(capsys):
    # non-json mode prints the human PASS line and exits 0
    old = sys.stdin
    sys.stdin = io.StringIO(json.dumps({"per_trade_pct": EFFECTIVE}))
    try:
        assert pbc.main(["--claim", "-"]) == 0
    finally:
        sys.stdin = old
    assert "PASS: this projection's per-trade bound is publishable" in capsys.readouterr().out


# --- stdin path (`--claim -`) ------------------------------------------------

def test_stdin_publishable_exit_0(capsys):
    assert _run_main({"per_trade_pct": EFFECTIVE}) == 0
    assert json.loads(capsys.readouterr().out)["ok"] is True


def test_stdin_refused_exit_3(capsys):
    assert _run_main({}) == 3
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is False
    assert "MISSING per_trade_pct" in payload["reasons"][0]


# --- alternate key aliases ----------------------------------------------------

def test_per_trade_bound_alias_is_honoured():
    """`per_trade_bound` is accepted as the bound key, not just per_trade_pct."""
    ok, reasons = pbc.fails({"per_trade_bound": EFFECTIVE})
    assert ok, reasons


def test_ratio_to_effective_alias_is_honoured():
    ok, reasons = pbc.fails({
        "per_trade_pct": 0.05,
        "ratio_to_effective": 0.05 / EFFECTIVE,
        "non_production_bound": True,
    })
    assert ok, reasons


# --- TOL boundary ------------------------------------------------------------

def test_bound_within_tol_of_effective_is_treated_as_production():
    """A bound inside 1e-12 of the effective value is the production bound."""
    ok, reasons = pbc.fails({"per_trade_pct": EFFECTIVE + 5e-13})
    assert ok, reasons


def test_bound_outside_tol_without_ratio_is_refused():
    """Just outside the tolerance is NOT the production bound and needs a ratio."""
    ok, reasons = pbc.fails({"per_trade_pct": EFFECTIVE + 1e-11})
    assert not ok
    assert any("MISSING bound_ratio" in r for r in reasons), reasons


def test_bound_equal_to_effective_ignores_a_wrong_stated_ratio():
    """When the bound equals the effective value the tool returns early; a stray
    stated ratio does not turn a production-bound projection into a refusal."""
    ok, reasons = pbc.fails({"per_trade_pct": EFFECTIVE, "bound_ratio": 999.0})
    assert ok, reasons


# --- malformed inputs ----------------------------------------------------------

def test_malformed_bound_string_is_refused_as_missing():
    """A non-numeric bound is not a bound at all - refused, not coerced."""
    ok, reasons = pbc.fails({"per_trade_pct": "0.05x"})
    assert not ok
    assert "MISSING per_trade_pct" in reasons[0], reasons


def test_malformed_ratio_string_is_refused_as_missing_ratio():
    ok, reasons = pbc.fails({
        "per_trade_pct": 0.05,
        "bound_ratio": "not-a-number",
        "non_production_bound": True,
    })
    assert not ok
    assert any("MISSING bound_ratio" in r for r in reasons), reasons


def test_empty_claim_is_refused():
    ok, reasons = pbc.fails({})
    assert not ok
    assert "MISSING per_trade_pct" in reasons[0]


def test_bound_none_is_refused_as_missing():
    ok, reasons = pbc.fails({"per_trade_pct": None})
    assert not ok
    assert "MISSING per_trade_pct" in reasons[0]


# --- fail-closed CLI exit codes (subprocess, effective-independent) -------------

def test_cli_missing_claim_file_does_not_exit_0(tmp_path):
    missing = tmp_path / "does_not_exist.json"
    r = subprocess.run([sys.executable, str(TOOL), "--claim", str(missing)],
                       capture_output=True, text=True)
    assert r.returncode != 0, "a missing claim must never be publishable"
    assert r.returncode != 0


def test_cli_malformed_json_does_not_exit_0(tmp_path):
    bad = tmp_path / "bad.json"
    bad.write_text("{not valid json")
    r = subprocess.run([sys.executable, str(TOOL), "--claim", str(bad)],
                       capture_output=True, text=True)
    assert r.returncode != 0, "a malformed claim must never be publishable"


def test_cli_stdin_refused_exit_3():
    r = subprocess.run(
        [sys.executable, str(TOOL), "--claim", "-"],
        input="{}", capture_output=True, text=True,
    )
    assert r.returncode == 3, r.stdout + r.stderr
    assert "NOT publishable" in r.stdout


def test_cli_subprocess_publishable_exit_0():
    """End-to-end subprocess pass: derive the effective from the subprocess and
    publish a claim that equals it (no coupling to ambient config)."""
    eff = _subprocess_effective()
    r = subprocess.run(
        [sys.executable, str(TOOL), "--json", "--claim", "-"],
        input=json.dumps({"per_trade_pct": eff}), capture_output=True, text=True,
    )
    assert r.returncode == 0, r.stdout + r.stderr
    payload = json.loads(r.stdout)
    assert payload["ok"] is True
    assert payload["reasons"] == []