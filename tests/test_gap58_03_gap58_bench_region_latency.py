"""Tests for scripts/bench_region_latency.py (GAP58-03).

Verifies region latency benchmark parsing/aggregation, malformed input,
pure/mocked fixtures.
Target scope: scripts/bench_region_latency.py.

Pure fixtures, no live network/keys/services.
"""
import json
import asyncio
import json
import os
import sys
from pathlib import Path
from unittest.mock import patch, MagicMock, AsyncMock, mock_open

import pytest

sys.path.insert(0, "/opt/HydrogenBot/scripts")

import bench_region_latency as bl


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

def _node(endpoints=None, cls_ms=None, feed_rtt_p95_ms=None, region_label="TEST"):
    n = {"region_label": region_label, "endpoints": endpoints or {}}
    if cls_ms is not None:
        n["cls_ms"] = cls_ms
    if feed_rtt_p95_ms is not None:
        n["feed_rtt_p95_ms"] = feed_rtt_p95_ms
    return n


def _endpoint(p50=None, p95=None, p99=None, reachable=True, reason=None,
              samples_collected=0, kind="rest"):
    return {
        "p50_ms": p50, "p95_ms": p95, "p99_ms": p99,
        "reachable": reachable, "reason": reason,
        "samples_collected": samples_collected, "kind": kind,
    }


# ---------------------------------------------------------------------------
# percentile tests
# ---------------------------------------------------------------------------

class TestPercentile:
    def test_empty_returns_none(self):
        assert bl.percentile([], 0.5) is None

    def test_single_sample(self):
        assert bl.percentile([42.0], 0.5) == 42.0

    def test_median_odd(self):
        assert bl.percentile([1.0, 2.0, 3.0], 0.5) == 2.0

    def test_p95_clamps_index(self):
        # q=0.95, len=10 => idx = int(0.95*9) = 8
        samples = list(range(1, 11))
        assert bl.percentile(samples, 0.95) == 9

    def test_p99_clamps_index(self):
        samples = list(range(1, 11))
        # q=0.99, len=10 => idx = int(0.99*9) = 8 => samples[8] = 9
        assert bl.percentile(samples, 0.99) == 9

    def test_sorts_unsorted_input(self):
        assert bl.percentile([3.0, 1.0, 2.0], 0.5) == 2.0


# ---------------------------------------------------------------------------
# summarize tests
# ---------------------------------------------------------------------------

class TestSummarize:
    def test_empty_returns_none_fields(self):
        s = bl.summarize([], errors=3)
        assert s == {"count": 0, "errors": 3, "min_ms": None, "p50_ms": None,
                     "p95_ms": None, "p99_ms": None, "max_ms": None,
                     "jitter_ms": None}

    def test_nonempty(self):
        s = bl.summarize([10.0, 20.0, 30.0, 40.0, 50.0], errors=1)
        assert s["count"] == 5
        assert s["errors"] == 1
        assert s["min_ms"] == 10.0
        assert s["max_ms"] == 50.0
        # p50 = ordered[int(0.5*4)] = ordered[2] = 30; p99 = ordered[int(0.99*4)] = ordered[3] = 40
        assert s["jitter_ms"] == 40.0 - 30.0


# ---------------------------------------------------------------------------
# endpoint_p95 tests
# ---------------------------------------------------------------------------

class TestEndpointP95:
    def test_returns_p95(self):
        node = _node(endpoints={"kalshi_rest": _endpoint(p95=45.0)})
        assert bl.endpoint_p95(node, "kalshi_rest") == 45.0

    def test_missing_endpoint_returns_none(self):
        node = _node(endpoints={})
        assert bl.endpoint_p95(node, "kalshi_rest") is None

    def test_none_endpoints_returns_none(self):
        node = {"region_label": "X", "endpoints": None}
        assert bl.endpoint_p95(node, "kalshi_rest") is None


# ---------------------------------------------------------------------------
# cls_inputs tests
# ---------------------------------------------------------------------------

