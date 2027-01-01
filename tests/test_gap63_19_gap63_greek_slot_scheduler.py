#!/usr/bin/env python3
"""GAP63-19: scheduler/greek_slot_scheduler.py audit (DRY only, pure/mocked fixtures).

Covers the public symbols named in the dispatch that existing tests do not
reference, plus the JSON helpers they rely on:

  CloudYieldEntry        dataclass shape / defaults / asdict round-trip
  CloudYieldManager      _load (missing/corrupt/valid), _atomic_save,
                        validate_provider_for_agent (permanent mono providers
                        kappa->copilot-cli, gamma->github-mcp, others pass
                        through), record_slot_yield (lowercased agent key,
                        enforced provider, yielded_at==last_checked, single key
                        per agent, monkeypatched clock),
                        check_github_ref_ready (PR merged/open-non-draft/open-
                        draft/closed, issue CLOSED fallback, malformed JSON
                        fallback, missing '#', non-numeric id, timeouts via
                        kwargs, no subprocess call for bad refs),
                        poll_and_collect_wake_candidates (min-interval boundary,
                        pending-only scan, WAKE_QUEUED promotion, not-ready keeps
                        ASYNC_CLOUD_PENDING with refreshed last_checked, mixed
                        batch, default 45s boundary),
                        clear_resumed_lane (case-insensitive removal, missing key
                        no-save/no-error)
  atomic_write_json      indent=2/sort_keys=False preservation, parent creation,
                        replace-in-place, no leftover temp files, fsync called,
                        TypeError on unserializable payload leaves no temp and
                        leaves the old file intact
  read_json              missing/corrupt/OSError -> default, valid -> value

No live network, no keys, no services: subprocess.run, time.time, os.fsync are
stubbed; all state files live under tmp_path.
"""

from __future__ import annotations

import json
import sys
import types
from dataclasses import asdict
from pathlib import Path

import pytest

sys.path.insert(0, "/opt/HydrogenBot/scheduler")
import greek_slot_scheduler as gss  # noqa: E402


# ---------------------------------------------------------------- CloudYieldEntry
class TestCloudYieldEntry:
    def test_defaults(self):
        entry = gss.CloudYieldEntry(
            agent="alpha", provider="github-mcp", ref="oak/repo#7", yielded_at=1.5
        )
        assert entry.agent == "alpha"
        assert entry.provider == "github-mcp"
        assert entry.ref == "oak/repo#7"
        assert entry.yielded_at == 1.5
        assert entry.last_checked == 0.0
        assert entry.status == "ASYNC_CLOUD_PENDING"

    def test_asdict_roundtrip(self):
        entry = gss.CloudYieldEntry(
            agent="beta", provider="copilot-cli", ref="oak/repo#8",
            yielded_at=2.5, last_checked=3.5, status="WAKE_QUEUED",
        )
        assert gss.CloudYieldEntry(**asdict(entry)) == entry


# ---------------------------------------------------------------- CloudYieldManager loading
class TestCloudYieldManagerLoad:
    def test_missing_state_returns_empty(self, tmp_path):
        m = gss.CloudYieldManager(tmp_path / "yield.json")
        assert m._load() == {}

    def test_init_creates_parent_dir(self, tmp_path):
        state = tmp_path / "a" / "b" / "yield.json"
        m = gss.CloudYieldManager(state)
        assert state.parent.is_dir()
        assert m.state_file == state

    def test_corrupt_json_returns_empty(self, tmp_path):
        state = tmp_path / "yield.json"
        state.write_text("{not json", encoding="utf-8")
        m = gss.CloudYieldManager(state)
        assert m._load() == {}

    def test_valid_state_roundtrip(self, tmp_path):
        state = tmp_path / "yield.json"
        state.write_text(json.dumps({"alpha": {"agent": "alpha",
                                                "status": "WAKE_QUEUED"}}),
                         encoding="utf-8")
        assert gss.CloudYieldManager(state)._load() == {
            "alpha": {"agent": "alpha", "status": "WAKE_QUEUED"}
        }


