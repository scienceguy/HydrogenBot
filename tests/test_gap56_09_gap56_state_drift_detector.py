#!/usr/bin/env python3
"""GAP56-09: Unit tests for tools/state_drift_detector.py.

Tests cover:
  * git_head: returns full HEAD sha or None when not a repo / git unavailable
  * ledger_head_hash: extracts HEAD hash from TASK_LEDGER.MD, handles missing file
  * systemd_unit_states: returns {unit: active_state} for hydrogenbot-* services
  * scheduler_updated_ts: returns updated_ts or None for missing/unreadable file
  * DriftFinding dataclass fields
  * build_findings: git HEAD vs ledger hash match/mismatch, systemd inactive,
    scheduler staleness, missing sources
  * main: returns 0 (no drift) or 1 (drift detected)
  * pure fixtures, no live network/keys/services

DRY-only, ASCII, compile-clean.
"""

import json
import subprocess
import sys
import tempfile
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

sys.path.insert(0, "/opt/HydrogenBot/tools")

import state_drift_detector as sdd  # noqa: E402


# --- Test class: git_head ---------------------------------------------------

class TestGitHead:
    """git_head: returns full HEAD sha or None."""

    def test_git_head_returns_sha(self, monkeypatch, tmp_path):
        """Returns HEAD sha when git rev-parse succeeds."""
        fake = MagicMock()
        fake.returncode = 0
        fake.stdout = "d9d96c1a2b3c4d5e6f7a8b9c0d1e2f3a4b5c6d7e\n"
        monkeypatch.setattr(subprocess, "run", lambda *a, **k: fake)
        result = sdd.git_head()
        assert result == "d9d96c1a2b3c4d5e6f7a8b9c0d1e2f3a4b5c6d7e"

    def test_git_head_nonzero_returns_none(self, monkeypatch):
        """Non-zero returncode returns None."""
        fake = MagicMock()
        fake.returncode = 128
        fake.stdout = ""
        monkeypatch.setattr(subprocess, "run", lambda *a, **k: fake)
        assert sdd.git_head() is None

    def test_git_head_file_not_found_returns_none(self, monkeypatch):
        """FileNotFoundError returns None."""
        monkeypatch.setattr(subprocess, "run", lambda *a, **k: (_ for _ in ()).throw(FileNotFoundError("git")))
        assert sdd.git_head() is None


# --- Test class: ledger_head_hash ------------------------------------------

class TestLedgerHeadHash:
    """ledger_head_hash: extracts HEAD hash from TASK_LEDGER.MD."""

    def test_ledger_head_hash_extracts(self, tmp_path, monkeypatch):
        """Extracts the last HEAD hash from ledger text."""
        ledger = tmp_path / "TASK_LEDGER.MD"
        ledger.write_text(
            "Some text HEAD abc1234 more\n"
            "Push verified ls-remote==HEAD fc6cf693ab1\n"
            "Other line\n"
        )
        monkeypatch.setattr(sdd, "LEDGER_PATH", ledger)
        result = sdd.ledger_head_hash()
        assert result == "fc6cf693ab1"

    def test_ledger_head_hash_missing_file(self, monkeypatch, tmp_path):
        """Missing file returns None."""
        missing = tmp_path / "missing.md"
        monkeypatch.setattr(sdd, "LEDGER_PATH", missing)
        assert sdd.ledger_head_hash() is None

    def test_ledger_head_hash_no_match(self, monkeypatch, tmp_path):
        """No HEAD token returns None."""
        ledger = tmp_path / "TASK_LEDGER.MD"
        ledger.write_text("Just some text without HEAD hash\n")
        monkeypatch.setattr(sdd, "LEDGER_PATH", ledger)
        assert sdd.ledger_head_hash() is None

    def test_ledger_head_hash_short_hash(self, monkeypatch, tmp_path):
        """7-char hash is accepted."""
        ledger = tmp_path / "TASK_LEDGER.MD"
        ledger.write_text("HEAD d9d96c1\n")
        monkeypatch.setattr(sdd, "LEDGER_PATH", ledger)
        result = sdd.ledger_head_hash()
        assert result == "d9d96c1"


# --- Test class: systemd_unit_states ---------------------------------------

