#!/usr/bin/env python3
"""GAP58-06: Unit tests for scripts/bus_inbox.py.

DRY-only, pure/mocked fixtures - no live network, keys, services, or
production source edits. Tests cover:
- _json() - JSON output of rows
- _table() - table output of rows (empty and non-empty)
- main() - list, list --table, ack (success/failure), drain commands
- Module import from scripts/ directory
- Edge cases: empty list-table output, missing id arg, get_pending_bus_messages
  raising, mark_bus_message_delivered raising, missing body key
"""

import json
import sys
from unittest.mock import MagicMock, patch

import pytest

sys.path.insert(0, "/opt/HydrogenBot/scripts")

import bus_inbox as bi  # noqa: E402
from local_db import LocalDB  # noqa: E402


# =====================================================================
# _json (supporting)
# =====================================================================

class TestJson:
    def test_prints_json_array(self):
        rows = [{"id": 1, "type": "status.update"}, {"id": 2, "type": "finding"}]
        with patch("builtins.print") as mock_print:
            bi._json(rows)
        mock_print.assert_called_once()
        printed = mock_print.call_args[0][0]
        data = json.loads(printed)
        assert data == rows

    def test_prints_empty_array(self):
        with patch("builtins.print") as mock_print:
            bi._json([])
        mock_print.assert_called_once()
        printed = mock_print.call_args[0][0]
        assert printed == "[]"

    def test_ensure_ascii_false(self):
        rows = [{"body": "caf\u00e9"}]
        with patch("builtins.print") as mock_print:
            bi._json(rows)
        printed = mock_print.call_args[0][0]
        assert "caf\u00e9" in printed  # non-ASCII preserved


# =====================================================================
# _table (supporting)
# =====================================================================

class TestTable:
    def test_empty_rows(self):
        with patch("builtins.print") as mock_print:
            bi._table([])
        mock_print.assert_called_once_with("(inbox empty)")

    def test_non_empty_rows(self):
        rows = [
            {
                "id": 1,
                "message_id": "msg-1",
                "type": "status.update",
                "from_agent": "theta",
                "correlation_id": "corr-1",
                "created_at": "2027-01-01T00:00:00Z",
                "body": "A" * 200,  # Long body to test 80-char truncation
            },
        ]
        with patch("builtins.print") as mock_print:
            bi._table(rows)
        # Should print header + 1 data row = 2 calls
        assert mock_print.call_count == 2
        header = mock_print.call_args_list[0][0][0]
        assert header.startswith("id\tmessage_id")
        # Check body truncation at 80 chars
        printed = " ".join(str(a) for args, _ in mock_print.call_args_list for a in args)
        body_part = printed.split("\t")[-1]  # Last tab-separated field is the body
        assert len(body_part) <= 80  # Body truncated to 80 chars
        assert "A" * 80 == body_part[:80]  # First 80 chars are 'A's

    def test_none_values(self):
        rows = [{"id": 1, "message_id": None, "type": None, "from_agent": None,
                 "correlation_id": None, "created_at": None, "body": None}]
        with patch("builtins.print") as mock_print:
            bi._table(rows)
        # Should not crash on None values
        assert mock_print.call_count == 2

    def test_row_missing_body_key(self):
        """row missing 'body' key -> r.get('body') or '' -> ''."""
        rows = [
            {
                "id": 1,
                "message_id": "msg-1",
                "type": "status.update",
                "from_agent": "theta",
                "correlation_id": "corr-1",
                "created_at": "2027-01-01T00:00:00Z",
                # no 'body' key
            },
        ]
        with patch("builtins.print") as mock_print:
            bi._table(rows)
        assert mock_print.call_count == 2  # header + 1 data row
        header = mock_print.call_args_list[0][0][0]
        assert header.startswith("id\tmessage_id")
        printed = " ".join(str(a) for args, _ in mock_print.call_args_list for a in args)
        body_part = printed.split("\t")[-1]
        assert body_part == ""  # missing body -> empty string


# =====================================================================
# main() - list command
# =====================================================================