# ---------------------------------------------------------------- validate_provider_for_agent
class TestValidateProviderForAgent:
    def test_kappa_pinned_to_copilot_cli(self, tmp_path):
        m = gss.CloudYieldManager(tmp_path / "yield.json")
        assert m.validate_provider_for_agent("kappa", "github-mcp") == "copilot-cli"

    def test_gamma_pinned_to_github_mcp(self, tmp_path):
        m = gss.CloudYieldManager(tmp_path / "yield.json")
        assert m.validate_provider_for_agent("gamma", "copilot-cli") == "github-mcp"

    def test_pin_is_case_insensitive(self, tmp_path):
        m = gss.CloudYieldManager(tmp_path / "yield.json")
        assert m.validate_provider_for_agent("KAPPA", "whatever") == "copilot-cli"

    def test_other_agent_passes_provider_through(self, tmp_path):
        m = gss.CloudYieldManager(tmp_path / "yield.json")
        assert m.validate_provider_for_agent("Alpha", "github-mcp") == "github-mcp"
        assert m.validate_provider_for_agent("Alpha", "copilot-cli") == "copilot-cli"


# ---------------------------------------------------------------- record_slot_yield
class TestRecordSlotYield:
    def test_persists_entry_and_single_key(self, tmp_path):
        state = tmp_path / "yield.json"
        m = gss.CloudYieldManager(state)
        entry = m.record_slot_yield("Alpha", "github-mcp", "oak/repo#7")
        assert entry.agent == "alpha"
        assert entry.provider == "github-mcp"
        assert entry.ref == "oak/repo#7"
        assert entry.status == "ASYNC_CLOUD_PENDING"
        assert entry.yielded_at == entry.last_checked
        saved = json.loads(state.read_text(encoding="utf-8"))
        assert list(saved) == ["alpha"]
        assert saved["alpha"] == {
            "agent": "alpha",
            "provider": "github-mcp",
            "ref": "oak/repo#7",
            "yielded_at": entry.yielded_at,
            "last_checked": entry.last_checked,
            "status": "ASYNC_CLOUD_PENDING",
        }

    def test_enforces_permanent_provider_on_write(self, tmp_path):
        state = tmp_path / "yield.json"
        m = gss.CloudYieldManager(state)
        entry = m.record_slot_yield("KAPPA", "github-mcp", "oak/repo#9")
        assert entry.provider == "copilot-cli"
        assert json.loads(state.read_text(encoding="utf-8"))["kappa"]["provider"] == (
            "copilot-cli"
        )

    def test_monkeypatched_clock(self, tmp_path, monkeypatch):
        m = gss.CloudYieldManager(tmp_path / "yield.json")
        monkeypatch.setattr(gss.time, "time", lambda: 1700000000.0)
        entry = m.record_slot_yield("Alpha", "copilot-cli", "oak/repo#10")
        assert entry.yielded_at == 1700000000.0
        assert entry.last_checked == 1700000000.0

    def test_replaces_previous_entry_for_same_agent(self, tmp_path):
        state = tmp_path / "yield.json"
        m = gss.CloudYieldManager(state)
        m.record_slot_yield("alpha", "copilot-cli", "oak/repo#1")
        second = m.record_slot_yield("alpha", "copilot-cli", "oak/repo#2")
        saved = json.loads(state.read_text(encoding="utf-8"))
        assert list(saved) == ["alpha"]
        assert saved["alpha"]["ref"] == "oak/repo#2"
        assert second.ref == "oak/repo#2"

    def test_multiple_agents_kept(self, tmp_path):
        state = tmp_path / "yield.json"
        m = gss.CloudYieldManager(state)
        m.record_slot_yield("Alpha", "copilot-cli", "oak/repo#1")
        m.record_slot_yield("Beta", "github-mcp", "oak/repo#2")
        saved = json.loads(state.read_text(encoding="utf-8"))
        assert set(saved) == {"alpha", "beta"}


# ---------------------------------------------------------------- check_github_ref_ready
def _stub_gh(monkeypatch, *, pr=None, pr_rc=0, issue=None, issue_rc=0):
    """Stub gss.subprocess.run; returns the recorded (cmd, kwargs) list."""
    calls = []

    def fake_run(cmd, **kwargs):
        calls.append((cmd, kwargs))
        if cmd[:3] == ["gh", "pr", "view"]:
            if pr_rc != 0:
                return types.SimpleNamespace(returncode=pr_rc, stdout="")
            return types.SimpleNamespace(returncode=0, stdout=json.dumps(pr))
        return types.SimpleNamespace(
            returncode=issue_rc, stdout=json.dumps(issue) if issue is not None else ""
        )

    monkeypatch.setattr(gss.subprocess, "run", fake_run)
    return calls


