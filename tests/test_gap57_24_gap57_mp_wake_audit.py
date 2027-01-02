#!/usr/bin/env python3
"""Gap57-24: DRY-only edge audit of tools/mp_wake_audit.py.

Existing suites cover (NOT duplicated here):
- _json: JSON output of rows; empty array; ensure_ascii=False
- _table: table output of rows; empty rows -> "(inbox empty)"; None values; missing body key -> ""
- main() - list command with JSON output; list --table command; empty list
- main() - ack command success/failure; id type int
- main() - drain command prints and marks delivered; empty drain
- main() - no command -> SystemExit; unknown command -> SystemExit

Genuine gaps added in this extended pass:

  G1 main() list --table empty rows -> prints "(inbox empty)" (only the JSON
     path is tested with empty rows).
  G2 main() ack missing id -> argparse required-arg -> SystemExit.
  G3 get_pending_bus_messages raising -> propagates out of main().
  G4 mark_bus_message_delivered raising -> propagates out of main().
  G5 _table row missing body key -> "" (r.get("body") or "").
"""
import json
import sys
from unittest.mock import MagicMock, patch

import pytest

sys.path.insert(0, "/opt/HydrogenBot/scripts")

import bus_inbox as bi  # noqa: E402


# =====================================================================
# G1: main() list --table empty rows
# =====================================================================

class TestListTableEmpty:
    def test_list_table_empty_rows_prints_inbox_empty(self):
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


# ---------------------------------------------------------------------------
# G2: main() ack missing id
# ---------------------------------------------------------------------------


class TestAckMissingId:
    def test_ack_missing_id_raises_system_exit(self):
        """ack with no id argument -> argparse required-arg -> SystemExit."""
        with patch.object(sys, "argv", ["bus_inbox.py", "ack"]):
            with pytest.raises(SystemExit):
                bi.main(["ack"])


# ---------------------------------------------------------------------------
# G3: get_pending_bus_messages raising propagates
# ---------------------------------------------------------------------------


class TestGetPendingBusMessagesRaises:
    def test_get_pending_bus_messages_exception_propagates(self):
        """get_pending_bus_messages raising -> propagates out of main()."""
        mock_db = MagicMock()
        mock_db.get_pending_bus_messages.side_effect = RuntimeError("db down")
        with patch.object(bi, "get_local_db", return_value=mock_db):
            with pytest.raises(RuntimeError, match="db down"):
                bi.main(["list"])


# ---------------------------------------------------------------------------
# G4: mark_bus_message_delivered raising propagates
# ---------------------------------------------------------------------------


class TestMarkBusMessageDeliveredRaises:
    def test_mark_bus_message_delivered_exception_propagates(self):
        """mark_bus_message_delivered raising -> propagates out of main()."""
        mock_db = MagicMock()
        mock_db.get_pending_bus_messages.return_value = [
            {"id": 1, "type": "status.update"},
        ]
        mock_db.mark_bus_message_delivered.side_effect = RuntimeError("write fail")
        with patch.object(bi, "get_local_db", return_value=mock_db):
            with pytest.raises(RuntimeError, match="write fail"):
                bi.main(["ack", "1"])


# ---------------------------------------------------------------------------
# G5: _table row missing body key
# ---------------------------------------------------------------------------


class TestTableMissingBodyKey:
    def test_table_row_missing_body_key_prints_empty_string(self):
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


# ---------------------------------------------------------------------------
# Helper
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    pytest.main([__file__, "-v"])
