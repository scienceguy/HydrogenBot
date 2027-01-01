#!/usr/bin/env python3
"""GAP62-06: scripts/send_command.py - signed control-command enqueue contract.

Pure/mocked fixtures: the per-identity HMAC signer/verifier and the SQLite
handle are replaced, so no live keys, network, DB or services are touched.
The two paths are tested separately:

* operator path (--command/--by/--reason/--payload-json): signs and enqueues;
* n8n path (--stdin): re-verifies the verify-node envelope and enqueues.

Covered:
  * operator: compact payload_json (command first, no spaces), reason attached
    only for pause_entries/resume_entries and never overriding a payload
    reason, non-dict/invalid payload-json refused, non-allowlisted sender
    refused, default sender "operator", sign_body args (ts ms, nonce, body,
    identity), enqueue None -> exit 2 replay/DB failure, nonce is uuid4 hex
  * stdin: invalid JSON refused, non-object stdin is a DOCUMENTED GAP (it
    crashes with AttributeError/exit 1 instead of exit 2), body list/scalar
    refused with the exact reason, headers case-insensitive and non-ASCII
    preserved, body-as-JSON-string stored raw (not re-canonicalised),
    verify identity taken from the body agent_id, allowlist and payload
    object checks, verify failure refused with no enqueue, headers non-dict
    passes None through to verify, enqueue None refused, no-args usage error
  * the two paths do not cross: operator signs and never verifies, stdin
    verifies and never signs

DRY-only: no production edits, no live orders/network/keys/services.

DOCUMENTED GAP (kept failing, not weakened): valid JSON but not an object on
stdin ("5", "[]", "null") raises AttributeError inside _from_stdin before any
refusal path, so the CLI exits 1 with a traceback instead of the documented
exit 2 clean refusal. Suggested one-line fix in _from_stdin, after the
json.loads: `if not isinstance(payload, dict): return _refuse("stdin body
must be a JSON object")`.
"""

from __future__ import annotations

import contextlib
import io
import json
import string
import sys
import time as _real_time
from pathlib import Path
from types import SimpleNamespace

import pytest

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "scripts"))

import send_command as S  # noqa: E402

# the real nonce generator, for the format test (the fixture patches it)
REAL_MK_NONCE = S._mk_nonce

FIXED_TS_MS = 1796256030000
FIXED_NONCE = "n" * 32
ALLOWED = frozenset({"operator", "n8n", "ubuntu:opencode:kalshi_deepbot"})


class _FakeTime:
    @staticmethod
    def time():
        return FIXED_TS_MS / 1000.0

    @staticmethod
    def strftime(fmt, tm):
        return _real_time.strftime(fmt, tm)

    @staticmethod
    def gmtime(t):
        return _real_time.gmtime(t)


class FakeDB:
    def __init__(self, row_id=7):
        self.calls = []
        self.row_id = row_id

    def enqueue_control_command(self, **kwargs):
        self.calls.append(kwargs)
        return self.row_id


class _Recorder:
    def __init__(self):
        self.calls = []
        self.ok = True
        self.reason = "ok"

    def __call__(self, *args, **kwargs):
        self.calls.append({"args": args, "kwargs": kwargs})
        return (self.ok, self.reason)


class _Verifier(_Recorder):
    def __call__(self, ts, nonce, body_str, sig, identity=None):
        # mirror verify_request's first guard: missing signed fields are
        # refused before any signature check (real: "missing signed fields")
        if ts is None or nonce is None or sig is None:
            self.calls.append({"ts": ts, "nonce": nonce, "body": body_str,
                               "sig": sig, "identity": identity})
            return (False, "missing signed fields")
        self.calls.append({"ts": ts, "nonce": nonce, "body": body_str,
                           "sig": sig, "identity": identity})
        return (self.ok, self.reason)


class _Signer(_Recorder):
    def __call__(self, ts_ms, nonce, body_str, identity=None):
        self.calls.append({"ts": ts_ms, "nonce": nonce, "body": body_str,
                           "identity": identity})
        return "SIG"


@pytest.fixture
def harness(monkeypatch):
    db = FakeDB()
    verifier = _Verifier()
    signer = _Signer()
    monkeypatch.setattr(S, "get_local_db", lambda: db)
    monkeypatch.setattr(S, "_mk_nonce", lambda: FIXED_NONCE)
    monkeypatch.setattr(S, "time", _FakeTime)
    monkeypatch.setattr(S, "allowed_senders", lambda: ALLOWED)
    monkeypatch.setattr(S.n8n_webhook_auth, "verify_request", verifier)
    monkeypatch.setattr(S.n8n_webhook_auth, "sign_body", signer)
    return SimpleNamespace(db=db, verifier=verifier, signer=signer)