class TestCheckGithubRefReady:
    def test_missing_hash_is_false_without_subprocess(self, tmp_path, monkeypatch):
        m = gss.CloudYieldManager(tmp_path / "yield.json")

        def boom(*a, **k):
            raise AssertionError("subprocess must not run for a ref without '#'")

        monkeypatch.setattr(gss.subprocess, "run", boom)
        assert m.check_github_ref_ready("oak/repo-main") is False

    def test_non_numeric_id_is_false_without_subprocess(self, tmp_path, monkeypatch):
        m = gss.CloudYieldManager(tmp_path / "yield.json")

        def boom(*a, **k):
            raise AssertionError("subprocess must not run for a non-numeric id")

        monkeypatch.setattr(gss.subprocess, "run", boom)
        assert m.check_github_ref_ready("oak/repo#abc") is False

    def test_pr_merged_is_true(self, tmp_path, monkeypatch):
        m = gss.CloudYieldManager(tmp_path / "yield.json")
        calls = _stub_gh(monkeypatch, pr={"state": "MERGED", "isDraft": False})
        assert m.check_github_ref_ready("oak/repo#12") is True
        cmd, kwargs = calls[0]
        assert cmd == ["gh", "pr", "view", "12", "--repo", "oak/repo",
                       "--json", "state,isDraft,statusCheckRollup"]
        assert kwargs["capture_output"] is True
        assert kwargs["text"] is True
        assert kwargs["timeout"] == 15

    def test_pr_open_non_draft_is_true(self, tmp_path, monkeypatch):
        m = gss.CloudYieldManager(tmp_path / "yield.json")
        _stub_gh(monkeypatch, pr={"state": "OPEN", "isDraft": False})
        assert m.check_github_ref_ready("oak/repo#12") is True

    def test_pr_open_draft_is_false_and_skips_issue(self, tmp_path, monkeypatch):
        m = gss.CloudYieldManager(tmp_path / "yield.json")
        calls = _stub_gh(monkeypatch,
                        pr={"state": "OPEN", "isDraft": True},
                        issue={"state": "CLOSED"})
        assert m.check_github_ref_ready("oak/repo#12") is False
        assert len(calls) == 1  # draft PR answers false; issue not consulted

    def test_pr_closed_is_true(self, tmp_path, monkeypatch):
        m = gss.CloudYieldManager(tmp_path / "yield.json")
        _stub_gh(monkeypatch, pr={"state": "CLOSED", "isDraft": True})
        assert m.check_github_ref_ready("oak/repo#12") is True

    def test_pr_failure_falls_back_to_closed_issue(self, tmp_path, monkeypatch):
        m = gss.CloudYieldManager(tmp_path / "yield.json")
        _stub_gh(monkeypatch, pr_rc=1, issue={"state": "CLOSED"})
        assert m.check_github_ref_ready("oak/repo#12") is True

    def test_pr_failure_open_issue_is_false(self, tmp_path, monkeypatch):
        m = gss.CloudYieldManager(tmp_path / "yield.json")
        _stub_gh(monkeypatch, pr_rc=1, issue={"state": "OPEN"})
        assert m.check_github_ref_ready("oak/repo#12") is False

    def test_malformed_pr_json_falls_back_to_issue(self, tmp_path, monkeypatch):
        m = gss.CloudYieldManager(tmp_path / "yield.json")
        calls = []

        def fake_run(cmd, **kwargs):
            calls.append(cmd)
            if cmd[:3] == ["gh", "pr", "view"]:
                return types.SimpleNamespace(returncode=0, stdout="{not json")
            return types.SimpleNamespace(returncode=0, stdout=json.dumps({"state": "CLOSED"}))

        monkeypatch.setattr(gss.subprocess, "run", fake_run)
        assert m.check_github_ref_ready("oak/repo#12") is True
        assert len(calls) == 2

    def test_non_dict_pr_json_falls_back_to_issue(self, tmp_path, monkeypatch):
        m = gss.CloudYieldManager(tmp_path / "yield.json")
        _stub_gh(monkeypatch, pr=[], issue={"state": "CLOSED"})
        assert m.check_github_ref_ready("oak/repo#12") is True

    def test_both_fail_is_false(self, tmp_path, monkeypatch):
        m = gss.CloudYieldManager(tmp_path / "yield.json")
        _stub_gh(monkeypatch, pr_rc=1, issue_rc=1)
        assert m.check_github_ref_ready("oak/repo#12") is False


