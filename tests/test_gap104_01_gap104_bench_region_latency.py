#!/usr/bin/env python3
"""GAP104-01: Unit tests for scripts/bench_region_latency.py.

DRY-only, pure/mocked fixtures - no live network, keys, services, or
production source edits. Tests cover the named public symbols
(EndpointSpec, default_endpoints, percentile, summarize, endpoint_p95,
cls_inputs) plus supporting symbols (jitter_penalty_ms,
composite_latency_score, feed_rtt_p95, inter_node_rtt, decide_regions,
_split_feed_relay, region_profile, redstone_ws_url, endpoints_from_env,
load_dotenv, _unreachable) and module constants
(CLS_WEIGHTS, JITTER_PENALTY_THRESHOLD_MS, JITTER_PENALTY_SCALE,
TIE_SPREAD_MS, PREFERRED_TIE_REGION, SPLIT_DELTA_FEED_MS,
SPLIT_WG_MARGIN_MS, FEED_WEIGHTS, REGION_LABELS, REDSTONE_WS_DEFAULT,
DIRECTIVE_PAIRS, WARMUP_DEFAULT, SAMPLES_DEFAULT, QUICK_SAMPLES).

All tests are hermetic - no network, no subprocess, no file writes outside
tmp_path.
"""

import json
import os
import sys
import tempfile
import asyncio
import inspect
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

sys.path.insert(0, "/opt/HydrogenBot/scripts")

import bench_region_latency as bl  # noqa: E402


# =====================================================================
# Constants
# =====================================================================

class TestConstants:
    def test_cls_weights(self):
        assert bl.CLS_WEIGHTS == {
            "kalshi": 0.35,
            "polymarket_us": 0.35,
            "binance_us": 0.20,
            "redstone": 0.10,
        }

    def test_jitter_threshold(self):
        assert bl.JITTER_PENALTY_THRESHOLD_MS == 12.0

    def test_jitter_scale(self):
        assert bl.JITTER_PENALTY_SCALE == 0.5

    def test_tie_spread(self):
        assert bl.TIE_SPREAD_MS == 3.0

    def test_preferred_tie_region(self):
        assert bl.PREFERRED_TIE_REGION == "ASHBURN"

    def test_split_delta_feed(self):
        assert bl.SPLIT_DELTA_FEED_MS == 20.0

    def test_split_wg_margin(self):
        assert bl.SPLIT_WG_MARGIN_MS == 8.0

    def test_feed_weights(self):
        assert bl.FEED_WEIGHTS == {"binance_us": 0.67, "redstone": 0.33}

    def test_region_labels(self):
        assert bl.REGION_LABELS == {
            "us-ashburn-1": "ASHBURN",
            "us-phoenix-1": "PHX",
            "us-east-1": "USEAST_COLO",
            "us-east-2": "USEAST_COLO",
        }

    def test_redstone_ws_default(self):
        assert bl.REDSTONE_WS_DEFAULT == "wss://gateway.redstone.finance/ws"

    def test_directive_pairs(self):
        assert bl.DIRECTIVE_PAIRS == ("ASHBURN<->PHX", "ASHBURN<->USEAST_COLO",
                                      "PHX<->USEAST_COLO")

    def test_warmup_default(self):
        assert bl.WARMUP_DEFAULT == 25

    def test_samples_default(self):
        assert bl.SAMPLES_DEFAULT == 200

    def test_quick_samples(self):
        assert bl.QUICK_SAMPLES == 25


# =====================================================================
# EndpointSpec (named target)
# =====================================================================

class TestEndpointSpec:
    def test_construction(self):
        spec = bl.EndpointSpec(
            key="kalshi_rest", label="Kalshi REST", kind="rest",
            url="https://example.com", cls_weight_key="kalshi")
        assert spec.key == "kalshi_rest"
        assert spec.label == "Kalshi REST"
        assert spec.kind == "rest"
        assert spec.url == "https://example.com"
        assert spec.cls_weight_key == "kalshi"

    def test_default_cls_weight_key_none(self):
        spec = bl.EndpointSpec(key="x", label="X", kind="ws", url="wss://x")
        assert spec.cls_weight_key is None

    def test_is_frozen(self):
        spec = bl.EndpointSpec(key="x", label="X", kind="ws", url="wss://x")
        with pytest.raises(Exception):
            spec.key = "changed"

    def test_is_dataclass(self):
        from dataclasses import is_dataclass
        assert is_dataclass(bl.EndpointSpec)