class TestMainList:
    def test_list_json(self):
        mock_db = MagicMock()
        mock_db.get_pending_bus_messages.return_value = [
            {"id": 1, "type": "status.update", "from_agent": "theta"}
        ]
        with patch.object(bi, "get_local_db", return_value=mock_db):
            with patch("builtins.print") as mock_print:
                result = bi.main(["list"])
        assert result == 0
        mock_db.get_pending_bus_messages.assert_called_once()
        printed = mock_print.call_args[0][0]
        data = json.loads(printed)
        assert len(data) == 1

    def test_list_table(self):
        mock_db = MagicMock()
        mock_db.get_pending_bus_messages.return_value = [
            {"id": 1, "message_id": "m1", "type": "status.update",
             "from_agent": "theta", "correlation_id": "c1",
             "created_at": "2027-01-01T00:00:00Z", "body": "hi"}
        ]
        with patch.object(bi, "get_local_db", return_value=mock_db):
            with patch("builtins.print"):
                result = bi.main(["list", "--table"])
        assert result == 0

    def test_list_table_empty_rows(self):
        """--table with zero rows prints '(inbox empty)' (only the JSON path
        is tested with empty rows in the existing suite)."""
        mock_db = MagicMock()
        mock_db.get_pending_bus_messages.return_value = []
        with patch.object(bi, "get_local_db", return_value=mock_db):
            with patch("builtins.print") as mock_print:
                result = bi.main(["list", "--table"])
        assert result == 0
        mock_db.get_pending_bus_messages.assert_called_once()
        printed = mock_print.call_args[0][0]
        assert printed == "(inbox empty)"

    def test_list_empty(self):
        mock_db = MagicMock()
        mock_db.get_pending_bus_messages.return_value = []
        with patch.object(bi, "get_local_db", return_value=mock_db):
            with patch("builtins.print") as mock_print:
                result = bi.main(["list"])
        assert result == 0
        printed = mock_print.call_args[0][0]
        assert printed == "[]"


# =====================================================================
# main() - ack command
# =====================================================================

class TestMainAck:
    def test_ack_success(self):
        mock_db = MagicMock()
        mock_db.mark_bus_message_delivered.return_value = True
        with patch.object(bi, "get_local_db", return_value=mock_db):
            with patch("builtins.print") as mock_print:
                result = bi.main(["ack", "42"])
        assert result == 0
        mock_db.mark_bus_message_delivered.assert_called_once_with(42)
        printed = mock_print.call_args[0][0]
        data = json.loads(printed)
        assert data == {"ok": True, "id": 42}

    def test_ack_failure(self):
        mock_db = MagicMock()
        mock_db.mark_bus_message_delivered.return_value = False
        with patch.object(bi, "get_local_db", return_value=mock_db):
            with patch("builtins.print"):
                result = bi.main(["ack", "999"])
        assert result == 1

    def test_ack_id_type_int(self):
        mock_db = MagicMock()
        mock_db.mark_bus_message_delivered.return_value = True
        with patch.object(bi, "get_local_db", return_value=mock_db):
            with patch("builtins.print"):
                bi.main(["ack", "42"])
        mock_db.mark_bus_message_delivered.assert_called_once_with(42)
        # Verify it was called with int, not str
        call_arg = mock_db.mark_bus_message_delivered.call_args[0][0]
        assert isinstance(call_arg, int)

    def test_ack_missing_id_raises_system_exit(self):
        """ack with no id argument -> argparse required-arg -> SystemExit."""
        with patch.object(sys, "argv", ["bus_inbox.py", "ack"]):
            with pytest.raises(SystemExit):
                bi.main(["ack"])


# =====================================================================
# main() - drain command
# =====================================================================

class TestMainDrain:
    def test_drain_prints_and_marks_delivered(self):
        mock_db = MagicMock()
        mock_db.get_pending_bus_messages.return_value = [
            {"id": 1, "type": "status.update"},
            {"id": 2, "type": "finding"},
        ]
        with patch.object(bi, "get_local_db", return_value=mock_db):
            with patch("builtins.print") as mock_print:
                result = bi.main(["drain"])
        assert result == 0
        # get_pending_bus_messages called once
        mock_db.get_pending_bus_messages.assert_called_once()
        # mark_bus_message_delivered called for each row
        assert mock_db.mark_bus_message_delivered.call_count == 2
        mock_db.mark_bus_message_delivered.assert_any_call(1)
        mock_db.mark_bus_message_delivered.assert_any_call(2)

    def test_drain_empty(self):
        mock_db = MagicMock()
        mock_db.get_pending_bus_messages.return_value = []
        with patch.object(bi, "get_local_db", return_value=mock_db):
            with patch("builtins.print") as mock_print:
                result = bi.main(["drain"])
        assert result == 0
        mock_db.mark_bus_message_delivered.assert_not_called()
        printed = mock_print.call_args[0][0]
        assert printed == "[]"


# =====================================================================
# main() - error handling
# =====================================================================

class TestMainErrors:
    def test_no_command(self):
        with patch.object(sys, "argv", ["bus_inbox.py"]):
            with pytest.raises(SystemExit):
                bi.main([])

    def test_unknown_command(self):
        with patch.object(sys, "argv", ["bus_inbox.py", "bogus"]):
            with pytest.raises(SystemExit):
                bi.main(["bogus"])

    def test_get_pending_bus_messages_raises_propagates(self):
        """get_pending_bus_messages raising -> propagates out of main()."""
        mock_db = MagicMock()
        mock_db.get_pending_bus_messages.side_effect = RuntimeError("db down")
        with patch.object(bi, "get_local_db", return_value=mock_db):
            with pytest.raises(RuntimeError, match="db down"):
                bi.main(["list"])

    def test_mark_bus_message_delivered_raises_propagates(self):
        """mark_bus_message_delivered raising -> propagates out of main()."""
        mock_db = MagicMock()
        mock_db.get_pending_bus_messages.return_value = [
            {"id": 1, "type": "status.update"},
        ]
        mock_db.mark_bus_message_delivered.side_effect = RuntimeError("write fail")
        with patch.object(bi, "get_local_db", return_value=mock_db):
            with pytest.raises(RuntimeError, match="write fail"):
                bi.main(["ack", "1"])


