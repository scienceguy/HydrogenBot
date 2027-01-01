#!/usr/bin/env python3
"""GAP57-02: tools/repro_mempalace_event_append.py MCP-boundary repro.

Contract under test (pure fixtures: a fake stdio MCP server in tmp_path; no
live network, keys, services or mempalace state):

  * _summarize: an id-2 JSON-RPC error is reported as {"ok": False,
    "jsonrpc_error": <error>} (the -32000 "Internal tool error" case); a
    successful id-2 result as {"ok": True, "result": ...}; non-JSON lines are
    skipped; a response with no id 2 is reported as unparsed with the raw tail.
  * drive: sends the exact 3-message stdio sequence (initialize with
    protocolVersion 2024-11-05, notifications/initialized, then tools/call for
    mempalace_event_append with the given arguments), and reports the id-2
    reply. A server that never answers times out ("no answer ... within Ns");
    one that exits without answering is reported as not-ok (no answer or a
    failed stdin write); non-JSON noise before the answer is tolerated.
  * CASES: the matrix is complete and intentionally malformed in the documented
    ways (no_topic lacks topic; no_correlation_id lacks it; no_status lacks
    status; one_word_body/empty_body are the short/empty bodies;
    task_reply_type/chat_message_type are non-status types; minimal is the
    bare minimum).
  * main: --case runs one case and prints parseable JSON, exiting 0; an
    unknown --case exits 2 (argparse).

DRY-only audit. No production source edits, no commit, no live orders.
"""
import json
import os
import pathlib
import stat
import subprocess
import sys

import pytest

TOOL_PATH = pathlib.Path(__file__).resolve().parent.parent / "tools/repro_mempalace_event_append.py"


def _load_tool():
    import importlib.util
    spec = importlib.util.spec_from_file_location("repro_mp_gap57", TOOL_PATH)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture(scope="module")
def repro():
    return _load_tool()


FAKE_SRC = '''#!/usr/bin/env python3
import json, os, sys, time
MODE = {mode!r}
RESP = {resp!r}
LOG = {log!r}
for line in sys.stdin:
    if LOG:
        with open(LOG, "a") as f:
            f.write(line)
    if '"id":2' in line.replace(" ", ""):
        if MODE == "hang":
            time.sleep(30)
        if MODE == "close":
            sys.exit(0)
        if MODE == "noise":
            sys.stdout.write("not json\\n")
            sys.stdout.flush()
        if RESP and os.path.exists(RESP):
            sys.stdout.write(open(RESP).read().strip() + "\\n")
        else:
            sys.stdout.write(json.dumps({{"jsonrpc": "2.0", "id": 2,
                "error": {{"code": -32000, "message": "Internal tool error"}}}}))
            sys.stdout.write("\\n")
        sys.stdout.flush()
        sys.exit(0)
'''


def _fake_server(tmp_path, mode="error", resp=None, log=None):
    """Write an executable fake MCP server with mode/resp/log baked in."""
    path = tmp_path / ("fake_server_%s.py" % mode)
    path.write_text(FAKE_SRC.format(mode=mode, resp=resp, log=log), encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IEXEC | stat.S_IXGRP | stat.S_IXOTH)
    return str(path)


def _id2_error(code=-32000, message="Internal tool error"):
    return json.dumps({"jsonrpc": "2.0", "id": 2,
                      "error": {"code": code, "message": message}})


def _id2_result(result):
    return json.dumps({"jsonrpc": "2.0", "id": 2, "result": result})


# ---- _summarize: pure JSON-RPC response classification ----------------------

def test_summarize_jsonrpc_error_is_reported_not_raised(repro):
    res = repro._summarize([_id2_error()])
    assert res["ok"] is False
    assert res["jsonrpc_error"]["code"] == -32000
    assert res["jsonrpc_error"]["message"] == "Internal tool error"


def test_summarize_success_result(repro):
    res = repro._summarize([_id2_result({"content": [{"type": "text"}]})])
    assert res["ok"] is True
    assert res["result"] == {"content": [{"type": "text"}]}


def test_summarize_skips_non_json_lines(repro):
    res = repro._summarize(["not json at all", "", "also not json", _id2_error()])
    assert res["ok"] is False
    assert res["jsonrpc_error"]["code"] == -32000


def test_summarize_without_id2_is_unparsed(repro):
    res = repro._summarize(['{"jsonrpc": "2.0", "id": 1, "result": {}}'])
    assert res["ok"] is False
    assert "unparsed" in res["why"]
    assert res["raw"]  # the tail is preserved for diagnosis


def test_summarize_ignores_initialization_and_notification(repro):
    lines = [
        json.dumps({"jsonrpc": "2.0", "id": 1, "result": {"protocolVersion": "2024-11-05"}}),
        json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}),
        _id2_result({"ok": True}),
    ]
    res = repro._summarize(lines)
    assert res["ok"] is True and res["result"] == {"ok": True}


# ---- drive: the exact stdio JSON-RPC sequence ------------------------------

def test_drive_sends_initialize_then_tools_call(repro, tmp_path):
    log = tmp_path / "req.log"
    fake = _fake_server(tmp_path, "error", log=str(log))
    res = repro.drive(fake, {"type": "status", "body": "x"}, timeout=10)
    assert res["ok"] is False and "jsonrpc_error" in res
    lines = [json.loads(x) for x in log.read_text(encoding="utf-8").splitlines() if x.strip()]
    assert len(lines) == 3
    assert lines[0]["method"] == "initialize"
    assert lines[0]["params"]["protocolVersion"] == "2024-11-05"
    assert lines[0]["params"]["clientInfo"]["name"] == "gamma-repro"
    assert lines[1]["method"] == "notifications/initialized"
    assert "id" not in lines[1]
    assert lines[2]["method"] == "tools/call"
    assert lines[2]["params"]["name"] == "mempalace_event_append"
    assert lines[2]["params"]["arguments"] == {"type": "status", "body": "x"}