class TestSystemdUnitStates:
    """systemd_unit_states: returns {unit: active_state}."""

    def test_systemd_unit_states_parses(self, monkeypatch):
        """Parses hydrogenbot-* service lines."""
        output = (
            "hydrogenbot-kalshi-dry.service  loaded active running Kalshi dry trader\n"
            "hydrogenbot-poly-us-dry.service loaded active running PolyUS dry trader\n"
            "other-unit.service              loaded inactive dead   Other unit\n"
            "hydrogenbot-recorder.service    loaded failed    failed   Recorder\n"
        )
        fake = MagicMock()
        fake.returncode = 0
        fake.stdout = output
        monkeypatch.setattr(subprocess, "run", lambda *a, **k: fake)
        result = sdd.systemd_unit_states()
        assert "hydrogenbot-kalshi-dry.service" in result
        assert result["hydrogenbot-kalshi-dry.service"] == "active"
        assert result["hydrogenbot-poly-us-dry.service"] == "active"
        assert result["hydrogenbot-recorder.service"] == "failed"
        assert "other-unit.service" not in result

    def test_systemd_unit_states_nonzero(self, monkeypatch):
        """Non-zero returncode returns empty dict."""
        fake = MagicMock()
        fake.returncode = 1
        fake.stdout = ""
        monkeypatch.setattr(subprocess, "run", lambda *a, **k: fake)
        assert sdd.systemd_unit_states() == {}

    def test_systemd_unit_states_file_not_found(self, monkeypatch):
        """FileNotFoundError returns empty dict."""
        monkeypatch.setattr(subprocess, "run", lambda *a, **k: (_ for _ in ()).throw(FileNotFoundError("systemctl")))
        assert sdd.systemd_unit_states() == {}


# --- Test class: scheduler_updated_ts --------------------------------------

class TestSchedulerUpdatedTs:
    """scheduler_updated_ts: returns updated_ts or None."""

    def test_scheduler_updated_ts_returns_float(self, tmp_path, monkeypatch):
        """Returns float updated_ts from valid JSON."""
        state = tmp_path / "scheduler_state.json"
        state.write_text(json.dumps({"updated_ts": 1735689600.0}))
        monkeypatch.setattr(sdd, "SCHEDULER_STATE_PATH", state)
        result = sdd.scheduler_updated_ts()
        assert result == 1735689600.0

    def test_scheduler_updated_ts_missing_file(self, monkeypatch, tmp_path):
        """Missing file returns None."""
        missing = tmp_path / "missing.json"
        monkeypatch.setattr(sdd, "SCHEDULER_STATE_PATH", missing)
        assert sdd.scheduler_updated_ts() is None

    def test_scheduler_updated_ts_invalid_json(self, monkeypatch, tmp_path):
        """Invalid JSON returns None."""
        state = tmp_path / "scheduler_state.json"
        state.write_text("{not json")
        monkeypatch.setattr(sdd, "SCHEDULER_STATE_PATH", state)
        assert sdd.scheduler_updated_ts() is None

    def test_scheduler_updated_ts_missing_key(self, monkeypatch, tmp_path):
        """Missing updated_ts key returns None."""
        state = tmp_path / "scheduler_state.json"
        state.write_text(json.dumps({"other": "value"}))
        monkeypatch.setattr(sdd, "SCHEDULER_STATE_PATH", state)
        assert sdd.scheduler_updated_ts() is None


# --- Test class: DriftFinding ----------------------------------------------

class TestDriftFinding:
    """DriftFinding dataclass fields."""

    def test_drift_finding_fields(self):
        """DriftFinding has all expected fields."""
        f = sdd.DriftFinding(
            source="git HEAD",
            value="abc1234",
            reference="abc1234",
            drift=False,
            detail="matches",
        )
        assert f.source == "git HEAD"
        assert f.value == "abc1234"
        assert f.reference == "abc1234"
        assert f.drift is False
        assert f.detail == "matches"


# --- Test class: build_findings -------------------------------------------