def invoke(monkeypatch, argv, stdin_text=None):
    if stdin_text is not None:
        monkeypatch.setattr(sys, "stdin", io.StringIO(stdin_text))
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = S.main(argv)
    return code, out.getvalue(), err.getvalue()


def envelope(body, headers=None):
    if headers is None:
        headers = {"x-superbot-timestamp": str(FIXED_TS_MS),
                   "x-superbot-nonce": FIXED_NONCE,
                   "x-superbot-signature": "SIG"}
    return json.dumps({"body": body, "headers": headers})


def refused(err: str) -> dict:
    return json.loads(err)


# ---------------------------------------------------------------------------
# operator path
# ---------------------------------------------------------------------------


class TestOperatorPath:
    def test_pause_enqueues_compact_payload_with_reason(self, harness, monkeypatch):
        code, out, err = invoke(
            monkeypatch,
            ["--command", "pause_entries", "--by", "operator",
             "--reason", "vol spike", "--payload-json", '{"per_trade_pct": 0.04}'],
        )
        assert code == 0
        assert json.loads(out) == {"accepted": True, "command": "pause_entries",
                                  "agent_id": "operator", "row_id": 7}
        assert harness.db.calls == [{
            "command": "pause_entries", "agent_id": "operator",
            "nonce": FIXED_NONCE, "ts": FIXED_TS_MS,
            "payload_json": '{"command":"pause_entries","per_trade_pct":0.04,"reason":"vol spike"}',
            "signature": "SIG",
        }]
        # the operator path signs and never verifies
        assert harness.signer.calls == [{
            "ts": FIXED_TS_MS, "nonce": FIXED_NONCE,
            "body": '{"command":"pause_entries","per_trade_pct":0.04,"reason":"vol spike"}',
            "identity": "operator",
        }]
        assert harness.verifier.calls == []

    def test_reason_not_attached_to_other_commands(self, harness, monkeypatch):
        code, _, err = invoke(
            monkeypatch,
            ["--command", "request_status", "--by", "operator", "--reason", "why"],
        )
        assert code == 0
        assert harness.db.calls[0]["payload_json"] == '{"command":"request_status"}'
        assert "reason" not in harness.db.calls[0]["payload_json"]

    def test_reason_does_not_override_payload_reason(self, harness, monkeypatch):
        code, _, _ = invoke(
            monkeypatch,
            ["--command", "pause_entries", "--by", "operator",
             "--reason", "cli", "--payload-json", '{"reason":"body"}'],
        )
        assert code == 0
        assert harness.db.calls[0]["payload_json"] == '{"command":"pause_entries","reason":"body"}'

    def test_payload_must_be_json_object(self, harness, monkeypatch):
        code, _, err = invoke(
            monkeypatch,
            ["--command", "pause_entries", "--payload-json", "[1,2]"],
        )
        assert code == 2
        assert refused(err)["reason"] == "payload: payload must be an object"
        assert harness.db.calls == []

    def test_invalid_payload_json_refused(self, harness, monkeypatch):
        code, _, err = invoke(
            monkeypatch,
            ["--command", "pause_entries", "--payload-json", "not json"],
        )
        assert code == 2
        assert refused(err)["reason"].startswith("payload: ")
        assert harness.db.calls == []

    def test_unallowlisted_sender_refused(self, harness, monkeypatch):
        code, _, err = invoke(
            monkeypatch,
            ["--command", "pause_entries", "--by", "evil"],
        )
        assert code == 2
        assert refused(err)["reason"] == "sender not allowlisted: 'evil'"
        assert harness.db.calls == []
        assert harness.signer.calls == []  # refused before signing

    def test_default_sender_is_operator(self, harness, monkeypatch):
        code, _, _ = invoke(monkeypatch, ["--command", "request_status"])
        assert code == 0
        assert harness.db.calls[0]["agent_id"] == "operator"
        assert harness.signer.calls[0]["identity"] == "operator"

    def test_enqueue_none_refused_as_replay(self, harness, monkeypatch):
        harness.db.row_id = None
        code, _, err = invoke(
            monkeypatch, ["--command", "pause_entries", "--by", "operator"],
        )
        assert code == 2
        assert refused(err)["reason"] == "replayed nonce or DB insert failed"

    def test_nonce_is_uuid_hex(self, harness):
        a, b = REAL_MK_NONCE(), REAL_MK_NONCE()
        assert len(a) == 32 and all(c in string.hexdigits for c in a)
        assert a != b