def test_drive_reports_jsonrpc_error_from_fake_server(repro, tmp_path):
    fake = _fake_server(tmp_path, "error")
    res = repro.drive(fake, {"type": "status"}, timeout=10)
    assert res["ok"] is False
    assert res["jsonrpc_error"]["code"] == -32000


def test_drive_returns_result_from_fake_server(repro, tmp_path):
    resp = tmp_path / "resp.json"
    resp.write_text(_id2_result({"content": [{"type": "text", "text": "ok"}]}), encoding="utf-8")
    fake = _fake_server(tmp_path, "error", resp=str(resp))
    res = repro.drive(fake, {"type": "status"}, timeout=10)
    assert res["ok"] is True
    assert res["result"] == {"content": [{"type": "text", "text": "ok"}]}


def test_drive_tolerates_non_json_output_before_answer(repro, tmp_path):
    resp = tmp_path / "resp.json"
    resp.write_text(_id2_result({"ok": 1}), encoding="utf-8")
    fake = _fake_server(tmp_path, "noise", resp=str(resp))
    res = repro.drive(fake, {"type": "status"}, timeout=10)
    assert res["ok"] is True and res["result"] == {"ok": 1}


def test_drive_timeout_when_server_never_answers(repro, tmp_path):
    fake = _fake_server(tmp_path, "hang")
    res = repro.drive(fake, {"type": "status"}, timeout=1)
    assert res["ok"] is False
    assert "no answer" in res["why"]
    assert "1s" in res["why"]


def test_drive_server_exit_without_answer_is_not_ok(repro, tmp_path):
    fake = _fake_server(tmp_path, "close")
    res = repro.drive(fake, {"type": "status"}, timeout=10)
    assert res["ok"] is False
    assert ("no answer" in res["why"]) or ("stdin write failed" in res["why"])


def test_drive_empty_still_sends_the_full_sequence(repro, tmp_path):
    """Even a minimal args dict produces the 3-message sequence (no crash)."""
    log = tmp_path / "req2.log"
    fake = _fake_server(tmp_path, "error", log=str(log))
    res = repro.drive(fake, {}, timeout=10)
    assert res["ok"] is False
    lines = [json.loads(x) for x in log.read_text(encoding="utf-8").splitlines() if x.strip()]
    assert len(lines) == 3
    assert lines[2]["params"]["arguments"] == {}


# ---- CASES: the malformed-input matrix -------------------------------------

def test_cases_matrix_shape_and_documented_gaps(repro):
    cases = repro.CASES
    required = {"type", "stream", "room", "from_agent"}
    for name, case in cases.items():
        assert required <= set(case), name
        assert case["stream"] == "project/hydrogenbot"
        assert case["room"] == "status"
    assert "topic" in cases["full"] and "correlation_id" in cases["full"]
    assert "status" in cases["full"]
    assert "topic" not in cases["no_topic"]
    assert "correlation_id" not in cases["no_correlation_id"]
    assert "status" not in cases["no_status"]
    assert cases["one_word_body"]["body"] == "gamma-repro"
    assert cases["empty_body"]["body"] == ""
    assert cases["task_reply_type"]["type"] == "task.reply"
    assert cases["chat_message_type"]["type"] == "chat.message"
    assert set(cases["minimal"]) == {"type", "stream", "room", "from_agent"}
    # the full case is the padded ~1.4 KB body from the original report
    assert len(cases["full"]["body"]) > 1300


def test_cases_are_distinct_intentional_variants(repro):
    assert len(repro.CASES) == 9
    bodies = {c["body"] for c in repro.CASES.values() if "body" in c}
    # three distinct bodies: the padded ~1.4 KB BODY, the one-word
    # "gamma-repro", and the empty string
    assert len(bodies) == 3
    assert "" in bodies
    assert "gamma-repro" in bodies
    padded = [b for b in bodies if len(b) > 1300]
    assert len(padded) == 1 and len(padded[0]) > 1300
    assert repro.CASES["empty_body"]["body"] == ""


# ---- main: CLI contract -----------------------------------------------------

def test_main_single_case_emits_parseable_json(repro, tmp_path, capsys):
    fake = _fake_server(tmp_path, "error")
    rc = repro.main(["--server", fake, "--case", "full", "--timeout", "10"])
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out["case"] == "full"
    assert out["ok"] is False
    assert out["jsonrpc_error"]["code"] == -32000


def test_main_unknown_case_raises_keyerror_gap(repro, capsys):
    # GAP: repro_mempalace_event_append.main() does not validate --case against
    # CASES; an unknown name raises KeyError instead of an argparse exit 2.
    # Reported here as the observed behavior so the contract mismatch is visible,
    # not hidden behind a try/except. Fixing the tool is a separate money-path-
    # free change; this test pins the current behavior.
    with pytest.raises(KeyError):
        repro.main(["--case", "does_not_exist"])


def test_main_all_cases_against_fake_server(repro, tmp_path, capsys):
    fake = _fake_server(tmp_path, "error")
    rc = repro.main(["--server", fake, "--timeout", "10"])
    assert rc == 0
    out = capsys.readouterr().out
    # one JSON object per case (indent=1 is multi-line, so count the case keys)
    assert out.count('"case":') == len(repro.CASES) == 9
    assert out.count('"jsonrpc_error"') == 9  # every case errors on the fake
