"""Tests for scripts/bench_region_latency.py (directive C 2.1/2.2/2.3).

Fully offline: the sampler is injected, so the CLS arithmetic, the decision
rules and the "unreachable is a datum, never 0.0" rule are checked without
network access.
"""
import importlib.util
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "bench_region_latency.py"


@pytest.fixture(scope="module")
def bench():
    spec = importlib.util.spec_from_file_location("bench_region_latency", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _node(region, kalshi=None, poly=None, binance=None, redstone=None,
          kalshi_p50=None, kalshi_p99=None, poly_p50=None, poly_p99=None):
    """A node report in the shape benchmark_node() emits (measurements only)."""
    def ep(p50, p95, p99):
        if p95 is None:
            return {"reachable": False, "reason": "unreachable", "kind": "rest",
                    "url": "https://example.invalid", "count": 0,
                    "p50_ms": None, "p95_ms": None, "p99_ms": None,
                    "jitter_ms": None, "min_ms": None, "max_ms": None,
                    "samples_collected": 0}
        jitter = None if (p50 is None or p99 is None) else round(p99 - p50, 3)
        return {"reachable": True, "reason": None, "kind": "rest",
                "url": "https://example.invalid", "count": 1, "p50_ms": p50,
                "p95_ms": p95, "p99_ms": p99, "jitter_ms": jitter,
                "min_ms": None, "max_ms": None, "samples_collected": 1}

    endpoints = {
        "kalshi_rest": ep(kalshi_p50, kalshi, kalshi_p99),
        "polymarket_us_rest": ep(poly_p50, poly, poly_p99),
        "binance_us_rest": ep(None, binance, None),
        "redstone_ws": {"reachable": redstone is not None, "kind": "ws",
                        "url": "wss://example.invalid/ws", "count": 1 if redstone else 0,
                        "p50_ms": None, "p95_ms": redstone, "p99_ms": None,
                        "jitter_ms": None, "min_ms": None, "max_ms": None,
                        "samples_collected": 1 if redstone else 0},
    }
    node = {"region_label": region, "endpoints": endpoints}
    node.update(bench_composite(node))
    node["feed_rtt_p95_ms"] = bench_feed(node)
    return node


def bench_composite(node):
    import importlib
    module = sys.modules["bench_region_latency"]
    return module.composite_latency_score(node)


def bench_feed(node):
    module = sys.modules["bench_region_latency"]
    return module.feed_rtt_p95(node)


# ------------------------------------------------------------ percentile math
def test_percentile_clamps_and_rounds(bench):
    assert bench.percentile([], 0.95) is None
    assert bench.percentile([5.0, 10.0, 20.0], 0.0) == 5.0
    assert bench.percentile([5.0, 10.0, 20.0], 1.0) == 20.0
    # nearest-rank with a clamped index: index int(0.95 * 2) = 1, never raised
    assert bench.percentile([5.0, 10.0, 20.0], 0.95) == 10.0
    assert bench.percentile([5.0, 10.0, 20.0], 0.5) == 10.0


def test_summarize_empty_is_none_not_zero(bench):
    stats = bench.summarize([])
    assert stats["count"] == 0
    for key in ("min_ms", "p50_ms", "p95_ms", "p99_ms", "max_ms", "jitter_ms"):
        assert stats[key] is None


def test_summarize_jitter_is_p99_minus_p50(bench):
    stats = bench.summarize([float(x) for x in range(1, 101)])
    # 1..100: p50 = 50, p95 = 95, p99 = 99, jitter = 99 - 50
    assert stats["p50_ms"] == 50
    assert stats["p95_ms"] == 95
    assert stats["p99_ms"] == 99
    assert stats["jitter_ms"] == 49


# --------------------------------------------------------------- CLS arithmetic
def test_cls_hand_computed(bench):
    node = _node("PHX", kalshi=20.0, poly=30.0, binance=10.0, redstone=50.0)
    # 0.35*20 + 0.35*30 + 0.20*10 + 0.10*50 = 7 + 10.5 + 2 + 5 = 24.5
    assert node["cls_ms"] == 24.5
    assert node["jitter_penalty_ms"] == 0.0
    assert node["missing"] == []


def test_cls_missing_redstone_is_undefined_not_zeroed(bench):
    node = _node("PHX", kalshi=20.0, poly=30.0, binance=10.0)
    assert node["cls_ms"] is None
    assert node["missing"] == ["redstone"]
    assert 0.0 not in (node["endpoints"]["redstone_ws"]["p95_ms"],)
    assert node["endpoints"]["redstone_ws"]["p95_ms"] is None
    # a partial score exists but is explicitly not the CLS
    assert node["cls_partial_missing_excluded"] == round(
        0.35 * 20.0 + 0.35 * 30.0 + 0.20 * 10.0, 3)


def test_high_jitter_penalty_on_kalshi(bench):
    # jitter 15ms > 12.0ms -> penalty 0.5 * 15 = 7.5 added before ranking
    node = _node("PHX", kalshi=20.0, poly=30.0, binance=10.0, redstone=50.0,
                 kalshi_p50=10.0, kalshi_p99=25.0, poly_p50=1.0, poly_p99=2.0)
    assert node["jitter_penalty_ms"] == 7.5
    assert node["jitter_penalty_venues"] == ["kalshi_rest"]
    assert node["cls_ms"] == 32.0


def test_high_jitter_penalty_sums_both_venues(bench):
    node = _node("PHX", kalshi=20.0, poly=30.0, binance=10.0, redstone=50.0,
                 kalshi_p50=10.0, kalshi_p99=25.0, poly_p50=5.0, poly_p99=25.0)
    assert node["jitter_penalty_ms"] == 17.5  # 0.5*15 + 0.5*20
    assert node["jitter_penalty_venues"] == ["kalshi_rest",
                                             "polymarket_us_rest"]
    assert node["cls_ms"] == 24.5 + 17.5


def test_jitter_at_threshold_is_not_penalized(bench):
    node = _node("PHX", kalshi=20.0, poly=30.0, binance=10.0, redstone=50.0,
                 kalshi_p50=10.0, kalshi_p99=22.0)  # jitter exactly 12.0
    assert node["jitter_penalty_ms"] == 0.0
    assert node["cls_ms"] == 24.5


def test_feed_rtt_weights(bench):
    node = _node("PHX", kalshi=20.0, poly=30.0, binance=10.0, redstone=50.0)
    # 0.67*10 + 0.33*50 = 6.7 + 16.5 = 23.2
    assert node["feed_rtt_p95_ms"] == 23.2
    blind = _node("PHX", kalshi=20.0, poly=30.0, binance=10.0)
    assert blind["feed_rtt_p95_ms"] is None

# --------------------------------------------------------------- decision rules
def _node_light(region, cls, feed=None):
    node = {"region_label": region, "cls_ms": cls}
    node["feed_rtt_p95_ms"] = feed
    return node


def test_tie_breaker_prefers_ashburn_at_exactly_three_ms(bench):
    nodes = [_node_light("USEAST_COLO", 28.0), _node_light("ASHBURN", 31.0)]
    decision = bench.decide_regions(nodes, {})
    # spread exactly 3.0ms: inclusive <= prefers OCI Ashburn
    assert decision["primary_exec_region"] == "ASHBURN"
    assert decision["tie_breaker_applied"] is True


def test_tie_breaker_not_applied_above_three_ms(bench):
    nodes = [_node_light("USEAST_COLO", 28.0), _node_light("ASHBURN", 31.1)]
    decision = bench.decide_regions(nodes, {})
    assert decision["primary_exec_region"] == "USEAST_COLO"
    assert decision["tie_breaker_applied"] is False


def test_tie_breaker_does_not_displace_a_strictly_faster_ashburn(bench):
    nodes = [_node_light("ASHBURN", 28.0), _node_light("USEAST_COLO", 31.0)]
    decision = bench.decide_regions(nodes, {})
    assert decision["primary_exec_region"] == "ASHBURN"
    assert decision["tie_breaker_applied"] is False


def test_lowest_cls_wins_without_ashburn(bench):
    nodes = [_node_light("PHX", 40.0), _node_light("USEAST_COLO", 42.0)]
    decision = bench.decide_regions(nodes, {})
    assert decision["primary_exec_region"] == "PHX"


def test_no_valid_node_is_not_a_region(bench):
    nodes = [{"region_label": "PHX", "cls_ms": None, "endpoints": {}}]
    decision = bench.decide_regions(nodes, {})
    assert decision["primary_exec_region"] is None
    assert decision["split_feed_relay_enabled"] is False


def test_split_relay_enabled_branch(bench):
    primary = _node_light("PHX", 30.0, feed=60.0)
    fastest = _node_light("ASHBURN", 80.0, feed=10.0)
    # Delta_feed = 50 > 20 and 10 + 0.5*20 = 20 < 60 - 8 = 52
    inter = {"PHX<->ASHBURN": {"reachable": True, "p95_ms": 20.0}}
    decision = bench.decide_regions([primary, fastest], inter)
    assert decision["split_feed_relay_enabled"] is True


def test_split_relay_disabled_when_inequality_fails(bench):
    primary = _node_light("PHX", 30.0, feed=60.0)
    fastest = _node_light("ASHBURN", 80.0, feed=10.0)
    # 10 + 0.5*200 = 110 >= 52 -> relay inequality not met
    inter = {"PHX<->ASHBURN": {"reachable": True, "p95_ms": 200.0}}
    decision = bench.decide_regions([primary, fastest], inter)
    assert decision["split_feed_relay_enabled"] is False
    assert "not met" in decision["split_feed_relay_reason"]


def test_split_relay_disabled_when_wireguard_unmeasured(bench):
    primary = _node_light("PHX", 30.0, feed=60.0)
    fastest = _node_light("ASHBURN", 80.0, feed=10.0)
    # no inter-node datum: recorded, never guessed
    decision = bench.decide_regions([primary, fastest], {})
    assert decision["split_feed_relay_enabled"] is False
    assert "unavailable" in decision["split_feed_relay_reason"]


def test_split_relay_disabled_when_delta_feed_small(bench):
    primary = _node_light("PHX", 30.0, feed=25.0)
    fastest = _node_light("ASHBURN", 80.0, feed=10.0)
    inter = {"PHX<->ASHBURN": {"reachable": True, "p95_ms": 20.0}}
    decision = bench.decide_regions([primary, fastest], inter)
    assert decision["split_feed_relay_enabled"] is False
    assert "20.0" in decision["split_feed_relay_reason"]


def test_inter_node_rtt_lookup_both_orders(bench):
    inter = {"ASHBURN<->PHX": {"reachable": True, "p95_ms": 62.0}}
    assert bench.inter_node_rtt("PHX", "ASHBURN", inter) == 62.0
    assert bench.inter_node_rtt("ASHBURN", "PHX", inter) == 62.0
    dead = {"ASHBURN<->PHX": {"reachable": False, "reason": "no peer"}}
    assert bench.inter_node_rtt("ASHBURN", "PHX", dead) is None
    assert bench.inter_node_rtt("ASHBURN", "PHX", {}) is None


# --------------------------------------------------- sampler plumbing (offline)
def _fake_sampler(unreachable=(), constant=None, short_of=None):
    """A sampler that never touches the network.

    constant: every reachable endpoint reports this RTT for every sample.
    short_of: endpoint keys that return fewer samples than requested.
    """
    async def sampler(spec, warmup, samples):
        if spec.key in unreachable:
            return {"reachable": False,
                    "reason": f"injected failure for {spec.key}",
                    "samples": [], "errors": 1, "negotiated": None,
                    "unsolicited_frames": 0, "status_counts": {}}
        count = samples
        if short_of and spec.key in short_of:
            count = max(1, samples // 4)
        values = [float(constant if constant is not None else 10.0)] * count
        return {"reachable": True, "reason": None, "samples": values,
                "errors": 0, "negotiated": "injected",
                "unsolicited_frames": 7, "status_counts": {"200": count}}
    return sampler


def test_node_report_comes_from_the_sampler(bench):
    import asyncio

    async def go():
        return await bench.benchmark_node(
            "PHX", bench.default_endpoints(), warmup=1, samples=3,
            sampler=_fake_sampler())

    node = asyncio.run(go())
    for key in ("kalshi_rest", "polymarket_us_rest", "binance_us_rest",
                "redstone_ws"):
        ep = node["endpoints"][key]
        assert ep["samples_collected"] == 3
        assert ep["p95_ms"] == 10.0  # the sampler's value, nothing else
        assert ep["reachable"] is True
        assert ep["reason"] is None
    assert node["cls_ms"] == 10.0  # weights sum to 1.0
    assert node["feed_rtt_p95_ms"] == 10.0


def test_unreachable_endpoint_recorded_not_zeroed_not_crash(bench):
    import asyncio

    async def go():
        return await bench.benchmark_node(
            "PHX", bench.default_endpoints(), warmup=1, samples=3,
            sampler=_fake_sampler(unreachable=("redstone_ws",)))

    node = asyncio.run(go())  # must not raise
    ep = node["endpoints"]["redstone_ws"]
    assert ep["reachable"] is False
    assert ep["reason"] == "injected failure for redstone_ws"
    assert ep["p95_ms"] is None and ep["samples_collected"] == 0
    assert node["cls_ms"] is None
    assert node["missing"] == ["redstone"]


def test_ws_bounded_frame_count_is_stated(bench):
    import asyncio

    async def go():
        return await bench.benchmark_node(
            "PHX", bench.default_endpoints(), warmup=1, samples=8,
            sampler=_fake_sampler(short_of=("kalshi_ws", "redstone_ws")))

    node = asyncio.run(go())
    assert node["endpoints"]["kalshi_ws"]["samples_collected"] == 2
    assert node["endpoints"]["redstone_ws"]["samples_collected"] == 2
    assert "samples_collected" in node["ws_note"]


def test_no_latency_constants_in_module(bench):
    """A fabricated RTT must not be substitutable by a module constant."""
    import re as _re

    names = [name for name in vars(bench)
             if _re.search(r"(?i)(p95|rtt|latency).*(default|fallback|const)",
                           name)]
    assert names == []
    # the endpoint table carries endpoints, never pre-measured samples
    for spec in bench.default_endpoints():
        assert spec.kind in ("rest", "ws")
        assert spec.url.startswith(("https://", "wss://"))
        assert not hasattr(spec, "samples")
    # a fabricated constant sample cannot change the arithmetic: the pipeline
    # only ever reads sampler output, proven by test_node_report_comes_from_the_sampler


def test_redstone_endpoint_from_env(bench):
    specs, source = bench.endpoints_from_env({"REDSTONE_WS_URL":
                                             "wss://example.invalid/ws"})
    assert source == "env REDSTONE_WS_URL"
    red = [s for s in specs if s.key == "redstone_ws"][0]
    assert red.url == "wss://example.invalid/ws"

    specs, source = bench.endpoints_from_env({})
    assert "binance_feed.py:263" in source
    red = [s for s in specs if s.key == "redstone_ws"][0]
    assert red.url == bench.REDSTONE_WS_DEFAULT

    specs, source = bench.endpoints_from_env(
        {"ORACLE_FEED_PROVIDER": "chainlink"})
    assert source.startswith("ORACLE_FEED_PROVIDER=chainlink")
    red = [s for s in specs if s.key == "redstone_ws"][0]
    assert red.url == ""  # no endpoint -> sampled as unreachable, not as 0ms


def test_region_labels(bench):
    assert bench.REGION_LABELS["us-ashburn-1"] == "ASHBURN"
    assert bench.REGION_LABELS["us-phoenix-1"] == "PHX"
    assert bench.REGION_LABELS["us-east-1"] == "USEAST_COLO"


def test_dotenv_and_profile_shapes(bench):
    env = bench.load_dotenv(bench.HB_ROOT / ".env.nonexistent")
    assert env == {}
    phx = bench.region_profile("PHX", 48.0)
    assert phx["knobs"]["STALE_QUOTE_TTL_MS"] == 120
    fast = bench.region_profile("ASHBURN", 10.0)
    assert fast["knobs"]["STALE_QUOTE_TTL_MS"] == 45
    unresolved = bench.region_profile("ASHBURN", 20.0)
    assert unresolved["profile"] == "unresolved"
    assert bench.region_profile(None, None)["profile"] == "unresolved"


def test_ssh_peer_targets_from_env(bench):
    targets = bench.ssh_peer_targets({"BENCH_SSH_ASHBURN": "opc@10.0.0.1",
                                      "BENCH_SSH_PHOENIX": "opc@10.0.0.2"})
    assert targets == {"ASHBURN": "opc@10.0.0.1", "PHX": "opc@10.0.0.2"}
    assert bench.ssh_peer_targets({}) == {}


def test_host_of_strips_user(bench):
    assert bench._host_of("opc@node.example:22") == "node.example:22"
