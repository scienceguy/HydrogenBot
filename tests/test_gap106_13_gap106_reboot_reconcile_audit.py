#!/usr/bin/env python3
"""Second-pass edge audit for tools/reboot_reconcile.py (GAP106-13).

DRY only. tmp_path isolation; no /run writes; no live network/keys/services.
All module paths monkeypatched; _git_head is patched to a fixed 40-hex HEAD
unless a test targets the real git failure path.

Existing coverage (grep "reboot_reconcile" in tests/), NOT duplicated:
  test_gap12_06.py (12): missing queue -> ok/empty lists; valid task respawned
    (dry); dry writes no state; live writes state; already-processed skipped;
    missing/empty corr_id skipped; missing task_result skipped; matching and
    nonmatching git marker; main returns 0; corrupt queue JSON -> ok.
  test_reboot_hook_gap11.py (2): no queue; success + idempotency.
    CAVEAT: both assert status == "no_queue", but the current source returns
    "ok" plus a "message" for a missing queue (reconcile ~line 120). Stale
    assertions; this suite pins the current "ok" behavior instead.
  test_reboot_idempotency_hook.py (~28): helper corr_id (whitespace/non-string/
    none), task_result (mempalace/inline/none/empty/int), git marker (skip/
    exact/prefix both ways/mismatch/alias), _load_json (missing/valid/corrupt),
    _save_json, reconcile (no/empty queue, idempotency, dry respawn, invalid
    corr skip, missing result skip, single-dict queue, marker mismatch,
    total_processed dry, dry no save, live save), _git_head non-empty.

Gaps filled here (new):
  1. _check_git_marker threshold vs message: 3-char rejected with
     "need >=7 chars" though the check is <4; 4-char accepted when matching.
  2. Whitespace-padded marker tolerated via strip; strip-to-3 rejected.
  3. Empty HEAD: no marker -> skip (permissive, no git needed); marker ->
     "cannot verify: git HEAD unavailable".
  4. _git_head returns the FULL 40-char hash unchanged (docstring says
     "short") and "" when git fails.
  5. _load_json on a directory -> OSError caught -> None; valid JSON scalar
     returned as-is (type unenforced).
  6. State valid JSON but wrong type (non-empty list) -> AttributeError crash,
     while corrupt JSON -> None/fresh default (asymmetry pinned).
  7. Queue entry non-dict (str/int) or a JSON scalar queue -> AttributeError
     propagates, no state save (dry and live).
  8. task_id falls back to "id"; empty task_id falls through to "id"/"unknown".
  9. "unknown" task_id collision: two id-less entries -> second skipped as
     already-processed, masking its own corr_id failure.
 10. Dry-run does not persist skips (state byte-identical); live records the
     skip. total_processed asymmetry: dry 0 vs live 2 for one valid + one invalid.
 11. Duplicate task_id in one run: non-dry 1 respawned + 1 skipped within the
     run; dry 2 would-respawn (dry does not persist).
 12. processed entry shapes: respawn (status/corr_id/git_head + ISO-8601 UTC
     ts, offset 0) and skip (status "skipped" + reason).
 13. State round-trip preserves unknown top-level keys; mempalace_results is a
     MEMBERSHIP check (a None value still counts as found) - quirk pinned.
 14. _save_json leaves no .tmp after replace; the .lock sibling exists.
 15. CLI exit codes: 0 for missing/corrupt/empty/all-invalid queues (dry);
     non-dry corrupt queue also exits 0 and writes no state; argparse unknown
     flag -> SystemExit 2; --help -> 0.
 16. --json schema differs by path: missing/corrupt queue -> early return
     (no state_path/git_head/dry_run/total_processed); normal run -> full key
     set. --json dry writes no state; live writes it.
"""

from __future__ import annotations

import json
import sys
import types
from datetime import datetime

import pytest

sys.path.insert(0, "/opt/HydrogenBot")
import tools.reboot_reconcile as rr

# 40-char hex HEAD; _git_head's docstring says "(short)" but it returns full.
HEAD = "a1b2c3d4e5f6a7b8c9d0e1f2a3b4c5d6e7f8a9b0"
_REAL_GIT_HEAD = rr._git_head