class TestClsInputs:
    def test_returns_all_four_keys(self):
        node = _node(endpoints={
            "kalshi_rest": _endpoint(p95=10.0),
            "polymarket_us_rest": _endpoint(p95=20.0),
            "binance_us_rest": _endpoint(p95=30.0),
            "redstone_ws": _endpoint(p95=40.0),
        })
        inputs = bl.cls_inputs(node)
        assert set(inputs.keys()) == {"kalshi", "polymarket_us", "binance_us", "redstone"}
        assert inputs["kalshi"] == 10.0
        assert inputs["polymarket_us"] == 20.0
        assert inputs["binance_us"] == 30.0
        assert inputs["redstone"] == 40.0

    def test_missing_inputs_are_none(self):
        node = _node(endpoints={"kalshi_rest": _endpoint(p95=10.0)})
        inputs = bl.cls_inputs(node)
        assert inputs["kalshi"] == 10.0
        assert inputs["polymarket_us"] is None
        assert inputs["binance_us"] is None
        assert inputs["redstone"] is None


# ---------------------------------------------------------------------------
# jitter_penalty_ms tests
# ---------------------------------------------------------------------------

class TestJitterPenalty:
    def test_no_penalty_when_jitter_below_threshold(self):
        node = _node(endpoints={
            "kalshi_rest": _endpoint(p50=10.0, p99=15.0),  # jitter 5 < 12
            "polymarket_us_rest": _endpoint(p50=10.0, p99=15.0),
        })
        penalty, venues = bl.jitter_penalty_ms(node)
        assert penalty == 0.0
        assert venues == []

    def test_penalty_applied_when_jitter_above_threshold(self):
        node = _node(endpoints={
            "kalshi_rest": _endpoint(p50=10.0, p99=30.0),  # jitter 20 > 12
            "polymarket_us_rest": _endpoint(p50=10.0, p99=15.0),  # jitter 5 < 12
        })
        penalty, venues = bl.jitter_penalty_ms(node)
        assert abs(penalty - 0.5 * 20.0) < 1e-12  # 0.5 * jitter
        assert "kalshi_rest" in venues

    def test_none_p50_or_p99_skipped(self):
        node = _node(endpoints={
            "kalshi_rest": _endpoint(p50=None, p99=None),
            "polymarket_us_rest": _endpoint(p50=10.0, p99=30.0),
        })
        penalty, venues = bl.jitter_penalty_ms(node)
        assert abs(penalty - 0.5 * 20.0) < 1e-12


# ---------------------------------------------------------------------------
# composite_latency_score tests
# ---------------------------------------------------------------------------

class TestCompositeLatencyScore:
    def test_complete_inputs(self):
        node = _node(endpoints={
            "kalshi_rest": _endpoint(p95=10.0),
            "polymarket_us_rest": _endpoint(p95=20.0),
            "binance_us_rest": _endpoint(p95=30.0),
            "redstone_ws": _endpoint(p95=40.0),
        })
        result = bl.composite_latency_score(node)
        base = 0.35 * 10.0 + 0.35 * 20.0 + 0.20 * 30.0 + 0.10 * 40.0
        assert result["cls_ms"] == round(base, 3)
        assert result["missing"] == []
        assert result["inputs"]["kalshi"] == 10.0

    def test_missing_excludes_missing(self):
        node = _node(endpoints={
            "kalshi_rest": _endpoint(p95=10.0),
            "polymarket_us_rest": _endpoint(p95=None),
            "binance_us_rest": _endpoint(p95=30.0),
            "redstone_ws": _endpoint(p95=40.0),
        })
        result = bl.composite_latency_score(node)
        assert result["cls_ms"] is None
        assert "polymarket_us" in result["missing"]
        assert result["cls_partial_missing_excluded"] is not None

    def test_all_missing_partial_is_none(self):
        node = _node(endpoints={})
        result = bl.composite_latency_score(node)
        assert result["cls_ms"] is None
        # no known inputs => partial sum is 0.0
        assert result["cls_partial_missing_excluded"] == 0.0

    def test_jitter_penalty_included(self):
        node = _node(endpoints={
            "kalshi_rest": _endpoint(p95=10.0, p50=10.0, p99=30.0),
            "polymarket_us_rest": _endpoint(p95=20.0),
            "binance_us_rest": _endpoint(p95=30.0),
            "redstone_ws": _endpoint(p95=40.0),
        })
        result = bl.composite_latency_score(node)
        assert result["jitter_penalty_ms"] == round(0.5 * 20.0, 3)