# =====================================================================
# default_endpoints (named target)
# =====================================================================

class TestDefaultEndpoints:
    def test_returns_list(self):
        specs = bl.default_endpoints()
        assert isinstance(specs, list)
        assert len(specs) == 7

    def test_all_endpoint_specs(self):
        specs = bl.default_endpoints()
        for s in specs:
            assert isinstance(s, bl.EndpointSpec)

    def test_keys(self):
        specs = bl.default_endpoints()
        keys = [s.key for s in specs]
        assert "kalshi_rest" in keys
        assert "kalshi_ws" in keys
        assert "polymarket_us_rest" in keys
        assert "polymarket_us_ws" in keys
        assert "binance_us_rest" in keys
        assert "binance_us_ws" in keys
        assert "redstone_ws" in keys

    def test_kalshi_rest(self):
        specs = {s.key: s for s in bl.default_endpoints()}
        s = specs["kalshi_rest"]
        assert s.label == "Kalshi REST"
        assert s.kind == "rest"
        assert "kalshi.com" in s.url
        assert s.cls_weight_key == "kalshi"

    def test_redstone_ws_default_url(self):
        specs = {s.key: s for s in bl.default_endpoints()}
        s = specs["redstone_ws"]
        assert s.url == bl.REDSTONE_WS_DEFAULT
        assert s.cls_weight_key == "redstone"

    def test_kinds(self):
        specs = {s.key: s for s in bl.default_endpoints()}
        rest_keys = [s.key for s in bl.default_endpoints() if s.kind == "rest"]
        ws_keys = [s.key for s in bl.default_endpoints() if s.kind == "ws"]
        assert "kalshi_rest" in rest_keys
        assert "polymarket_us_rest" in rest_keys
        assert "binance_us_rest" in rest_keys
        assert "kalshi_ws" in ws_keys
        assert "polymarket_us_ws" in ws_keys
        assert "binance_us_ws" in ws_keys
        assert "redstone_ws" in ws_keys


# =====================================================================
# percentile (named target)
# =====================================================================

class TestPercentile:
    def test_empty(self):
        assert bl.percentile([], 0.5) is None

    def test_single(self):
        assert bl.percentile([42.0], 0.5) == 42.0

    def test_median_odd(self):
        assert bl.percentile([1, 2, 3], 0.5) == 2

    def test_median_even(self):
        # idx = int(0.5 * 3) = 1 -> ordered[1] = 2
        assert bl.percentile([1, 2, 3, 4], 0.5) == 2

    def test_p95(self):
        samples = list(range(1, 101))  # 1..100
        # idx = int(0.95 * 99) = 94 -> ordered[94] = 95
        assert bl.percentile(samples, 0.95) == 95

    def test_p99(self):
        samples = list(range(1, 101))
        # idx = int(0.99 * 99) = 98 -> ordered[98] = 99
        assert bl.percentile(samples, 0.99) == 99

    def test_p0(self):
        assert bl.percentile([5, 3, 1, 4, 2], 0.0) == 1

    def test_p1(self):
        assert bl.percentile([5, 3, 1, 4, 2], 1.0) == 5

    def test_unsorted_input(self):
        assert bl.percentile([3, 1, 2], 0.5) == 2

    def test_clamped_index(self):
        # q > 1 clamps to last element
        assert bl.percentile([10, 20, 30], 2.0) == 30
        # q < 0 clamps to first element
        assert bl.percentile([10, 20, 30], -1.0) == 10


# =====================================================================
# summarize (named target)
# =====================================================================

