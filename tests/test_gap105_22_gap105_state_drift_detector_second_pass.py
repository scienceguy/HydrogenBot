#!/usr/bin/env python3
"""GAP105-22: tools/state_drift_detector.py - SECOND-PASS edge audit.

Existing suites already pin the primary surface; this file does NOT duplicate:
  git_head success/nonzero/FileNotFoundError; ledger_head_hash basic extract,
  missing file, no match, short hash, last-wins, ls-remote==HEAD variant;
  systemd_unit_states basic parse / systemctl failure / missing binary /
  non-hydrogenbot units; scheduler_updated_ts valid/missing-file/invalid-json/
  missing-key/non-dict/numeric-string; build_findings every source branch
  incl. the >300s boundary (exactly 300 not stale); main exit codes;
  DriftFinding fields.

This file fills ONLY the edges those leave open:

  ledger_head_hash   a "HEAD" word inside another word (SHREAD/HEADING) is not
                     matched (\\b boundary); a hex token beyond the 60-char
                     window after HEAD is not matched (200-char gap -> None,
                     40-char gap control -> match); a trailing "HEAD" line with
                     no hash does not erase the earlier valid token (last MATCHED
                     token, not last HEAD line); an UPPERCASE hex ledger hash is
                     returned unchanged and, under the case-sensitive compare in
                     build_findings, causes a drift FALSE POSITIVE (GAP/current
                     behavior - git shas are lowercase, a hand-edited uppercase
                     ledger would falsely report drift)
  systemd_unit_states hydrogenbot-.timer/.socket units are excluded (only
                     *.service are read); a systemctl line with only 2 columns
                     (UNIT LOAD, no ACTIVE) yields "unknown" which counts as
                     inactive; build_findings counts transitional/failed states
                     (activating, failed, inactive) as not-active drift while
                     active/running do not (control)
  scheduler_updated_ts an explicit null updated_ts returns None (float(None)
                     TypeError is swallowed with the other unreadable cases)
  main               the exact stdout format (header, [ok]/[DRIFT] per-finding
                     tags, VERDICT line) and its exit code for clean vs drift

DRY-only: pure/mocked fixtures, temp ledger/state files, no live network/keys/
services, no production source edits. ASCII-only source.
"""

from __future__ import annotations

import json
import sys
import time
from pathlib import Path

sys.path.insert(0, "/opt/HydrogenBot/tools")
import state_drift_detector as sdd  # noqa: E402

SHA40 = "0123456789abcdef0123456789abcdef01234567"  # 40 chars


# ---------------------------------------------------------------------------
# ledger_head_hash: regex window / word boundary / case edges
# ---------------------------------------------------------------------------

class TestLedgerHeadHashSecondPass:
    def _hash(self, monkeypatch, tmp_path, text):
        p = tmp_path / "ledger.md"
        p.write_text(text)
        monkeypatch.setattr(sdd, "LEDGER_PATH", p)
        return sdd.ledger_head_hash()

    def test_head_inside_other_words_not_matched(self, monkeypatch, tmp_path):
        # \bHEAD\b must not match the HEAD inside SHREAD/HEADING
        assert self._hash(monkeypatch, tmp_path,
                          "SHREAD abcdef1\nHEADING abcdef2\n") is None

    def test_hex_beyond_60_char_window_not_matched(self, monkeypatch, tmp_path):
        # the regex allows only 60 non-newline chars between HEAD and the hex
        assert self._hash(
            monkeypatch, tmp_path,
            "HEAD " + "x" * 200 + " deadbeef1234567890\n") is None

    def test_hex_within_60_char_window_matched(self, monkeypatch, tmp_path):
        # control: a short gap still matches, proving the None above is the
        # window and not a broken regex
        assert self._hash(
            monkeypatch, tmp_path,
            "HEAD " + "x" * 40 + " deadbeef1234567890\n") == "deadbeef1234567890"

    def test_trailing_head_without_hash_keeps_earlier_token(self, monkeypatch, tmp_path):
        # last MATCHED token wins, not last HEAD line: the trailing
        # "HEAD no hash here" has no hex and must not erase deadbeef123
        assert self._hash(
            monkeypatch, tmp_path,
            "HEAD deadbeef123\nHEAD no hash here\n") == "deadbeef123"

    def test_uppercase_hex_unchanged_and_case_sensitive_drift(self, monkeypatch, tmp_path):
        # GAP/current behavior: the capture preserves case and build_findings
        # compares case-sensitively, so an uppercase ledger hash vs a lowercase
        # git sha is reported as drift (a false positive). Pinned as observed.
        p = tmp_path / "ledger.md"
        p.write_text("HEAD ABCDEF1234567\n")
        monkeypatch.setattr(sdd, "LEDGER_PATH", p)
        assert sdd.ledger_head_hash() == "ABCDEF1234567"  # no lowercasing

        monkeypatch.setattr(sdd, "git_head", lambda: SHA40)
        monkeypatch.setattr(sdd, "systemd_unit_states",
                            lambda: {"u.service": "active"})
        monkeypatch.setattr(sdd, "scheduler_updated_ts", lambda: time.time())
        findings = sdd.build_findings()
        git_f = [f for f in findings
                 if f.source == "git HEAD vs TASK_LEDGER.MD head hash"][0]
        assert git_f.drift is True  # uppercase != lowercase sha


