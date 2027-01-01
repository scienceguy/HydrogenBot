#!/usr/bin/env python3
"""GAP103-09: extended audit of scripts/l2_archive_bitrot.py.

Baseline coverage already exists in tests/test_gap60_20_gap60_l2_archive_bitrot.py
for family_of (4 path shapes), read_manifest (malformed/blank/non-rows/missing
file, incl. empty-string remote), weight (size*age with the 0.001 MiB and
1-day floors, unparseable values, future ts) and draw (determinism/seed
sensitivity, zero/full/empty, family floor, families-beyond-sample
truncation), plus one Drive adapter test (token resolved once, passed
through, list_parent normalised for a relative and an absolute path).

This file adds what that file does NOT cover: load_drive() itself (never
called - only monkeypatched in the run() tests), the sys.path side effect and
module-reuse behaviour, Drive root/repeated-slash normalisation, Drive error
propagation (it is a thin adapter; verify_row is the catcher), and two
independent Drive instances re-authenticating. Plus four edges: family_of on
a trailing-slash and a double-slash path, weight's integer-zero-vs-string-zero
ts asymmetry (the helper's `if ts` treats the integer as missing and the
string as epoch 0), and draw's undocumented "remote" precondition.

KNOWN GAPS / PRECONDITIONS (pinned in this docstring, NOT asserted as correct
behaviour):
  * weight() applies the 1-day floor with `if ts`, so an integer ts of 0 is
    treated as missing while the string "0" parses as epoch 0; the same
    instant encoded two ways weights differently (1.0 vs 11.574 at the test's
    clock). The exporter manifests carry numeric ts, so this is an encoding
    inconsistency, not a normal-path defect; the test pins the measured
    behaviour and does not assert which side is correct.
  * read_manifest only checks that "remote" is truthy, not that it is a
    string: a row with "remote": 123 is admitted and would fail later in
    family_of/draw. The manifest is producer-written, so this is a
    producer-contract gap the reader does not defend against.
  * draw assumes every row has a "remote" key: with sample < len(rows) a
    row without it raises KeyError('remote'). read_manifest guarantees the
    key for manifests it reads, but draw does not self-defend.
  * family_of on a malformed double-slash path ("l2_data//x.zst") yields the
    empty family, which would group such rows under one family floor; the
    exporter's paths are well-formed, so this is a precondition.
  * load_drive has two side effects: it inserts the script's directory on
    sys.path and returns a fresh Drive per call (no adapter cache), so two
    adapters re-authenticate against the drive. That is intentional (one
    adapter per run) but a test must not assume a clean sys.path.
"""
from __future__ import annotations

import sys
import types
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import l2_archive_bitrot as bl  # noqa: E402


class FakeUpload:
    """Records every adapter call; returns fixed values / streams."""

    def __init__(self):
        self.calls = []
        self.cookie = "COOKIE"
        self.token = "TOKEN"
        self.verify_result = {"ok": True, "remote_sha256": "abc", "bytes": 7}
        self.stream = [b"ab", b"cd"]
        self.entries = [{"path": "/rel/x.zst", "size": 3}]
        self.error = None

    def load_cookie(self):
        self.calls.append("load_cookie")
        return self.cookie

    def extract_js_token(self, cookie):
        self.calls.append(("extract", cookie))
        return self.token

    def verify_remote(self, remote, local, **kwargs):
        self.calls.append(("verify", remote, local, kwargs))
        if self.error:
            raise self.error
        return self.verify_result

    def download_bytes(self, remote, **kwargs):
        self.calls.append(("download", remote, kwargs))
        if self.error:
            raise self.error
        return iter(self.stream)

    def _list_parent(self, parent, cookie, js_token):
        self.calls.append(("list", parent, cookie, js_token))
        if self.error:
            raise self.error
        return self.entries


def _install(monkeypatch, fake=None):
    fake = fake or FakeUpload()
    monkeypatch.setitem(sys.modules, "terabox_pcs_upload", fake)
    return fake


# ---------------------------------------------------------------------------
# load_drive: the lazy adapter factory (never called by the existing tests)
# ---------------------------------------------------------------------------

def test_load_drive_wraps_the_upload_module_and_verifies_through_it(
        monkeypatch):
    fake = _install(monkeypatch)

    drive = bl.load_drive()

    assert isinstance(drive, bl.Drive)
    assert drive.module is fake
    # the adapter really goes through the wrapped module, with the token
    assert drive.verify_remote("r/a.zst", "/tmp/local.zst") == fake.verify_result
    assert ("verify", "r/a.zst", "/tmp/local.zst",
            {"cookie": "COOKIE", "js_token": "TOKEN"}) in fake.calls
    assert b"".join(drive.download_bytes("r/b.zst")) == b"abcd"
    assert ("download", "r/b.zst",
            {"cookie": "COOKIE", "js_token": "TOKEN"}) in fake.calls
    assert drive.list_parent("rel/parent") == fake.entries
    assert ("list", "/rel/parent", "COOKIE", "TOKEN") in fake.calls