class TestSummarize:
    def test_empty(self):
        result = bl.summarize([], errors=3)
        assert result == {
            "count": 0, "errors": 3, "min_ms": None, "p50_ms": None,
            "p95_ms": None, "p99_ms": None, "max_ms": None, "jitter_ms": None,
        }

    def test_empty_default_errors(self):
        result = bl.summarize([])
        assert result["errors"] == 0

    def test_basic(self):
        samples = [10.0, 20.0, 30.0, 40.0, 50.0]
        result = bl.summarize(samples, errors=1)
        assert result["count"] == 5
        assert result["errors"] == 1
        assert result["min_ms"] == 10.0
        assert result["max_ms"] == 50.0
        # p50 = ordered[int(0.5*4)=2] = 30
        assert result["p50_ms"] == 30.0
        # p99 = ordered[int(0.99*4)=3] = 40, jitter = 40-30 = 10
        assert result["jitter_ms"] == 10.0

    def test_rounded_to_3(self):
        samples = [1.0005, 2.0005, 3.0005]
        result = bl.summarize(samples)
        assert result["min_ms"] == round(1.0005, 3)
        assert result["p50_ms"] == round(2.0005, 3)


# =====================================================================
# endpoint_p95 (named target)
# =====================================================================

class TestEndpointP95:
    def test_basic(self):
        node = {
            "endpoints": {
                "kalshi_rest": {"p95_ms": 42.5},
            }
        }
        assert bl.endpoint_p95(node, "kalshi_rest") == 42.5

    def test_missing_endpoints(self):
        assert bl.endpoint_p95({}, "kalshi_rest") is None
        assert bl.endpoint_p95({"endpoints": None}, "kalshi_rest") is None

    def test_missing_key(self):
        node = {"endpoints": {"other": {"p95_ms": 1.0}}}
        assert bl.endpoint_p95(node, "kalshi_rest") is None

    def test_missing_p95(self):
        node = {"endpoints": {"kalshi_rest": {}}}
        assert bl.endpoint_p95(node, "kalshi_rest") is None

    def test_none_p95(self):
        node = {"endpoints": {"kalshi_rest": {"p95_ms": None}}}
        assert bl.endpoint_p95(node, "kalshi_rest") is None


# =====================================================================
# cls_inputs (named target)
# =====================================================================

class TestClsInputs:
    def test_all_present(self):
        node = {
            "endpoints": {
                "kalshi_rest": {"p95_ms": 10.0},
                "polymarket_us_rest": {"p95_ms": 20.0},
                "binance_us_rest": {"p95_ms": 30.0},
                "redstone_ws": {"p95_ms": 40.0},
            }
        }
        result = bl.cls_inputs(node)
        assert result == {
            "kalshi": 10.0,
            "polymarket_us": 20.0,
            "binance_us": 30.0,
            "redstone": 40.0,
        }

    def test_missing_endpoints(self):
        result = bl.cls_inputs({"endpoints": {}})
        assert result == {
            "kalshi": None,
            "polymarket_us": None,
            "binance_us": None,
            "redstone": None,
        }

    def test_partial(self):
        node = {
            "endpoints": {
                "kalshi_rest": {"p95_ms": 10.0},
            }
        }
        result = bl.cls_inputs(node)
        assert result["kalshi"] == 10.0
        assert result["polymarket_us"] is None
        assert result["binance_us"] is None
        assert result["redstone"] is None


# =====================================================================
# jitter_penalty_ms (supporting)
# =====================================================================

