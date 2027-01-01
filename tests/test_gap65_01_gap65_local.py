#!/usr/bin/env python3
"""GAP65-01: local.py - interests, narrative log, peer awareness, artifacts.

DRY-only, pure/mocked fixtures: no real mempalace CLI, no network, no keys, and
no writes outside tmp_path. The narrative log normally lives at
<repo>/.continuity/narrative.json, so local._CONTINUITY_DIR is redirected to a
tmp_path dir for every test that touches the writer.

Symbols covered (the six the task names; none of them is exercised by the
existing local.py test files - those cover checkpoint/resume/on_session_end/
check_for_tasks and the pure getters):

  * update_interests / get_interests
      - merge + dedupe through exactly one checkpoint call
      - set semantics: result order is NOT a contract (set iteration), so
        assertions compare sorted()
      - only "interests" reaches the checkpoint (plus the resume_key that
        checkpoint() stamps on the dict it is given); other _STORE keys survive
      - empty new interests still checkpoints and keeps the same set
      - get_interests default [] and stored value
  * record_webfind
      - writes a "webfind" entry with the exact "topic=%s url=%s depth=%s"
        text, default depth=0, through append_narrative_entry
  * append_narrative_entry
      - create (missing dir/file), append, session_count monotonicity,
        last_topic, last-50 truncation, corrupt JSON treated as empty,
        file mode 0600, entry key set, ISO-8601 UTC timestamp
      - the current sharp edges on malformed-but-valid JSON are pinned as a
        characterization and reported (they raise instead of degrading)
  * get_peer_awareness
      - peers from the continuity room: self and blank from_agent filtered,
        missing topic -> "unknown", no topic/status filtering
      - the first three cross-project broadcast bodies, stripped, in CLI order
      - CLI failure / empty stdout / invalid JSON degrade to empty lists
  * artifact_put
      - exact argv for every parameter, default from-agent/stream and a default
        correlation id that is an ISO timestamp
      - None on CLI failure, unparseable stdout, and when the CLI is unavailable
        (with no subprocess call)

No production edits; no live network, keys, or services.
"""

from __future__ import annotations

import json
import stat
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import local  # noqa: E402


class _FakeProc:
    def __init__(self, rc=0, stdout="", stderr=""):
        self.returncode = rc
        self.stdout = stdout
        self.stderr = stderr


class _Recorder:
    """Fake _mp: records argv, returns a canned CompletedProcess-like."""

    def __init__(self):
        self.calls = []
        self.rc = 0
        self.stdout = ""
        self.stderr = ""

    def __call__(self, *args, **kwargs):
        self.calls.append(args)
        return _FakeProc(rc=self.rc, stdout=self.stdout, stderr=self.stderr)

    def set(self, *, rc=0, stdout="", stderr=""):
        self.rc = rc
        self.stdout = stdout
        self.stderr = stderr


@pytest.fixture
def store(monkeypatch):
    """Fresh module _STORE per test (getters/writers read the module global)."""
    monkeypatch.setattr(local, "_STORE", {})
    return local._STORE


@pytest.fixture
def recorder(monkeypatch):
    rec = _Recorder()
    monkeypatch.setattr(local, "_mp_available", lambda: True)
    monkeypatch.setattr(local, "_mp", rec)
    return rec


@pytest.fixture
def narrative(tmp_path, monkeypatch):
    """Redirect the narrative log into tmp_path (never the repo's .continuity)."""
    d = tmp_path / ".continuity"
    monkeypatch.setattr(local, "_CONTINUITY_DIR", str(d))
    return d


def _read_narrative(path: Path) -> dict:
    return json.loads(path.read_text())


# --- update_interests / get_interests ---------------------------------------

def test_merges_dedupes_and_checkpoints_once(store, recorder):
    store["_interests"] = ["alpha", "beta"]

    assert local.update_interests(["beta", "gamma", "gamma"]) is None

    merged = store["_interests"]
    assert sorted(merged) == ["alpha", "beta", "gamma"]   # set semantics
    assert len(merged) == 3                              # deduped, order not pinned

    # exactly one checkpoint (one logstream append), and it carries the merge
    assert len(recorder.calls) == 1
    call = recorder.calls[0]
    assert call[:2] == ("logstream", "append")
    body = call[call.index("--body") + 1]
    assert body.startswith("CHECKPOINT_ENTITY:")
    payload = json.loads(body.split("CHECKPOINT_ENTITY:", 1)[1])
    assert sorted(payload["interests"]) == ["alpha", "beta", "gamma"]


