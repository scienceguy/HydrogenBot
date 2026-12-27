"""Tests for tools/config_fingerprint.py - the ratcheted per-environment
fingerprint S-11 requires, and the mechanical gate AGENTS.md 11b(a)+(d) lacked.

Each test builds a throwaway environment file in tmp_path and a throwaway
reference beside it, so the repo's real reference is never modified and the
repo's real config is only READ.
"""

import subprocess
import sys
from pathlib import Path

import pytest

TOOL = Path(__file__).resolve().parents[1] / "tools" / "config_fingerprint.py"
sys.path.insert(0, str(TOOL.parent))

import config_fingerprint as cf  # noqa: E402

import config  # noqa: E402


def _env(tmp_path, **kv):
    p = tmp_path / "captured.env"
    p.write_text("".join("%s=%s\n" % (k, v) for k, v in kv.items()))
    return p


def _ref(tmp_path, rows):
    p = tmp_path / "refs.tsv"
    p.write_text("env\tkey\tvalue\n" + "".join(rows))
    return p


def _full_ref(tmp_path, env="dry", **overrides):
    """A COMPLETE reference for one environment: every tracked key that exists in
    config, at its current value, with `overrides` applied.

    MEASURED need: a one-row reference makes every OTHER tracked key "UNTRACKED",
    and the ratchet refuses an untracked key by design. So a test that only cares
    about one key must still carry the rest, exactly as the repo's real reference
    does - otherwise it asserts against a reference that could not exist.
    """
    import config
    rows = []
    for name, _ in cf.TRACKED:
        if not cf._exists_in_config(name):
            continue
        value = overrides.get(name, getattr(config, name))
        rows.append("%s\t%s\t%r\n" % (env, name, value))
    return _ref(tmp_path, rows)


def test_fingerprint_is_canonical_and_stable():
    """Key order is the TRACKED order, not alphabetical, so a diff between two
    runs of the same environment is EMPTY and a diff between environments shows
    only the keys that differ."""
    a = cf.fingerprint().splitlines()
    b = cf.fingerprint().splitlines()
    assert a == b, "the fingerprint is not stable across calls"
    names = [line.split()[0] for line in a if line.split()]
    tracked = [n for n, _ in cf.TRACKED]
    assert [n for n in names if n in tracked] == [n for n in tracked if n in names]


def test_secrets_are_reduced_to_set_missing_never_a_value(tmp_path):
    # A secret-bearing NAME, not just any name: the redactor reduces keys whose
    # name carries KEY/SECRET/TOKEN/PASSWORD. PAPER_KILL_SWITCH does not, so it is
    # correctly not redacted at all - which is why this test uses a name that does.
    p = _env(tmp_path, SUPERBOT_GATE_KEY="supersecretvalue", PAPER_KILL_KEY="")
    red = cf._redacted(p)
    assert red.get("SUPERBOT_GATE_KEY") == "set"
    assert red.get("PAPER_KILL_KEY") == "missing"
    assert "supersecretvalue" not in repr(red)


def test_a_new_key_in_a_live_environment_is_refused(tmp_path):
    """AGENTS.md 11b(a): a dry-only knob in a live environment is a parity break,
    so the checker refuses it rather than adding it to the reference."""
    p = _env(tmp_path, PAPER_DRAWDOWN_HALT_PCT=0.9)
    ref = _ref(tmp_path, ["live\tPER_TRADE_PCT\t0.0018\n"])
    rc, reasons = cf.check("live", p, ref)
    assert rc != 0
    assert any("PARITY BREAK" in r for r in reasons), reasons


def test_a_relaxation_is_refused_by_the_ratchet(tmp_path, monkeypatch):
    """A cap that went UP is a relaxation; the reference may only tighten."""
    monkeypatch.setattr(config, "PER_TRADE_PCT", 0.0018)
    p = _env(tmp_path, PER_TRADE_PCT=0.005)
    ref = _full_ref(tmp_path)
    rc, reasons = cf.check("dry", p, ref)
    assert rc == 1
    assert any("RATCHET VIOLATION" in r for r in reasons), reasons


def test_a_tightening_is_permitted_and_named(tmp_path):
    p = _env(tmp_path, PER_TRADE_PCT=0.0009)
    ref = _full_ref(tmp_path)
    rc, reasons = cf.check("dry", p, ref)
    assert rc == 0, reasons
    assert any("TIGHTENED" in r and "recorded reason" in r for r in reasons), reasons


def test_a_floor_that_went_down_is_the_relaxation(tmp_path, monkeypatch):
    """MIN_EV_EDGE_PCT is floor-shaped: HIGHER is tighter, so lower is the
    relaxation. The direction is per-key, which is the whole subtlety of a
    ratchet over mixed-shape keys."""
    monkeypatch.setattr(config, "MIN_EV_EDGE_PCT", 0.05)
    p = _env(tmp_path, MIN_EV_EDGE_PCT=0.03)
    ref = _full_ref(tmp_path)
    rc, reasons = cf.check("dry", p, ref)
    assert rc == 1
    assert any("RATCHET VIOLATION" in r for r in reasons), reasons