# ---------------------------------------------------------------------------
# feed_rtt_p95 tests
# ---------------------------------------------------------------------------

class TestFeedRttP95:
    def test_weighted_average(self):
        node = _node(endpoints={
            "binance_us_rest": _endpoint(p95=10.0),
            "redstone_ws": _endpoint(p95=20.0),
        })
        result = bl.feed_rtt_p95(node)
        expected = 0.67 * 10.0 + 0.33 * 20.0
        assert abs(result - round(expected, 3)) < 1e-12

    def test_missing_returns_none(self):
        node = _node(endpoints={"binance_us_rest": _endpoint(p95=10.0)})
        assert bl.feed_rtt_p95(node) is None


# ---------------------------------------------------------------------------
# inter_node_rtt tests
# ---------------------------------------------------------------------------

class TestInterNodeRtt:
    def test_returns_p95_when_reachable(self):
        matrix = {"ASHBURN<->PHX": {"reachable": True, "p95_ms": 25.0}}
        assert bl.inter_node_rtt("ASHBURN", "PHX", matrix) == 25.0

    def test_reverse_lookup(self):
        matrix = {"ASHBURN<->PHX": {"reachable": True, "p95_ms": 25.0}}
        assert bl.inter_node_rtt("PHX", "ASHBURN", matrix) == 25.0

    def test_none_when_not_reachable(self):
        matrix = {"ASHBURN<->PHX": {"reachable": False, "p95_ms": None}}
        assert bl.inter_node_rtt("ASHBURN", "PHX", matrix) is None

    def test_none_when_pair_missing(self):
        matrix = {}
        assert bl.inter_node_rtt("ASHBURN", "PHX", matrix) is None

    def test_none_when_entry_not_dict(self):
        matrix = {"ASHBURN<->PHX": "not a dict"}
        assert bl.inter_node_rtt("ASHBURN", "PHX", matrix) is None

    def test_none_when_p95_none(self):
        matrix = {"ASHBURN<->PHX": {"reachable": True, "p95_ms": None}}
        assert bl.inter_node_rtt("ASHBURN", "PHX", matrix) is None


# ---------------------------------------------------------------------------
# decide_regions tests
# ---------------------------------------------------------------------------

class TestDecideRegions:
    def test_no_complete_cls(self):
        nodes = [_node(cls_ms=None), _node(cls_ms=None)]
        result = bl.decide_regions(nodes, {})
        assert result["primary_exec_region"] is None
        assert result["tie_breaker_applied"] is False
        assert result["split_feed_relay_enabled"] is False
        assert "no node has a complete CLS" in result["reason"]

    def test_lowest_cls_wins(self):
        nodes = [_node(cls_ms=50.0, region_label="PHX"),
                 _node(cls_ms=10.0, region_label="ASHBURN")]
        result = bl.decide_regions(nodes, {})
        assert result["primary_exec_region"] == "ASHBURN"
        assert result["tie_breaker_applied"] is False

    def test_tie_prefers_ashburn(self):
        # spread <= 3ms, PHX slightly lower but ASHBURN preferred
        nodes = [_node(cls_ms=10.0, region_label="PHX"),
                 _node(cls_ms=11.0, region_label="ASHBURN")]
        result = bl.decide_regions(nodes, {})
        assert result["primary_exec_region"] == "ASHBURN"
        assert result["tie_breaker_applied"] is True

    def test_ranking_sorted(self):
        nodes = [_node(cls_ms=50.0, region_label="PHX"),
                 _node(cls_ms=10.0, region_label="ASHBURN"),
                 _node(cls_ms=30.0, region_label="USEAST_COLO")]
        result = bl.decide_regions(nodes, {})
        labels = [r["region_label"] for r in result["ranking"]]
        assert labels == ["ASHBURN", "USEAST_COLO", "PHX"]

    def test_tie_spread_exceeds_threshold_no_tie(self):
        nodes = [_node(cls_ms=10.0, region_label="ASHBURN"),
                 _node(cls_ms=20.0, region_label="PHX")]  # spread 10 > 3
        result = bl.decide_regions(nodes, {})
        assert result["primary_exec_region"] == "ASHBURN"
        assert result["tie_breaker_applied"] is False


