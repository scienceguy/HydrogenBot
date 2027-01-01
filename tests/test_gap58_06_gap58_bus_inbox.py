#!/usr/bin/env python3
"""GAP58-06: Unit tests verifying scripts/bus_inbox.py.

Contract covered:
  * `list` prints pending rows as JSON, and a table with --table
  * table output normalizes newlines and truncates the body to 80 chars
  * an empty inbox prints "(inbox empty)" in table mode and [] in JSON mode
  * `ack <id>` reports ok:true/exit 0 for a pending row and ok:false/exit 1
    when the row is missing or already delivered
  * `drain` prints all pending rows in order and marks each delivered
  * unknown subcommand, non-integer ack id and missing subcommand exit 2
  * the CLI only talks to the DB through get_local_db (no real DB, no network)

Pure fixtures, no live network/keys/services. DRY-only, read-only, compile-clean.
"""
from __future__ import annotations

import json
import sys

import pytest

sys.path.insert(0, "/opt/HydrogenBot")
sys.path.insert(0, "/opt/HydrogenBot/scripts")

import bus_inbox  # noqa: E402


class FakeDB:
    """In-memory stand-in for LocalDB's bus_inbox surface."""

    def __init__(self, rows):
        self.rows = [dict(r) for r in rows]
        self.delivered = []

    def get_pending_bus_messages(self, limit: int = 100):
        out = [r for r in self.rows if r.get("status", "pending") == "pending"]
        return out[:limit]

    def mark_bus_message_delivered(self, row_id: int) -> bool:
        for r in self.rows:
            if r["id"] == row_id and r.get("status", "pending") == "pending":
                r["status"] = "delivered"
                self.delivered.append(row_id)
                return True
        return False


def _row(row_id, message_id, body='{"body": "hello"}', status="pending",
         type_="task.request", from_agent="ubuntu:opencode:kalshi_trader",
         correlation_id="task_1", created_at="2027-01-01T00:00:00Z"):
    return {
        "id": row_id,
        "message_id": message_id,
        "type": type_,
        "from_agent": from_agent,
        "correlation_id": correlation_id,
        "body": body,
        "created_at": created_at,
        "status": status,
    }


def _install(monkeypatch, rows):
    """Point the CLI's get_local_db at a fake and forbid the real DB."""
    import local_db

    db = FakeDB(rows)
    monkeypatch.setattr(bus_inbox, "get_local_db", lambda: db)

    def _boom(*args, **kwargs):
        raise AssertionError("real local_db.get_local_db must not be called")

    monkeypatch.setattr(local_db, "get_local_db", _boom)
    return db


def _run(capsys, monkeypatch, argv, rows):
    db = _install(monkeypatch, rows)
    code = bus_inbox.main(argv)
    out, err = capsys.readouterr()
    return code, out, err, db


class TestListJSON:
    def test_list_json_prints_pending_rows(self, capsys, monkeypatch):
        _install(monkeypatch, [_row(1, "m-1"), _row(2, "m-2")])
        code = bus_inbox.main(["list"])
        out, err = capsys.readouterr()
        assert code == 0
        assert err == ""
        rows = json.loads(out)
        assert [r["message_id"] for r in rows] == ["m-1", "m-2"]
        assert rows[0]["body"] == '{"body": "hello"}'
        assert rows[0]["correlation_id"] == "task_1"

    def test_list_json_empty_prints_empty_array(self, capsys, monkeypatch):
        _install(monkeypatch, [])
        assert bus_inbox.main(["list"]) == 0
        out, _ = capsys.readouterr()
        assert json.loads(out) == []

    def test_list_json_preserves_body_whitespace(self, capsys, monkeypatch):
        body = '{\n  "a": 1,\n  "b": [1, 2]\n}\n'
        _install(monkeypatch, [_row(3, "m-3", body=body)])
        assert bus_inbox.main(["list"]) == 0
        out, _ = capsys.readouterr()
        assert json.loads(out)[0]["body"] == body