def test_no_reference_row_refuses_rather_than_passing(tmp_path):
    """Comparing against nothing must not read as parity."""
    p = _env(tmp_path, PER_TRADE_PCT=0.0018)
    ref = _ref(tmp_path, [])
    rc, reasons = cf.check("dry", p, ref)
    assert rc == 2
    assert "refusing to compare against nothing" in reasons[0]


def test_regen_never_writes_and_only_tightens(tmp_path):
    """The proposed row moves toward strict; the file it came from is untouched."""
    p = _env(tmp_path, PER_TRADE_PCT=0.005, MIN_EV_EDGE_PCT=0.09)
    ref = _ref(tmp_path, ["dry\tPER_TRADE_PCT\t0.0018\n",
                          "dry\tMIN_EV_EDGE_PCT\t0.05\n"])
    before = ref.read_text()
    out = cf.regen("dry", p, ref)
    assert ref.read_text() == before, "regen wrote to the reference"
    assert "PROPOSED (NOT WRITTEN)" in out
    # the cap keeps the OLD (stricter) value; the floor keeps the NEW (stricter)
    assert "dry\tPER_TRADE_PCT\t0.0018" in out
    assert "dry\tMIN_EV_EDGE_PCT\t0.09" in out


def test_a_key_absent_from_config_is_not_a_refusal(tmp_path):
    """AGENTS.md 11b's list names two keys this repo does not carry as globals;
    refusing on a name the repo never had is the false-positive class."""
    p = _env(tmp_path)
    ref = _full_ref(tmp_path)
    rc, reasons = cf.check("dry", p, ref)
    assert rc == 0, reasons
    assert not any("UNTRACKED" in r for r in reasons), reasons


def test_the_repo_reference_itself_passes_its_own_check(tmp_path):
    """The shipped reference must describe the repo's current dry config, or the
    gate is broken on the first run after it lands. Reads the REAL repo config
    (config module globals loaded from .env) against the reference - not a temp
    env built from the reference itself (which was tautological and always
    passed)."""
    ref_path = Path(__file__).resolve().parents[1] / "deploy" / "config-fingerprint.references"
    rc, reasons = cf.check("dry", None, ref_path)
    assert rc == 0, reasons

def test_live_reference_keeps_conservative_floors_not_dry_relaxed():
    """P0 live-reference correction: live rows for PER_TRADE_PCT, BOOTSTRAP_MAX_FRACTION,
    MIN_EV_EDGE_PCT, GATES_MIN_CUSHION_Z must stay at conservative floors, not the
    dry-run relaxed values (0.5 / 0.01 / 0.1). Dry rows may reflect dry-run calibration.
    """
    ref_path = Path(__file__).resolve().parents[1] / "deploy" / "config-fingerprint.references"
    rows = {}
    for line in ref_path.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        parts = line.split("\t")
        if len(parts) != 3:
            continue
        env, key, value = parts
        rows.setdefault(env, {})[key] = value

    # Live rows must be conservative floors
    live = rows["live"]
    assert float(live["PER_TRADE_PCT"]) == 0.0018, "live PER_TRADE_PCT must be conservative floor"
    assert float(live["BOOTSTRAP_MAX_FRACTION"]) == 0.0018, "live BOOTSTRAP_MAX_FRACTION must be conservative floor"
    assert float(live["MIN_EV_EDGE_PCT"]) == 0.05, "live MIN_EV_EDGE_PCT must be conservative floor"
    assert float(live["GATES_MIN_CUSHION_Z"]) == 0.5, "live GATES_MIN_CUSHION_Z must be conservative floor"

    # Live must NOT carry the dry-run relaxed values
    assert float(live["PER_TRADE_PCT"]) != 0.5, "live PER_TRADE_PCT must not be dry-run relaxed"
    assert float(live["BOOTSTRAP_MAX_FRACTION"]) != 0.5, "live BOOTSTRAP_MAX_FRACTION must not be dry-run relaxed"
    assert float(live["MIN_EV_EDGE_PCT"]) != 0.01, "live MIN_EV_EDGE_PCT must not be dry-run relaxed"
    assert float(live["GATES_MIN_CUSHION_Z"]) != 0.1, "live GATES_MIN_CUSHION_Z must not be dry-run relaxed"

    # Dry rows may reflect dry-run calibration (just verify they exist and differ from live)
    dry = rows["dry"]
    assert float(dry["PER_TRADE_PCT"]) == 0.5, "dry PER_TRADE_PCT should reflect dry-run calibration"
    assert float(dry["BOOTSTRAP_MAX_FRACTION"]) == 0.5, "dry BOOTSTRAP_MAX_FRACTION should reflect dry-run calibration"
    assert float(dry["MIN_EV_EDGE_PCT"]) == 0.01, "dry MIN_EV_EDGE_PCT should reflect dry-run calibration"
    assert float(dry["GATES_MIN_CUSHION_Z"]) == 0.1, "dry GATES_MIN_CUSHION_Z should reflect dry-run calibration"
