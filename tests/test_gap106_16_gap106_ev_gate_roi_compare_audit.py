"""GAP106-16: ev_gate_roi_compare.py second-pass edge audit.

DRY-only: the tool is loaded from its source path and all tapes are tmp_path
files; no network, keys, services or production edits.

Existing suite (GAP54-09) pins: load valid/malformed/missing-or-null keys,
empty tape, blank lines; the four-way classification, the 1e-10 absolute and
1e-12 ROI epsilons, exact floor equality, just-below rejection, zero/negative
price (roi None), custom floors, the documented ROI example, stats (upper
median, rounding, key sets, empty groups, totals identity); and main exit 0
JSON, malformed-line filtering through the CLI, custom flags, exit 2 on an
unreadable tape, and the pinned uncaught AttributeError for non-dict/null
JSON lines.

Gaps this file fills (not covered by GAP54-09):
1. CLI exit 2 for a directory tape (IsADirectoryError, same OSError handler
   as the missing-file test but a different exception type).
2. argparse exit 2 for a non-numeric --roi and for an unknown argument.
3. CLI end-to-end empty tape and garbage-only tape: exit 0 with rows 0 and
   every group {"n": 0} (not exit 2, not an error).
4. CRLF tape: json.loads tolerates the trailing \\r, so all rows load.
5. Gap pins (same uncaught-exception family as the existing non-dict/null
   test, pinned not worked around): a string entry_price_cents passes load
   (only None is filtered) and crashes compare with TypeError -> exit 1
   traceback instead of the JSON exit 2; a UTF-8 BOM on the first line makes
   load skip it silently (encoding="utf-8", not "utf-8-sig"), so a BOM'd
   single-row tape reports rows 0 / ok True with no warning.
6. Floor boundaries at 0 and 1 for min_ev / roi_floor, including the 1e-10 /
   1e-12 epsilons: zero EV and -1e-13 ROI are admitted, -1e-9 / -1e-9 are not.
"""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import pytest

TOOL_PATH = Path("/opt/HydrogenBot/tools/ev_gate_roi_compare.py")


def _load_tool():
    spec = importlib.util.spec_from_file_location(
        "ev_gate_roi_compare_gap106_16", str(TOOL_PATH))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


V = _load_tool()


def _row(price_cents, ev):
    return {"entry_price_cents": price_cents, "net_ev": ev}


def _write(path, text):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


# ---------------------------------------------------------------------------
# CLI exit codes: unreadable but existing, argparse rejections
# ---------------------------------------------------------------------------

class TestCliExitCodes:
    def test_cli_directory_tape_is_exit_2(self, tmp_path, capsys):
        tape = tmp_path / "tape_dir"
        tape.mkdir()
        rc = V.main(["--tape", str(tape)])
        assert rc == 2
        out = json.loads(capsys.readouterr().out)
        assert out["ok"] is False
        assert "cannot read" in out["error"]

    def test_cli_invalid_float_is_exit_2(self, tmp_path, capsys):
        tape = _write(tmp_path / "t.jsonl", json.dumps(_row(50, 0.10)) + "\n")
        with pytest.raises(SystemExit) as ei:
            V.main(["--tape", str(tape), "--roi", "not-a-number"])
        assert ei.value.code == 2
        assert "invalid float value" in capsys.readouterr().err

    def test_cli_unknown_argument_is_exit_2(self, tmp_path, capsys):
        tape = _write(tmp_path / "t.jsonl", json.dumps(_row(50, 0.10)) + "\n")
        with pytest.raises(SystemExit) as ei:
            V.main(["--tape", str(tape), "--bogus", "1"])
        assert ei.value.code == 2
        assert "unrecognized arguments" in capsys.readouterr().err


# ---------------------------------------------------------------------------
# CLI end-to-end: empty / all-malformed / CRLF tapes
# ---------------------------------------------------------------------------

