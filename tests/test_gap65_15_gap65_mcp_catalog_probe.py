#!/usr/bin/env python3
"""GAP65-15: unit tests for tools/mcp_catalog_probe.py, focused on probe_one().

probe_one() drives one stdio MCP server through a real initialize /
notifications/initialized / tools/list exchange and classifies it into four
outcomes (config_disabled, spawn_or_handshake, handshake_ok_no_tools,
tools_listed) - never a silent pass. These tests exercise that classification
end to end with a local fake MCP server (a pure stdlib script, no network, keys
or services) plus mocked subprocess-free branches, and pin the parser and the
exit-code/summary logic around it.

DRY-only: the fake server is a local python script; nothing touches the network,
keys, services or a live DB.

REPORTED GAPS (pinned, not fixed; production untouched):
  G1 probe_one() raises AttributeError when tools/list returns a non-list or a
     list holding non-dict entries, even though the docstring says "never
     raises". Pinned with pytest.raises(AttributeError).
  G2 _servers() raises AttributeError when mcp.servers is a non-empty non-dict
     (e.g. a list) instead of returning an error note, so main() tracebacks
     instead of exiting 2. Pinned.

CHARACTERISATION (pinned, NOT gaps):
  - only literal enabled=False disables; the string "false" is still probed
  - a string "command" is rejected as "no command list" (Popen would accept it)
  - an empty command list falls through to args
  - a null/empty tools answer is handshake_ok_no_tools, not a failure
"""

from __future__ import annotations

import importlib.util
import json
import sys
import time
from pathlib import Path

import pytest

ROOT = Path("/opt/HydrogenBot")
TOOL_PATH = ROOT / "tools" / "mcp_catalog_probe.py"


def _load_tool():
    spec = importlib.util.spec_from_file_location(
        "mcp_catalog_probe_gap65_15", str(TOOL_PATH)
    )
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


CM = _load_tool()


# ---------------------------------------------------------------------------
# fake stdio MCP server: reads JSON-RPC lines from stdin, answers id 1/2
# ---------------------------------------------------------------------------

_FAKE_SRC = r'''import json
import os
import sys
import time

mode = sys.argv[1] if len(sys.argv) > 1 else "ok"
payload = json.loads(sys.argv[2]) if len(sys.argv) > 2 else None


def send(obj):
    sys.stdout.write(json.dumps(obj) + "\n")
    sys.stdout.flush()


INIT = {"jsonrpc": "2.0", "id": 1,
        "result": {"protocolVersion": "2024-11-05", "capabilities": {}}}

if mode == "garbage":
    sys.stdout.write("this is not json\n")
    sys.stdout.flush()

if mode == "env" and payload is not None:
    payload = list(payload) + [
        {"name": "marker-" + os.environ.get("PROBE_ENV_MARKER", "missing")}]

for raw in sys.stdin:
    line = raw.strip()
    if not line:
        continue
    try:
        msg = json.loads(line)
    except json.JSONDecodeError:
        continue
    mid = msg.get("id")
    if mid is None:
        continue
    if mid == 1:
        if mode in ("noinit", "stderr_noinit"):
            if mode == "stderr_noinit":
                sys.stderr.write("boom-stderr-marker\n")
                sys.stderr.flush()
            time.sleep(30)
            continue
        if mode == "init_only":
            send(INIT)
            time.sleep(30)
            continue
        send(INIT)
    elif mid == 2:
        if mode == "tools_not_list":
            send({"jsonrpc": "2.0", "id": 2, "result": {"tools": payload}})
        elif mode == "null_result":
            send({"jsonrpc": "2.0", "id": 2, "result": None})
        elif mode == "empty_tools":
            send({"jsonrpc": "2.0", "id": 2, "result": {"tools": []}})
        elif mode == "tools_null":
            send({"jsonrpc": "2.0", "id": 2, "result": {"tools": None}})
        else:
            send({"jsonrpc": "2.0", "id": 2, "result": {"tools": payload}})
'''


def _fake_cmd(tmp_path, mode, payload=None):
    script = tmp_path / ("fake_mcp_%s.py" % mode)
    script.write_text(_FAKE_SRC, encoding="ascii")
    argv = [sys.executable, str(script), mode]
    if payload is not None:
        argv.append(json.dumps(payload))
    return argv