class TestListTable:
    def test_list_table_header_and_rows(self, capsys, monkeypatch):
        _install(monkeypatch, [_row(7, "m-7", body="payload")])
        assert bus_inbox.main(["list", "--table"]) == 0
        out, _ = capsys.readouterr()
        lines = out.splitlines()
        assert lines[0].startswith(
            "id\tmessage_id\ttype\tfrom_agent\tcorrelation_id\tcreated_at"
        )
        assert "payload" in lines[1]
        assert "m-7" in lines[1]

    def test_list_table_empty_prints_inbox_empty(self, capsys, monkeypatch):
        _install(monkeypatch, [])
        assert bus_inbox.main(["list", "--table"]) == 0
        out, _ = capsys.readouterr()
        assert out.strip() == "(inbox empty)"

    def test_list_table_newlines_replaced_with_space(self, capsys, monkeypatch):
        _install(monkeypatch, [_row(4, "m-4", body="line1\nline2\nline3")])
        assert bus_inbox.main(["list", "--table"]) == 0
        out, _ = capsys.readouterr()
        body_col = out.splitlines()[1].split("\t")[-1]
        assert "\n" not in body_col
        assert body_col == "line1 line2 line3"

    def test_list_table_truncates_body_to_80_chars(self, capsys, monkeypatch):
        _install(monkeypatch, [_row(5, "m-5", body="x" * 100)])
        assert bus_inbox.main(["list", "--table"]) == 0
        out, _ = capsys.readouterr()
        body_col = out.splitlines()[1].split("\t")[-1]
        assert body_col == "x" * 80

    def test_list_table_empty_body_prints_blank_cell(self, capsys, monkeypatch):
        _install(monkeypatch, [_row(6, "m-6", body=None)])
        assert bus_inbox.main(["list", "--table"]) == 0
        out, _ = capsys.readouterr()
        assert out.splitlines()[1].endswith("\t")


class TestAck:
    def test_ack_valid_row_returns_ok_true_exit_0(self, capsys, monkeypatch):
        db = _install(monkeypatch, [_row(11, "m-11")])
        assert bus_inbox.main(["ack", "11"]) == 0
        out, _ = capsys.readouterr()
        assert json.loads(out) == {"ok": True, "id": 11}
        assert db.delivered == [11]

    def test_ack_missing_row_returns_ok_false_exit_1(self, capsys, monkeypatch):
        _install(monkeypatch, [_row(12, "m-12")])
        assert bus_inbox.main(["ack", "999"]) == 1
        out, _ = capsys.readouterr()
        assert json.loads(out) == {"ok": False, "id": 999}

    def test_ack_already_delivered_returns_ok_false_exit_1(
        self, capsys, monkeypatch
    ):
        db = _install(monkeypatch, [_row(13, "m-13", status="delivered")])
        assert bus_inbox.main(["ack", "13"]) == 1
        out, _ = capsys.readouterr()
        assert json.loads(out) == {"ok": False, "id": 13}
        assert db.delivered == []


class TestDrain:
    def test_drain_prints_all_pending_and_marks_delivered_in_order(
        self, capsys, monkeypatch
    ):
        db = _install(monkeypatch, [_row(21, "m-21"), _row(22, "m-22"),
                                    _row(23, "m-23")])
        assert bus_inbox.main(["drain"]) == 0
        out, _ = capsys.readouterr()
        assert [r["id"] for r in json.loads(out)] == [21, 22, 23]
        assert db.delivered == [21, 22, 23]
        assert db.get_pending_bus_messages() == []

    def test_drain_empty_prints_empty_array_and_marks_nothing(
        self, capsys, monkeypatch
    ):
        db = _install(monkeypatch, [])
        assert bus_inbox.main(["drain"]) == 0
        out, _ = capsys.readouterr()
        assert json.loads(out) == []
        assert db.delivered == []

    def test_drain_skips_already_delivered_rows(self, capsys, monkeypatch):
        db = _install(monkeypatch, [_row(31, "m-31", status="delivered"),
                                    _row(32, "m-32")])
        assert bus_inbox.main(["drain"]) == 0
        out, _ = capsys.readouterr()
        assert [r["id"] for r in json.loads(out)] == [32]
        assert db.delivered == [32]


class TestArgparseContract:
    def test_unknown_subcommand_exits_2(self, capsys, monkeypatch):
        _install(monkeypatch, [])
        with pytest.raises(SystemExit) as ei:
            bus_inbox.main(["frobnicate"])
        assert ei.value.code == 2
        capsys.readouterr()

    def test_ack_non_integer_id_exits_2(self, capsys, monkeypatch):
        _install(monkeypatch, [])
        with pytest.raises(SystemExit) as ei:
            bus_inbox.main(["ack", "not-an-int"])
        assert ei.value.code == 2
        capsys.readouterr()

    def test_missing_subcommand_exits_2(self, capsys, monkeypatch):
        _install(monkeypatch, [])
        with pytest.raises(SystemExit) as ei:
            bus_inbox.main([])
        assert ei.value.code == 2
        capsys.readouterr()


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-v"]))