def test_checkpoint_gets_only_interests_plus_stamped_resume_key(store, recorder):
    """checkpoint() mutates the dict it is given: it stamps resume_key.

    update_interests passes only {"interests": ...}, so the checkpoint body
    carries no session/cycle fields, and _STORE's other keys are not cleared
    (they are simply not written).
    """
    store["_interests"] = []
    store["_session_total"] = 4
    store["_last_topic"] = "pre-existing-topic"
    store["_resume_key"] = "original-key"

    local.update_interests(["only"])

    payload = json.loads(
        recorder.calls[0][recorder.calls[0].index("--body") + 1]
        .split("CHECKPOINT_ENTITY:", 1)[1]
    )
    assert set(payload) == {"interests", "resume_key"}   # nothing else added
    assert payload["interests"] == ["only"]
    # the stamped resume_key is an ISO timestamp, not "original-key"
    assert datetime.fromisoformat(payload["resume_key"]).tzinfo is not None
    # other store keys survive untouched (not written, not cleared)
    assert store["_session_total"] == 4
    assert store["_last_topic"] == "pre-existing-topic"


def test_empty_new_interests_still_checkpoints_and_keeps_set(store, recorder):
    store["_interests"] = ["a"]

    local.update_interests([])

    assert sorted(store["_interests"]) == ["a"]
    assert len(recorder.calls) == 1


def test_get_interests_default_and_value(store):
    assert local.get_interests() == []
    interests = ["x", "y"]
    store["_interests"] = interests
    assert local.get_interests() == interests


# --- append_narrative_entry / record_webfind ---------------------------------

def test_append_creates_file_single_entry(narrative):
    local.append_narrative_entry("topic-a", "text-a")

    path = narrative / "narrative.json"
    assert path.exists()
    nar = _read_narrative(path)
    assert set(nar) == {"entries", "last_topic", "session_count"}
    assert nar["last_topic"] == "topic-a"
    assert nar["session_count"] == 1
    assert len(nar["entries"]) == 1
    entry = nar["entries"][0]
    assert set(entry) == {"timestamp", "topic", "text"}
    assert entry["topic"] == "topic-a"
    assert entry["text"] == "text-a"
    ts = datetime.fromisoformat(entry["timestamp"])
    assert ts.tzinfo is not None
    assert ts.utcoffset() == timedelta(0)
    assert stat.S_IMODE(path.stat().st_mode) == 0o600


def test_appends_and_increments_session_count(narrative):
    local.append_narrative_entry("t1", "x1")
    local.append_narrative_entry("t2", "x2")

    nar = _read_narrative(narrative / "narrative.json")
    assert [e["topic"] for e in nar["entries"]] == ["t1", "t2"]
    assert nar["last_topic"] == "t2"
    assert nar["session_count"] == 2


def test_preserves_existing_entries_and_session_count(narrative):
    path = narrative / "narrative.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({
        "entries": [{"timestamp": "old", "topic": "e0", "text": "0"}],
        "last_topic": "old-topic",
        "session_count": 7,
    }))

    local.append_narrative_entry("new", "body")

    nar = _read_narrative(path)
    assert nar["entries"][0] == {"timestamp": "old", "topic": "e0", "text": "0"}
    assert len(nar["entries"]) == 2
    assert nar["entries"][1]["topic"] == "new"
    assert nar["last_topic"] == "new"
    assert nar["session_count"] == 8          # continues from the stored value


def test_truncates_to_last_50(narrative):
    path = narrative / "narrative.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({
        "entries": [
            {"timestamp": "t", "topic": f"e{i:02d}", "text": ""}
            for i in range(55)
        ],
        "last_topic": "e54",
        "session_count": 55,
    }))

    local.append_narrative_entry("new", "body")

    nar = _read_narrative(path)
    assert len(nar["entries"]) == 50
    assert nar["entries"][0]["topic"] == "e06"   # 56 entries, last 50
    assert nar["entries"][-1]["topic"] == "new"
    assert nar["session_count"] == 56            # counted before truncation