class TestJitterPenaltyMs:
    def test_no_jitter(self):
        node = {
            "endpoints": {
                "kalshi_rest": {"p50_ms": 10.0, "p99_ms": 15.0},
                "polymarket_us_rest": {"p50_ms": 10.0, "p99_ms": 20.0},
            }
        }
        penalty, venues = bl.jitter_penalty_ms(node)
        # jitter: 5 and 10, both <= 12 -> no penalty
        assert penalty == 0.0
        assert venues == []

    def test_jitter_exceeds_threshold(self):
        node = {
            "endpoints": {
                "kalshi_rest": {"p50_ms": 10.0, "p99_ms": 30.0},
                "polymarket_us_rest": {"p50_ms": 10.0, "p99_ms": 20.0},
            }
        }
        penalty, venues = bl.jitter_penalty_ms(node)
        # kalshi jitter = 20 > 12 -> penalty = 0.5 * 20 = 10
        # polymarket jitter = 10 <= 12 -> no penalty
        assert penalty == pytest.approx(10.0)
        assert venues == ["kalshi_rest"]

    def test_missing_p50_p99_skipped(self):
        node = {
            "endpoints": {
                "kalshi_rest": {"p50_ms": None, "p99_ms": 30.0},
            }
        }
        penalty, venues = bl.jitter_penalty_ms(node)
        assert penalty == 0.0
        assert venues == []

    def test_empty_endpoints(self):
        penalty, venues = bl.jitter_penalty_ms({})
        assert penalty == 0.0
        assert venues == []

    def test_none_endpoints(self):
        penalty, venues = bl.jitter_penalty_ms({"endpoints": None})
        assert penalty == 0.0
        assert venues == []


# =====================================================================
# composite_latency_score (supporting)
# =====================================================================

class TestCompositeLatencyScore:
    def test_all_present(self):
        node = {
            "endpoints": {
                "kalshi_rest": {"p95_ms": 10.0},
                "polymarket_us_rest": {"p95_ms": 20.0},
                "binance_us_rest": {"p95_ms": 30.0},
                "redstone_ws": {"p95_ms": 40.0},
            }
        }
        result = bl.composite_latency_score(node)
        # base = 0.35*10 + 0.35*20 + 0.20*30 + 0.10*40 = 3.5+7+6+4 = 20.5
        assert result["cls_ms"] == pytest.approx(20.5)
        assert result["missing"] == []
        assert result["cls_partial_missing_excluded"] is None

    def test_some_missing(self):
        node = {
            "endpoints": {
                "kalshi_rest": {"p95_ms": 10.0},
                "polymarket_us_rest": {"p95_ms": 20.0},
            }
        }
        result = bl.composite_latency_score(node)
        assert result["cls_ms"] is None
        assert "binance_us" in result["missing"]
        assert "redstone" in result["missing"]
        # known = 0.35*10 + 0.35*20 = 3.5 + 7 = 10.5
        assert result["cls_partial_missing_excluded"] == pytest.approx(10.5)

    def test_all_missing(self):
        node = {"endpoints": {}}
        result = bl.composite_latency_score(node)
        assert result["cls_ms"] is None
        assert result["missing"] == ["binance_us", "kalshi",
                                     "polymarket_us", "redstone"]
        assert result["cls_partial_missing_excluded"] == 0.0

    def test_jitter_penalty_applied(self):
        node = {
            "endpoints": {
                "kalshi_rest": {"p95_ms": 10.0, "p50_ms": 10.0, "p99_ms": 30.0},
                "polymarket_us_rest": {"p95_ms": 20.0, "p50_ms": 10.0,
                                       "p99_ms": 20.0},
                "binance_us_rest": {"p95_ms": 30.0},
                "redstone_ws": {"p95_ms": 40.0},
            }
        }
        result = bl.composite_latency_score(node)
        # base = 20.5, penalty = 0.5 * (30-10) = 10 -> cls = 30.5
        assert result["cls_ms"] == pytest.approx(30.5)
        assert result["jitter_penalty_ms"] == pytest.approx(10.0)


# =====================================================================
# feed_rtt_p95 (supporting)
# =====================================================================

class TestFeedRttP95:
    def test_both_present(self):
        node = {
            "endpoints": {
                "binance_us_rest": {"p95_ms": 30.0},
                "redstone_ws": {"p95_ms": 40.0},
            }
        }
        # 0.67*30 + 0.33*40 = 20.1 + 13.2 = 33.3
        result = bl.feed_rtt_p95(node)
        assert result == pytest.approx(33.3)

    def test_one_missing(self):
        node = {
            "endpoints": {
                "binance_us_rest": {"p95_ms": 30.0},
            }
        }
        assert bl.feed_rtt_p95(node) is None

    def test_empty(self):
        assert bl.feed_rtt_p95({}) is None


# =====================================================================
# inter_node_rtt (supporting)
# =====================================================================

