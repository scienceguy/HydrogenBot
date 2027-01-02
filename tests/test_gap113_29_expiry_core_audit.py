#!/usr/bin/env python3
"""GAP113-29: expiry_core.py - deep edge audit of what GAP107-11 and the
49-test boundary suite left open.

Prior coverage (NOT duplicated): tests/test_gap46_06_gap46_expiry_core_boundaries.py
(49 tests) pins the primary surface - window/cutoff boundaries, interpolation,
raises, timezone handling, promo boundaries, taker coeff/fee, evaluate
allow/reject, telemetry structure, config validation, ticks_locked at 60/15/30.1.
tests/test_gap107_11_gap107_expiry_core_audit.py (27 tests) adds non-finite
inputs, fee validation gaps, the promo exact boundary, _parse_utc leniency and
_float_env non-finite rejection.

This file pins ONLY the edges those left open (each probed before writing):

  1. ticks_locked for seconds_to_expiry > 60 is NEGATIVE (60 - ceil(s)):
     120 -> -60. The 49-test suite pins ticks_locked only at 60/15/30.1 and
     GAP107-11 never inspects ticks_locked. GAP: telemetry reports a negative
     tick count and the literal 60 is not the configured window start.

  2. The literal 60 ignores EXPIRY_WINDOW_START_SEC: in a clean process with a
     120s window, evaluating at 120s yields ticks_locked -60 instead of 0,
     while the threshold correctly uses the 120s window (0.98). Reproduced with
     a subprocess so the module is imported fresh with the alternate config.

  3. _float_env's finite guard does not cover non-numeric config text:
     "abc" raises ValueError "could not convert string to float" (not the
     "must be finite" message the nan/inf path uses). GAP107-11 pins
     nan/inf/-inf but not a non-numeric string.

DRY-only: no live network/keys/services; the only subprocess is a local python
import with an explicit minimal env (no secrets inherited). ASCII-only source.
"""

import datetime as dt
import json
import math
import os
import subprocess
import sys
from pathlib import Path

import pytest

import expiry_core as ec

SCRIPTS_DIR = Path(ec.__file__).resolve().parent
NOW = dt.datetime(2027, 1, 2, 0, 0, 0, tzinfo=dt.timezone.utc)


def _run_clean_process(extra_env, code):
    """Import expiry_core in a fresh interpreter with extra_env, parse JSON."""
    env = {
        "PATH": os.environ.get("PATH", ""),
        "EXPIRY_WINDOW_START_SEC": extra_env.get("start", "60"),
        "EXPIRY_WINDOW_CUTOFF_SEC": extra_env.get("cutoff", "15"),
    }
    proc = subprocess.run(
        [sys.executable, "-c", code],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout)


# --- GAP 1: ticks_locked beyond the 60s literal is negative ------------------

class TestTicksLockedBeyondWindowStart:
    def test_ticks_locked_negative_at_120_seconds(self):
        # GAP/observed: 60 - ceil(120) == -60. The 49-test suite pins
        # ticks_locked only at 60/15/30.1; telemetry can report negative ticks.
        allowed, telemetry = ec.evaluate_expiry_candidate(
            "kalshi", 120, 0.99, 0.10, NOW
        )
        assert allowed is True
        assert telemetry["ticks_locked"] == 60 - math.ceil(120)
        assert telemetry["ticks_locked"] < 0

    def test_ticks_locked_negative_for_seconds_above_60(self):
        # GAP/observed: the same drift for a range of seconds above the literal
        # 60; every one is negative, so the telemetry formula is window-blind.
        for seconds in (61, 90, 300):
            _, telemetry = ec.evaluate_expiry_candidate(
                "kalshi", float(seconds), 0.99, 0.10, NOW
            )
            assert telemetry["ticks_locked"] == 60 - math.ceil(seconds)
            assert telemetry["ticks_locked"] < 0


# --- GAP 2: the literal 60 ignores EXPIRY_WINDOW_START_SEC --------------------

class TestTicksLockedIgnoresConfiguredWindowStart:
    def test_ticks_locked_uses_literal_60_not_configured_start(self):
        # GAP/observed: with a clean 120s window the threshold at 120s is the
        # window start (0.98) but ticks_locked is still 60 - ceil(120) = -60,
        # not 0. Proves the telemetry literal ignores EXPIRY_WINDOW_START_SEC.
        code = (
            "import sys, json; sys.path.insert(0, %r); import expiry_core as ec; "
            "import datetime; "
            "now = datetime.datetime(2027, 1, 2, tzinfo=datetime.timezone.utc); "
            "t = ec.evaluate_expiry_candidate('kalshi', 120, 0.99, 0.10, now)[1]; "
            "print(json.dumps({'ticks_locked': t['ticks_locked'], "
            "'start': ec.EXPIRY_WINDOW_START_SEC, "
            "'threshold': ec.get_expiry_min_prob(120)}))"
        ) % str(SCRIPTS_DIR)
        result = _run_clean_process(
            {"start": "120", "cutoff": "15"},
            code,
        )
        assert result["start"] == 120
        assert result["threshold"] == pytest.approx(0.98)
        # GAP: still the literal 60, not the configured 120 window edge.
        assert result["ticks_locked"] == -60


# --- GAP 3: _float_env non-numeric text bypasses the finite guard -------------

class TestFloatEnvNonNumericText:
    def test_non_numeric_string_raises_conversion_message_not_finite(self, monkeypatch):
        # GAP/config: the finite guard rejects nan/inf/-inf with "must be
        # finite" but a non-numeric string fails earlier in float() with the
        # conversion message. GAP107-11 pins the non-finite forms only.
        monkeypatch.setenv("GAP113_FLOAT_ENV_TEST", "abc")
        with pytest.raises(ValueError) as excinfo:
            ec._float_env("GAP113_FLOAT_ENV_TEST", 1.0)
        assert "could not convert string to float" in str(excinfo.value)
        assert "must be finite" not in str(excinfo.value)

    def test_non_finite_still_uses_finite_message(self, monkeypatch):
        # CONTROL: the existing nan path keeps its own message, so the two
        # config error paths stay distinguishable.
        monkeypatch.setenv("GAP113_FLOAT_ENV_TEST", "nan")
        with pytest.raises(ValueError, match="must be finite"):
            ec._float_env("GAP113_FLOAT_ENV_TEST", 1.0)