def test_corrupt_json_treated_as_empty(narrative):
    path = narrative / "narrative.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("{not json at all")

    local.append_narrative_entry("recover", "body")

    nar = _read_narrative(path)
    assert len(nar["entries"]) == 1
    assert nar["entries"][0]["topic"] == "recover"
    assert nar["last_topic"] == "recover"
    assert nar["session_count"] == 1


@pytest.mark.parametrize("payload, exc", [
    ("[]", TypeError),                  # valid JSON, not an object
    ('{"note": "x"}', KeyError),         # object, but no "entries" list
])
def test_malformed_json_object_current_gap(narrative, payload, exc):
    """Current behavior, pinned as a characterization: append_narrative_entry
    assumes the parsed document is an object with an "entries" list. A valid
    JSON document of any other shape raises instead of being treated as empty.
    This is NOT a blessed contract - when the gap is fixed, this test should be
    flipped to assert the graceful result.
    """
    path = narrative / "narrative.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(payload)
    with pytest.raises(exc):
        local.append_narrative_entry("t", "x")


def test_narrative_writer_is_not_gated_by_local_checkpoint_narrative(
        narrative, monkeypatch):
    # The flag gates the fields of the *default checkpoint state* (see
    # _default_checkpoint_state); it does not gate the narrative log writer.
    monkeypatch.setenv("LOCAL_CHECKPOINT_NARRATIVE", "0")
    assert "interests" not in local._default_checkpoint_state()

    local.append_narrative_entry("still-writes", "body")

    nar = _read_narrative(narrative / "narrative.json")
    assert nar["entries"][0]["topic"] == "still-writes"


def test_record_webfind_explicit_depth(narrative):
    local.record_webfind("kalshi fees", "https://example.com/x", 3)

    nar = _read_narrative(narrative / "narrative.json")
    entry = nar["entries"][0]
    assert entry["topic"] == "webfind"
    assert entry["text"] == "topic=kalshi fees url=https://example.com/x depth=3"
    assert nar["last_topic"] == "webfind"
    assert nar["session_count"] == 1


def test_record_webfind_default_depth_zero(narrative):
    local.record_webfind("t", "https://example.com/y")

    nar = _read_narrative(narrative / "narrative.json")
    assert nar["entries"][0]["text"] == "topic=t url=https://example.com/y depth=0"


# --- get_peer_awareness -----------------------------------------------------

class _PeerRecorder:
    """Dispatch fake: continuity room -> peers, cross-project topic -> broadcasts."""

    def __init__(self, continuity_events, broadcasts, *, rc=0, bad_json=False):
        self.continuity_events = continuity_events
        self.broadcasts = broadcasts
        self.rc = rc
        self.bad_json = bad_json
        self.calls = []

    def __call__(self, *args, **kwargs):
        self.calls.append(args)
        if "--room" in args:
            stdout = json.dumps({"events": self.continuity_events})
        else:
            stdout = json.dumps({"events": self.broadcasts})
        if self.bad_json:
            stdout = "not json"
        return _FakeProc(rc=self.rc, stdout=stdout)


@pytest.fixture
def peer_fixture(monkeypatch):
    def _make(continuity_events, broadcasts, *, rc=0, bad_json=False, resume_state=None):
        rec = _PeerRecorder(continuity_events, broadcasts, rc=rc, bad_json=bad_json)
        monkeypatch.setattr(local, "_mp_available", lambda: True)
        monkeypatch.setattr(local, "_mp", rec)
        monkeypatch.setattr(local, "resume", lambda: resume_state)
        return rec
    return _make


def test_peers_filtered_and_broadcasts_first_three(peer_fixture, monkeypatch):
    self_id = local.AGENT_IDENTITY
    rec = peer_fixture(
        continuity_events=[
            {"from_agent": "beta", "topic": "lane-status"},
            {"from_agent": self_id, "topic": "ignored-self"},
            {"topic": "ignored-blank-agent"},
            {"from_agent": "", "topic": "ignored-empty-agent"},
            {"from_agent": "gamma"},                       # missing topic -> unknown
            {"from_agent": "delta", "topic": "chat", "status": "closed"},
        ],
        broadcasts=[
            {"body": " b1 "},
            {"body": "b2"},
            {"body": "b3"},
            {"body": "b4"},
        ],
        resume_state={"resume_key": "k"},
    )

    awareness = local.get_peer_awareness()

    assert awareness["self_status"] == "working"
    assert awareness["continuity_active"] is True
    assert awareness["peers_working"] == [
        ("beta", "lane-status", "working"),
        ("gamma", "unknown", "working"),
        ("delta", "chat", "working"),     # no topic/status filtering
    ]
    # first three bodies in CLI order, stripped; the 4th is dropped
    assert awareness["recent_broadcasts"] == ["b1", "b2", "b3"]

    # exact argv for both calls
    assert len(rec.calls) == 2
    cont = rec.calls[0]
    assert cont[:4] == ("logstream", "list", "--room", "continuity")
    assert "--json" in cont and cont[cont.index("--limit") + 1] == "20"
    bc = rec.calls[1]
    assert bc[:4] == ("logstream", "list", "--topic", "cross-project-awareness")
    assert bc[bc.index("--to-agent") + 1] == self_id
    assert bc[bc.index("--limit") + 1] == "3"


def test_between_sessions_without_checkpoint(peer_fixture):
    rec = peer_fixture(
        continuity_events=[{"from_agent": "beta", "topic": "t"}],
        broadcasts=[{"body": "b1"}],
        resume_state=None,
    )

    awareness = local.get_peer_awareness()

    assert awareness["self_status"] == "between_sessions"
    assert awareness["continuity_active"] is False
    assert awareness["peers_working"] == [("beta", "t", "working")]
    assert awareness["recent_broadcasts"] == ["b1"]
    assert len(rec.calls) == 2


def test_cli_failure_degrades_to_empty_lists(peer_fixture):
    # continuity CLI fails outright: still a dict, no peers, no raise
    rec = peer_fixture([], [], rc=1, bad_json=False)
    awareness = local.get_peer_awareness()
    assert awareness["self_status"] == "between_sessions"
    assert awareness["peers_working"] == []
    assert awareness["recent_broadcasts"] == []


def test_invalid_json_on_both_calls_degrades(peer_fixture):
    peer_fixture([], [], rc=0, bad_json=True)
    awareness = local.get_peer_awareness()
    assert awareness["peers_working"] == []
    assert awareness["recent_broadcasts"] == []
    assert awareness["continuity_active"] is False


# --- artifact_put ------------------------------------------------------------

def test_exact_args_and_parsed_result(recorder):
    recorder.stdout = json.dumps({"id": "a1", "sha256": "ab" * 32})

    result = local.artifact_put(
        "CONTENT", "wing1", "room1",
        from_agent="from-x", stream="stream-y", correlation_id="corr-1",
    )

    assert result == {"id": "a1", "sha256": "ab" * 32}
    assert len(recorder.calls) == 1
    assert recorder.calls[0] == (
        "artifact", "put",
        "--content", "CONTENT",
        "--wing", "wing1",
        "--room", "room1",
        "--from-agent", "from-x",
        "--stream", "stream-y",
        "--correlation-id", "corr-1",
    )


def test_defaults_and_iso_correlation_id(recorder):
    recorder.stdout = json.dumps({"id": "a2"})

    local.artifact_put("c", "w", "r")

    call = recorder.calls[0]
    assert call[:4] == ("artifact", "put", "--content", "c")
    assert call[call.index("--from-agent") + 1] == local.AGENT_IDENTITY
    assert call[call.index("--stream") + 1] == "project/kalshi_deepbot"
    corr = call[call.index("--correlation-id") + 1]
    parsed = datetime.fromisoformat(corr)
    assert parsed.tzinfo is not None
    assert abs((parsed - datetime.now(timezone.utc)).total_seconds()) < 60


def test_cli_failure_returns_none(recorder):
    recorder.set(rc=1, stdout="", stderr="boom")
    assert local.artifact_put("c", "w", "r") is None


@pytest.mark.parametrize("stdout", ["", "not json", "null"])
def test_unparseable_stdout_returns_none(recorder, stdout):
    recorder.set(rc=0, stdout=stdout)
    assert local.artifact_put("c", "w", "r") is None


def test_cli_unavailable_returns_none_without_calling(monkeypatch, recorder):
    monkeypatch.setattr(local, "_mp_available", lambda: False)
    assert local.artifact_put("c", "w", "r") is None
    assert recorder.calls == []