class TestInterNodeRtt:
    def test_basic(self):
        matrix = {
            "ASHBURN<->PHX": {"reachable": True, "p95_ms": 15.0},
        }
        assert bl.inter_node_rtt("ASHBURN", "PHX", matrix) == 15.0

    def test_reverse_lookup(self):
        matrix = {
            "ASHBURN<->PHX": {"reachable": True, "p95_ms": 15.0},
        }
        assert bl.inter_node_rtt("PHX", "ASHBURN", matrix) == 15.0

    def test_not_reachable(self):
        matrix = {
            "ASHBURN<->PHX": {"reachable": False, "p95_ms": None},
        }
        assert bl.inter_node_rtt("ASHBURN", "PHX", matrix) is None

    def test_none_matrix(self):
        assert bl.inter_node_rtt("ASHBURN", "PHX", None) is None

    def test_empty_matrix(self):
        assert bl.inter_node_rtt("ASHBURN", "PHX", {}) is None

    def test_pair_not_in_matrix(self):
        matrix = {"ASHBURN<->PHX": {"reachable": True, "p95_ms": 15.0}}
        assert bl.inter_node_rtt("ASHBURN", "USEAST_COLO", matrix) is None


# =====================================================================
# decide_regions (supporting)
# =====================================================================

class TestDecideRegions:
    def test_basic_lowest_cls_wins(self):
        nodes = [
            {"region_label": "PHX", "cls_ms": 25.0},
            {"region_label": "ASHBURN", "cls_ms": 10.0},
            {"region_label": "USEAST_COLO", "cls_ms": 20.0},
        ]
        result = bl.decide_regions(nodes, {})
        assert result["primary_exec_region"] == "ASHBURN"
        assert result["tie_breaker_applied"] is False
        assert len(result["ranking"]) == 3
        assert result["ranking"][0]["region_label"] == "ASHBURN"

    def test_no_complete_cls(self):
        nodes = [
            {"region_label": "PHX", "cls_ms": None},
            {"region_label": "ASHBURN", "cls_ms": None},
        ]
        result = bl.decide_regions(nodes, {})
        assert result["primary_exec_region"] is None
        assert result["reason"] == "no node has a complete CLS (missing venue p95)"
        assert result["ranking"] == []

    def test_empty_nodes(self):
        result = bl.decide_regions([], {})
        assert result["primary_exec_region"] is None

    def test_tie_breaker_prefers_ashburn(self):
        # PHX lowest at 10, ASHBURN at 11 (within 3ms spread) -> ASHBURN wins via tie breaker
        nodes = [
            {"region_label": "PHX", "cls_ms": 10.0},
            {"region_label": "ASHBURN", "cls_ms": 11.0},
        ]
        result = bl.decide_regions(nodes, {})
        assert result["primary_exec_region"] == "ASHBURN"
        assert result["tie_breaker_applied"] is True

    def test_tie_breaker_not_applied_outside_spread(self):
        nodes = [
            {"region_label": "PHX", "cls_ms": 10.0},
            {"region_label": "ASHBURN", "cls_ms": 15.0},  # 5ms spread > 3ms
        ]
        result = bl.decide_regions(nodes, {})
        assert result["primary_exec_region"] == "PHX"
        assert result["tie_breaker_applied"] is False


# =====================================================================
# _split_feed_relay (supporting)
# =====================================================================

