#!/usr/bin/env python3
"""Gap 108-08: n8n_coordination.py third-pass edge audit.

Existing suite (test_gap48_06_gap48_n8n_coordination_helpers.py) covers:
  * _NonceStore: replay rejection, malformed nonces, TTL expiry, bounded
    eviction, persistence across instances, fail-closed on corrupt/non-object
    store and invalid entries, rollback on persist failure
  * _verify_payload: missing signature material, non-dict headers, uppercase
    header normalization, canonicalization candidates, first-match success,
    mismatch refusal
  * _refuse: exit 1 and JSON refusal envelope
  * _post_to_bus: broadcast never posted, stale peer refused, success
    passthrough, non-ok result, exception
  * main(): invalid JSON, verify failure, success writes logstream,
    correlation_id forwarded/omitted, logstream failure reports false exit 0,
    subprocess exception, body string JSON parsed, non-dict body defaults,
    bus failure advisory

This third-pass audit covers only the gaps those suites leave open:

* _NonceStore: now_ms=None (uses time.time), _load_failed persists on
  subsequent calls, empty store file, non-hex nonce with mixed case
* _verify_payload: empty header values, very long nonce/header values,
  all canonicalization candidates fail, empty nonce string
* _refuse: empty reason string, reason with special characters/newlines
* _post_to_bus: None post_result, peer_status exception, empty to_agent
* main(): missing fields defaults (to_agent/type/body/topic/correlation_id),
  body None/list, body missing correlation_id, empty body string, bus
  failure advisory with success still True, multiple metadata fields,
  MEMPALACE_HOME override, correlation_id present but empty string

Pure/mocked fixtures, DRY only, no live network/keys/services.
"""
from __future__ import annotations

import io
import json
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import n8n_coordination as mod  # noqa: E402
import agent_identity


def _store(tmp_path, ttl_ms=120_000, max_entries=4096):
    store = mod._NonceStore(ttl_ms=ttl_ms, max_entries=max_entries)
    store._path = tmp_path / "nonces.json"
    store._lock_path = store._path.with_name(store._path.name + ".lock")
    return store


def _fake_auth(result=(True, "ok")):
    class FakeAuth:
        def __init__(self):
            self.calls = []
            self.result = result

        def verify_request(self, ts, nonce, body, sig, store=None):
            self.calls.append((ts, nonce, body, sig, store))
            return self.result

    return FakeAuth()


def _payload(body, headers=None):
    return {"body": body, "headers": headers or {}}


# --- _NonceStore: now_ms, _load_failed persistence, empty file -------------

class TestNonceStoreEdgeCases:
    def test_now_ms_none_uses_time(self, tmp_path, monkeypatch):
        store = _store(tmp_path)
        called = {}
        monkeypatch.setattr("time.time", lambda: called.setdefault("t", 1234567890.0))
        assert store.check_and_mark("aa11") is True
        assert "aa11" in store._seen

    def test_load_failed_persists_on_subsequent_calls(self, tmp_path):
        store = _store(tmp_path)
        store._path.write_text("{not json")
        assert store.check_and_mark("aa11", now_ms=0) is False
        assert store._load_failed is True
        # Subsequent call should still fail closed
        assert store.check_and_mark("bb22", now_ms=0) is False
        assert store._load_failed is True

    def test_empty_store_file_fails_closed(self, tmp_path):
        store = _store(tmp_path)
        store._path.write_text("")
        assert store.check_and_mark("aa11", now_ms=0) is False
        assert store._load_failed is True

    def test_non_hex_nonce_rejected(self, tmp_path):
        store = _store(tmp_path)
        assert store.check_and_mark("zzzz", now_ms=0) is False
        assert store.check_and_mark("gg11", now_ms=0) is False
        assert store.check_and_mark("", now_ms=0) is False

    def test_256_hex_chars_boundary_accepted(self, tmp_path):
        store = _store(tmp_path)
        assert store.check_and_mark("a" * 256, now_ms=0) is True


# --- _verify_payload: empty/long headers, all candidates fail --------------

