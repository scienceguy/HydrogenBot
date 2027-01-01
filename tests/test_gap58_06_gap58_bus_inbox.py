#!/usr/bin/env python3
"""GAP58-06: Unit tests for scripts/bus_inbox.py.

DRY-only, pure/mocked fixtures - no live network, keys, services, or
production source edits. Tests cover:
- _json() - JSON output of rows
- _table() - table output of rows (empty and non-empty)
- main() - list, list --table, ack (success/failure), drain commands
- Module import from scripts/ directory
"""

import json
import sys
from unittest.mock import MagicMock, patch

import pytest

sys.path.insert(0, "/opt/HydrogenBot/scripts")

import bus_inbox as bi  # noqa: E402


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