class TestSplitFeedRelay:
    def test_delta_within_threshold_no_split(self):
        primary = {"region_label": "ASHBURN", "feed_rtt_p95_ms": 25.0}
        nodes = [
            {"region_label": "ASHBURN", "feed_rtt_p95_ms": 25.0},
            {"region_label": "PHX", "feed_rtt_p95_ms": 20.0},
        ]
        matrix = {}
        split, reason = bl._split_feed_relay(primary, nodes, matrix)
        assert split is False
        assert "Delta_feed=5.000ms <= 20.0ms" in reason

    def test_primary_feed_none(self):
        primary = {"region_label": "ASHBURN", "feed_rtt_p95_ms": None}
        nodes = [primary]
        split, reason = bl._split_feed_relay(primary, nodes, {})
        assert split is False
        assert "primary feed RTT unavailable" in reason

    def test_no_feeds(self):
        primary = {"region_label": "ASHBURN", "feed_rtt_p95_ms": 25.0}
        nodes = [{"region_label": "ASHBURN", "feed_rtt_p95_ms": None}]
        split, reason = bl._split_feed_relay(primary, nodes, {})
        assert split is False
        assert "no node has a complete feed RTT" in reason

    def test_split_enabled(self):
        primary = {"region_label": "ASHBURN", "feed_rtt_p95_ms": 50.0}
        nodes = [
            {"region_label": "ASHBURN", "feed_rtt_p95_ms": 50.0},
            {"region_label": "PHX", "feed_rtt_p95_ms": 20.0},
        ]
        matrix = {
            "ASHBURN<->PHX": {"reachable": True, "p95_ms": 10.0},
        }
        split, reason = bl._split_feed_relay(primary, nodes, matrix)
        assert split is True
        assert "Delta_feed=30.000ms > 20.0ms" in reason
        assert "relay inequality" in reason or "20.000 + 0.5*10.000 < 50.000 - 8.0" in reason

    def test_split_not_inequality_not_met(self):
        primary = {"region_label": "ASHBURN", "feed_rtt_p95_ms": 50.0}
        nodes = [
            {"region_label": "ASHBURN", "feed_rtt_p95_ms": 50.0},
            {"region_label": "PHX", "feed_rtt_p95_ms": 20.0},
        ]
        matrix = {
            "ASHBURN<->PHX": {"reachable": True, "p95_ms": 50.0},
        }
        split, reason = bl._split_feed_relay(primary, nodes, matrix)
        assert split is False
        assert "relay inequality not met" in reason
        # delta = 30 > 20, fastest + 0.5*wg = 20+25 = 45, feed - margin = 50-8 = 42, 45 >= 42

    def test_wg_unavailable(self):
        primary = {"region_label": "ASHBURN", "feed_rtt_p95_ms": 50.0}
        nodes = [
            {"region_label": "ASHBURN", "feed_rtt_p95_ms": 50.0},
            {"region_label": "PHX", "feed_rtt_p95_ms": 20.0},
        ]
        matrix = {}  # no inter-node RTT
        split, reason = bl._split_feed_relay(primary, nodes, matrix)
        assert split is False
        assert "WireGuard RTT" in reason


# =====================================================================
# region_profile (supporting)
# =====================================================================

class TestRegionProfile:
    def test_none_label(self):
        result = bl.region_profile(None, None)
        assert result["profile"] == "unresolved"
        assert result["knobs"] == {}

    def test_none_cls(self):
        result = bl.region_profile("ASHBURN", None)
        assert result["profile"] == "unresolved"
        assert result["knobs"] == {}

    def test_phx(self):
        result = bl.region_profile("PHX", 20.0)
        assert result["profile"] == "PHX"
        assert result["cls_ms"] == 20.0
        assert "MODEL_MIN_EDGE_CENTS" in result["knobs"]

    def test_ashburn_low_cls(self):
        result = bl.region_profile("ASHBURN", 10.0)
        assert result["profile"] == "ASHBURN"
        assert result["cls_ms"] == 10.0
        assert result["knobs"]["MODEL_MIN_EDGE_CENTS"] == 1.50

    def test_other_region_low_cls(self):
        result = bl.region_profile("USEAST_COLO", 10.0)
        assert result["profile"] == "USEAST_COLO"
        assert result["knobs"]["MODEL_MIN_EDGE_CENTS"] == 1.50

    def test_region_ge_15ms_unresolved(self):
        result = bl.region_profile("PHX", 20.0)
        assert result["profile"] == "PHX"

    def test_other_region_ge_15ms(self):
        result = bl.region_profile("USEAST_COLO", 20.0)
        assert result["profile"] == "unresolved"
        assert result["knobs"] == {}


# =====================================================================
# redstone_ws_url (supporting)
# =====================================================================