# ---------------------------------------------------------------- poll_and_collect_wake_candidates
def _write_state(path, entries):
    path.write_text(json.dumps(entries), encoding="utf-8")
    return gss.CloudYieldManager(path)


def _pending(agent, ref, last_checked):
    return {
        "agent": agent,
        "provider": "copilot-cli",
        "ref": ref,
        "yielded_at": last_checked,
        "last_checked": last_checked,
        "status": "ASYNC_CLOUD_PENDING",
    }


class TestPollAndCollectWakeCandidates:
    def test_ready_pending_is_promoted_and_saved(self, tmp_path, monkeypatch):
        state = tmp_path / "yield.json"
        m = _write_state(state, {"alpha": _pending("alpha", "oak/repo#1", 0.0)})
        monkeypatch.setattr(gss.time, "time", lambda: 1000.0)
        monkeypatch.setattr(m, "check_github_ref_ready", lambda ref: ref == "oak/repo#1")
        ready = m.poll_and_collect_wake_candidates()
        assert len(ready) == 1
        assert ready[0].agent == "alpha"
        assert ready[0].status == "WAKE_QUEUED"
        saved = json.loads(state.read_text(encoding="utf-8"))
        assert saved["alpha"]["status"] == "WAKE_QUEUED"
        assert saved["alpha"]["last_checked"] == 1000.0

    def test_not_ready_stays_pending_with_refreshed_check(self, tmp_path, monkeypatch):
        state = tmp_path / "yield.json"
        m = _write_state(state, {"alpha": _pending("alpha", "oak/repo#1", 0.0)})
        monkeypatch.setattr(gss.time, "time", lambda: 1000.0)
        monkeypatch.setattr(m, "check_github_ref_ready", lambda ref: False)
        assert m.poll_and_collect_wake_candidates() == []
        saved = json.loads(state.read_text(encoding="utf-8"))
        assert saved["alpha"]["status"] == "ASYNC_CLOUD_PENDING"
        assert saved["alpha"]["last_checked"] == 1000.0

    def test_min_interval_boundary_is_inclusive(self, tmp_path, monkeypatch):
        state = tmp_path / "yield.json"
        m = _write_state(state, {"alpha": _pending("alpha", "oak/repo#1", 955.0)})
        monkeypatch.setattr(gss.time, "time", lambda: 1000.0)
        monkeypatch.setattr(m, "check_github_ref_ready", lambda ref: True)
        # exactly 45s since last check -> eligible (< min_interval only skips)
        assert len(m.poll_and_collect_wake_candidates(min_interval_sec=45)) == 1

    def test_just_inside_min_interval_is_skipped(self, tmp_path, monkeypatch):
        state = tmp_path / "yield.json"
        m = _write_state(state, {"alpha": _pending("alpha", "oak/repo#1", 955.001)})
        monkeypatch.setattr(gss.time, "time", lambda: 1000.0)
        monkeypatch.setattr(m, "check_github_ref_ready", lambda ref: True)
        assert m.poll_and_collect_wake_candidates(min_interval_sec=45) == []
        saved = json.loads(state.read_text(encoding="utf-8"))
        assert saved["alpha"]["last_checked"] == 955.001  # not touched

    def test_non_pending_entries_are_skipped(self, tmp_path, monkeypatch):
        state = tmp_path / "yield.json"
        wake = _pending("alpha", "oak/repo#1", 0.0)
        wake["status"] = "WAKE_QUEUED"
        m = _write_state(state, {"alpha": wake, "beta": _pending("beta", "oak/repo#2", 0.0)})
        monkeypatch.setattr(gss.time, "time", lambda: 1000.0)
        monkeypatch.setattr(m, "check_github_ref_ready", lambda ref: True)
        ready = m.poll_and_collect_wake_candidates()
        assert [e.agent for e in ready] == ["beta"]

    def test_mixed_batch_returns_only_ready(self, tmp_path, monkeypatch):
        state = tmp_path / "yield.json"
        m = _write_state(
            state,
            {
                "alpha": _pending("alpha", "oak/repo#1", 0.0),
                "beta": _pending("beta", "oak/repo#2", 0.0),
                "gamma": _pending("gamma", "oak/repo#3", 0.0),
            },
        )
        monkeypatch.setattr(gss.time, "time", lambda: 1000.0)
        monkeypatch.setattr(
            m, "check_github_ref_ready",
            lambda ref: ref in ("oak/repo#1", "oak/repo#3"),
        )
        ready = m.poll_and_collect_wake_candidates()
        assert sorted(e.agent for e in ready) == ["alpha", "gamma"]
        saved = json.loads(state.read_text(encoding="utf-8"))
        assert saved["alpha"]["status"] == "WAKE_QUEUED"
        assert saved["beta"]["status"] == "ASYNC_CLOUD_PENDING"
        assert saved["gamma"]["status"] == "WAKE_QUEUED"

    def test_no_entries_is_noop(self, tmp_path, monkeypatch):
        state = tmp_path / "yield.json"
        m = _write_state(state, {})
        monkeypatch.setattr(gss.time, "time", lambda: 1000.0)
        assert m.poll_and_collect_wake_candidates() == []


