#!/usr/bin/env python3
"""GAP101-02: extended audit of scripts/bench_region_latency.py, focused on
run_benchmark() - the public driver GAP58-03 / GAP63-03 left unreferenced
(no test calls it; they cover the sampling/transport layer instead).

Covers the driver's orchestration: the --json-only short circuit (prints the
local report, writes no matrix), the full path (matrix write, all directive
pairs recorded as unmeasured when no peers are configured, quick-flag sample
mapping, --region override, meta/git_head carry-through, RedStone env source
resolution), peer success/failure wiring, and benchmarks/ peer-report
ingestion (valid file added with its peer_report marker; malformed, foreign
schema and duplicate-region files skipped).

Pure/mocked fixtures: benchmark_node, detect_region, run_ssh_peer,
measure_inter_node and ingest_peer_reports are replaced with fakes; BENCH_DIR
and MATRIX_PATH point at tmp_path, so nothing touches the real matrix or the
network, keys or services. DRY-only, no production edits.

KNOWN GAPS / NOTES (pinned in this docstring, NOT asserted as correct):
  * The matrix is written with a single MATRIX_PATH.write_text (no temp file
    + rename), so a concurrent reader can observe a partial JSON; the driver
    has no atomic publish path.
  * --json-only still runs the full peer and inter-node measurement before
    printing only the local report; the flag changes the output, not the work.
  * When peers are configured but every peer fails, inter_node_rtt_ms still
    carries the measured-unreachable pairs (the driver records them, never
    guesses), and the decision falls back to the local node.
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import sys
from argparse import Namespace
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import bench_region_latency as bl  # noqa: E402

DEFAULT_P95 = {
    "kalshi_rest": 3.0,
    "polymarket_us_rest": 3.5,
    "binance_us_rest": 4.0,
    "redstone_ws": 5.0,
}

SLOW_P95 = {
    "kalshi_rest": 8.0,
    "polymarket_us_rest": 8.0,
    "binance_us_rest": 8.0,
    "redstone_ws": 8.0,
}


def _drive(coro):
    """Run one coroutine to completion (no pytest-asyncio in this env)."""
    return asyncio.run(coro)


def _raw_node(label: str, p95=None) -> dict:
    """A raw peer-report shape: region_label + endpoints, no CLS/feed fields."""
    p95 = dict(DEFAULT_P95 if p95 is None else p95)
    return {
        "region_label": label,
        "endpoints": {
            key: {"p95_ms": value, "p50_ms": value, "p99_ms": value,
                  "reachable": True, "samples_collected": 200}
            for key, value in p95.items()
        },
    }


def _node(label: str, p95=None, feed=None) -> dict:
    """A node report in the shape benchmark_node() emits, CLS computed."""
    node = _raw_node(label, p95)
    node.update(bl.composite_latency_score(node))
    node["feed_rtt_p95_ms"] = bl.feed_rtt_p95(node) if feed is None else feed
    return node


def _args(**overrides) -> Namespace:
    base = {
        "region": None,
        "quick": False,
        "samples": bl.SAMPLES_DEFAULT,
        "warmup": bl.WARMUP_DEFAULT,
        "no_peers": True,
        "json_only": False,
    }
    base.update(overrides)
    return Namespace(**base)


def _install_benchmark(monkeypatch, p95_by_label=None):
    """Replace benchmark_node with a recorder returning a synthetic node."""
    calls = []
    p95_by_label = p95_by_label or {}

    async def fake_benchmark(region_label, specs, warmup, samples, meta=None):
        node = _node(region_label, p95_by_label.get(region_label))
        node["meta"] = meta
        calls.append({
            "region_label": region_label,
            "warmup": warmup,
            "samples": samples,
            "meta": meta,
            "specs": list(specs),
            "node": node,
        })
        return node

    monkeypatch.setattr(bl, "benchmark_node", fake_benchmark)
    return calls


def _patch_env(monkeypatch, **extra):
    """Clear the benchmark env prefixes, then add the given ones."""
    for key in list(os.environ):
        if key.startswith(("BENCH_SSH_", "REDSTONE_", "ORACLE_FEED")):
            monkeypatch.delenv(key, raising=False)
    for key, value in extra.items():
        monkeypatch.setenv(key, str(value))


def _patch_static(monkeypatch, tmp_path, *, peers=None, inter=None,
                  ingest=None):
    """Patch everything run_benchmark touches except the decision/reporting."""
    bench = tmp_path / "bench"
    monkeypatch.setattr(bl, "BENCH_DIR", bench)
    monkeypatch.setattr(bl, "MATRIX_PATH", bench / "region_latency_matrix.json")
    monkeypatch.setattr(bl, "load_dotenv", lambda path: {})
    monkeypatch.setattr(
        bl, "detect_region",
        lambda env: ("ASHBURN", "us-ashburn-1", "ad-001", "test-metadata"))
    monkeypatch.setattr(bl, "_hostname", lambda: "testhost")
    monkeypatch.setattr(bl, "_git_head", lambda: "a" * 40)
    if peers is not None:
        monkeypatch.setattr(bl, "run_ssh_peer", peers)
    if inter is not None:
        monkeypatch.setattr(bl, "measure_inter_node", inter)
    if ingest is not None:
        monkeypatch.setattr(bl, "ingest_peer_reports", ingest)
    return bench


_UNREACHABLE_DICT = {
    pair: {"reachable": False, "reason": "peer unreachable",
           "count": 0, "p50_ms": None, "p95_ms": None, "p99_ms": None}
    for pair in bl.DIRECTIVE_PAIRS
}

_INTER_OK_DICT = {
    "ASHBURN<->PHX": {"reachable": True, "p50_ms": 30.0, "p95_ms": 33.0,
                      "p99_ms": 40.0, "count": 200},
    **{pair: entry for pair, entry in _UNREACHABLE_DICT.items()
       if pair != "ASHBURN<->PHX"},
}


async def _unreachable_inter(targets, samples, local_label):
    return dict(_UNREACHABLE_DICT)


async def _inter_ok(targets, samples, local_label):
    return dict(_INTER_OK_DICT)


# ---------------------------------------------------------------------------
# --json-only short circuit
# ---------------------------------------------------------------------------

def test_json_only_prints_local_report_and_writes_no_matrix(monkeypatch, tmp_path,
                                                           capsys):
    calls = _install_benchmark(monkeypatch)
    _patch_static(monkeypatch, tmp_path)

    rc = _drive(bl.run_benchmark(_args(json_only=True, no_peers=True)))

    captured = capsys.readouterr()
    assert rc == 0
    assert json.loads(captured.out) == calls[0]["node"]
    assert "PRIMARY_EXEC_REGION" not in captured.out
    assert not (tmp_path / "bench").exists()  # no matrix, no BENCH_DIR


def test_json_only_still_benchmarks_the_local_node_with_requested_args(
        monkeypatch, tmp_path, capsys):
    calls = _install_benchmark(monkeypatch)
    _patch_static(monkeypatch, tmp_path)

    _drive(bl.run_benchmark(_args(json_only=True, no_peers=True,
                                 warmup=7, samples=11)))

    assert len(calls) == 1
    assert calls[0]["warmup"] == 7
    assert calls[0]["samples"] == 11
    assert calls[0]["meta"]["warmup_discarded"] == 7
    assert calls[0]["meta"]["samples_requested"] == 11


# ---------------------------------------------------------------------------
# full path: matrix write, unmeasured pairs, quick mapping, region flag
# ---------------------------------------------------------------------------

def test_full_run_writes_matrix_with_all_pairs_unmeasured(monkeypatch, tmp_path,
                                                         capsys):
    calls = _install_benchmark(monkeypatch)
    _patch_static(monkeypatch, tmp_path)

    rc = _drive(bl.run_benchmark(_args(no_peers=True)))

    captured = capsys.readouterr()
    assert rc == 0
    matrix = json.loads(bl.MATRIX_PATH.read_text())
    assert matrix["schema"] == bl.SCHEMA
    assert matrix["version"] == 1
    assert re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z",
                        matrix["generated_at_utc"])
    assert matrix["git_head"] == "a" * 40
    assert matrix["samples_requested"] == bl.SAMPLES_DEFAULT
    assert matrix["warmup_discarded"] == bl.WARMUP_DEFAULT
    assert matrix["quick_run"] is False
    assert len(matrix["nodes"]) == 1
    assert matrix["nodes"][0]["region_label"] == "ASHBURN"
    assert set(matrix["inter_node_rtt_ms"]) == set(bl.DIRECTIVE_PAIRS)
    for entry in matrix["inter_node_rtt_ms"].values():
        assert entry["reachable"] is False
        assert "peer not configured" in entry["reason"]
    decision = matrix["decision"]
    assert decision["primary_exec_region"] == "ASHBURN"
    assert decision["tie_breaker_applied"] is False
    assert [r["region_label"] for r in decision["ranking"]] == ["ASHBURN"]
    assert matrix["region_profile_recommended"]["profile"] == "ASHBURN"
    assert "PRIMARY_EXEC_REGION=ASHBURN" in captured.out
    assert "SPLIT_FEED_RELAY_ENABLED=False" in captured.out


def test_quick_run_uses_quick_samples(monkeypatch, tmp_path, capsys):
    calls = _install_benchmark(monkeypatch)
    _patch_static(monkeypatch, tmp_path)

    _drive(bl.run_benchmark(_args(quick=True, no_peers=True)))

    assert calls[0]["samples"] == bl.QUICK_SAMPLES == 25
    matrix = json.loads(bl.MATRIX_PATH.read_text())
    assert matrix["quick_run"] is True
    assert matrix["samples_requested"] == bl.QUICK_SAMPLES


def test_region_flag_overrides_label_and_source(monkeypatch, tmp_path, capsys):
    calls = _install_benchmark(monkeypatch)
    _patch_static(monkeypatch, tmp_path)

    _drive(bl.run_benchmark(_args(region="PHX", no_peers=True)))

    assert calls[0]["region_label"] == "PHX"
    assert calls[0]["meta"]["region_source"] == "--region flag"
    matrix = json.loads(bl.MATRIX_PATH.read_text())
    assert matrix["local_node"]["region_label"] == "PHX"
    assert matrix["decision"]["primary_exec_region"] == "PHX"


def test_meta_carries_run_configuration_and_git_head(monkeypatch, tmp_path):
    calls = _install_benchmark(monkeypatch)
    _patch_static(monkeypatch, tmp_path)

    _drive(bl.run_benchmark(_args(warmup=7, samples=11, no_peers=True)))

    meta = calls[0]["meta"]
    assert meta["host"] == "testhost"
    assert meta["canonical_region"] == "us-ashburn-1"
    assert meta["availability_domain"] == "ad-001"
    assert meta["region_source"] == "test-metadata"
    assert meta["samples_requested"] == 11
    assert meta["warmup_discarded"] == 7
    matrix = json.loads(bl.MATRIX_PATH.read_text())
    assert matrix["git_head"] == "a" * 40
    assert matrix["samples_requested"] == 11
    assert matrix["warmup_discarded"] == 7


def test_redstone_env_url_is_used_and_reported(monkeypatch, tmp_path, capsys):
    calls = _install_benchmark(monkeypatch)
    _patch_static(monkeypatch, tmp_path)
    _patch_env(monkeypatch, REDSTONE_WS_URL="wss://example.invalid/ws")

    _drive(bl.run_benchmark(_args(no_peers=True)))

    meta = calls[0]["meta"]
    assert meta["redstone_endpoint_source"] == "env REDSTONE_WS_URL"
    redstone_url = [s.url for s in calls[0]["specs"]
                    if s.key == "redstone_ws"][0]
    assert redstone_url == "wss://example.invalid/ws"
    matrix = json.loads(bl.MATRIX_PATH.read_text())
    assert matrix["methodology_notes"][-1] == \
        "RedStone endpoint: env REDSTONE_WS_URL"


# ---------------------------------------------------------------------------
# peer wiring: success and failure
# ---------------------------------------------------------------------------

def test_peer_success_is_included_with_inter_rtt(monkeypatch, tmp_path, capsys):
    calls = _install_benchmark(monkeypatch, {"ASHBURN": DEFAULT_P95, "PHX": SLOW_P95})
    _patch_static(
        monkeypatch, tmp_path,
        peers=_peer_ok(),
        inter=_inter_ok,
    )
    _patch_env(monkeypatch, BENCH_SSH_PHX="opc@10.0.0.12")

    rc = _drive(bl.run_benchmark(_args(no_peers=False)))

    assert rc == 0
    # peers reach run_ssh_peer, not benchmark_node, so the recorder holds the
    # local node only
    assert len(calls) == 1
    assert calls[0]["region_label"] == "ASHBURN"
    matrix = json.loads(bl.MATRIX_PATH.read_text())
    assert [n["region_label"] for n in matrix["nodes"]] == ["ASHBURN", "PHX"]
    assert matrix["inter_node_rtt_ms"] == _INTER_OK_DICT
    peer = next(n for n in matrix["nodes"] if n["region_label"] == "PHX")
    assert peer["ssh_target"] == "opc@10.0.0.12"
    assert "benchmark_error" not in peer
    assert matrix["decision"]["primary_exec_region"] == "ASHBURN"
    assert [r["region_label"] for r in matrix["decision"]["ranking"]] == [
        "ASHBURN", "PHX"]
    assert "PRIMARY_EXEC_REGION=ASHBURN" in capsys.readouterr().out


def test_peer_failure_is_skipped_and_reported_on_stderr(monkeypatch, tmp_path,
                                                       capsys):
    _install_benchmark(monkeypatch, {"ASHBURN": DEFAULT_P95})
    _patch_static(monkeypatch, tmp_path,
                  peers=_peer_error("ssh timeout"),
                  inter=_unreachable_inter)
    _patch_env(monkeypatch, BENCH_SSH_PHX="opc@10.0.0.12")

    rc = _drive(bl.run_benchmark(_args(no_peers=False)))

    captured = capsys.readouterr()
    assert rc == 0
    assert "peer PHX failed: ssh timeout" in captured.err
    assert "PRIMARY_EXEC_REGION=ASHBURN" in captured.out
    matrix = json.loads(bl.MATRIX_PATH.read_text())
    assert [n["region_label"] for n in matrix["nodes"]] == ["ASHBURN"]
    assert matrix["inter_node_rtt_ms"] == _UNREACHABLE_DICT
    assert matrix["decision"]["primary_exec_region"] == "ASHBURN"


# ---------------------------------------------------------------------------
# benchmarks/ peer-report ingestion
# ---------------------------------------------------------------------------

def test_ingested_peer_report_is_added_with_peer_report_marker(
        monkeypatch, tmp_path, capsys):
    _install_benchmark(monkeypatch, {"ASHBURN": DEFAULT_P95})
    bench = _patch_static(monkeypatch, tmp_path)
    raw_peer = _raw_node("USEAST_COLO", {key: 12.0 for key in DEFAULT_P95})
    (bench).mkdir()
    (bench / "peer_us_east.json").write_text(
        json.dumps({"schema": bl.SCHEMA, "node": raw_peer}))
    _patch_env(monkeypatch)  # no BENCH_SSH_* -> no ssh peers

    _drive(bl.run_benchmark(_args(no_peers=True)))

    expected_cls = bl.composite_latency_score(raw_peer)["cls_ms"]
    expected_feed = bl.feed_rtt_p95(raw_peer)
    matrix = json.loads(bl.MATRIX_PATH.read_text())
    assert [n["region_label"] for n in matrix["nodes"]] == [
        "ASHBURN", "USEAST_COLO"]
    ingested = next(n for n in matrix["nodes"]
                    if n["region_label"] == "USEAST_COLO")
    assert ingested["peer_report"] == "peer_us_east.json"
    # ingestion recomputes CLS/feed from the raw report instead of trusting it
    assert ingested["cls_ms"] == pytest.approx(expected_cls)
    assert ingested["feed_rtt_p95_ms"] == pytest.approx(expected_feed)
    assert ingested["missing"] == []


def test_ingest_skips_malformed_foreign_and_duplicate_region(
        monkeypatch, tmp_path):
    _install_benchmark(monkeypatch, {"ASHBURN": DEFAULT_P95})
    bench = _patch_static(monkeypatch, tmp_path)
    bench.mkdir()
    (bench / "broken.json").write_text("{not json")
    (bench / "foreign.json").write_text(json.dumps(
        {"schema": "something_else", "node": _node("PHX", SLOW_P95)}))
    (bench / "duplicate.json").write_text(json.dumps(
        {"schema": bl.SCHEMA, "node": _node("ASHBURN", SLOW_P95)}))
    (bench / "not_a_node.json").write_text(json.dumps(
        {"schema": bl.SCHEMA, "node": "not-a-dict"}))
    _patch_env(monkeypatch)

    _drive(bl.run_benchmark(_args(no_peers=True)))

    matrix = json.loads(bl.MATRIX_PATH.read_text())
    assert [n["region_label"] for n in matrix["nodes"]] == ["ASHBURN"]
    assert all("peer_report" not in n for n in matrix["nodes"])


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------

def _peer_ok():
    async def fake_peer(label, target, samples, warmup):
        node = _node("PHX", SLOW_P95)
        node["ssh_target"] = target
        return node

    return fake_peer


def _peer_error(message):
    async def fake_peer(label, target, samples, warmup):
        return {"region_label": label, "benchmark_error": message,
                "ssh_target": target, "endpoints": {}}

    return fake_peer