class TestVerifyPayloadEdgeCases:
    def test_empty_header_values_refused(self, monkeypatch):
        fake = _fake_auth()
        monkeypatch.setattr(mod, "n8n_webhook_auth", fake)
        ok, reason = mod._verify_payload(_payload({}, {
            "x-superbot-timestamp": "",
            "x-superbot-nonce": "",
            "x-superbot-signature": ""}))
        assert ok is False
        assert reason == "no signature material in payload"
        assert fake.calls == []

    def test_very_long_header_values(self, monkeypatch):
        fake = _fake_auth()
        monkeypatch.setattr(mod, "n8n_webhook_auth", fake)
        long_ts = "1" * 500
        long_nonce = "a" * 200
        long_sig = "s" * 1000
        ok, reason = mod._verify_payload(_payload({}, {
            "x-superbot-timestamp": long_ts,
            "x-superbot-nonce": long_nonce,
            "x-superbot-signature": long_sig}))
        assert (ok, reason) == (True, "ok")
        assert fake.calls[0][0] == long_ts
        assert fake.calls[0][1] == long_nonce
        assert fake.calls[0][3] == long_sig

    def test_all_candidates_fail_refuses(self, monkeypatch):
        fake = _fake_auth(result=(False, "sig"))
        monkeypatch.setattr(mod, "n8n_webhook_auth", fake)
        ok, reason = mod._verify_payload(_payload({}, {
            "x-superbot-timestamp": "1", "x-superbot-nonce": "aa11",
            "x-superbot-signature": "sig"}))
        assert ok is False
        assert reason == "signature mismatch"
        assert len(fake.calls) == 2  # both compact candidates tried

    def test_body_is_none_uses_default_candidates(self, monkeypatch):
        fake = _fake_auth()
        monkeypatch.setattr(mod, "n8n_webhook_auth", fake)
        ok, reason = mod._verify_payload(_payload(None, {
            "x-superbot-timestamp": "1", "x-superbot-nonce": "aa11",
            "x-superbot-signature": "sig"}))
        # None body: json.dumps(None) = "null", candidates are ["null", "null"]
        assert ok is True
        assert fake.calls[0][2] == "null"


# --- _refuse: empty/special-char reason ------------------------------------

class TestRefuseEdgeCases:
    def test_refuse_empty_reason(self, capsys):
        rc = mod._refuse("")
        captured = capsys.readouterr()
        assert rc == 1
        assert json.loads(captured.out) == {
            "success": False, "error": "refused: "}
        assert "REFUSED coordination message: " in captured.err

    def test_refuse_special_characters(self, capsys):
        rc = mod._refuse("bad\ninput\twith\tquotes\"here")
        captured = capsys.readouterr()
        assert rc == 1
        out = json.loads(captured.out)
        assert out["error"] == 'refused: bad\ninput\twith\tquotes"here'
        assert captured.err == "REFUSED coordination message: bad\ninput\twith\tquotes\"here\n"


# --- _post_to_bus: None post_result, peer_status exception, empty to_agent --

class TestPostToBusEdgeCases:
    def test_post_result_none(self, monkeypatch):
        fake = _FakeAgentBus()
        fake.post_result = None  # override after init (init converts None to {"ok": True})
        _bus(monkeypatch, fake)
        result = mod._post_to_bus("ubuntu:opencode:x", "status", "hi", "t", "c1")
        assert result["delivered"] is False

    def test_peer_status_exception(self, monkeypatch):
        fake = _FakeAgentBus(status=RuntimeError("boom"))
        _bus(monkeypatch, fake)
        result = mod._post_to_bus("ubuntu:opencode:x", "status", "hi", "t", "c1")
        assert result == {"delivered": False, "reason": "bus error: boom"}

    def test_empty_to_agent(self, monkeypatch):
        fake = _FakeAgentBus()
        _bus(monkeypatch, fake)
        result = mod._post_to_bus("", "status", "hi", "t", "c1")
        assert fake.peer_calls == [""]
        assert result["delivered"] is True


class _FakeAgentBus:
    def __init__(self, status="ok", post_result=None, post_exc=None):
        self.status = status
        self.post_result = post_result if post_result is not None else {"ok": True}
        self.post_exc = post_exc
        self.peer_calls = []
        self.post_calls = []
        self.envelope_calls = []

    def peer_status(self, to_agent):
        self.peer_calls.append(to_agent)
        if isinstance(self.status, Exception):
            raise self.status
        return self.status

    def envelope(self, **kwargs):
        self.envelope_calls.append(kwargs)
        return {"v": 1, **kwargs}

    def post_envelope(self, env, timeout=None):
        self.post_calls.append((env, timeout))
        if self.post_exc is not None:
            raise self.post_exc
        return self.post_result


def _bus(monkeypatch, fake):
    monkeypatch.setitem(sys.modules, "agent_bus", fake)


# --- main(): missing fields defaults, body None/list, empty body string -----