class TestCliTapeShapes:
    def test_cli_empty_tape_is_ok_zero_rows(self, tmp_path, capsys):
        tape = _write(tmp_path / "t.jsonl", "")
        rc = V.main(["--tape", str(tape)])
        assert rc == 0
        out = json.loads(capsys.readouterr().out)
        assert out["ok"] is True
        assert out["rows"] == 0
        for key in ("both", "only_absolute_ev", "only_roi", "neither"):
            assert out[key] == {"n": 0}

    def test_cli_only_malformed_tape_is_ok_zero_rows(self, tmp_path, capsys):
        tape = _write(tmp_path / "t.jsonl", "garbage\n{not json\n\n")
        rc = V.main(["--tape", str(tape)])
        assert rc == 0
        out = json.loads(capsys.readouterr().out)
        assert out["ok"] is True
        assert out["rows"] == 0
        assert out["neither"]["n"] == 0

    def test_cli_crlf_tape_loads_all_rows(self, tmp_path, capsys):
        tape = _write(
            tmp_path / "t.jsonl",
            json.dumps(_row(50, 0.10)) + "\r\n"
            + json.dumps(_row(70, 0.20)) + "\r\n",
        )
        rc = V.main(["--tape", str(tape)])
        assert rc == 0
        out = json.loads(capsys.readouterr().out)
        assert out["rows"] == 2
        assert out["both"]["n"] == 2


# ---------------------------------------------------------------------------
# Gap pins: malformed-but-parseable tape / BOM fail open or crash
# ---------------------------------------------------------------------------

class TestUncaughtMalformedGaps:
    def test_cli_string_price_crashes_uncaught_gap(self, tmp_path):
        # GAP (reported, not fixed): load() only filters None, so a string
        # price passes through and compare()'s r["entry_price_cents"] / 100.0
        # raises TypeError, escaping main as a traceback (exit 1) instead of
        # the JSON exit 2 used for unreadable tapes. Pinned, not worked around.
        tape = _write(
            tmp_path / "t.jsonl",
            json.dumps({"entry_price_cents": "50", "net_ev": 0.10}) + "\n",
        )
        with pytest.raises(TypeError):
            V.main(["--tape", str(tape)])

    def test_cli_bom_first_line_skipped_silently_gap(self, tmp_path, capsys):
        # GAP (reported, not fixed): the tape is opened with encoding="utf-8",
        # not "utf-8-sig", so the BOM survives as U+FEFF and json.loads
        # rejects the first line; load() silently drops it, so a BOM'd
        # single-row tape reports rows 0 / ok True with no warning.
        tape = tmp_path / "t.jsonl"
        tape.write_bytes(
            b"\xef\xbb\xbf" + json.dumps(_row(50, 0.10)).encode() + b"\n")
        assert V.load(str(tape)) == []
        rc = V.main(["--tape", str(tape)])
        assert rc == 0
        out = json.loads(capsys.readouterr().out)
        assert out["ok"] is True
        assert out["rows"] == 0


# ---------------------------------------------------------------------------
# Floor boundaries at 0 and 1 with the epsilon tolerances
# ---------------------------------------------------------------------------

class TestFloorBoundaries:
    def test_compare_min_ev_zero_boundary_with_epsilon(self):
        # min_ev 0: ev 0 and -1e-11 are admitted inside the 1e-10 tolerance,
        # -1e-9 is not; roi_floor .99 keeps ROI out of the picture.
        out = V.compare(
            [_row(100, 0.0), _row(100, -1e-11), _row(100, -1e-9)],
            min_ev=0.0, roi_floor=0.99)
        assert out["only_absolute_ev"]["n"] == 2
        assert out["neither"]["n"] == 1
        assert out["both"]["n"] == 0

    def test_compare_roi_floor_zero_boundary_with_epsilon(self):
        # roi_floor 0: roi 0 and -1e-13 admitted inside the 1e-12 tolerance,
        # -1e-9 is not; min_ev 0 keeps absolute EV out of the picture.
        out = V.compare(
            [_row(100, 0.0), _row(100, -1e-13), _row(100, -1e-9)],
            min_ev=0.0, roi_floor=0.0)
        assert out["both"]["n"] == 2
        assert out["neither"]["n"] == 1

    def test_compare_roi_floor_one_boundary_with_epsilon(self):
        # roi_floor 1.0: roi 1.0 and 1-5e-13 admitted inside the 1e-12
        # tolerance, 1-1e-9 is not (it falls to abs_only since min_ev is 0).
        out = V.compare(
            [_row(100, 1.0), _row(100, 1.0 - 5e-13), _row(100, 1.0 - 1e-9)],
            min_ev=0.0, roi_floor=1.0)
        assert out["both"]["n"] == 2
        assert out["only_absolute_ev"]["n"] == 1
        assert out["neither"]["n"] == 0