# ---------------------------------------------------------------------------
# _split_feed_relay tests
# ---------------------------------------------------------------------------

class TestSplitFeedRelay:
    def test_primary_feed_unavailable(self):
        primary = {"region_label": "ASHBURN", "feed_rtt_p95_ms": None}
        nodes = [_node(region_label="ASHBURN", feed_rtt_p95_ms=None)]
        split, reason = bl._split_feed_relay(primary, nodes, {})
        assert split is False
        assert "unavailable" in reason

    def test_delta_within_threshold_no_split(self):
        primary = {"region_label": "ASHBURN", "feed_rtt_p95_ms": 30.0}
        nodes = [_node(region_label="ASHBURN", feed_rtt_p95_ms=30.0),
                 _node(region_label="PHX", feed_rtt_p95_ms=28.0)]
        split, reason = bl._split_feed_relay(primary, nodes, {})
        assert split is False
        assert "2.000ms <= 20.0ms" in reason

    def test_delta_exceeds_but_wg_unavailable_no_split(self):
        primary = {"region_label": "ASHBURN", "feed_rtt_p95_ms": 60.0}
        nodes = [_node(region_label="ASHBURN", feed_rtt_p95_ms=60.0),
                 _node(region_label="PHX", feed_rtt_p95_ms=30.0)]
        split, reason = bl._split_feed_relay(primary, nodes, {})
        assert split is False
        assert "unavailable" in reason

    def test_split_when_relay_inequality_met(self):
        primary = {"region_label": "ASHBURN", "feed_rtt_p95_ms": 60.0}
        nodes = [_node(region_label="ASHBURN", feed_rtt_p95_ms=60.0),
                 _node(region_label="PHX", feed_rtt_p95_ms=30.0)]
        matrix = {"ASHBURN<->PHX": {"reachable": True, "p95_ms": 10.0}}
        split, reason = bl._split_feed_relay(primary, nodes, matrix)
        # 30 + 0.5*10 = 35 < 60 - 8 = 52 => split
        assert split is True
        assert "Delta_feed=30.000ms > 20.0ms" in reason


# ---------------------------------------------------------------------------
# region_profile tests
# ---------------------------------------------------------------------------

class TestRegionProfile:
    def test_none_label_returns_unresolved(self):
        p = bl.region_profile(None, 10.0)
        assert p["profile"] == "unresolved"
        assert p["knobs"] == {}

    def test_none_cls_returns_unresolved(self):
        p = bl.region_profile("ASHBURN", None)
        assert p["profile"] == "unresolved"

    def test_phx_profile(self):
        p = bl.region_profile("PHX", 20.0)
        assert p["profile"] == "PHX"
        assert p["cls_ms"] == 20.0

    def test_ashburn_cls_below_15(self):
        p = bl.region_profile("ASHBURN", 10.0)
        assert p["profile"] == "ASHBURN"
        assert p["cls_ms"] == 10.0

    def test_ashburn_cls_ge_15_unresolved(self):
        p = bl.region_profile("ASHBURN", 20.0)
        assert p["profile"] == "unresolved"

    def test_phx_cls_ge_15_returns_phx_profile(self):
        p = bl.region_profile("PHX", 20.0)
        assert p["profile"] == "PHX"
        assert p["cls_ms"] == 20.0


# ---------------------------------------------------------------------------
# load_dotenv tests
# ---------------------------------------------------------------------------