# ---------------------------------------------------------------------------
# stdin (n8n) path
# ---------------------------------------------------------------------------


class TestStdinPath:
    def test_invalid_json_refused(self, harness, monkeypatch):
        code, _, err = invoke(monkeypatch, ["--stdin"], stdin_text="{bad")
        assert code == 2
        assert refused(err)["reason"] == "invalid JSON on stdin"
        assert harness.db.calls == []

    def test_body_list_is_not_an_object(self, harness, monkeypatch):
        code, _, err = invoke(
            monkeypatch, ["--stdin"],
            stdin_text=envelope([1, 2]),
        )
        assert code == 2
        assert refused(err)["reason"] == "body must be a JSON object"
        assert harness.db.calls == []

    def test_body_scalar_string_is_not_json(self, harness, monkeypatch):
        code, _, err = invoke(monkeypatch, ["--stdin"], stdin_text=envelope("hello"))
        assert code == 2
        assert refused(err)["reason"] == "body is not a JSON object"
        assert harness.db.calls == []

    def test_body_scalar_number_is_not_an_object(self, harness, monkeypatch):
        code, _, err = invoke(monkeypatch, ["--stdin"], stdin_text=envelope(5))
        assert code == 2
        assert refused(err)["reason"] == "body must be a JSON object"
        assert harness.db.calls == []

    def test_headers_case_insensitive_and_non_ascii_preserved(self, harness, monkeypatch):
        code, out, _ = invoke(
            monkeypatch, ["--stdin"],
            stdin_text=json.dumps({
                "body": {"command": "pause_entries", "agent_id": "operator",
                         "reason": "vol spike \u00fc"},
                "headers": {"X-Superbot-Timestamp": str(FIXED_TS_MS),
                           "X-Superbot-Nonce": FIXED_NONCE,
                           "X-Superbot-Signature": "SIG"},
            }, ensure_ascii=False),
        )
        assert code == 0
        assert json.loads(out)["accepted"] is True
        expected = '{"command":"pause_entries","agent_id":"operator","reason":"vol spike \u00fc"}'
        assert harness.db.calls[0]["payload_json"] == expected
        # ensure_ascii=False: the literal character is stored, not \u00fc-escaped
        assert "\u00fc" in harness.db.calls[0]["payload_json"]
        assert "\\u00fc" not in harness.db.calls[0]["payload_json"]
        assert harness.verifier.calls[0]["body"] == expected
        assert harness.signer.calls == []  # stdin verifies, never signs

    def test_body_as_json_string_stored_raw(self, harness, monkeypatch):
        raw = '{"command": "pause_entries", "agent_id": "operator"}'
        code, _, _ = invoke(
            monkeypatch, ["--stdin"],
            stdin_text=envelope(raw),
        )
        assert code == 0
        # the raw string is stored verbatim, not re-canonicalised
        assert harness.db.calls[0]["payload_json"] == raw
        assert harness.verifier.calls[0]["body"] == raw

    def test_unallowlisted_body_agent_refused(self, harness, monkeypatch):
        code, _, err = invoke(
            monkeypatch, ["--stdin"],
            stdin_text=envelope({"command": "pause_entries", "agent_id": "evil"}),
        )
        assert code == 2
        assert refused(err)["reason"] == "sender not allowlisted: 'evil'"
        assert harness.db.calls == []
        assert harness.verifier.calls[0]["identity"] == "evil"

    def test_verify_identity_taken_from_body_agent_id(self, harness, monkeypatch):
        code, _, _ = invoke(
            monkeypatch, ["--stdin"],
            stdin_text=envelope({"command": "pause_entries",
                                "agent_id": "ubuntu:opencode:kalshi_deepbot"}),
        )
        assert code == 0
        assert harness.verifier.calls[0]["identity"] == "ubuntu:opencode:kalshi_deepbot"
        assert harness.db.calls[0]["agent_id"] == "ubuntu:opencode:kalshi_deepbot"
        assert harness.signer.calls == []

    def test_payload_must_be_object(self, harness, monkeypatch):
        code, _, err = invoke(
            monkeypatch, ["--stdin"],
            stdin_text=envelope({"command": "pause_entries", "agent_id": "operator",
                                "payload": [1]}),
        )
        assert code == 2
        assert refused(err)["reason"] == "payload must be a JSON object"
        assert harness.db.calls == []

    def test_verify_failure_refused_and_no_enqueue(self, harness, monkeypatch):
        harness.verifier.ok = False
        harness.verifier.reason = "bad sig"
        code, _, err = invoke(
            monkeypatch, ["--stdin"],
            stdin_text=envelope({"command": "pause_entries", "agent_id": "operator"}),
        )
        assert code == 2
        assert refused(err)["reason"] == "signature: bad sig"
        assert harness.db.calls == []
        assert len(harness.verifier.calls) == 1

    def test_headers_non_dict_passes_none_to_verify(self, harness, monkeypatch):
        harness.verifier.ok = False
        harness.verifier.reason = "bad sig"
        code, _, err = invoke(
            monkeypatch, ["--stdin"],
            stdin_text=json.dumps({
                "body": {"command": "pause_entries"},  # no agent_id -> identity defaults to n8n
                "headers": "x",
            }),
        )
        assert code == 2
        assert refused(err)["reason"] == "signature: missing signed fields"
        call = harness.verifier.calls[0]
        assert call["ts"] is None and call["nonce"] is None and call["sig"] is None
        assert call["identity"] == "n8n"
        assert harness.db.calls == []

    def test_enqueue_none_refused_as_replay(self, harness, monkeypatch):
        harness.db.row_id = None
        code, _, err = invoke(
            monkeypatch, ["--stdin"],
            stdin_text=envelope({"command": "pause_entries", "agent_id": "operator"}),
        )
        assert code == 2
        assert refused(err)["reason"] == "replayed nonce or DB insert failed"

    def test_valid_body_without_payload_uses_empty_object(self, harness, monkeypatch):
        code, _, _ = invoke(
            monkeypatch, ["--stdin"],
            stdin_text=envelope({"command": "request_status", "agent_id": "operator"}),
        )
        assert code == 0
        assert harness.db.calls[0]["payload_json"] == \
            '{"command":"request_status","agent_id":"operator"}'

    def test_main_requires_stdin_or_command(self, harness, monkeypatch):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            with pytest.raises(SystemExit) as exc:
                S.main([])
        assert exc.value.code == 2  # argparse's usage-exit code (docstring says 1; see summary)
        assert "need --stdin or --command" in err.getvalue()