@pytest.fixture(autouse=True)
def _fixed_head(monkeypatch):
    monkeypatch.setattr(rr, "_git_head", lambda git_dir: HEAD)


def _write_queue(path, payload):
    path.write_text(json.dumps(payload), encoding="utf-8")


def _task(task_id="t1", corr_id="c1", result="done", marker=None):
    task = {"task_id": task_id, "corr_id": corr_id, "task_result": result}
    if marker is not None:
        task["git_commit"] = marker
    return task


class TestHelperBoundaries:
    def test_git_marker_threshold_vs_message(self):
        # 3 chars: rejected, but the message claims >=7 while the check is <4
        ok, msg = rr._check_git_marker({"git_commit": "a1b"}, HEAD)
        assert ok is False
        assert "too short" in msg and "need >=7" in msg
        # 4 chars: the actual threshold - accepted when it is a prefix
        ok, msg = rr._check_git_marker({"git_commit": "a1b2"}, HEAD)
        assert ok is True
        assert "matches" in msg

    def test_git_marker_whitespace_stripped(self):
        ok, _ = rr._check_git_marker({"git_commit": "  a1b2  "}, HEAD)
        assert ok is True
        # stripping to 3 chars then trips the <4 guard
        ok, msg = rr._check_git_marker({"git_commit": "  a1b  "}, HEAD)
        assert ok is False and "too short" in msg

    def test_git_marker_empty_head_skip_vs_unverifiable(self):
        # no marker -> permissive skip even with no HEAD (no git needed)
        ok, msg = rr._check_git_marker({}, "")
        assert ok is True and "skip" in msg
        # a marker with no HEAD -> cannot verify
        ok, msg = rr._check_git_marker({"git_commit": "a1b2"}, "")
        assert ok is False and "cannot verify" in msg

    def test_git_head_full_hash_unchanged_and_failure_empty(self, monkeypatch, tmp_path):
        # docstring says "(short)" but the return is the full 40-char hash, verbatim
        monkeypatch.setattr(rr, "_git_head", _REAL_GIT_HEAD)
        monkeypatch.setattr(
            rr.subprocess, "run",
            lambda *a, **k: types.SimpleNamespace(returncode=0, stdout=HEAD + "\n", stderr=""),
        )
        assert rr._git_head(tmp_path) == HEAD
        assert len(rr._git_head(tmp_path)) == 40
        # non-zero exit -> empty string, no exception
        monkeypatch.setattr(
            rr.subprocess, "run",
            lambda *a, **k: types.SimpleNamespace(returncode=1, stdout="", stderr="fatal"),
        )
        assert rr._git_head(tmp_path) == ""


class TestLoadJsonIo:
    def test_load_json_directory_returns_none(self, tmp_path):
        # read_text on a directory raises IsADirectoryError (OSError) -> None
        assert rr._load_json(tmp_path) is None

    def test_load_json_scalar_returned_as_is(self, tmp_path):
        p = tmp_path / "scalar.json"
        p.write_text("5", encoding="utf-8")
        # type is not enforced: a JSON number passes through as int 5
        assert rr._load_json(p) == 5


class TestReconcileMalformed:
    def test_state_valid_list_crashes_corrupt_json_recovers(self, tmp_path):
        q = tmp_path / "queue.json"
        _write_queue(q, [])
        # valid JSON but a non-empty list: truthy, so setdefault crashes
        s_list = tmp_path / "state_list.json"
        s_list.write_text("[1, 2]", encoding="utf-8")
        with pytest.raises(AttributeError):
            rr.reconcile(q, s_list, tmp_path, dry_run=False)
        assert s_list.read_text(encoding="utf-8") == "[1, 2]"  # no save on crash
        # corrupt JSON -> None -> fresh default -> recovers and saves a dict
        s_bad = tmp_path / "state_bad.json"
        s_bad.write_text("{not json", encoding="utf-8")
        res = rr.reconcile(q, s_bad, tmp_path, dry_run=False)
        assert res["status"] == "ok"
        assert isinstance(json.loads(s_bad.read_text(encoding="utf-8")), dict)

    @pytest.mark.parametrize("dry_run", [True, False])
    def test_queue_non_dict_entry_crashes_without_state_write(self, tmp_path, dry_run):
        q = tmp_path / "queue.json"
        _write_queue(q, ["notadict"])
        s = tmp_path / "state.json"
        with pytest.raises(AttributeError):
            rr.reconcile(q, s, tmp_path, dry_run=dry_run)
        assert not s.exists()  # save is after the loop, never reached

    @pytest.mark.parametrize("payload", [5, "str"])
    @pytest.mark.parametrize("dry_run", [True, False])
    def test_queue_scalar_crashes(self, tmp_path, payload, dry_run):
        q = tmp_path / "queue.json"
        q.write_text(json.dumps(payload), encoding="utf-8")
        s = tmp_path / "state.json"
        with pytest.raises(AttributeError):
            rr.reconcile(q, s, tmp_path, dry_run=dry_run)
        assert not s.exists()