def _probe(cfg, monkeypatch, timeout=5.0):
    """Run probe_one.

    Success paths get a generous deadline (5s) so a loaded box cannot turn a
    healthy fake server into a false spawn_or_handshake; the three intentional
    hang tests pass timeout=3.0 so they fail fast on purpose.
    """
    monkeypatch.setattr(CM, "HANDSHAKE_TIMEOUT_S", timeout)
    return CM.probe_one("srv", cfg)


# ---------------------------------------------------------------------------
# probe_one(): classification matrix
# ---------------------------------------------------------------------------

class TestProbeOneClassification:
    def test_probe_one_enabled_false_is_config_disabled_without_spawn(
            self, tmp_path, monkeypatch):
        cfg = {"enabled": False,
               "command": ["/nonexistent/iota-probe-no-such-binary"]}
        r = _probe(cfg, monkeypatch)
        # If it had spawned, this would be spawn_or_handshake, so a
        # config_disabled result proves the server was never started.
        assert r["state"] == "config_disabled"
        assert "enabled=false" in r["why"]
        assert "config answer" in r["why"]

    def test_probe_one_no_command_is_config_disabled(self, tmp_path, monkeypatch):
        r = _probe({"enabled": True}, monkeypatch)
        assert r["state"] == "config_disabled"
        assert "no command list" in r["why"]

    def test_probe_one_string_command_is_not_a_command_list(
            self, tmp_path, monkeypatch):
        # Characterisation, not a gap: Popen accepts a string command, but the
        # tool requires a list and reports a config answer instead.
        r = _probe({"enabled": True, "command": "server-cmd"}, monkeypatch)
        assert r["state"] == "config_disabled"
        assert "no command list" in r["why"]

    def test_probe_one_empty_command_falls_through_to_args(
            self, tmp_path, monkeypatch):
        cmd = _fake_cmd(tmp_path, "ok", [{"name": "a"}])
        r = _probe({"enabled": True, "command": [], "args": cmd}, monkeypatch)
        assert r["state"] == "tools_listed"
        assert r["tools"] == 1

    def test_probe_one_args_only_is_used_when_no_command(
            self, tmp_path, monkeypatch):
        cmd = _fake_cmd(tmp_path, "ok", [{"name": "a"}])
        r = _probe({"enabled": True, "args": cmd}, monkeypatch)
        assert r["state"] == "tools_listed"
        assert r["tools"] == 1

    def test_probe_one_tools_listed_reports_count_sample_and_why(
            self, tmp_path, monkeypatch):
        names = ["zeta", "alpha", "mu", "beta", "gamma", "delta"]
        tools = [{"name": n} for n in names]
        cmd = _fake_cmd(tmp_path, "ok", tools)
        r = _probe({"enabled": True, "command": cmd}, monkeypatch)
        assert r["state"] == "tools_listed"
        assert r["tools"] == 6
        # Sample is sorted and capped at 5.
        assert r["sample"] == ["alpha", "beta", "delta", "gamma", "mu"]
        assert r["why"] == "6 tools registered over a real handshake"

    def test_probe_one_tools_entries_without_name_use_question_mark(
            self, tmp_path, monkeypatch):
        tools = [{"description": "x"}, {"name": "real"}]
        cmd = _fake_cmd(tmp_path, "ok", tools)
        r = _probe({"enabled": True, "command": cmd}, monkeypatch)
        assert r["state"] == "tools_listed"
        assert r["sample"] == ["?", "real"]

    def test_probe_one_empty_tools_is_handshake_ok_no_tools(
            self, tmp_path, monkeypatch):
        cmd = _fake_cmd(tmp_path, "empty_tools")
        r = _probe({"enabled": True, "command": cmd}, monkeypatch)
        assert r["state"] == "handshake_ok_no_tools"
        assert "ZERO tools" in r["why"]

    def test_probe_one_null_tools_is_handshake_ok_no_tools(
            self, tmp_path, monkeypatch):
        cmd = _fake_cmd(tmp_path, "tools_null")
        r = _probe({"enabled": True, "command": cmd}, monkeypatch)
        assert r["state"] == "handshake_ok_no_tools"

    def test_probe_one_null_result_is_handshake_ok_no_tools(
            self, tmp_path, monkeypatch):
        cmd = _fake_cmd(tmp_path, "null_result")
        r = _probe({"enabled": True, "command": cmd}, monkeypatch)
        assert r["state"] == "handshake_ok_no_tools"

    def test_probe_one_initialize_only_is_spawn_or_handshake(
            self, tmp_path, monkeypatch):
        cmd = _fake_cmd(tmp_path, "init_only")
        start = time.monotonic()
        r = _probe({"enabled": True, "command": cmd}, monkeypatch, timeout=3.0)
        elapsed = time.monotonic() - start
        assert r["state"] == "spawn_or_handshake"
        assert "tools/list never answered" in r["why"]
        assert elapsed < 5  # the patched deadline bound the wait

    def test_probe_one_no_initialize_response_reports_stdout(
            self, tmp_path, monkeypatch):
        cmd = _fake_cmd(tmp_path, "noinit")
        r = _probe({"enabled": True, "command": cmd}, monkeypatch, timeout=3.0)
        assert r["state"] == "spawn_or_handshake"
        assert "no initialize response" in r["why"]
        assert "stdout 0 bytes" in r["why"]

    def test_probe_one_stderr_is_reported_on_failed_handshake(
            self, tmp_path, monkeypatch):
        cmd = _fake_cmd(tmp_path, "stderr_noinit")
        r = _probe({"enabled": True, "command": cmd}, monkeypatch, timeout=3.0)
        assert r["state"] == "spawn_or_handshake"
        assert "no initialize response" in r["why"]
        assert "boom-stderr-marker" in r["why"]

    def test_probe_one_malformed_stdout_line_is_skipped(
            self, tmp_path, monkeypatch):
        tools = [{"name": "a"}, {"name": "b"}]
        cmd = _fake_cmd(tmp_path, "garbage", tools)
        r = _probe({"enabled": True, "command": cmd}, monkeypatch)
        assert r["state"] == "tools_listed"
        assert r["tools"] == 2
        assert r["sample"] == ["a", "b"]

    def test_probe_one_spawn_failure_is_spawn_or_handshake(
            self, tmp_path, monkeypatch):
        r = _probe({"enabled": True,
                    "command": ["/nonexistent/iota-probe-no-such-binary"]},
                   monkeypatch)
        assert r["state"] == "spawn_or_handshake"
        assert "could not run" in r["why"]

    def test_probe_one_environment_is_forwarded(self, tmp_path, monkeypatch):
        cmd = _fake_cmd(tmp_path, "env", [{"name": "base"}])
        r = _probe({"enabled": True, "command": cmd,
                    "environment": {"PROBE_ENV_MARKER": "fromcfg"}},
                   monkeypatch)
        assert r["state"] == "tools_listed"
        assert r["tools"] == 2
        assert "marker-fromcfg" in r["sample"]

    def test_probe_one_enabled_string_false_is_probed_characterisation(
            self, tmp_path, monkeypatch):
        # Characterisation, not a gap: only literal False disables, so the
        # string "false" is treated as enabled and probed.
        cmd = _fake_cmd(tmp_path, "ok", [{"name": "a"}])
        r = _probe({"enabled": "false", "command": cmd}, monkeypatch)
        assert r["state"] == "tools_listed"
        assert r["tools"] == 1

    def test_probe_one_non_dict_tool_entry_raises_gap(self, tmp_path, monkeypatch):
        # GAP G1 (pinned, not fixed): the docstring says probe_one never
        # raises, but a tools/list entry that is not an object crashes the
        # sample comprehension with AttributeError.
        cmd = _fake_cmd(tmp_path, "tools_not_list", ["a", "b"])
        with pytest.raises(AttributeError):
            _probe({"enabled": True, "command": cmd}, monkeypatch)


