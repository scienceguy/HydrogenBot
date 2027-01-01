#!/usr/bin/env python3
"""Checks the explicit TeraBox source override in zst_stream_loader (DRY)."""
from __future__ import annotations

import sys

sys.path.insert(0, "/opt/HydrogenBot")
import scripts.zst_stream_loader as z


def test_oos_source_terabox_skips_local_tapes(monkeypatch, tmp_path):
    local = tmp_path / "local.jsonl"
    local.write_text('{"yes_bid": 49, "yes_ask": 51}\n', encoding="utf-8")
    monkeypatch.setitem(z.LOCAL_VENUE_FILES, "kalshi", [str(local)])
    monkeypatch.setenv("SIGMA_OOS_SOURCE", "terabox")
    called = {"rclone": 0, "stream": 0}
    monkeypatch.setattr(z, "_rclone_available", lambda: True)
    monkeypatch.setattr(z, "list_rclone_zst", lambda venue, limit=None: ["terabox:l2_data/kalshi_depth/a.zst"])
    def fake_stream(arc, use_rclone=True):
        called["stream"] += 1
        yield {"yes_bid": 49, "yes_ask": 51, "model_prob": 0.80}
    monkeypatch.setattr(z, "stream_remote_zst", fake_stream)
    prices, probs, edges = z.load_oos_stream_for_venue("kalshi", max_records=5, edge_threshold=0.02)
    assert called["stream"] == 1
    assert prices and probs and edges


def test_default_auto_keeps_local_tape_authority(monkeypatch, tmp_path):
    local = tmp_path / "local.jsonl"
    local.write_text('{"yes_bid": 49, "yes_ask": 51, "model_prob": 0.80}\n', encoding="utf-8")
    monkeypatch.setitem(z.LOCAL_VENUE_FILES, "kalshi", [str(local)])
    monkeypatch.delenv("SIGMA_OOS_SOURCE", raising=False)
    monkeypatch.setattr(z, "list_rclone_zst", lambda *a, **kw: (_ for _ in ()).throw(AssertionError("remote called")))
    prices, probs, edges = z.load_oos_stream_for_venue("kalshi", max_records=5, edge_threshold=0.02)
    assert prices and probs and edges


def test_loader_prefers_tape_manifest_over_rclone(monkeypatch):
    paths = ["terabox:l2_data/kalshi_depth/a.zst", "terabox:l2_data/kalshi_depth/b.zst"]
    monkeypatch.setattr(z, "list_manifest_zst", lambda venue, limit=None: paths[:limit] if limit else paths)
    def _boom(*a, **kw):
        raise AssertionError("rclone called")
    monkeypatch.setattr(z.subprocess, "run", _boom)
    got = z.list_rclone_zst("kalshi", limit=1)
    assert got == paths[:1]