class TestTaskIdFallbacks:
    def test_task_id_fallback_to_id_and_unknown(self, tmp_path):
        git = tmp_path
        # falls back to "id" when task_id is absent
        q1 = tmp_path / "q1.json"
        _write_queue(q1, {"id": "from-id", "corr_id": "c1", "task_result": "done"})
        r1 = rr.reconcile(q1, tmp_path / "s1.json", git, dry_run=False)
        assert [t["task_id"] for t in r1["respawned"]] == ["from-id"]
        # empty task_id falls through to "id"
        q2 = tmp_path / "q2.json"
        _write_queue(q2, {"task_id": "", "id": "x", "corr_id": "c2", "task_result": "done"})
        r2 = rr.reconcile(q2, tmp_path / "s2.json", git, dry_run=False)
        assert [t["task_id"] for t in r2["respawned"]] == ["x"]
        # empty task_id and no id -> "unknown", still processed
        q3 = tmp_path / "q3.json"
        _write_queue(q3, {"task_id": "", "corr_id": "c3", "task_result": "done"})
        r3 = rr.reconcile(q3, tmp_path / "s3.json", git, dry_run=False)
        assert [t["task_id"] for t in r3["respawned"]] == ["unknown"]

    def test_unknown_task_id_collision_masks_second_failure(self, tmp_path):
        # two id-less entries both key "unknown": the second is skipped as
        # already-processed, masking its own corr_id failure
        q = tmp_path / "queue.json"
        _write_queue(q, [
            {"corr_id": "c1", "task_result": "done"},
            {"corr_id": "", "task_result": "done"},
        ])
        res = rr.reconcile(q, tmp_path / "state.json", tmp_path, dry_run=False)
        assert len(res["respawned"]) == 1
        assert len(res["skipped"]) == 1
        assert "already processed" in res["skipped"][0]["reason"]
        assert "corr_id" not in res["skipped"][0]["reason"]


class TestDryRunSkipsNotPersisted:
    def test_dry_run_does_not_persist_skip_but_live_does(self, tmp_path):
        s = tmp_path / "state.json"
        s.write_text(json.dumps({"processed": {"t1": {"status": "respawned"}},
                                "respawned": [], "skipped": []}), encoding="utf-8")
        before = s.read_text(encoding="utf-8")
        q = tmp_path / "queue.json"
        _write_queue(q, [{"task_id": "t2", "corr_id": "", "task_result": "done"}])
        dry = rr.reconcile(q, s, tmp_path, dry_run=True)
        assert len(dry["skipped"]) == 1
        assert s.read_text(encoding="utf-8") == before  # byte-identical: no persist
        assert "t2" not in json.loads(s.read_text(encoding="utf-8"))["processed"]
        live = rr.reconcile(q, s, tmp_path, dry_run=False)
        assert len(live["skipped"]) == 1
        processed = json.loads(s.read_text(encoding="utf-8"))["processed"]
        assert processed["t2"]["status"] == "skipped"
        assert "corr_id" in processed["t2"]["reason"]

    def test_total_processed_dry_zero_vs_live_two(self, tmp_path):
        q = tmp_path / "queue.json"
        _write_queue(q, [_task("t1"), _task("t2", corr_id="")])
        s_dry = tmp_path / "state_dry.json"
        dry = rr.reconcile(q, s_dry, tmp_path, dry_run=True)
        assert len(dry["respawned"]) == 1 and len(dry["skipped"]) == 1
        assert dry["total_processed"] == 0  # nothing saved in dry
        assert not s_dry.exists()
        s_live = tmp_path / "state_live.json"
        live = rr.reconcile(q, s_live, tmp_path, dry_run=False)
        assert len(live["respawned"]) == 1 and len(live["skipped"]) == 1
        assert live["total_processed"] == 2  # both recorded (respawned + skipped)