# ---------------------------------------------------------------------------
# _servers(): config loading / filtering / malformed shape
# ---------------------------------------------------------------------------

class TestServers:
    def test_servers_missing_config_returns_error_note(self, tmp_path):
        servers, note = CM._servers(tmp_path / "missing.json")
        assert servers == {}
        assert note.startswith("config not found:")

    def test_servers_unreadable_json_returns_error_note(self, tmp_path):
        p = tmp_path / "bad.json"
        p.write_text("{not json", encoding="ascii")
        servers, note = CM._servers(p)
        assert servers == {}
        assert note.startswith("config unreadable:")

    def test_servers_filters_non_dict_entries(self, tmp_path):
        p = tmp_path / "ok.json"
        p.write_text(json.dumps({"mcp": {"servers": {
            "alpha": {"command": ["a"]},
            "beta": "not-a-dict",
            "gamma": 3,
        }}}), encoding="ascii")
        servers, note = CM._servers(p)
        assert note == "ok"
        assert set(servers) == {"alpha"}

    def test_servers_without_mcp_key_is_empty_ok(self, tmp_path):
        p = tmp_path / "none.json"
        p.write_text("{}", encoding="ascii")
        assert CM._servers(p) == ({}, "ok")

    def test_servers_non_dict_servers_list_raises_gap(self, tmp_path):
        # GAP G2 (pinned, not fixed): a non-empty non-dict mcp.servers raises
        # AttributeError instead of returning an error note, so main() would
        # traceback rather than exit 2.
        p = tmp_path / "badshape.json"
        p.write_text(json.dumps({"mcp": {"servers": ["alpha"]}}),
                     encoding="ascii")
        with pytest.raises(AttributeError):
            CM._servers(p)
        # Same defect through the CLI boundary: main() propagates instead of
        # exiting 2, so a malformed config is not a clean usage error.
        with pytest.raises(AttributeError):
            CM.main(["--config", str(p)])