# ---------------------------------------------------------------- clear_resumed_lane
class TestClearResumedLane:
    def test_removes_case_insensitively(self, tmp_path):
        state = tmp_path / "yield.json"
        m = _write_state(state, {"alpha": {"agent": "alpha", "status": "WAKE_QUEUED"}})
        m.clear_resumed_lane("ALPHA")
        assert json.loads(state.read_text(encoding="utf-8")) == {}

    def test_missing_key_does_not_write(self, tmp_path):
        state = tmp_path / "yield.json"
        original = json.dumps({"beta": {"agent": "beta"}})
        state.write_text(original, encoding="utf-8")
        m = gss.CloudYieldManager(state)
        m.clear_resumed_lane("alpha")  # no key, must not raise
        assert state.read_text(encoding="utf-8") == original


# ---------------------------------------------------------------- atomic_write_json
class TestAtomicWriteJson:
    def test_roundtrip_indent_and_order(self, tmp_path):
        path = tmp_path / "sub" / "state.json"
        payload = {"b": 1, "a": [1, 2]}
        gss.atomic_write_json(path, payload)
        text = path.read_text(encoding="utf-8")
        assert json.loads(text) == payload
        assert "\n  " in text  # indent=2
        assert text.index('"b"') < text.index('"a"')  # sort_keys=False preserved

    def test_creates_parent_directories(self, tmp_path):
        path = tmp_path / "x" / "y" / "z.json"
        gss.atomic_write_json(path, {"ok": True})
        assert json.loads(path.read_text(encoding="utf-8")) == {"ok": True}

    def test_replaces_existing_without_leftover_temp(self, tmp_path):
        path = tmp_path / "state.json"
        gss.atomic_write_json(path, {"v": 1})
        gss.atomic_write_json(path, {"v": 2})
        assert json.loads(path.read_text(encoding="utf-8")) == {"v": 2}
        assert sorted(p.name for p in tmp_path.iterdir()) == ["state.json"]

    def test_fsync_is_called(self, tmp_path, monkeypatch):
        calls = []
        monkeypatch.setattr(gss.os, "fsync", lambda fd: calls.append(fd))
        path = tmp_path / "state.json"
        gss.atomic_write_json(path, {"v": 3})
        assert len(calls) == 1

    def test_unserializable_raises_and_cleans_temp(self, tmp_path):
        path = tmp_path / "state.json"
        gss.atomic_write_json(path, {"ok": True})
        with pytest.raises(TypeError):
            gss.atomic_write_json(path, {"bad": object()})
        assert json.loads(path.read_text(encoding="utf-8")) == {"ok": True}
        assert sorted(p.name for p in tmp_path.iterdir()) == ["state.json"]


# ---------------------------------------------------------------- read_json
class TestReadJson:
    def test_missing_returns_default(self, tmp_path):
        assert gss.read_json(tmp_path / "nope.json", {"d": 1}) == {"d": 1}

    def test_valid_returns_value(self, tmp_path):
        path = tmp_path / "ok.json"
        path.write_text(json.dumps({"a": 2}), encoding="utf-8")
        assert gss.read_json(path, {"d": 1}) == {"a": 2}

    def test_corrupt_returns_default(self, tmp_path, caplog):
        path = tmp_path / "bad.json"
        path.write_text("{oops", encoding="utf-8")
        with caplog.at_level("ERROR"):
            assert gss.read_json(path, "fallback") == "fallback"
        assert "Failed reading" in caplog.text

    def test_oserror_returns_default(self, tmp_path):
        path = tmp_path / "adir"
        path.mkdir()
        assert gss.read_json(path, {"d": 1}) == {"d": 1}