# ---------------------------------------------------------------------------
# systemd_unit_states: column position, unit type, transitional states
# ---------------------------------------------------------------------------

class TestSystemdUnitStatesSecondPass:
    REALISTIC = (
        "UNIT LOAD ACTIVE SUB DESCRIPTION\n"
        "hydrogenbot-a.service loaded active running desc\n"
        "hydrogenbot-b.service loaded activating start desc\n"
        "hydrogenbot-c.service loaded failed failed desc\n"
        "hydrogenbot-d.service loaded inactive dead desc\n"
        "hydrogenbot-e.service loaded running running desc\n"
        "hydrogenbot-f.timer loaded active waiting desc\n"
        "hydrogenbot-g.socket loaded listening desc\n"
    )

    def _states(self, monkeypatch, stdout):
        monkeypatch.setattr(
            sdd.subprocess, "run",
            lambda *a, **k: type("P", (), {"returncode": 0, "stdout": stdout})())
        return sdd.systemd_unit_states()

    def test_non_service_hydrogenbot_units_excluded(self, monkeypatch):
        states = self._states(monkeypatch, self.REALISTIC)
        # only *.service are read; .timer/.socket are not hydrogenbot services
        assert set(states) == {
            "hydrogenbot-a.service", "hydrogenbot-b.service",
            "hydrogenbot-c.service", "hydrogenbot-d.service",
            "hydrogenbot-e.service",
        }
        assert "hydrogenbot-f.timer" not in states
        assert "hydrogenbot-g.socket" not in states

    def test_two_column_line_becomes_unknown(self, monkeypatch):
        # a line missing the ACTIVE column (parts[2]) yields "unknown"
        states = self._states(
            monkeypatch, "UNIT LOAD ACTIVE\nhydrogenbot-f.service loaded\n")
        assert states["hydrogenbot-f.service"] == "unknown"

    def test_activating_and_failed_count_as_drift(self, monkeypatch):
        monkeypatch.setattr(sdd, "git_head", lambda: SHA40)
        monkeypatch.setattr(sdd, "ledger_head_hash", lambda: SHA40)
        monkeypatch.setattr(sdd, "scheduler_updated_ts", lambda: time.time())
        monkeypatch.setattr(sdd, "systemd_unit_states", lambda: {
            "x.service": "active", "y.service": "running",
            "z.service": "activating", "w.service": "failed",
        })
        findings = sdd.build_findings()
        sys_f = [f for f in findings if f.source == "systemd units"][0]
        assert sys_f.drift is True
        # activating + failed are not active/running -> 2 of 4
        assert "2 not active/running" in sys_f.detail

    def test_all_active_running_no_drift(self, monkeypatch):
        monkeypatch.setattr(sdd, "git_head", lambda: SHA40)
        monkeypatch.setattr(sdd, "ledger_head_hash", lambda: SHA40)
        monkeypatch.setattr(sdd, "scheduler_updated_ts", lambda: time.time())
        monkeypatch.setattr(sdd, "systemd_unit_states", lambda: {
            "x.service": "active", "y.service": "running",
        })
        findings = sdd.build_findings()
        sys_f = [f for f in findings if f.source == "systemd units"][0]
        assert sys_f.drift is False
        assert "0 not active/running" in sys_f.detail


# ---------------------------------------------------------------------------
# scheduler_updated_ts: null ts
# ---------------------------------------------------------------------------

class TestSchedulerUpdatedTsSecondPass:
    def test_null_updated_ts_returns_none(self, monkeypatch, tmp_path):
        p = tmp_path / "scheduler_state.json"
        p.write_text(json.dumps({"updated_ts": None}))
        monkeypatch.setattr(sdd, "SCHEDULER_STATE_PATH", p)
        # float(None) raises TypeError, swallowed with the other unreadable cases
        assert sdd.scheduler_updated_ts() is None


# ---------------------------------------------------------------------------
# main: exact stdout format / exit code (not pinned by the exit-code tests)
# ---------------------------------------------------------------------------

class TestMainOutputSecondPass:
    def _clean_getters(self, monkeypatch, unit_state):
        monkeypatch.setattr(sdd, "git_head", lambda: SHA40)
        monkeypatch.setattr(sdd, "ledger_head_hash", lambda: SHA40)
        monkeypatch.setattr(sdd, "systemd_unit_states",
                            lambda: {"u.service": unit_state})
        monkeypatch.setattr(sdd, "scheduler_updated_ts", lambda: time.time())

    def test_clean_output_format(self, monkeypatch, capsys):
        self._clean_getters(monkeypatch, "active")
        rc = sdd.main()
        out = capsys.readouterr().out
        assert rc == 0
        assert "=== State Drift Detector ===" in out
        assert "[ok] git HEAD vs TASK_LEDGER.MD head hash" in out
        assert "[ok] systemd units" in out
        assert "[ok] scheduler_state.json updated_ts" in out
        assert "VERDICT: NO DRIFT" in out

    def test_drift_output_format(self, monkeypatch, capsys):
        self._clean_getters(monkeypatch, "failed")
        rc = sdd.main()
        out = capsys.readouterr().out
        assert rc == 1
        assert "[DRIFT] systemd units" in out
        assert "VERDICT: DRIFT DETECTED" in out