class TestLoadDotenv:
    def test_nonexistent_file_returns_empty(self):
        env = bl.load_dotenv(Path("/nonexistent/.env"))
        assert env == {}

    def test_parses_key_value(self, tmp_path):
        env_file = tmp_path / ".env"
        env_file.write_text("REDSTONE_WS_URL=wss://example.com/ws\n# comment\n")
        env = bl.load_dotenv(env_file)
        assert env["REDSTONE_WS_URL"] == "wss://example.com/ws"

    def test_skips_comments_and_blanks(self, tmp_path):
        env_file = tmp_path / ".env"
        env_file.write_text("# comment\n\nFOO=bar\n")
        env = bl.load_dotenv(env_file)
        assert env == {"FOO": "bar"}

    def test_strips_quotes(self, tmp_path):
        env_file = tmp_path / ".env"
        env_file.write_text('FOO="bar"\nBAZ=\'qux\'\n')
        env = bl.load_dotenv(env_file)
        assert env["FOO"] == "bar"
        assert env["BAZ"] == "qux"


# ---------------------------------------------------------------------------
# redstone_ws_url tests
# ---------------------------------------------------------------------------

class TestRedstoneWsUrl:
    def test_env_url_returned(self):
        url, source = bl.redstone_ws_url({"REDSTONE_WS_URL": "wss://custom/ws"})
        assert url == "wss://custom/ws"
        assert "env REDSTONE_WS_URL" in source

    def test_default_when_provider_is_redstone(self):
        url, source = bl.redstone_ws_url({"ORACLE_FEED_PROVIDER": "redstone"})
        assert url == bl.REDSTONE_WS_DEFAULT

    def test_empty_when_provider_is_other(self):
        url, source = bl.redstone_ws_url({"ORACLE_FEED_PROVIDER": "other"})
        assert url == ""
        assert "no benchmark endpoint" in source

    def test_default_when_no_env(self):
        url, source = bl.redstone_ws_url({})
        assert url == bl.REDSTONE_WS_DEFAULT


# ---------------------------------------------------------------------------
# _host_of tests
# ---------------------------------------------------------------------------

class TestHostOf:
    def test_extracts_host(self):
        assert bl._host_of("user@host.example.com") == "host.example.com"
        assert bl._host_of("host.example.com") == "host.example.com"


# ---------------------------------------------------------------------------
# _fmt tests
# ----------=-----------------------------------------------

class TestFmt:
    def test_formats_value(self):
        assert bl._fmt(1.5) == "    1.50"

    def test_formats_none(self):
        assert bl._fmt(None) == "       -"


# ---------------------------------------------------------------------------
# ingest_peer_reports tests
# ---------------------------------------------------------------------------

class TestIngestPeerReports:
    def test_nonexistent_directory_returns_empty(self):
        nodes = bl.ingest_peer_reports(Path("/nonexistent/dir"))
        assert nodes == []

    def test_skips_matrix_file(self, tmp_path):
        matrix_file = tmp_path / "region_latency_matrix.json"
        matrix_file.write_text("{}")
        nodes = bl.ingest_peer_reports(tmp_path)
        assert nodes == []

    def test_skips_non_json(self, tmp_path):
        (tmp_path / "readme.txt").write_text("hello")
        nodes = bl.ingest_peer_reports(tmp_path)
        assert nodes == []

    def test_skips_wrong_schema(self, tmp_path):
        (tmp_path / "peer.json").write_text(json.dumps({"schema": "other"}))
        nodes = bl.ingest_peer_reports(tmp_path)
        assert nodes == []

    def test_ingests_valid_peer_report(self, tmp_path):
        node = {"region_label": "ASHBURN", "endpoints": {}}
        (tmp_path / "peer.json").write_text(json.dumps({"schema": bl.SCHEMA, "node": node}))
        nodes = bl.ingest_peer_reports(tmp_path)
        assert len(nodes) == 1
        assert nodes[0]["region_label"] == "ASHBURN"
        assert "peer_report" in nodes[0]



# ---------------------------------------------------------------------------
# benchmark_node / sampling plumbing (injected sampler, loopback only)
# ---------------------------------------------------------------------------