# ---------------------------------------------------------------------------
# documented gap (kept failing, not weakened)
# ---------------------------------------------------------------------------


class TestDocumentedGap:
    @pytest.mark.xfail(strict=True, reason=(
        "GAP (module-side, pinned not fixed; production fix belongs to the "
        "orchestrator): valid JSON but not an object on stdin (\"5\", \"[]\", "
        "\"null\") raises AttributeError inside _from_stdin before any refusal "
        "path, so the CLI exits 1 with a traceback instead of the documented "
        "exit 2 clean refusal. Suggested one-line fix after json.loads: "
        "if not isinstance(payload, dict): return _refuse(\"stdin body must "
        "be a JSON object\"). Strict: if this test XPASSes the gap is closed, "
        "the run fails until the marker is dropped and the assertion becomes "
        "the contract."))
    def test_stdin_non_object_json_is_refused_not_crashing(self, harness, monkeypatch):
        # GAP: valid JSON but not an object on stdin ("5", "[]", "null") raises
        # AttributeError inside _from_stdin before any refusal path, so the CLI
        # exits 1 with a traceback instead of the documented exit 2 clean
        # refusal. Suggested one-line fix after json.loads:
        #     if not isinstance(payload, dict):
        #         return _refuse("stdin body must be a JSON object")
        for raw in ("5", "[]", "null"):
            monkeypatch.setattr(sys, "stdin", io.StringIO(raw))
            out, err = io.StringIO(), io.StringIO()
            try:
                with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                    code = S.main(["--stdin"])
            except AttributeError as exc:
                pytest.fail(f"GAP: stdin {raw!r} raised AttributeError instead of exit 2: {exc}")
            assert code == 2, f"stdin {raw!r}: exit {code}, stderr={err.getvalue()[:120]}"
            assert harness.db.calls == []