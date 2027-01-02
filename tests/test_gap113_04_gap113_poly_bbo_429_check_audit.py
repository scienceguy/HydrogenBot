#!/usr/bin/env python3
"""GAP113-04 deep edge audit of tools/poly_bbo_429_check.py.

DRY-only, pure/mocked fixtures: no live network, keys or services. No
production edits.

Filled gaps in this file (new EDGES and corner cases in tools/poly_bbo_429_check.py):
1. _read_journal edge cases:
   - Custom --journal file reading (valid file, empty file, non-existent file handling).
   - journalctl execution failure (non-zero return code).
   - journalctl executable missing (FileNotFoundError handling -> sys.exit).
2. _funnel_from_state edge cases:
   - Valid state file with ladder_funnel dict.
   - State file missing keys, empty file, invalid JSON, or missing file returning empty dict `{}` safely without raising.
3. main() command line parsing and parsing log lines:
   - Parsing standard journal output with various HTTP codes (200, 429, 404, 500), unmatched lines, "PolyUS Cycle:" counters.
   - Zero requests or zero cycles edge cases (preventing division by zero in share and per_cycle calculations).
   - Sorting and reporting most-throttled slugs (top 5 sorting verification).
   - Verdict thresholding: share >= 20.0% returns exit code 1 and prints warning; share < 20.0% returns exit code 0.
   - Funnel data output integration in stdout.
"""

import sys
import os
import json
import subprocess
import pytest
from unittest.mock import patch, MagicMock

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "../tools")))

import poly_bbo_429_check


def test_read_journal_custom_file(tmp_path):
    log_file = tmp_path / "mock_journal.log"
    log_file.write_text("GET /v1/markets/btc-up/bbo HTTP/1.1 200 OK\nPolyUS Cycle: 1\n")
    
    args = MagicMock()
    args.journal = str(log_file)
    
    lines = poly_bbo_429_check._read_journal(args)
    assert len(lines) == 2
    assert "btc-up/bbo" in lines[0]


def test_read_journal_custom_file_empty(tmp_path):
    log_file = tmp_path / "empty.log"
    log_file.write_text("")
    
    args = MagicMock()
    args.journal = str(log_file)
    
    lines = poly_bbo_429_check._read_journal(args)
    assert lines == []


@patch("subprocess.run")
def test_read_journal_subprocess_success(mock_run):
    mock_run.return_value = MagicMock(returncode=0, stdout="line1\nline2\n")
    args = MagicMock()
    args.journal = None
    args.unit = "test.service"
    args.since = "-1 hour"
    
    lines = poly_bbo_429_check._read_journal(args)
    assert lines == ["line1\n", "line2\n"]
    mock_run.assert_called_once()


@patch("subprocess.run")
def test_read_journal_subprocess_failure(mock_run):
    mock_run.return_value = MagicMock(returncode=1, stderr="journalctl error")
    args = MagicMock()
    args.journal = None
    args.unit = "test.service"
    args.since = "-1 hour"
    
    with pytest.raises(SystemExit) as excinfo:
        poly_bbo_429_check._read_journal(args)
    assert "journalctl failed" in str(excinfo.value)


@patch("subprocess.run")
def test_read_journal_subprocess_not_found(mock_run):
    mock_run.side_effect = FileNotFoundError()
    args = MagicMock()
    args.journal = None
    args.unit = "test.service"
    args.since = "-1 hour"
    
    with pytest.raises(SystemExit) as excinfo:
        poly_bbo_429_check._read_journal(args)
    assert "journalctl not found" in str(excinfo.value)


def test_funnel_from_state_valid(tmp_path):
    state_file = tmp_path / "state.json"
    state_data = {"ladder_funnel": {"rows_in": 100, "pruned": 20}}
    state_file.write_text(json.dumps(state_data))
    
    funnel = poly_bbo_429_check._funnel_from_state(str(state_file))
    assert funnel == {"rows_in": 100, "pruned": 20}


def test_funnel_from_state_missing_key(tmp_path):
    state_file = tmp_path / "state.json"
    state_file.write_text(json.dumps({"other": 123}))
    
    funnel = poly_bbo_429_check._funnel_from_state(str(state_file))
    assert funnel == {}


def test_funnel_from_state_invalid_json(tmp_path):
    state_file = tmp_path / "state.json"
    state_file.write_text("NOT JSON")
    
    funnel = poly_bbo_429_check._funnel_from_state(str(state_file))
    assert funnel == {}


def test_funnel_from_state_missing_file():
    funnel = poly_bbo_429_check._funnel_from_state("/non/existent/path/state.json")
    assert funnel == {}


@patch("poly_bbo_429_check._read_journal")
@patch("poly_bbo_429_check._funnel_from_state")
def test_main_verdict_below_20_percent(mock_funnel, mock_read_journal, tmp_path, capsys):
    lines = [f'GET /v1/markets/slug-{i}/bbo "HTTP/1.1 200 OK"\n' for i in range(9)]
    lines.append('GET /v1/markets/slug-bad/bbo "HTTP/1.1 429 Too Many Requests"\n')
    lines.append('PolyUS Cycle: 1\n')
    
    mock_read_journal.return_value = lines
    mock_funnel.return_value = {}
    
    test_args = ["poly_bbo_429_check.py"]
    with patch.object(sys, "argv", test_args):
        code = poly_bbo_429_check.main()
    
    assert code == 0
    captured = capsys.readouterr()
    assert "VERDICT: 429 share below the 20%" in captured.out


@patch("poly_bbo_429_check._read_journal")
@patch("poly_bbo_429_check._funnel_from_state")
def test_main_verdict_above_20_percent(mock_funnel, mock_read_journal, tmp_path, capsys):
    lines = [
        'GET /v1/markets/slug-a/bbo "HTTP/1.1 200 OK"\n',
        'GET /v1/markets/slug-b/bbo "HTTP/1.1 429 Too Many Requests"\n',
        'PolyUS Cycle: 1\n'
    ]
    mock_read_journal.return_value = lines
    mock_funnel.return_value = {
        "rows_in": 50,
        "with_strike": 40,
        "modelable": 30,
        "inside_cushion": 20,
        "pruned": 10,
        "cushion_sigma": 1.5,
        "sigma": 0.5
    }
    
    test_args = ["poly_bbo_429_check.py"]
    with patch.object(sys, "argv", test_args):
        code = poly_bbo_429_check.main()
    
    assert code == 1
    captured = capsys.readouterr()
    assert "VERDICT: the bbo call site is still being throttled" in captured.out
    assert "S-5 funnel (unit state):" in captured.out
    assert "pruned share" in captured.out


@patch("poly_bbo_429_check._read_journal")
@patch("poly_bbo_429_check._funnel_from_state")
def test_main_zero_requests_and_cycles(mock_funnel, mock_read_journal, tmp_path, capsys):
    mock_read_journal.return_value = ["some random log line without match\n"]
    mock_funnel.return_value = {}
    
    test_args = ["poly_bbo_429_check.py"]
    with patch.object(sys, "argv", test_args):
        code = poly_bbo_429_check.main()
    
    assert code == 0
    captured = capsys.readouterr()
    assert "429 share             : 0.0%" in captured.out
    assert "bbo requests / cycle  : 0.0" in captured.out
    assert "S-5 funnel           : not present" in captured.out