class TestBenchmarkNode:
    def test_fake_sampler_reachable_and_unreachable(self):
        async def sampler(spec, warmup, samples):
            if spec.key == "down":
                return {"reachable": False, "reason": "fake down",
                        "samples": [], "errors": 2}
            return {"reachable": True, "reason": None,
                    "samples": [10.0, 20.0, 30.0], "errors": 0,
                    "negotiated": "http/2"}

        specs = [
            bl.EndpointSpec("kalshi_rest", "Kalshi REST", "rest", "u", "kalshi"),
            bl.EndpointSpec("down", "Down", "rest", "d", None),
        ]
        node = asyncio.run(bl.benchmark_node(
            "TEST", specs, warmup=7, samples=10, sampler=sampler,
            meta={"host": "h1"}))
        assert node["region_label"] == "TEST"
        assert node["meta"] == {"host": "h1"}
        assert node["endpoints"]["kalshi_rest"]["reachable"] is True
        assert node["endpoints"]["kalshi_rest"]["samples_collected"] == 3
        # nearest-rank q=.95 on 3 samples -> index int(.95*2)=1 -> 20.0
        assert node["endpoints"]["kalshi_rest"]["p95_ms"] == 20.0
        assert node["endpoints"]["kalshi_rest"]["warmup_discarded"] == 7
        assert node["endpoints"]["down"]["reachable"] is False
        assert node["endpoints"]["down"]["reason"] == "fake down"
        assert node["endpoints"]["down"]["p95_ms"] is None  # never 0.0
        assert node["endpoints"]["down"]["samples_collected"] == 0
        assert node["endpoints"]["down"]["errors"] == 2
        assert node["cls_ms"] is None
        assert set(node["missing"]) == {"polymarket_us", "binance_us",
                                       "redstone"}
        assert node["feed_rtt_p95_ms"] is None

    def test_unreachable_never_zero(self):
        async def sampler(spec, warmup, samples):
            return {"reachable": False, "reason": "connect refused",
                    "samples": [], "errors": 1}

        node = asyncio.run(bl.benchmark_node(
            "TEST", [bl.EndpointSpec("a", "A", "rest", "u", "kalshi")],
            warmup=0, samples=5, sampler=sampler))
        ep = node["endpoints"]["a"]
        assert ep["reachable"] is False
        assert ep["p95_ms"] is None and ep["max_ms"] is None
        assert ep["reason"] == "connect refused"

    def test_ws_note_for_bounded_frames(self):
        async def sampler(spec, warmup, samples):
            if spec.kind == "ws":
                return {"reachable": True, "reason": None,
                        "samples": [1.0, 2.0, 3.0], "errors": 0,
                        "negotiated": "ws", "unsolicited_frames": 4}
            return {"reachable": True, "reason": None,
                    "samples": [10.0, 20.0, 30.0], "errors": 0,
                    "negotiated": "http/2"}

        specs = [bl.EndpointSpec("r", "R", "rest", "u", "kalshi"),
                 bl.EndpointSpec("w", "W", "ws", "w", None)]
        node = asyncio.run(bl.benchmark_node(
            "TEST", specs, warmup=0, samples=10, sampler=sampler))
        assert "ws_note" in node


def test_sample_rest_unreachable_on_closed_port():
    spec = bl.EndpointSpec("dead", "Dead", "rest", "http://127.0.0.1:1/", None)
    out = bl.sample_rest(spec, warmup=0, samples=2, timeout=2.0)
    assert out["reachable"] is False
    assert "no successful REST sample" in out["reason"]
    assert out["errors"] >= 1


# ---------------------------------------------------------------------------
# print_ranking
# ---------------------------------------------------------------------------

def test_print_ranking_output(capsys):
    nodes = [
        _node(cls_ms=100.0, feed_rtt_p95_ms=100.0, region_label="ASHBURN",
              endpoints={
                  "kalshi_rest": _endpoint(p95=100.0),
                  "polymarket_us_rest": _endpoint(p95=200.0),
                  "binance_us_rest": _endpoint(p95=300.0),
                  "redstone_ws": _endpoint(p95=400.0),
              }),
        _node(cls_ms=120.0, region_label="PHX",
              endpoints={"kalshi_rest": _endpoint(reachable=False,
                                                  reason="offline",
                                                  p95=None)}),
    ]
    decision = {
        "primary_exec_region": "ASHBURN",
        "tie_breaker_applied": False,
        "split_feed_relay_enabled": False,
        "split_feed_relay_reason": "Delta_feed small",
        "ranking": [{"region_label": "ASHBURN", "cls_ms": 100.0},
                    {"region_label": "PHX", "cls_ms": 120.0}],
    }
    bl.print_ranking(nodes, decision, Path("/tmp/matrix.json"))
    out = capsys.readouterr().out
    assert "Composite Latency Score ranking" in out
    assert "PRIMARY_EXEC_REGION=ASHBURN" in out
    assert "SPLIT_FEED_RELAY_ENABLED=False" in out
    assert "rank ASHBURN: CLS=100.0ms" in out
    assert "rank PHX: CLS=120.0ms" in out
    assert "unreachable: PHX/kalshi_rest" in out


