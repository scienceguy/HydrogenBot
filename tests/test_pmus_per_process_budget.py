"""Tests for tools/pmus_per_process_budget.py - S-6's per-process half.

The module is exercised with a synthetic socket table and a synthetic inode map,
so no /proc read and no DNS is needed and the ATTRIBUTION logic is what is tested.
"""
import sys
from pathlib import Path
from unittest.mock import patch

TOOL = Path(__file__).resolve().parents[1] / "tools" / "pmus_per_process_budget.py"
sys.path.insert(0, str(TOOL.parent))

import pmus_per_process_budget as m  # noqa: E402


def _row(hip, inode, state="01"):
    """A /proc/net/tcp row with the inode at field 9.

    MEASURED need: my first helper emitted twelve whitespace-separated tokens, so
    the inode landed at index 11 and `sample()`'s f[9] read the timeout column -
    every row was silently skipped and the tests asserted against Counter() with
    no clue why. /proc/net/tcp's real shape is `sl local rem st tx:rx tr:tm
    retrnsmt uid timeout inode` = 10 tokens, inode at index 9.
    """
    return ("0: 0100007F:0000 %s:01BB %s 00000000:00000000 00:00000000 "
            "00000000 0 0 %s" % (hip, state, inode))


def test_a_socket_with_no_owner_is_reported_not_dropped():
    """An inode with no fd owner is unattributed - dropping it would understate
    the total and flatter the host."""
    with patch.object(m, "_inode_owners", return_value={}), \
         patch.object(m, "_read_tcp_lines",
                      return_value=["hdr", _row("01020304", "77")]):
        rows = m.sample({"4.3.2.1"})
    assert rows[None] == 1, rows


def test_the_owner_is_the_pid_that_holds_the_inode():
    with patch.object(m, "_inode_owners", return_value={"42": "777"}), \
         patch.object(m, "_read_tcp_lines", return_value=["hdr", _row("01020304", "42")]):
        rows = m.sample({"4.3.2.1"})
    assert rows["777"] == 1, rows


def test_only_established_sockets_to_the_venue_count():
    """A TIME_WAIT row is not a request in flight, and a different host is not
    the venue."""
    lines = [_row("01020304", "7", state="01"),   # ESTABLISHED
             _row("01020304", "8", state="06"),   # TIME_WAIT
             _row("0A0B0C0D", "9", state="01")]   # a different host
    with patch.object(m, "_inode_owners", return_value={}), \
         patch.object(m, "_read_tcp_lines", return_value=["hdr"] + lines):
        rows = m.sample({"4.3.2.1"})
    assert rows[None] == 1, rows


def test_a_malformed_row_is_skipped_not_fatal():
    with patch.object(m, "_inode_owners", return_value={}), \
         patch.object(m, "_read_tcp_lines", return_value=["hdr", "garbage", "x y z"]):
        rows = m.sample({"4.3.2.1"})
    assert rows == {}, rows


def test_no_venue_resolution_refuses_rather_than_reporting_zero():
    """An empty observation is not a zero - the silent-empty defect class."""
    with patch.object(m, "_resolve", return_value=set()):
        rc = m.main(["--seconds", "0"])
    assert rc == 3


def test_pid_label_names_the_command_and_survives_a_gone_process():
    assert m._pid_label(99999999).startswith("99999999")
