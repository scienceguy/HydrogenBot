"""Tests for tools/refresh_continuity_header.py - the targeted-continuation header.

The point of the tool is the STALENESS CONTRACT: a header that names a HEAD the
repo has left behind must be a FAILURE, not a silent re-read. These tests pin
that, plus the one thing the tool must never do: change queue history.
"""

import sys
from pathlib import Path

TOOL = Path(__file__).resolve().parents[1] / "tools" / "refresh_continuity_header.py"
sys.path.insert(0, str(TOOL.parent))

import refresh_continuity_header as rch  # noqa: E402


def _state(**over):
    s = {"generated_at": "2026-12-07T20:05:00Z", "head": "1b937f8",
         "ledger_tail_sig": "S-46", "ledger_tail_line": 10268,
         "lanes": "2/3", "last_event": "evt_20261128T051406_184f1241a7c6",
         "top_open_signal": "S-47", "top_open_status": "no lane on it",
         "open_after_top": "S-49 S-50 S-48", "closed_marked": "18",
         "stale_top10": "6/10", "ledger_wins": "S-25",
         "verify": "tools/refresh_continuity_header.py --check"}
    s.update(over)
    return s


def _queue():
    return "## S-47 - A REAL SIGNAL\nbody line one\n\n## S-50 - ANOTHER\nbody two\n"


def test_a_fresh_header_has_no_drift():
    text = rch.build_header(_state()) + "\n" + _queue()
    assert rch.drift(text, "1b937f8", "S-46", 10268) == []


def test_a_stale_head_is_a_failure_not_a_silence():
    """The staleness contract: HEAD moved, the header did not, --check fails."""
    text = rch.build_header(_state()) + "\n" + _queue()
    problems = rch.drift(text, "abc1234", "S-46", 10268)
    assert problems == ["head '1b937f8' != current 'abc1234'"]


def test_a_stale_ledger_tail_is_a_failure_too():
    text = rch.build_header(_state()) + "\n" + _queue()
    problems = rch.drift(text, "1b937f8", "S-52", 10340)
    assert len(problems) == 2, problems
    assert any("ledger_tail_sig" in p for p in problems)
    assert any("ledger_tail_line" in p for p in problems)


def test_a_missing_header_is_a_failure():
    assert rch.drift(_queue(), "1b937f8", "S-46", 10268) != []


def test_missing_head_in_state_is_omitted_not_empty():
    """A repo with no git must not produce head=None in the header."""
    header = rch.build_header(_state(head=None))
    assert "head=" not in header
    assert "top_open_signal=S-47" in header


def test_header_never_exceeds_the_line_budget():
    """A multi-line value would break the one-key-per-line machine format."""
    try:
        rch.build_header(_state(top_open_status="line one\nline two"))
    except ValueError as exc:
        assert "newline" in str(exc)
    else:
        raise AssertionError("a newline inside a header value was accepted")
    assert len(rch.build_header(_state()).splitlines()) <= rch.MAX_HEADER_LINES


def test_replacing_the_header_leaves_queue_history_byte_identical():
    first = rch.build_header(_state(generated_at="2026-12-07T20:05:00Z"))
    queue = first + "\n" + _queue()
    second = rch.build_header(_state(generated_at="2026-12-07T21:10:00Z"))
    out = rch.replace_header(queue, second)
    old_block, remainder = rch.split_header(queue)
    _, out_remainder = rch.split_header(out)
    assert remainder == out_remainder          # history untouched
    assert out.startswith(second)
    assert rch.replace_header(out, second) == out  # idempotent


def test_replace_header_on_a_bare_queue_only_prepends():
    queue = _queue()
    out = rch.replace_header(queue, rch.build_header(_state()))
    assert out.endswith(queue) and out.startswith(rch.MARK_START)


def test_parse_reads_the_state_the_file_actually_claims():
    text = rch.build_header(_state()) + "\n" + _queue()
    h = rch.parse_header(text)
    assert h["head"] == "1b937f8"
    assert h["top_open_signal"] == "S-47"
    assert h["last_event"] == "evt_20261128T051406_184f1241a7c6"


def test_end_to_end_check_and_write_on_a_real_file(tmp_path):
    ledger = tmp_path / "TASK_LEDGER.MD"
    ledger.write_text("### S-42 CLOSED BY LANE BF\nold\n\n### S-46 CLOSED BY LANE BH\nnewest\n",
                      encoding="utf-8")
    queue = tmp_path / "NEXT_SIGNALS.md"
    queue.write_text(_queue(), encoding="utf-8")

    # --check on a header-less queue must fail (missing header).
    rc = rch.main(["--check", "--queue", str(queue), "--ledger", str(ledger),
                   "--census", "2/3", "--last-event", "evt_x",
                   "--top-signal", "S-47", "--top-status", "no lane"])
    assert rc == 1

    # --write then --check must pass on the same HEAD (no git repo -> head omitted).
    rc = rch.main(["--write", "--queue", str(queue), "--ledger", str(ledger),
                   "--repo", str(tmp_path), "--census", "2/3",
                   "--last-event", "evt_x", "--top-signal", "S-47",
                   "--top-status", "no lane"])
    assert rc == 0
    text = queue.read_text(encoding="utf-8")
    assert "top_open_signal=S-47" in text
    assert "ledger_tail_sig=S-46" in text and "ledger_tail_line=4" in text
    rc = rch.main(["--check", "--queue", str(queue), "--ledger", str(ledger),
                   "--repo", str(tmp_path), "--census", "2/3",
                   "--last-event", "evt_x", "--top-signal", "S-47",
                   "--top-status", "no lane"])
    assert rc == 0

    # and a moved ledger tail makes the same --check fail.
    ledger.write_text(ledger.read_text(encoding="utf-8")
                      + "\n### S-52 CLOSED\nnewer\n", encoding="utf-8")
    rc = rch.main(["--check", "--queue", str(queue), "--ledger", str(ledger),
                   "--repo", str(tmp_path), "--census", "2/3",
                   "--last-event", "evt_x", "--top-signal", "S-47",
                   "--top-status", "no lane"])
    assert rc == 1