# ---------------------------------------------------------------------------
# main(): summary/exit-code contract
# ---------------------------------------------------------------------------

def _fake_probe(recorder, mapping):
    def fake(name, cfg):
        recorder.append(name)
        return mapping[name]
    return fake


class TestMain:
    def _write_config(self, tmp_path, servers):
        p = tmp_path / "oc.json"
        p.write_text(json.dumps({"mcp": {"servers": servers}}),
                     encoding="ascii")
        return p

    def test_main_exit_0_and_summary_when_all_listed(
            self, tmp_path, monkeypatch, capsys):
        p = self._write_config(tmp_path, {
            "alpha": {"command": ["a"]},
            "beta": {"command": ["b"]},
        })
        seen = []
        monkeypatch.setattr(CM, "probe_one", _fake_probe(seen, {
            "alpha": {"server": "alpha", "state": "tools_listed", "tools": 1},
            "beta": {"server": "beta", "state": "tools_listed", "tools": 2},
        }))
        rc = CM.main(["--config", str(p)])
        out = json.loads(capsys.readouterr().out)
        assert rc == 0
        assert seen == ["alpha", "beta"]  # sorted when no --server filter
        assert out["servers"] == 2
        assert out["summary"] == {"tools_listed": 2}
        assert out["failed"] == []

    def test_main_exit_1_when_one_server_fails(
            self, tmp_path, monkeypatch, capsys):
        p = self._write_config(tmp_path, {
            "alpha": {"command": ["a"]},
            "beta": {"command": ["b"]},
        })
        monkeypatch.setattr(CM, "probe_one", _fake_probe([], {
            "alpha": {"server": "alpha", "state": "tools_listed", "tools": 1},
            "beta": {"server": "beta",
                     "state": "handshake_ok_no_tools",
                     "why": "ZERO tools"},
        }))
        rc = CM.main(["--config", str(p)])
        out = json.loads(capsys.readouterr().out)
        assert rc == 1
        assert out["summary"] == {"tools_listed": 1,
                                 "handshake_ok_no_tools": 1}
        assert [r["server"] for r in out["failed"]] == ["beta"]

    def test_main_exit_2_on_unreadable_config(
            self, tmp_path, monkeypatch, capsys):
        monkeypatch.setattr(CM, "probe_one", _fake_probe([], {}))
        rc = CM.main(["--config", str(tmp_path / "missing.json")])
        out = json.loads(capsys.readouterr().out)
        assert rc == 2
        assert "error" in out
        assert out["error"].startswith("config not found:")

    def test_main_server_filter_probes_only_named(
            self, tmp_path, monkeypatch, capsys):
        p = self._write_config(tmp_path, {
            "alpha": {"command": ["a"]},
            "beta": {"command": ["b"]},
        })
        seen = []
        monkeypatch.setattr(CM, "probe_one", _fake_probe(seen, {
            "alpha": {"server": "alpha", "state": "tools_listed", "tools": 1},
            "beta": {"server": "beta", "state": "tools_listed", "tools": 2},
        }))
        rc = CM.main(["--config", str(p), "--server", "beta"])
        out = json.loads(capsys.readouterr().out)
        assert rc == 0
        assert seen == ["beta"]
        assert out["servers"] == 1