class TestDuplicateTaskId:
    def test_duplicate_task_id_non_dry_one_respawned_one_skipped(self, tmp_path):
        q = tmp_path / "queue.json"
        _write_queue(q, [_task("t1"), _task("t1", corr_id="c2")])
        res = rr.reconcile(q, tmp_path / "state.json", tmp_path, dry_run=False)
        assert len(res["respawned"]) == 1
        assert len(res["skipped"]) == 1
        assert "already processed" in res["skipped"][0]["reason"]
        assert res["total_processed"] == 1  # one key, not two

    def test_duplicate_task_id_dry_two_would_respawn(self, tmp_path):
        q = tmp_path / "queue.json"
        _write_queue(q, [_task("t1"), _task("t1", corr_id="c2")])
        res = rr.reconcile(q, tmp_path / "state.json", tmp_path, dry_run=True)
        assert len(res["respawned"]) == 2  # dry does not persist, so both fire
        assert res["total_processed"] == 0
        assert not (tmp_path / "state.json").exists()


class TestProcessedEntryShape:
    def test_processed_entry_shapes_respawn_and_skip(self, tmp_path):
        q = tmp_path / "queue.json"
        _write_queue(q, [_task("t1", marker=HEAD), _task("t2", corr_id="")])
        res = rr.reconcile(q, tmp_path / "state.json", tmp_path, dry_run=False)
        processed = json.loads((tmp_path / "state.json").read_text(encoding="utf-8"))["processed"]
        assert processed["t1"]["status"] == "respawned"
        assert processed["t1"]["corr_id"] == "c1"
        assert processed["t1"]["git_head"] == HEAD
        ts = datetime.fromisoformat(processed["t1"]["ts"])
        assert ts.tzinfo is not None and ts.utcoffset().total_seconds() == 0
        assert processed["t2"]["status"] == "skipped"
        assert "corr_id" in processed["t2"]["reason"]
        assert len(res["respawned"]) == 1 and len(res["skipped"]) == 1


class TestStateRoundTrip:
    def test_state_roundtrip_preserves_keys_and_mempalace_membership_quirk(self, tmp_path):
        # mempalace_results is a MEMBERSHIP check: a None value still counts
        s = tmp_path / "state.json"
        s.write_text(json.dumps({
            "processed": {},
            "respawned": [],
            "skipped": [],
            "custom_key": "keep",
            "mempalace_results": {"c9": None},
        }), encoding="utf-8")
        q = tmp_path / "queue.json"
        _write_queue(q, [{"task_id": "t9", "corr_id": "c9"}])  # no inline result
        res = rr.reconcile(q, s, tmp_path, dry_run=False)
        assert len(res["respawned"]) == 1  # None value still counts as found
        saved = json.loads(s.read_text(encoding="utf-8"))
        assert saved["custom_key"] == "keep"  # unknown key preserved
        assert "t9" in saved["processed"]


class TestSaveJsonAtomic:
    def test_save_json_no_tmp_leftover_and_lock_exists(self, tmp_path):
        q = tmp_path / "queue.json"
        _write_queue(q, [_task("t1")])
        s = tmp_path / "state.json"
        rr.reconcile(q, s, tmp_path, dry_run=False)
        assert s.exists()
        assert not s.with_suffix(".tmp").exists()  # replaced, no leftover
        assert s.with_suffix(".lock").exists()  # flock sibling created


