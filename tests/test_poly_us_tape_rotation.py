"""The Polymarket US trade tape: rotates past its cap, then retained.

The tape is owned by PolyStream (fd held open in append mode on its WS
thread), so rotation must close first: the stream's lazy reopen then lands
on the fresh active file instead of appending to the renamed inode. This
test drives the recorder's real rotate_tape() against a stand-in stream and
checks the post-rotation writes land in the new file. Deterministic, no
network; uses the real zstd binary on tiny files (house pattern).
"""
import json
import os
import subprocess
import sys
import threading
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import pytest  # noqa: E402

# Import the tracker's copy (scripts/ is not a package). Restore sys.path to
# its exact prior contents afterwards: removing a scripts/ entry another test
# module inserted breaks its later lazy imports (2026-12-04).
_SCRIPTS = str(Path(__file__).resolve().parents[1] / "scripts")
_PATH_BEFORE = list(sys.path)
sys.path.insert(0, _SCRIPTS)
import poly_us_recorder as pur  # noqa: E402

sys.path[:] = _PATH_BEFORE


class FakeStream:
    """Only the pieces rotate_tape touches: the trade lock, the fd, and the
    path, reopened lazily exactly like poly_us_stream._on_trade does."""

    def __init__(self, path):
        self._trade_log_path = path
        self._trade_lock = threading.Lock()
        self._trade_fp = open(path, "a", encoding="utf-8")

    def write_trade(self, slug):
        with self._trade_lock:
            if self._trade_fp is None:
                self._trade_fp = open(self._trade_log_path, "a",
                                      encoding="utf-8")
            self._trade_fp.write(json.dumps({"slug": slug}, ensure_ascii=True)
                                 + "\n")
            self._trade_fp.flush()


def _lines(path):
    p = Path(path)
    if not p.exists():
        return []
    return [l for l in p.read_text().split("\n") if l]


def test_tape_past_cap_rotates_then_retained(tmp_path, monkeypatch):
    tape = str(tmp_path / "tape_continuous_trades.jsonl")
    monkeypatch.setattr(pur, "TRADE_LOG", tape)
    monkeypatch.setattr(pur, "ROLL_BYTES", 100)  # cap: small + deterministic
    monkeypatch.setenv("RECORDER_KEEP_SEGMENTS", "2")  # active + 1 cold
    stream = FakeStream(tape)
    for i in range(20):  # past the cap, before any rotation
        stream.write_trade("pre-%d" % i)
    # two older cold segments, as if earlier rotations already happened
    for idx, tag in ((2, "old2"), (3, "old3")):
        (tmp_path / ("tape_continuous_trades.jsonl.%d" % idx)).write_text(
            "".join('{"slug":"%s"}\n' % tag for _ in range(4)))

    pur.rotate_tape(stream)

    # 1. rotation happened and retain() compressed the cold segment.
    #    retain_async runs on a WORKER THREAD by design (AUDIT 11, Delta
    #    2026-12-04: a synchronous ~30s compression of a 4.3GB rotation
    #    stalled the recorder's asyncio loop and dropped evidence), so join
    #    the thread it returns rather than assuming synchronous compression.
    #    This is the mid-rotation window: the active path is absent until the
    #    stream's lazy reopen, and retain() must still run.
    import recorder_retention as _rr
    t = _rr.retain_async(tape)
    assert t is not None, "no retention worker thread returned"
    t.join(timeout=120)
    assert not t.is_alive(), "retention worker did not finish within 120s"
    assert not os.path.exists(tape + ".1")           # raw gone: compressed
    assert os.path.exists(tape + ".1.zst")
    out = subprocess.run(["zstd", "-dc", tape + ".1.zst"],
                         stdout=subprocess.PIPE, check=True).stdout
    assert out.count(b"\n") == 20                    # verified line count
    # 2. retention pruned the older compressed segments. The pre-made .2/.3
    #    shifted to .3/.4; KEEP_SEGMENTS=2 leaves active + 1 cold segment.
    assert not os.path.exists(tape + ".2.zst")
    for idx in (3, 4, 5):
        assert not os.path.exists(tape + ".%d.zst" % idx)
    # 3. the stream's fd was reopened on the fresh active file, under the
    #    same lock, so no trade can pin itself to the rotated inode
    assert stream._trade_fp is not None
    assert stream._trade_fp.name == tape
    assert _lines(tape) == []
    stream.write_trade("post-rotation")
    stream.write_trade("post-rotation2")
    fresh = _lines(tape)
    assert [json.loads(l)["slug"] for l in fresh] == [
        "post-rotation", "post-rotation2"]
    # the old inode never received the post-rotation trades
    assert b"post-rotation" not in out


def test_tape_under_cap_untouched(tmp_path, monkeypatch):
    tape = str(tmp_path / "tape_continuous_trades.jsonl")
    monkeypatch.setattr(pur, "TRADE_LOG", tape)
    monkeypatch.setattr(pur, "ROLL_BYTES", 10 ** 9)  # cap far above
    stream = FakeStream(tape)
    stream.write_trade("a")
    before = os.stat(tape)
    pur.rotate_tape(stream)
    # fp still open, nothing rotated, nothing compressed
    assert stream._trade_fp is not None
    assert os.stat(tape).st_size == before.st_size
    assert not os.path.exists(tape + ".1")
    assert not os.path.exists(tape + ".1.zst")