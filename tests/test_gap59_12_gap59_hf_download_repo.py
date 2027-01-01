#!/usr/bin/env python3
"""Tests for scripts/hf_download_repo.py - direct-HTTPS HF dataset downloader.

Pure/mocked: no network, no keys, no live services. The module reads sys.argv
at import time, so each load patches sys.argv first and re-execs the module.

Covers:
- argv handling: repo/dest from argv[1]/[2]; ext filter from args starting with
  "." (non-dot args ignored); default ext tuple otherwise; BASE URL construction
- list_files(): tree API used first (only type=="file", endswith ext), fallback
  to siblings when the tree fails or yields no matches; correct URLs/timeouts
- dl(): skip existing non-empty file (no HTTP), re-download zero-size file,
  create parent dirs, stream chunks into .part then os.replace, retry up to 3
  attempts and report "ERR <exc>" with size 0, success after one retry
- main(): mocked list_files/dl -> ok/err counts, FAIL lines, DONE summary
"""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

TOOL_PATH = Path("/opt/HydrogenBot/scripts/hf_download_repo.py")

DEFAULT_EXTS = (".csv", ".parquet", ".json", ".jsonl")


def _load(monkeypatch, dest, extra=()):
    """Exec the module with controlled sys.argv; return the module object."""
    monkeypatch.setattr(
        sys, "argv", ["hf_download_repo.py", "org/repo", str(dest), *extra]
    )
    spec = importlib.util.spec_from_file_location(
        "hf_download_repo_under_test", TOOL_PATH
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class FakeResponse:
    def __init__(self, payload=None, ok=True, bad_status=False, chunks=None):
        self._payload = payload if payload is not None else []
        self.ok = ok
        self._bad = bad_status
        self._chunks = chunks or []

    def json(self):
        return self._payload

    def raise_for_status(self):
        if self._bad:
            raise RuntimeError("HTTP 500")

    def iter_content(self, chunk_size):
        for c in self._chunks:
            yield c

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def _fake_get(responses, calls):
    """requests.get dispatcher: list of (url_substring, response) in order."""

    def get(url, **kwargs):
        calls.append((url, kwargs))
        for needle, resp in responses:
            if needle in url:
                return resp
        raise AssertionError(f"unexpected URL: {url}")

    return get


# ---------------------------------------------------------------------------
# argv / module constants
# ---------------------------------------------------------------------------

def test_module_reads_repo_dest_and_default_exts(monkeypatch, tmp_path):
    mod = _load(monkeypatch, tmp_path)
    assert mod.repo == "org/repo"
    assert mod.dest == str(tmp_path)
    assert mod.exts == DEFAULT_EXTS
    assert mod.BASE == "https://huggingface.co/datasets/org/repo/resolve/main"


def test_module_custom_ext_filters_from_dot_args(monkeypatch, tmp_path):
    mod = _load(monkeypatch, tmp_path, [".json", "ignored", ".csv"])
    assert mod.exts == (".json", ".csv")


def test_module_non_dot_args_ignored_for_exts(monkeypatch, tmp_path):
    mod = _load(monkeypatch, tmp_path, ["--ext", "parquet"])
    assert mod.exts == DEFAULT_EXTS


# ---------------------------------------------------------------------------
# list_files()
# ---------------------------------------------------------------------------

def test_list_files_tree_api_filters_files_and_exts(monkeypatch, tmp_path):
    mod = _load(monkeypatch, tmp_path, [".csv"])
    tree = [
        {"type": "file", "path": "a.csv"},
        {"type": "file", "path": "b.json"},
        {"type": "directory", "path": "sub.csv"},
        {"type": "file", "path": "sub/c.csv"},
    ]
    calls = []
    monkeypatch.setattr(
        mod.requests,
        "get",
        _fake_get(
            [("/api/datasets/org/repo?full=true", FakeResponse({"siblings": []})),
             ("/tree/main", FakeResponse(tree))],
            calls,
        ),
    )
    assert mod.list_files() == ["a.csv", "sub/c.csv"]
    assert calls[0][0] == "https://huggingface.co/api/datasets/org/repo?full=true"
    assert calls[0][1]["timeout"] == 60
    assert calls[1][0] == "https://huggingface.co/api/datasets/org/repo/tree/main"


def test_list_files_tree_fails_falls_back_to_siblings(monkeypatch, tmp_path):
    mod = _load(monkeypatch, tmp_path, [".csv"])
    siblings = [{"rfilename": "x.csv"}, {"rfilename": "y.json"}]
    monkeypatch.setattr(
        mod.requests,
        "get",
        _fake_get(
            [
                ("/api/datasets/org/repo?full=true", FakeResponse({"siblings": siblings})),
                ("/tree/main", FakeResponse([], ok=False, bad_status=True)),
            ],
            [],
        ),
    )
    assert mod.list_files() == ["x.csv"]


def test_list_files_tree_empty_results_falls_back_to_siblings(monkeypatch, tmp_path):
    mod = _load(monkeypatch, tmp_path, [".csv"])
    monkeypatch.setattr(
        mod.requests,
        "get",
        _fake_get(
            [
                ("/api/datasets/org/repo?full=true", FakeResponse({"siblings": [{"rfilename": "z.csv"}]})),
                ("/tree/main", FakeResponse([{"type": "file", "path": "other.json"}])),
            ],
            [],
        ),
    )
    assert mod.list_files() == ["z.csv"]


# ---------------------------------------------------------------------------
# dl()
# ---------------------------------------------------------------------------

def test_dl_skips_existing_non_empty_file(tmp_path, monkeypatch):
    mod = _load(monkeypatch, tmp_path)
    target = tmp_path / "a.csv"
    target.write_bytes(b"already")
    calls = []
    monkeypatch.setattr(mod.requests, "get", _fake_get([], calls))

    assert mod.dl("a.csv") == ("a.csv", "skip", len(b"already"))
    assert calls == [], "skip must not hit the network"


def test_dl_redownloads_zero_size_existing_file(tmp_path, monkeypatch):
    mod = _load(monkeypatch, tmp_path)
    (tmp_path / "a.csv").write_bytes(b"")
    calls = []
    monkeypatch.setattr(
        mod.requests,
        "get",
        _fake_get([("/resolve/main/a.csv", FakeResponse(chunks=[b"new"]))], calls),
    )
    assert mod.dl("a.csv") == ("a.csv", "ok", 3)
    assert (tmp_path / "a.csv").read_bytes() == b"new"
    assert len(calls) == 1


def test_dl_creates_parent_dirs_and_replaces_part_file(tmp_path, monkeypatch):
    mod = _load(monkeypatch, tmp_path)
    calls = []
    monkeypatch.setattr(
        mod.requests,
        "get",
        _fake_get([("/resolve/main/sub/a.csv", FakeResponse(chunks=[b"abc", b"def"]))], calls),
    )
    rel, status, size = mod.dl("sub/a.csv")
    assert (rel, status, size) == ("sub/a.csv", "ok", 6)
    assert (tmp_path / "sub" / "a.csv").read_bytes() == b"abcdef"
    assert not (tmp_path / "sub" / "a.csv.part").exists()
    assert calls[0][0] == f"{mod.BASE}/sub/a.csv"
    assert calls[0][1]["stream"] is True
    assert calls[0][1]["timeout"] == 180
    assert calls[0][1]["allow_redirects"] is True


def test_dl_retries_then_succeeds(tmp_path, monkeypatch):
    mod = _load(monkeypatch, tmp_path)
    calls = []
    seq = [
        FakeResponse(bad_status=True),
        FakeResponse(chunks=[b"ok"]),
    ]

    def get(url, **kwargs):
        calls.append(url)
        return seq.pop(0)

    monkeypatch.setattr(mod.requests, "get", get)
    assert mod.dl("a.csv") == ("a.csv", "ok", 2)
    assert len(calls) == 2


def test_dl_exhausts_three_attempts_and_reports_error(tmp_path, monkeypatch):
    mod = _load(monkeypatch, tmp_path)
    calls = []

    def get(url, **kwargs):
        calls.append(url)
        return FakeResponse(bad_status=True)

    monkeypatch.setattr(mod.requests, "get", get)
    rel, status, size = mod.dl("a.csv")
    assert rel == "a.csv"
    assert size == 0
    assert status.startswith("ERR")
    assert "HTTP 500" in status
    assert len(calls) == 3
    assert not (tmp_path / "a.csv").exists()


# ---------------------------------------------------------------------------
# main()
# ---------------------------------------------------------------------------

def test_main_counts_ok_and_err_and_prints_fail(monkeypatch, tmp_path, capsys):
    mod = _load(monkeypatch, tmp_path)
    monkeypatch.setattr(mod, "list_files", lambda: ["a.csv", "b.csv", "c.csv"])

    def fake_dl(rel):
        if rel == "b.csv":
            return (rel, "ERR boom", 0)
        return (rel, "ok", 10)

    monkeypatch.setattr(mod, "dl", fake_dl)
    mod.main()
    out = capsys.readouterr().out
    assert "repo=org/repo files=3" in out
    assert "FAIL b.csv ERR boom" in out
    assert "DONE ok=2 errs=1" in out


def test_main_with_no_files_reports_zero_counts(monkeypatch, tmp_path, capsys):
    mod = _load(monkeypatch, tmp_path)
    monkeypatch.setattr(mod, "list_files", lambda: [])
    mod.main()
    out = capsys.readouterr().out
    assert "repo=org/repo files=0" in out
    assert "DONE ok=0 errs=0" in out