# =====================================================================
# Helper
# =====================================================================

# --- second-pass edges (probed; not in the original 16) ----------------------


class TestAckArgparseUsageErrors:
    def test_ack_non_integer_id_exits_2_before_db(self):
        # argparse type=int rejects "abc" with exit 2 before the DB is opened.
        mock_db = MagicMock()
        with patch.object(bi, "get_local_db", return_value=mock_db):
            with pytest.raises(SystemExit) as exc:
                bi.main(["ack", "abc"])
        assert exc.value.code == 2
        mock_db.mark_bus_message_delivered.assert_not_called()

    def test_ack_missing_id_exits_2(self):
        with pytest.raises(SystemExit) as exc:
            bi.main(["ack"])
        assert exc.value.code == 2

    def test_help_exits_zero_with_usage_on_stdout(self, capsys):
        with pytest.raises(SystemExit) as exc:
            bi.main(["--help"])
        assert exc.value.code == 0
        out = capsys.readouterr().out
        assert "usage" in out.lower()
        assert "ack" in out


class TestAckAgainstRealSqlite:
    def test_ack_existing_then_missing_end_to_end(self, tmp_path):
        # Real temp SQLite: ack of a real row returns ok true and the row
        # leaves the pending set; ack of a missing id affects 0 rows, so the
        # UPDATE rowcount is 0 and the command exits 1.
        db = LocalDB(db_path=str(tmp_path / "bus.db"), auto_sync=False)
        row_id = db.enqueue_bus_message("m-1", "status.update", "alpha",
                                        "corr-1", "hello")
        assert row_id is not None
        with patch.object(bi, "get_local_db", return_value=db):
            with patch("builtins.print") as mock_print:
                assert bi.main(["ack", str(row_id)]) == 0
            assert json.loads(mock_print.call_args[0][0]) == {
                "ok": True, "id": row_id}
            assert db.get_pending_bus_messages() == []

            with patch("builtins.print") as mock_print2:
                assert bi.main(["ack", str(row_id + 1000)]) == 1
            assert json.loads(mock_print2.call_args[0][0]) == {
                "ok": False, "id": row_id + 1000}


class TestDrainAgainstRealSqlite:
    def test_drain_marks_all_then_second_drain_is_empty(self, tmp_path):
        db = LocalDB(db_path=str(tmp_path / "bus.db"), auto_sync=False)
        db.enqueue_bus_message("m-1", "status.update", "alpha", "c1", "one")
        db.enqueue_bus_message("m-2", "finding", "beta", "c2", "two")
        with patch.object(bi, "get_local_db", return_value=db):
            with patch("builtins.print") as mock_print:
                assert bi.main(["drain"]) == 0
            assert len(json.loads(mock_print.call_args[0][0])) == 2
            assert db.get_pending_bus_messages() == []
            with patch("builtins.print") as mock_print2:
                assert bi.main(["drain"]) == 0
            assert json.loads(mock_print2.call_args[0][0]) == []


class TestTableBodyFormatting:
    def test_body_newlines_become_spaces(self):
        rows = [{"id": 1, "message_id": "m", "type": "t", "from_agent": "a",
                 "correlation_id": "c", "created_at": "ts",
                 "body": "line1\nline2"}]
        with patch("builtins.print") as mock_print:
            bi._table(rows)
        printed = mock_print.call_args[0][0]
        assert "line1 line2" in printed
        assert "\nline2" not in printed


class TestAckFailureOutput:
    def test_ack_failure_prints_ok_false(self):
        mock_db = MagicMock()
        mock_db.mark_bus_message_delivered.return_value = False
        with patch.object(bi, "get_local_db", return_value=mock_db):
            with patch("builtins.print") as mock_print:
                result = bi.main(["ack", "999"])
        assert result == 1
        assert json.loads(mock_print.call_args[0][0]) == {"ok": False, "id": 999}


class TestListTableEmpty:
    def test_list_table_empty_prints_inbox_empty(self):
        mock_db = MagicMock()
        mock_db.get_pending_bus_messages.return_value = []
        with patch.object(bi, "get_local_db", return_value=mock_db):
            with patch("builtins.print") as mock_print:
                result = bi.main(["list", "--table"])
        assert result == 0
        mock_print.assert_called_once_with("(inbox empty)")


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