class TestBuildFindings:
    """build_findings: drift detection logic."""

    def test_build_findings_git_head_matches_ledger(self, monkeypatch, tmp_path):
        """No drift when git HEAD matches ledger hash."""
        ledger = tmp_path / "TASK_LEDGER.MD"
        ledger.write_text("HEAD abc1234def5678901234567890123456789012\n")
        monkeypatch.setattr(sdd, "LEDGER_PATH", ledger)
        monkeypatch.setattr(sdd, "git_head", lambda: "abc1234def5678901234567890123456789012")
        monkeypatch.setattr(sdd, "systemd_unit_states", lambda: {"hydrogenbot-x.service": "active"})
        monkeypatch.setattr(sdd, "scheduler_updated_ts", lambda: __import__("time").time())
        findings = sdd.build_findings()
        # git HEAD vs ledger: no drift; systemd: no drift; scheduler: no drift
        drift_findings = [f for f in findings if f.drift]
        assert len(drift_findings) == 0

    def test_build_findings_git_head_mismatch_ledger(self, monkeypatch, tmp_path):
        """Drift when git HEAD doesn't match ledger hash."""
        ledger = tmp_path / "TASK_LEDGER.MD"
        ledger.write_text("HEAD abc1234\n")
        monkeypatch.setattr(sdd, "LEDGER_PATH", ledger)
        monkeypatch.setattr(sdd, "git_head", lambda: "zzzzzzz12345678901234567890123456789012")
        monkeypatch.setattr(sdd, "systemd_unit_states", lambda: {"hydrogenbot-x.service": "active"})
        monkeypatch.setattr(sdd, "scheduler_updated_ts", lambda: __import__("time").time())
        findings = sdd.build_findings()
        drift_findings = [f for f in findings if f.drift]
        assert len(drift_findings) >= 1
        assert any("git HEAD vs" in f.source for f in drift_findings)

    def test_build_findings_systemd_inactive(self, monkeypatch, tmp_path):
        """Drift when a systemd unit is not active."""
        ledger = tmp_path / "TASK_LEDGER.MD"
        ledger.write_text("HEAD abc1234\n")
        monkeypatch.setattr(sdd, "LEDGER_PATH", ledger)
        monkeypatch.setattr(sdd, "git_head", lambda: "abc1234def5678901234567890123456789012")
        monkeypatch.setattr(sdd, "systemd_unit_states", lambda: {"hydrogenbot-x.service": "failed"})
        monkeypatch.setattr(sdd, "scheduler_updated_ts", lambda: __import__("time").time())
        findings = sdd.build_findings()
        drift_findings = [f for f in findings if f.drift]
        assert any("systemd units" in f.source for f in drift_findings)

    def test_build_findings_scheduler_stale(self, monkeypatch, tmp_path):
        """Drift when scheduler_state.json is stale (>300s)."""
        ledger = tmp_path / "TASK_LEDGER.MD"
        ledger.write_text("HEAD abc1234\n")
        monkeypatch.setattr(sdd, "LEDGER_PATH", ledger)
        monkeypatch.setattr(sdd, "git_head", lambda: "abc1234def5678901234567890123456789012")
        monkeypatch.setattr(sdd, "systemd_unit_states", lambda: {"hydrogenbot-x.service": "active"})
        monkeypatch.setattr(sdd, "scheduler_updated_ts", lambda: __import__("time").time() - 600)
        findings = sdd.build_findings()
        drift_findings = [f for f in findings if f.drift]
        assert any("scheduler_state.json" in f.source for f in drift_findings)

    def test_build_findings_git_head_none(self, monkeypatch, tmp_path):
        """Drift when git HEAD is None."""
        ledger = tmp_path / "TASK_LEDGER.MD"
        ledger.write_text("HEAD abc1234\n")
        monkeypatch.setattr(sdd, "LEDGER_PATH", ledger)
        monkeypatch.setattr(sdd, "git_head", lambda: None)
        monkeypatch.setattr(sdd, "systemd_unit_states", lambda: {})
        monkeypatch.setattr(sdd, "scheduler_updated_ts", lambda: None)
        findings = sdd.build_findings()
        drift_findings = [f for f in findings if f.drift]
        assert len(drift_findings) >= 1

    def test_build_findings_ledger_none(self, monkeypatch, tmp_path):
        """Drift when ledger hash is None but git HEAD exists."""
        monkeypatch.setattr(sdd, "LEDGER_PATH", tmp_path / "missing.md")
        monkeypatch.setattr(sdd, "git_head", lambda: "abc1234def5678901234567890123456789012")
        monkeypatch.setattr(sdd, "systemd_unit_states", lambda: {})
        monkeypatch.setattr(sdd, "scheduler_updated_ts", lambda: None)
        findings = sdd.build_findings()
        drift_findings = [f for f in findings if f.drift]
        assert any("TASK_LEDGER.MD" in f.source for f in drift_findings)


# --- Test class: main -------------------------------------------------------

class TestMain:
    """main: returns 0 (no drift) or 1 (drift detected)."""

    def test_main_no_drift_returns_0(self, monkeypatch, capsys):
        """Returns 0 when no drift detected."""
        monkeypatch.setattr(sdd, "build_findings", lambda: [])
        result = sdd.main()
        assert result == 0

    def test_main_drift_returns_1(self, monkeypatch, capsys):
        """Returns 1 when drift detected."""
        finding = sdd.DriftFinding(
            source="test", value="a", reference="b", drift=True, detail="x"
        )
        monkeypatch.setattr(sdd, "build_findings", lambda: [finding])
        result = sdd.main()
        assert result == 1
        out = capsys.readouterr().out
        assert "VERDICT: DRIFT DETECTED" in out