class TestRedstoneWsUrl:
    def test_env_url(self):
        url, source = bl.redstone_ws_url({"REDSTONE_WS_URL": "wss://custom/ws"})
        assert url == "wss://custom/ws"
        assert source == "env REDSTONE_WS_URL"

    def test_default_url(self):
        url, source = bl.redstone_ws_url({})
        assert url == bl.REDSTONE_WS_DEFAULT
        assert "default REDSTONE_WS_URL" in source

    def test_other_provider(self):
        url, source = bl.redstone_ws_url({"ORACLE_FEED_PROVIDER": "other"})
        assert url == ""
        assert "no benchmark endpoint" in source

    def test_redstone_live_provider(self):
        url, source = bl.redstone_ws_url({"ORACLE_FEED_PROVIDER": "redstone_live"})
        assert url == bl.REDSTONE_WS_DEFAULT


# =====================================================================
# endpoints_from_env (supporting)
# =====================================================================

class TestEndpointsFromEnv:
    def test_basic(self):
        specs, source = bl.endpoints_from_env({})
        assert len(specs) == 7
        assert isinstance(source, str)
        # redstone_ws should use default URL
        redstone = [s for s in specs if s.key == "redstone_ws"][0]
        assert redstone.url == bl.REDSTONE_WS_DEFAULT

    def test_env_overrides_redstone(self):
        specs, source = bl.endpoints_from_env({"REDSTONE_WS_URL": "wss://custom/ws"})
        redstone = [s for s in specs if s.key == "redstone_ws"][0]
        assert redstone.url == "wss://custom/ws"
        assert "env REDSTONE_WS_URL" in source


# =====================================================================
# load_dotenv (supporting)
# =====================================================================

class TestLoadDotenv:
    def test_basic(self, tmp_path):
        env_file = tmp_path / ".env"
        env_file.write_text("A=1\nB=hello\n# comment\nC=\"quoted\"\n")
        result = bl.load_dotenv(env_file)
        assert result == {"A": "1", "B": "hello", "C": "quoted"}

    def test_missing_file(self):
        result = bl.load_dotenv(Path("/nonexistent/.env"))
        assert result == {}

    def test_blank_and_comment_skipped(self, tmp_path):
        env_file = tmp_path / ".env"
        env_file.write_text("\n# comment\n   \nA=1\n")
        result = bl.load_dotenv(env_file)
        assert result == {"A": "1"}

    def test_single_quotes_stripped(self, tmp_path):
        env_file = tmp_path / ".env"
        env_file.write_text("A='hello'\n")
        result = bl.load_dotenv(env_file)
        assert result == {"A": "hello"}


# =====================================================================
# _unreachable (supporting)
# =====================================================================

class TestUnreachable:
    def test_basic(self):
        result = bl._unreachable("connection refused")
        assert result == {
            "reachable": False,
            "reason": "connection refused",
            "samples": [],
            "errors": 1,
            "negotiated": None,
            "unsolicited_frames": 0,
            "status_counts": {},
        }


# =====================================================================
# benchmark_node with injected sampler (supporting)
# =====================================================================

class TestBenchmarkNodeSampler:
    def test_injected_sampler_used(self):
        fake_result = {
            "reachable": True, "samples": [1.0, 2.0, 3.0], "errors": 0,
            "negotiated": "h2", "unsolicited_frames": 0, "status_counts": {},
        }
        async def fake_sampler(spec, warmup, samples):
            return fake_result
        spec = bl.EndpointSpec("x", "X", "rest", "http://x")
        loop = asyncio.new_event_loop()
        try:
            node = loop.run_until_complete(
                bl.benchmark_node("TEST", [spec], warmup=1, samples=1,
                                  sampler=fake_sampler))
        finally:
            loop.close()
        assert node["region_label"] == "TEST"
        assert node["endpoints"]["x"]["reachable"] is True
        assert node["endpoints"]["x"]["p50_ms"] == 2.0

    def test_default_sampler_signature(self):
        # default_sampler(spec, warmup, samples) - no sampler param;
        # sampler injection happens at benchmark_node level
        import inspect
        sig = inspect.signature(bl.default_sampler)
        assert list(sig.parameters.keys()) == ["spec", "warmup", "samples"]