# ---------------------------------------------------------------------------
# main CLI contract
# ---------------------------------------------------------------------------

def test_main_help_and_unknown_option():
    with pytest.raises(SystemExit) as exc:
        bl.main(["--help"])
    assert exc.value.code == 0
    with pytest.raises(SystemExit) as exc2:
        bl.main(["--definitely-not-an-option"])
    assert exc2.value.code == 2


# ---------------------------------------------------------------------------
# loopback UDP echo/probe (no external network)
# ---------------------------------------------------------------------------

def test_udp_loopback_echo_and_probe():
    async def _run():
        port = 41234 + (os.getpid() % 500)
        echo = asyncio.create_task(bl.udp_echo_server(port, 4.0))
        await asyncio.sleep(0.5)
        try:
            return await bl.udp_probe("127.0.0.1", port, 5, wait_s=1.0)
        finally:
            echo.cancel()
    stats = asyncio.run(_run())
    assert stats["count"] == 5
    assert stats["min_ms"] is not None and stats["min_ms"] >= 0
    assert stats["max_ms"] >= stats["min_ms"]


# ---------------------------------------------------------------------------
# endpoints_from_env / ssh_peer_targets
# ---------------------------------------------------------------------------

class TestEndpointsFromEnv:
    def test_replaces_redstone_url(self):
        specs, source = bl.endpoints_from_env({"REDSTONE_WS_URL": "wss://custom"})
        redstone = [s for s in specs if s.key == "redstone_ws"][0]
        assert redstone.url == "wss://custom"
        assert source == "env REDSTONE_WS_URL"
        kalshi = [s for s in specs if s.key == "kalshi_rest"][0]
        assert kalshi.url.startswith("https://api.elections.kalshi.com")

    def test_ssh_peer_targets_and_aliases(self):
        targets = bl.ssh_peer_targets({
            "BENCH_SSH_ASHBURN": "u@ash.example",
            "BENCH_SSH_USEAST_COLO": "useast.example",
            "BENCH_SSH_PHOENIX": "phoenix.example",
        })
        assert targets == {"ASHBURN": "u@ash.example",
                           "USEAST": "useast.example",
                           "PHX": "phoenix.example"}
        assert bl.ssh_peer_targets({}) == {}


class TestDecideRegionsSplit:
    def test_split_feed_relay_enabled_via_decide(self):
        nodes = [
            _node(cls_ms=100.0, feed_rtt_p95_ms=100.0, region_label="ASHBURN",
                  endpoints={"kalshi_rest": _endpoint(p95=100.0),
                             "polymarket_us_rest": _endpoint(p95=100.0),
                             "binance_us_rest": _endpoint(p95=100.0),
                             "redstone_ws": _endpoint(p95=100.0)}),
            _node(cls_ms=110.0, feed_rtt_p95_ms=10.0, region_label="PHX",
                  endpoints={"kalshi_rest": _endpoint(p95=110.0),
                             "polymarket_us_rest": _endpoint(p95=110.0),
                             "binance_us_rest": _endpoint(p95=110.0),
                             "redstone_ws": _endpoint(p95=110.0)}),
        ]
        inter = {"ASHBURN<->PHX": {"reachable": True, "p95_ms": 100.0}}
        result = bl.decide_regions(nodes, inter)
        assert result["primary_exec_region"] == "ASHBURN"
        assert result["split_feed_relay_enabled"] is True
        assert "Delta_feed=90.000ms > 20.0ms" in result[
            "split_feed_relay_reason"]


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