class TestMainEdgeCases:
    def test_missing_fields_use_defaults(self, monkeypatch, tmp_path, capsys):
        body = {}  # all fields missing
        rc, captured, _ = self._run_main(monkeypatch, tmp_path,
                                        json.dumps({"body": body}))
        assert rc == 0
        pairs = self._pairs(captured["cmd"])
        assert pairs["--to-agent"] == "*"
        assert pairs["--type"] == "status"
        assert pairs["--body"] == ""
        assert pairs["--topic"] == "kalshi-superbot"
        assert "--correlation-id" not in captured["cmd"]
        out = json.loads(capsys.readouterr().out)
        assert out["success"] is True

    def test_body_is_none(self, monkeypatch, tmp_path, capsys):
        rc, captured, _ = self._run_main(
            monkeypatch, tmp_path, json.dumps({"body": None}))
        assert rc == 0
        pairs = self._pairs(captured["cmd"])
        assert pairs["--to-agent"] == "*"
        assert pairs["--body"] == ""

    def test_body_is_list(self, monkeypatch, tmp_path, capsys):
        rc, captured, _ = self._run_main(
            monkeypatch, tmp_path, json.dumps({"body": [1, 2, 3]}))
        assert rc == 0
        pairs = self._pairs(captured["cmd"])
        assert pairs["--to-agent"] == "*"
        assert pairs["--body"] == ""

    def test_correlation_id_empty_string_not_added(self, monkeypatch, tmp_path,
                                                   capsys):
        body = {"to_agent": "*", "type": "status", "body": "x",
                "correlation_id": ""}
        rc, captured, _ = self._run_main(monkeypatch, tmp_path,
                                        json.dumps({"body": body}))
        assert rc == 0
        cmd = captured["cmd"]
        assert "--correlation-id" not in cmd

    def test_empty_body_string(self, monkeypatch, tmp_path, capsys):
        body = {"to_agent": "ubuntu:opencode:x", "type": "status", "body": ""}
        rc, captured, _ = self._run_main(monkeypatch, tmp_path,
                                        json.dumps({"body": body}))
        assert rc == 0
        pairs = self._pairs(captured["cmd"])
        assert pairs["--body"] == ""
        out = json.loads(capsys.readouterr().out)
        assert out["success"] is True

    def test_bus_failure_advisory_still_success(self, monkeypatch, tmp_path,
                                                capsys):
        rc, _, _ = self._run_main(
            monkeypatch, tmp_path,
            json.dumps({"body": {"to_agent": "ubuntu:opencode:x"}}),
            bus_result={"delivered": False, "reason": "bus error: down"})
        assert rc == 0
        out = json.loads(capsys.readouterr().out)
        assert out["success"] is True
        assert out["bus"]["reason"] == "bus error: down"

    def test_metadata_fields_all_present(self, monkeypatch, tmp_path,
                                         capsys):
        body = {"to_agent": "ubuntu:opencode:beta", "type": "task.request",
                "body": "hello", "topic": "lane-beta",
                "correlation_id": "task-123"}
        rc, captured, _ = self._run_main(monkeypatch, tmp_path,
                                        json.dumps({"body": body}))
        assert rc == 0
        pairs = self._pairs(captured["cmd"])
        assert pairs["--from-agent"] == agent_identity.CODING_AGENT
        assert pairs["--to-agent"] == "ubuntu:opencode:beta"
        assert pairs["--type"] == "task.request"
        assert pairs["--topic"] == "lane-beta"
        assert pairs["--body"] == "hello"
        assert pairs["--correlation-id"] == "task-123"
        metadata = json.loads(pairs["--metadata"])
        assert metadata["source"] == "n8n_coordination"
        assert metadata["n8n_webhook"] == "superbot-coordinate"
        assert "timestamp" in metadata

    def test_mepalace_home_override(self, monkeypatch, tmp_path, capsys):
        body = {"to_agent": "*", "type": "status", "body": "x"}
        custom_home = tmp_path / "custom_mp_home"
        custom_home.mkdir()
        monkeypatch.setattr(mod, "MEMPALACE_HOME", str(custom_home))
        rc, captured, _ = self._run_main(monkeypatch, tmp_path,
                                        json.dumps({"body": body}))
        assert rc == 0
        assert captured["kwargs"]["cwd"] == str(custom_home)

    # -- helpers --

    @staticmethod
    def _run_main(monkeypatch, tmp_path, stdin_text, verify_result=(True, "ok"),
                  logstream_rc=0, logstream_stderr="", bus_result=None,
                  run_exc=None):
        monkeypatch.setattr(mod, "_verify_payload", lambda payload: verify_result)
        monkeypatch.setenv("MEMPALACE_HOME", str(tmp_path / "mp_home"))
        captured = {}

        def fake_run(cmd, **kwargs):
            captured["cmd"] = cmd
            captured["kwargs"] = kwargs
            if run_exc is not None:
                raise run_exc
            return SimpleNamespace(returncode=logstream_rc, stderr=logstream_stderr)

        monkeypatch.setattr(subprocess, "run", fake_run)
        monkeypatch.setattr(sys, "stdin", io.StringIO(stdin_text))
        if bus_result is None:
            bus_result = {"delivered": False, "reason": "broadcast"}
        monkeypatch.setattr(mod, "_post_to_bus", lambda *a, **k: bus_result)
        rc = mod.main()
        return rc, captured, bus_result

    @staticmethod
    def _pairs(cmd):
        start = cmd.index("--type")
        return dict(zip(cmd[start::2], cmd[start + 1::2]))


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