class TestCliExitCodes:
    @pytest.mark.parametrize("queue_text", [None, "{not json", "[]"])
    def test_main_exit_zero_noop_cases(self, tmp_path, monkeypatch, capsys, queue_text):
        q = tmp_path / "queue.json"
        if queue_text is not None:
            q.write_text(queue_text, encoding="utf-8")
        s = tmp_path / "state.json"
        monkeypatch.setattr(sys, "argv", [
            "prog", "--queue", str(q), "--state", str(s),
            "--git-dir", str(tmp_path), "--dry-run",
        ])
        assert rr.main() == 0
        assert "Reboot reconcile: ok" in capsys.readouterr().out

    def test_main_corrupt_queue_nondry_exits_zero_and_writes_no_state(self, tmp_path, monkeypatch, capsys):
        q = tmp_path / "queue.json"
        q.write_text("{not json", encoding="utf-8")
        s = tmp_path / "state.json"
        monkeypatch.setattr(sys, "argv", [
            "prog", "--queue", str(q), "--state", str(s),
            "--git-dir", str(tmp_path),
        ])
        assert rr.main() == 0
        assert not s.exists()  # corrupt queue == no queue: no state write
        assert "Reboot reconcile: ok" in capsys.readouterr().out

    def test_main_unknown_flag_exits_two(self, tmp_path, monkeypatch):
        monkeypatch.setattr(sys, "argv", ["prog", "--bogus-flag"])
        with pytest.raises(SystemExit) as ei:
            rr.main()
        assert ei.value.code == 2

    def test_main_help_exits_zero(self, monkeypatch, capsys):
        monkeypatch.setattr(sys, "argv", ["prog", "--help"])
        with pytest.raises(SystemExit) as ei:
            rr.main()
        assert ei.value.code == 0
        assert "usage" in capsys.readouterr().out.lower()


class TestJsonSchema:
    def test_main_json_missing_queue_early_shape(self, tmp_path, monkeypatch, capsys):
        q = tmp_path / "missing.json"
        monkeypatch.setattr(sys, "argv", [
            "prog", "--queue", str(q), "--state", str(tmp_path / "state.json"),
            "--git-dir", str(tmp_path), "--dry-run", "--json",
        ])
        rr.main()
        data = json.loads(capsys.readouterr().out)
        assert data["status"] == "ok"
        assert "not found" in data["message"]
        # early return omits the normal-run keys - schema differs by path
        assert "state_path" not in data
        assert "git_head" not in data
        assert "dry_run" not in data
        assert "total_processed" not in data

    def test_main_json_normal_full_shape(self, tmp_path, monkeypatch, capsys):
        q = tmp_path / "queue.json"
        q.write_text("[]", encoding="utf-8")
        monkeypatch.setattr(sys, "argv", [
            "prog", "--queue", str(q), "--state", str(tmp_path / "state.json"),
            "--git-dir", str(tmp_path), "--dry-run", "--json",
        ])
        rr.main()
        data = json.loads(capsys.readouterr().out)
        for key in ("status", "queue_path", "state_path", "git_head",
                    "dry_run", "respawned", "skipped", "errors",
                    "total_processed"):
            assert key in data
        assert data["dry_run"] is True
        assert data["total_processed"] == 0

    def test_main_json_live_writes_state_dry_does_not(self, tmp_path, monkeypatch, capsys):
        q = tmp_path / "queue.json"
        _write_queue(q, [_task("t1")])
        s_live = tmp_path / "state_live.json"
        monkeypatch.setattr(sys, "argv", [
            "prog", "--queue", str(q), "--state", str(s_live),
            "--git-dir", str(tmp_path), "--json",
        ])
        rr.main()
        live = json.loads(capsys.readouterr().out)
        assert live["respawned"][0]["task_id"] == "t1"
        assert live["total_processed"] == 1
        assert "t1" in json.loads(s_live.read_text(encoding="utf-8"))["processed"]

        s_dry = tmp_path / "state_dry.json"
        monkeypatch.setattr(sys, "argv", [
            "prog", "--queue", str(q), "--state", str(s_dry),
            "--git-dir", str(tmp_path), "--dry-run", "--json",
        ])
        rr.main()
        dry = json.loads(capsys.readouterr().out)
        assert dry["dry_run"] is True
        assert len(dry["respawned"]) == 1
        assert not s_dry.exists()