def test_load_drive_inserts_the_script_dir_on_sys_path(monkeypatch):
    scripts = str(Path(bl.__file__).resolve().parent)
    fake = _install(monkeypatch)
    monkeypatch.setattr(sys, "path", [p for p in sys.path if p != scripts])

    bl.load_drive()

    assert scripts in sys.path  # inserted before the lazy import


def test_load_drive_reuses_the_already_imported_module(monkeypatch):
    sentinel = types.ModuleType("terabox_pcs_upload")
    monkeypatch.setitem(sys.modules, "terabox_pcs_upload", sentinel)

    drive = bl.load_drive()

    assert drive.module is sentinel  # no re-import, no re-execution
    assert isinstance(drive, bl.Drive)


# ---------------------------------------------------------------------------
# Drive: normalisation, error propagation, per-instance auth
# ---------------------------------------------------------------------------

def test_drive_list_parent_normalises_root_and_repeated_slashes(monkeypatch):
    fake = _install(monkeypatch)
    drive = bl.Drive(fake)
    fake.entries = []

    drive.list_parent("")
    drive.list_parent("//a/b")
    drive.list_parent("a//b")

    listed = [c[1] for c in fake.calls if c[0] == "list"]
    assert listed == ["/", "/a/b", "/a//b"]
    # the root listing is the absolute "/" the drive's list API requires
    assert all(isinstance(p, str) and p.startswith("/") for p in listed)


def test_drive_propagates_module_errors(monkeypatch):
    fake = _install(monkeypatch)
    fake.error = RuntimeError("drive down")
    drive = bl.Drive(fake)

    for call in (lambda: drive.verify_remote("r", "l"),
                 lambda: drive.download_bytes("r"),
                 lambda: drive.list_parent("p")):
        with pytest.raises(RuntimeError, match="drive down"):
            call()
    # the adapter does not swallow; verify_row() is what turns this into a
    # per-row "error" and a run exit 1, not a silent zero
    assert fake.calls.count("load_cookie") == 1


def test_two_drive_instances_authenticate_independently(monkeypatch):
    fake = _install(monkeypatch)

    first = bl.Drive(fake)
    second = bl.Drive(fake)
    first.verify_remote("r1", "l1")
    second.verify_remote("r2", "l2")

    # one cookie+token resolution per Drive instance, not per process
    assert fake.calls.count("load_cookie") == 2
    assert fake.calls.count(("extract", "COOKIE")) == 2


# ---------------------------------------------------------------------------
# edges: family_of, weight, draw precondition
# ---------------------------------------------------------------------------

def test_family_of_trailing_and_double_slash_paths():
    # a trailing slash still resolves to the family (the empty last component
    # is not the family); a double slash produces the empty family instead
    assert bl.family_of("l2_data/kalshi/2026-12-04/a.zst") == "kalshi"
    assert bl.family_of("l2_data/kalshi/") == "kalshi"
    assert bl.family_of("l2_data//x.zst") == ""


def test_weight_zero_ts_int_vs_string_are_not_equivalent():
    # The helper does `if ts`, so the same instant encoded two ways does not
    # weight alike: integer 0 is falsy -> the 1-day floor; string "0" is
    # truthy -> parsed as epoch 0 -> the full age. 1 MiB of bytes at 1e6s now
    # is 1.0 for the int and 11.574... for the string.
    as_str = bl.weight({"bytes": "1048576", "ts": "0"}, 1_000_000.0)
    as_int = bl.weight({"bytes": 1048576, "ts": 0}, 1_000_000.0)
    assert as_int == pytest.approx(1.0)
    assert as_str == pytest.approx(1_000_000.0 / 86400.0)
    assert as_str > as_int
    # a missing ts still means one day of exposure, not zero
    assert bl.weight({"bytes": "1048576"}, 1_000_000.0) == pytest.approx(1.0)


def test_draw_requires_remote_key_when_sample_is_small():
    # draw() indexes row["remote"] through family_of when sample < len(rows);
    # a manifest row without it would KeyError. read_manifest guarantees the
    # key for manifests it reads, but draw() does not self-defend.
    rows = [
        {"remote": "l2_data/kalshi/a.zst", "bytes": 10, "ts": 0},
        {"bytes": 10, "ts": 0},  # no "remote"
    ]
    with pytest.raises(KeyError, match="remote"):
        bl.draw(rows, 1, 0)