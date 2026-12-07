#!/usr/bin/env python3
"""Directive C section 2.1 multi-region latency benchmark and decision matrix.

Measures warmed RTT over persistent HTTP/2 (REST) and WebSocket connections
per node, computes the Composite Latency Score (CLS), and applies the
section 2.3 decision rules. Every number in the JSON is measured: unreachable
endpoints are recorded with a reason, never as 0ms and never as a crash.

Offline-testable: the sampling layer is injected, so tests can drive
benchmark_node() with a fake sampler and assert the plumbing.
"""
import argparse
import asyncio
import dataclasses
import json
import os
import socket
import subprocess
import sys
import time
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple

HB_ROOT = Path(__file__).resolve().parent.parent
BENCH_DIR = HB_ROOT / "benchmarks"
MATRIX_PATH = BENCH_DIR / "region_latency_matrix.json"
SCHEMA = "bench_region_latency"

WARMUP_DEFAULT = 25
SAMPLES_DEFAULT = 200
QUICK_SAMPLES = 25

# Directive C section 2.2 weights and 2.3 thresholds (weights, not latencies).
CLS_WEIGHTS = {
    "kalshi": 0.35,
    "polymarket_us": 0.35,
    "binance_us": 0.20,
    "redstone": 0.10,
}
JITTER_PENALTY_THRESHOLD_MS = 12.0
JITTER_PENALTY_SCALE = 0.5
TIE_SPREAD_MS = 3.0
PREFERRED_TIE_REGION = "ASHBURN"
SPLIT_DELTA_FEED_MS = 20.0
SPLIT_WG_MARGIN_MS = 8.0
FEED_WEIGHTS = {"binance_us": 0.67, "redstone": 0.33}

REGION_LABELS = {
    "us-ashburn-1": "ASHBURN",
    "us-phoenix-1": "PHX",
    "us-east-1": "USEAST_COLO",
    "us-east-2": "USEAST_COLO",
}
REDSTONE_WS_DEFAULT = "wss://gateway.redstone.finance/ws"
DIRECTIVE_PAIRS = ("ASHBURN<->PHX", "ASHBURN<->USEAST_COLO",
                   "PHX<->USEAST_COLO")
# wss://gateway.redstone.finance/ws is the repo default when REDSTONE_WS_URL is
# unset (binance_feed.py:263). api.redstone.finance is decommissioned.


@dataclasses.dataclass(frozen=True)
class EndpointSpec:
    key: str
    label: str
    kind: str  # "rest" | "ws"
    url: str
    cls_weight_key: Optional[str] = None


def default_endpoints() -> List[EndpointSpec]:
    return [
        EndpointSpec("kalshi_rest", "Kalshi REST", "rest",
                     "https://api.elections.kalshi.com/trade-api/v2/exchange/status",
                     "kalshi"),
        EndpointSpec("kalshi_ws", "Kalshi WS", "ws",
                     "wss://api.elections.kalshi.com/trade-api/ws/v2"),
        EndpointSpec("polymarket_us_rest", "Polymarket US REST", "rest",
                     "https://api.polymarket.us/v1/markets", "polymarket_us"),
        EndpointSpec("polymarket_us_ws", "Polymarket US WS", "ws",
                     "wss://ws.polymarket.us"),
        EndpointSpec("binance_us_rest", "Binance.US REST", "rest",
                     "https://api.binance.us/api/v3/ping", "binance_us"),
        EndpointSpec("binance_us_ws", "Binance.US WS", "ws",
                     "wss://stream.binance.us:9443/ws/btcusdt@bookTicker"),
        EndpointSpec("redstone_ws", "RedStone WS", "ws", REDSTONE_WS_DEFAULT,
                     "redstone"),
    ]


# ---------------------------------------------------------------- percentiles
def percentile(samples: List[float], q: float) -> Optional[float]:
    """Nearest-rank percentile on an ascending list; index clamped, never raised."""
    if not samples:
        return None
    ordered = sorted(samples)
    idx = int(q * (len(ordered) - 1))
    idx = max(0, min(len(ordered) - 1, idx))
    return ordered[idx]


def summarize(samples: List[float], errors: int = 0) -> Dict[str, Optional[float]]:
    if not samples:
        return {"count": 0, "errors": errors, "min_ms": None, "p50_ms": None,
                "p95_ms": None, "p99_ms": None, "max_ms": None, "jitter_ms": None}
    p50 = percentile(samples, 0.50)
    p95 = percentile(samples, 0.95)
    p99 = percentile(samples, 0.99)
    return {
        "count": len(samples),
        "errors": errors,
        "min_ms": round(min(samples), 3),
        "p50_ms": round(p50, 3),
        "p95_ms": round(p95, 3),
        "p99_ms": round(p99, 3),
        "max_ms": round(max(samples), 3),
        "jitter_ms": round(p99 - p50, 3),
    }


# --------------------------------------------------------------- CLS + rules
def endpoint_p95(node: Dict, ep_key: str) -> Optional[float]:
    ep = (node.get("endpoints") or {}).get(ep_key) or {}
    return ep.get("p95_ms")


def cls_inputs(node: Dict) -> Dict[str, Optional[float]]:
    return {key: endpoint_p95(node, ep_key) for key, ep_key in
            (("kalshi", "kalshi_rest"), ("polymarket_us", "polymarket_us_rest"),
             ("binance_us", "binance_us_rest"), ("redstone", "redstone_ws"))}


def jitter_penalty_ms(node: Dict) -> Tuple[float, List[str]]:
    penalty = 0.0
    venues = []
    for key in ("kalshi_rest", "polymarket_us_rest"):
        ep = (node.get("endpoints") or {}).get(key) or {}
        p50, p99 = ep.get("p50_ms"), ep.get("p99_ms")
        if p50 is None or p99 is None:
            continue
        jitter = p99 - p50
        if jitter > JITTER_PENALTY_THRESHOLD_MS:
            penalty += JITTER_PENALTY_SCALE * jitter
            venues.append(key)
    return penalty, venues


def composite_latency_score(node: Dict) -> Dict:
    inputs = cls_inputs(node)
    missing = sorted(k for k, v in inputs.items() if v is None)
    penalty, penalty_venues = jitter_penalty_ms(node)
    if missing:
        known = sum(CLS_WEIGHTS[k] * inputs[k] for k in CLS_WEIGHTS
                    if inputs[k] is not None)
        return {"cls_ms": None, "missing": missing, "inputs": inputs,
                "jitter_penalty_ms": round(penalty, 3),
                "jitter_penalty_venues": penalty_venues,
                "cls_partial_missing_excluded": round(known, 3)}
    base = sum(CLS_WEIGHTS[k] * inputs[k] for k in CLS_WEIGHTS)
    known = sum(CLS_WEIGHTS[k] * inputs[k] for k in CLS_WEIGHTS
                if inputs[k] is not None)
    return {"cls_ms": round(base + penalty, 3),
            "missing": missing,
            "inputs": inputs,
            "jitter_penalty_ms": round(penalty, 3),
            "jitter_penalty_venues": penalty_venues,
            "cls_partial_missing_excluded": round(known, 3) if missing else None}


def feed_rtt_p95(node: Dict) -> Optional[float]:
    vals = {k: endpoint_p95(node, {"binance_us": "binance_us_rest",
                                   "redstone": "redstone_ws"}[k])
            for k in FEED_WEIGHTS}
    if any(v is None for v in vals.values()):
        return None
    return round(sum(FEED_WEIGHTS[k] * vals[k] for k in FEED_WEIGHTS), 3)


def inter_node_rtt(node_a: str, node_b: str, matrix: Dict) -> Optional[float]:
    """None when the pair was not measured (peer unreachable / not configured)."""
    entry = (matrix or {}).get(f"{node_a}<->{node_b}") or \
            (matrix or {}).get(f"{node_b}<->{node_a}")
    if not isinstance(entry, dict):
        return None
    if entry.get("reachable") and entry.get("p95_ms") is not None:
        return entry["p95_ms"]
    return None


def decide_regions(nodes: List[Dict], inter_matrix: Dict) -> Dict:
    """Directive C 2.3 rules: lowest CLS wins, <=3.0ms spread prefers OCI
    Ashburn, high-jitter penalty applied before ranking, split-node relay
    check from the feed RTTs and the inter-node WireGuard RTT."""
    scored = []
    for node in nodes:
        cls = node.get("cls_ms")
        if cls is not None:
            scored.append((cls, node))
    if not scored:
        return {"primary_exec_region": None, "tie_breaker_applied": False,
                "split_feed_relay_enabled": False,
                "reason": "no node has a complete CLS (missing venue p95)",
                "ranking": []}
    scored.sort(key=lambda pair: pair[0])
    ranking = [{"region_label": n["region_label"], "cls_ms": c} for c, n in scored]
    min_cls = scored[0][0]
    lowest = scored[0][1]
    within = [n for c, n in scored if c <= min_cls + TIE_SPREAD_MS]
    primary, tie = lowest, False
    for node in within:
        if node["region_label"] == PREFERRED_TIE_REGION:
            primary, tie = node, node is not lowest
    split, split_reason = _split_feed_relay(primary, nodes, inter_matrix)
    return {
        "primary_exec_region": primary["region_label"],
        "tie_breaker_applied": tie,
        "tie_breaker_note": (f"CLS spread <= {TIE_SPREAD_MS}ms prefers OCI "
                             f"{PREFERRED_TIE_REGION}" if tie else None),
        "split_feed_relay_enabled": split,
        "split_feed_relay_reason": split_reason,
        "ranking": ranking,
    }


def _split_feed_relay(primary: Dict, nodes: List[Dict],
                      inter_matrix: Dict) -> Tuple[bool, Optional[str]]:
    feed_primary = primary.get("feed_rtt_p95_ms")
    feeds = [(n["region_label"], n["feed_rtt_p95_ms"]) for n in nodes
             if n.get("feed_rtt_p95_ms") is not None]
    if feed_primary is None:
        return False, "primary feed RTT unavailable (Binance.US or RedStone p95 missing)"
    if not feeds:
        return False, "no node has a complete feed RTT"
    fastest_label, fastest = min(feeds, key=lambda pair: pair[1])
    delta = feed_primary - fastest
    if delta <= SPLIT_DELTA_FEED_MS:
        return False, f"Delta_feed={delta:.3f}ms <= {SPLIT_DELTA_FEED_MS}ms"
    wg = inter_node_rtt(primary["region_label"], fastest_label, inter_matrix)
    if wg is None:
        return False, (f"Delta_feed={delta:.3f}ms > {SPLIT_DELTA_FEED_MS}ms but "
                       f"inter-node WireGuard RTT {primary['region_label']}<->"
                       f"{fastest_label} unavailable")
    if fastest + 0.5 * wg < feed_primary - SPLIT_WG_MARGIN_MS:
        return True, (f"Delta_feed={delta:.3f}ms > {SPLIT_DELTA_FEED_MS}ms and "
                      f"{fastest:.3f} + 0.5*{wg:.3f} < {feed_primary:.3f} - "
                      f"{SPLIT_WG_MARGIN_MS}")
    return False, (f"Delta_feed={delta:.3f}ms > {SPLIT_DELTA_FEED_MS}ms but "
                   f"relay inequality not met: {fastest:.3f} + 0.5*{wg:.3f} "
                   f">= {feed_primary:.3f} - {SPLIT_WG_MARGIN_MS}")


def region_profile(label: Optional[str], cls_ms: Optional[float]) -> Dict:
    """Directive C 2.3 rule 3. Recommendation only; nothing is written to config."""
    ashburn = {"MODEL_MIN_EDGE_CENTS": 1.50, "TAKER_MIN_NET_EDGE_CENTS": 1.25,
               "STALE_QUOTE_TTL_MS": 45, "FAST_FEED_TTL_MS": 25,
               "MAKER_ORDER_TTL_MS": 400, "IMPULSE_CANCEL_BPS_CRYPTO": 3.5,
               "IMPULSE_CANCEL_BPS_COMMODITY": 1.5,
               "MIN_EV_EDGE_PCT": 0.020, "GATES_MIN_CUSHION_Z": 0.55,
               "MAKER_MOMENTUM_MIN_SLOPE": 0.00015, "MIN_DEPTH_CONTRACTS": 25}
    phx = {"MODEL_MIN_EDGE_CENTS": 1.75, "TAKER_MIN_NET_EDGE_CENTS": 1.50,
           "STALE_QUOTE_TTL_MS": 120, "FAST_FEED_TTL_MS": 50,
           "MAKER_ORDER_TTL_MS": 750, "IMPULSE_CANCEL_BPS_CRYPTO": 5.0,
           "IMPULSE_CANCEL_BPS_COMMODITY": 2.0,
           "MIN_EV_EDGE_PCT": 0.024, "GATES_MIN_CUSHION_Z": 0.65,
           "MAKER_MOMENTUM_MIN_SLOPE": 0.00020, "MIN_DEPTH_CONTRACTS": 25}
    if label is None or cls_ms is None:
        return {"profile": "unresolved", "note": "CLS or region undetermined",
                "knobs": {}}
    if label == "PHX":
        return {"profile": "PHX", "cls_ms": cls_ms,
                "note": "CLS >= 15ms transcontinental profile", "knobs": phx}
    if cls_ms < 15.0:
        return {"profile": label, "cls_ms": cls_ms,
                "note": "CLS < 15ms fast-metro profile", "knobs": ashburn}
    return {"profile": "unresolved", "cls_ms": cls_ms,
            "note": f"{label} with CLS >= 15ms: no directive profile matches",
            "knobs": {}}


# ------------------------------------------------------------- sampling layer
def _socket_options() -> List[tuple]:
    opts = [(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)]
    if hasattr(socket, "TCP_QUICKACK"):
        opts.append((socket.IPPROTO_TCP, socket.TCP_QUICKACK, 1))
    return opts


def _aio_socket_factory():
    loop_opts = _socket_options()

    def factory(self, *args, **kwargs):
        sock = socket.socket(*args, **kwargs)
        for level, optname, value in loop_opts:
            try:
                sock.setsockopt(level, optname, value)
            except OSError:
                pass  # QUICKACK is Linux-only; NODELAY is the mandatory one
        return sock

    return factory


def _unreachable(reason: str) -> Dict:
    return {"reachable": False, "reason": reason, "samples": [], "errors": 1,
            "negotiated": None, "unsolicited_frames": 0, "status_counts": {}}


def sample_rest(spec: EndpointSpec, warmup: int, samples: int,
                timeout: float = 10.0) -> Dict:
    """Warmed persistent HTTP/2 (server-negotiated) REST round trips."""
    import httpx

    transport = httpx.HTTPTransport(http2=True, socket_options=_socket_options())
    out: List[float] = []
    errors = 0
    status_counts: Dict[str, int] = {}
    negotiated = None
    with httpx.Client(transport=transport, timeout=timeout) as client:
        for phase, count in (("warmup", warmup), ("sample", samples)):
            for _ in range(count):
                t0 = time.perf_counter()
                try:
                    resp = client.get(spec.url)
                    resp.read()
                except Exception as exc:  # noqa: BLE001 - recorded, never raised
                    errors += 1
                    if phase == "sample":
                        status_counts[type(exc).__name__] = \
                            status_counts.get(type(exc).__name__, 0) + 1
                    continue
                negotiated = resp.http_version
                status_counts[str(resp.status_code)] = \
                    status_counts.get(str(resp.status_code), 0) + 1
                if phase == "sample":
                    out.append((time.perf_counter() - t0) * 1000.0)
    if not out:
        return _unreachable(f"no successful REST sample ({status_counts or 'all connect errors'})")
    return {"reachable": True, "reason": None, "samples": out, "errors": errors,
            "negotiated": negotiated, "unsolicited_frames": 0,
            "status_counts": status_counts,
            "auth_or_error_status": any(int(c) >= 400 for c in status_counts
                                        if c.isdigit())}


async def sample_ws(spec: EndpointSpec, warmup: int, samples: int,
                    gap_s: float = 0.2, wait_s: float = 3.0) -> Dict:
    """Warmed WebSocket ping/pong round trips over one persistent connection."""
    import aiohttp

    out: List[float] = []
    errors = 0
    frames = 0
    connector = aiohttp.TCPConnector(limit=0, socket_factory=_aio_socket_factory())
    timeout = aiohttp.ClientTimeout(total=wait_s + 5)
    try:
        async with aiohttp.ClientSession(connector=connector,
                                         timeout=timeout) as session:
            async with session.ws_connect(spec.url, heartbeat=None,
                                          autoping=False) as ws:
                for phase, count in (("warmup", warmup), ("sample", samples)):
                    for _ in range(count):
                        t0 = time.perf_counter()
                        try:
                            await ws.ping()
                        except Exception as exc:  # noqa: BLE001
                            errors += 1
                            if phase == "sample" and len(out) < 1:
                                return _unreachable(f"ws ping failed: {exc}")
                            continue
                        try:
                            while True:
                                msg = await asyncio.wait_for(ws.receive(),
                                                             timeout=wait_s)
                                if msg.type == aiohttp.WSMsgType.PONG:
                                    if phase == "sample":
                                        out.append((time.perf_counter() - t0)
                                                   * 1000.0)
                                    break
                                if msg.type == aiohttp.WSMsgType.TEXT:
                                    frames += 1
                                elif msg.type in (aiohttp.WSMsgType.CLOSED,
                                                  aiohttp.WSMsgType.ERROR):
                                    raise ConnectionError("ws closed")
                        except asyncio.TimeoutError:
                            errors += 1
                            if phase == "sample" and not out:
                                return _unreachable(
                                    f"no pong within {wait_s}s")
                        await asyncio.sleep(gap_s)
    except Exception as exc:  # noqa: BLE001 - unreachable endpoint, not a crash
        if not out:
            return _unreachable(f"{type(exc).__name__}: {exc}")
    if not out:
        return _unreachable("no successful WS sample")
    return {"reachable": True, "reason": None, "samples": out,
            "errors": errors, "negotiated": "ws", "unsolicited_frames": frames,
            "status_counts": {}}


async def sample_endpoint(spec: EndpointSpec, warmup: int, samples: int) -> Dict:
    if spec.kind == "rest":
        return sample_rest(spec, warmup, samples)
    return await sample_ws(spec, warmup, samples)


async def default_sampler(spec: EndpointSpec, warmup: int, samples: int) -> Dict:
    """Injected into benchmark_node; replaced wholesale in tests."""
    try:
        return await sample_endpoint(spec, warmup, samples)
    except Exception as exc:  # noqa: BLE001 - a dead endpoint is a datum
        return _unreachable(f"{type(exc).__name__}: {exc}")


# ------------------------------------------------------------- node assembly
async def benchmark_node(region_label: str, specs: List[EndpointSpec],
                         warmup: int = WARMUP_DEFAULT,
                         samples: int = SAMPLES_DEFAULT,
                         sampler: Callable = default_sampler,
                         meta: Optional[Dict] = None) -> Dict:
    """One node report: per-endpoint measured stats, CLS, feed RTT.

    Every p95/p99 in the report comes from sampler(); nothing is defaulted to
    a constant, and an endpoint that returns no samples is recorded
    unreachable with its reason (never 0.0).
    """
    endpoints: Dict[str, Dict] = {}
    for spec in specs:
        result = await sampler(spec, warmup, samples)
        if result.get("reachable"):
            stats = summarize(result.get("samples") or [],
                              errors=result.get("errors", 0))
            endpoints[spec.key] = {
                "label": spec.label, "kind": spec.kind, "url": spec.url,
                "reachable": True,
                "reason": result.get("reason"),
                "samples_requested": samples,
                "samples_collected": stats["count"],
                "warmup_discarded": warmup,
                "negotiated": result.get("negotiated"),
                "unsolicited_frames": result.get("unsolicited_frames", 0),
                "status_counts": result.get("status_counts", {}),
                "auth_or_error_status": result.get("auth_or_error_status", False),
                **stats,
            }
        else:
            endpoints[spec.key] = {
                "label": spec.label, "kind": spec.kind, "url": spec.url,
                "reachable": False, "reason": result.get("reason"),
                "samples_requested": samples, "samples_collected": 0,
                "warmup_discarded": warmup,
                "count": 0, "errors": result.get("errors", 1),
                "min_ms": None, "p50_ms": None, "p95_ms": None, "p99_ms": None,
                "max_ms": None, "jitter_ms": None,
            }
    node: Dict = {"region_label": region_label, "endpoints": endpoints}
    if meta:
        node["meta"] = meta
    cls = composite_latency_score(node)
    node.update(cls)
    node["feed_rtt_p95_ms"] = feed_rtt_p95(node)
    ws_keys = [k for k in endpoints if endpoints[k]["kind"] == "ws"]
    bounded = [k for k in ws_keys
               if endpoints[k]["reachable"]
               and endpoints[k]["samples_collected"] < samples]
    if bounded:
        node["ws_note"] = ("WS endpoints reported the number of ping/pong "
                           "samples actually collected (bounded frames); "
                           "see samples_collected per endpoint")
    return node


def load_dotenv(path: Path) -> Dict[str, str]:
    values: Dict[str, str] = {}
    if not path.exists():
        return values
    for line in path.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, val = line.split("=", 1)
        values[key.strip()] = val.strip().strip('"').strip("'")
    return values


def redstone_ws_url(env: Dict[str, str]) -> Tuple[str, str]:
    url = env.get("REDSTONE_WS_URL")
    if url:
        return url, "env REDSTONE_WS_URL"
    provider = env.get("ORACLE_FEED_PROVIDER", "")
    if provider and provider not in ("redstone_live", "redstone"):
        return "", f"ORACLE_FEED_PROVIDER={provider} has no benchmark endpoint"
    return REDSTONE_WS_DEFAULT, "default REDSTONE_WS_URL (binance_feed.py:263)"


def endpoints_from_env(env: Dict[str, str]) -> Tuple[List[EndpointSpec], str]:
    """Endpoint list with the RedStone URL resolved from .env, plus its source."""
    url, source = redstone_ws_url(env)
    specs = [spec if spec.key != "redstone_ws" else
             dataclasses.replace(spec, url=url) for spec in default_endpoints()]
    return specs, source


def detect_region(env: Dict[str, str]) -> Tuple[str, str, str, str]:
    """(region_label, canonical_region, availability_domain, source)."""
    import urllib.request
    try:
        with urllib.request.urlopen(
                "http://169.254.169.254/opc/v1/instance/", timeout=3.0) as resp:
            data = json.loads(resp.read().decode())
        canonical = str(data.get("canonicalRegionName", ""))
        ad = str(data.get("availabilityDomain", ""))
        label = REGION_LABELS.get(canonical)
        if label:
            return label, canonical, ad, "oci-metadata"
        return "UNKNOWN", canonical, ad, "oci-metadata-unmapped"
    except Exception as exc:  # noqa: BLE001 - metadata absent off-OCI
        return "UNKNOWN", "", "", f"oci-metadata-unavailable: {type(exc).__name__}"


# --------------------------------------------------------- inter-node UDP RTT
UDP_ECHO_PORT = 41234


async def udp_echo_server(port: int, seconds: float) -> None:
    loop = asyncio.get_running_loop()

    class _Echo(asyncio.DatagramProtocol):
        def connection_made(self, transport):
            self.transport = transport

        def datagram_received(self, data, addr):
            self.transport.sendto(data, addr)

    transport, _ = await loop.create_datagram_endpoint(
        _Echo, local_addr=("0.0.0.0", port))
    stop = loop.time() + seconds
    try:
        while loop.time() < stop:
            await asyncio.sleep(0.2)
    finally:
        transport.close()


async def udp_probe(host: str, port: int, samples: int,
                    wait_s: float = 1.0) -> Dict:
    loop = asyncio.get_running_loop()
    got: List[float] = []
    errors = 0

    class _Client(asyncio.DatagramProtocol):
        def datagram_received(self, data, addr):
            nonlocal sent_at
            if sent_at is not None:
                got.append((time.perf_counter() - sent_at) * 1000.0)
                sent_at = None

        def error_received(self, exc):
            nonlocal errors
            errors += 1

    transport, _ = await loop.create_datagram_endpoint(
        _Client, remote_addr=(host, port))
    try:
        for _ in range(samples):
            sent_at = time.perf_counter()
            transport.sendto(b"hb-bench")
            await asyncio.sleep(wait_s / 2)
            deadline = loop.time() + wait_s
            while sent_at is not None and loop.time() < deadline:
                await asyncio.sleep(0.005)
    finally:
        transport.close()
    return summarize(got, errors)


async def _ssh_json(argv_tail: List[str], timeout: float = 600.0) -> Dict:
    source = Path(__file__).read_text()
    proc = await asyncio.create_subprocess_exec(
        "ssh", *argv_tail, "python3", "-",
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE)
    try:
        out, err = await asyncio.wait_for(
            proc.communicate(source.encode()), timeout=timeout)
    except asyncio.TimeoutError:
        proc.kill()
        return {"error": "ssh timeout"}
    text = out.decode(errors="replace")
    start = text.find("{")
    if start < 0:
        return {"error": f"no JSON: {err.decode(errors='replace')[-300:]}"}
    try:
        return json.loads(text[start:text.rfind("}") + 1])
    except json.JSONDecodeError as exc:
        return {"error": f"bad JSON: {exc}"}


def ssh_peer_targets(env: Dict[str, str]) -> Dict[str, str]:
    targets = {}
    alias = {"USEAST": "USEAST_COLO", "PHX": "PHOENIX"}
    for label in ("ASHBURN", "PHX", "USEAST"):
        target = env.get(f"BENCH_SSH_{label}") or env.get(
            f"BENCH_SSH_{alias.get(label, label)}")
        if target:
            targets[label] = target
    return targets


async def run_ssh_peer(label: str, target: str, samples: int,
                       warmup: int) -> Dict:
    node = await _ssh_json([target, "python3", "-", "--region-name",
                            label, "--samples", str(samples),
                            "--warmup", str(warmup), "--json-only"])
    if "error" in node or "region_label" not in node:
        return {"region_label": label, "benchmark_error": node.get("error"),
                "ssh_target": target, "endpoints": {}}
    node["ssh_target"] = target
    node.update(composite_latency_score(node))
    node["feed_rtt_p95_ms"] = feed_rtt_p95(node)
    return node


def _host_of(target: str) -> str:
    return target.split("@")[-1].strip()


async def measure_inter_node(targets: Dict[str, str], samples: int,
                             local_label: str) -> Dict[str, Dict]:
    """UDP RTT between every pair of reachable nodes (local + ssh peers).

    A pair involving the local node is probed from here; a peer<->peer pair is
    probed from one of its own endpoints over ssh. Unreachable pairs are
    recorded as unreachable, never guessed.
    """
    labels = list(targets.keys())
    matrix: Dict[str, Dict] = {}
    echo_procs: Dict[str, asyncio.subprocess.Process] = {}

    async def start_echo(target: str) -> None:
        proc = await asyncio.create_subprocess_exec(
            "ssh", target, "python3", "-", "--udp-echo",
            "--port", str(UDP_ECHO_PORT), "--seconds", "90",
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL)
        echo_procs[target] = proc
        await asyncio.sleep(1.0)

    for i, a in enumerate(labels):
        for b in labels[i + 1:]:
            pair = f"{a}<->{b}"
            try:
                if a not in echo_procs:
                    await start_echo(targets[a])
                if b not in echo_procs:
                    await start_echo(targets[b])
                if local_label in (a, b):
                    stats = await udp_probe(_host_of(targets[b]),
                                            UDP_ECHO_PORT, samples)
                    runner = "local"
                else:
                    stats = await _ssh_json(["ssh", targets[a], "python3", "-",
                                             "--udp-probe", "--host",
                                             _host_of(targets[b]), "--port",
                                             str(UDP_ECHO_PORT), "--samples",
                                             str(samples)])
                    runner = targets[a]
                if stats.get("count"):
                    matrix[pair] = {"reachable": True, "probe_runner": runner,
                                    "method": "udp echo round trip", **stats}
                else:
                    matrix[pair] = {"reachable": False, "probe_runner": runner,
                                    "reason": "no UDP echo replies", "count": 0,
                                    "p50_ms": None, "p95_ms": None,
                                    "p99_ms": None}
            except Exception as exc:  # noqa: BLE001 - recorded, never guessed
                matrix[pair] = {"reachable": False,
                                "reason": f"{type(exc).__name__}: {exc}",
                                "count": 0, "p50_ms": None, "p95_ms": None,
                                "p99_ms": None}
    for proc in echo_procs.values():
        proc.kill()
    return matrix


def ingest_peer_reports(directory: Path) -> List[Dict]:
    """Node reports dropped into benchmarks/ by peers (never written by us)."""
    nodes = []
    if not directory.exists():
        return nodes
    for path in sorted(directory.glob("*.json")):
        if path.name == MATRIX_PATH.name:
            continue
        try:
            data = json.loads(path.read_text())
        except (OSError, json.JSONDecodeError):
            continue
        if not isinstance(data, dict) or data.get("schema") != SCHEMA:
            continue
        node = data.get("node")
        if isinstance(node, dict) and node.get("region_label"):
            node = dict(node)
            node["peer_report"] = path.name
            node.update(composite_latency_score(node))
            node["feed_rtt_p95_ms"] = feed_rtt_p95(node)
            nodes.append(node)
    return nodes


# ------------------------------------------------------------------- reporting
def _fmt(value: Optional[float], width: int = 8) -> str:
    return f"{value:>{width}.2f}" if value is not None else f"{'-':>{width}}"


def print_ranking(nodes: List[Dict], decision: Dict, matrix_path: Path) -> None:
    print(f"\n=== Composite Latency Score ranking (matrix: {matrix_path}) ===")
    header = (f"{'REGION':<12}{'KALSHI':>8}{'POLYUS':>8}{'BINANCE':>8}"
              f"{'REDSTONE':>9}{'JIT_PEN':>8}{'CLS':>8}{'FEED':>8}")
    print(header)
    for node in sorted(nodes, key=lambda n: (n.get("cls_ms") is None,
                                             n.get("cls_ms") or 0.0)):
        eps = node.get("endpoints") or {}
        cls = node.get("cls_ms")
        feed = node.get("feed_rtt_p95_ms")
        print(f"{node.get('region_label', '?'):<12}"
              f"{_fmt((eps.get('kalshi_rest') or {}).get('p95_ms'))}"
              f"{_fmt((eps.get('polymarket_us_rest') or {}).get('p95_ms'))}"
              f"{_fmt((eps.get('binance_us_rest') or {}).get('p95_ms'))}"
              f"{_fmt((eps.get('redstone_ws') or {}).get('p95_ms'))}"
              f"{_fmt(node.get('jitter_penalty_ms'))}"
              f"{_fmt(cls)}{_fmt(feed)}")
    for node in nodes:
        for key, ep in (node.get("endpoints") or {}).items():
            if not ep.get("reachable"):
                print(f"  unreachable: {node['region_label']}/{key} "
                      f"{ep.get('url')} -> {ep.get('reason')}")
    primary = decision.get("primary_exec_region")
    print(f"\nPRIMARY_EXEC_REGION={primary} "
          f"tie_breaker_applied={decision.get('tie_breaker_applied')}")
    print(f"SPLIT_FEED_RELAY_ENABLED={decision.get('split_feed_relay_enabled')} "
          f"({decision.get('split_feed_relay_reason')})")
    for rank in decision.get("ranking", []):
        print(f"  rank {rank['region_label']}: CLS={rank['cls_ms']}ms")


async def run_benchmark(args) -> int:
    env = dict(load_dotenv(HB_ROOT / ".env"))
    for key in list(env):
        if key in os.environ:
            env[key] = os.environ[key]
    for key, val in os.environ.items():
        if key.startswith(("BENCH_SSH_", "REDSTONE_", "ORACLE_FEED")) \
                and key not in env:
            env[key] = val
    label, canonical, ad, source = detect_region(env)
    if args.region:
        label, source = args.region, "--region flag"
    specs, redstone_source = endpoints_from_env(env)
    samples = QUICK_SAMPLES if args.quick else args.samples
    local = await benchmark_node(
        label, specs, args.warmup, samples,
        meta={"host": _hostname(), "canonical_region": canonical,
              "availability_domain": ad, "region_source": source,
              "redstone_endpoint_source": redstone_source,
              "samples_requested": samples, "warmup_discarded": args.warmup})
    nodes = [local]
    targets = ssh_peer_targets(env)
    inter: Dict[str, Dict] = {}
    peers: List[str] = []
    if not args.no_peers and targets:
        results = await asyncio.gather(*[
            run_ssh_peer(peer_label, target, samples, args.warmup)
            for peer_label, target in targets.items()])
        for node in results:
            if node.get("benchmark_error"):
                print(f"peer {node['region_label']} failed: "
                      f"{node['benchmark_error']}", file=sys.stderr)
                continue
            peers.append(node["region_label"])
            nodes.append(node)
        inter = await measure_inter_node(targets, samples, local_label=label)
    else:
        # No peer is reachable from here: every directive pair is recorded as
        # unmeasured with its reason (directive C 2.1: never guess).
        for pair in DIRECTIVE_PAIRS:
            inter[pair] = {"reachable": False,
                           "reason": "peer not configured "
                                     "(BENCH_SSH_* absent, --no-peers)",
                           "count": 0, "p50_ms": None, "p95_ms": None,
                           "p99_ms": None}
    for node in ingest_peer_reports(BENCH_DIR):
        if node["region_label"] not in [n["region_label"] for n in nodes]:
            nodes.append(node)
    decision = decide_regions(nodes, inter)
    primary_node = next((n for n in nodes
                         if n.get("region_label") ==
                         decision.get("primary_exec_region")), None)
    primary_cls = primary_node.get("cls_ms") if primary_node else None
    profile = region_profile(decision.get("primary_exec_region"), primary_cls)
    matrix = {
        "schema": SCHEMA,
        "version": 1,
        "generated_at_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "git_head": _git_head(),
        "samples_requested": samples,
        "warmup_discarded": args.warmup,
        "quick_run": bool(args.quick),
        "local_node": local,
        "inter_node_rtt_ms": inter,
        "nodes": nodes,
        "decision": decision,
        "region_profile_recommended": profile,
        "methodology_notes": [
            "CLS weights: kalshi 0.35, polymarket_us 0.35, binance_us 0.20, "
            "redstone 0.10 (directive C 2.2), each input is the endpoint p95 "
            "RTT over a warmed persistent connection.",
            "CLS inputs: kalshi_rest, polymarket_us_rest, binance_us_rest, "
            "redstone_ws; the WS endpoints are recorded as supplementary "
            "data (ping/pong RTT, bounded frames).",
            "ws_note: WS endpoints report samples_collected actually "
            "collected; a bounded frame count is stated, never assumed.",
            "unreachable endpoints carry a reason and never 0.0 ms.",
            "RedStone endpoint: " + redstone_source,
        ],
    }
    if args.json_only:
        print(json.dumps(local))
        return 0
    BENCH_DIR.mkdir(parents=True, exist_ok=True)
    MATRIX_PATH.write_text(json.dumps(matrix, indent=2, sort_keys=True) + "\n")
    print_ranking(nodes, decision, MATRIX_PATH)
    return 0


def _hostname() -> str:
    try:
        return os.uname().nodename
    except AttributeError:
        return "unknown"


def _git_head() -> Optional[str]:
    try:
        out = subprocess.run(["git", "-C", str(HB_ROOT), "rev-parse", "HEAD"],
                             capture_output=True, timeout=10)
        return out.stdout.decode().strip() or None
    except Exception:  # noqa: BLE001
        return None


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="Directive C 2.1 multi-region latency benchmark")
    parser.add_argument("--samples", type=int, default=SAMPLES_DEFAULT)
    parser.add_argument("--warmup", type=int, default=WARMUP_DEFAULT)
    parser.add_argument("--quick", action="store_true",
                        help=f"smoke run with {QUICK_SAMPLES} samples")
    parser.add_argument("--region", help="force this node's region label")
    parser.add_argument("--no-peers", action="store_true",
                        help="skip BENCH_SSH_* peers and benchmarks/ ingestion")
    parser.add_argument("--json-only", action="store_true",
                        help="print this node's report and exit (remote mode)")
    parser.add_argument("--udp-echo", action="store_true",
                        help="run a UDP echo server (remote helper)")
    parser.add_argument("--udp-probe", action="store_true",
                        help="measure UDP RTT to --host:--port (helper)")
    parser.add_argument("--host")
    parser.add_argument("--port", type=int, default=UDP_ECHO_PORT)
    parser.add_argument("--seconds", type=float, default=90.0)
    args = parser.parse_args(argv)

    if args.udp_echo:
        asyncio.run(udp_echo_server(args.port, args.seconds))
        return 0
    if args.udp_probe:
        stats = asyncio.run(udp_probe(args.host, args.port, args.samples))
        print(json.dumps(stats))
        return 0
    return asyncio.run(run_benchmark(args))


if __name__ == "__main__":
    sys.exit(main())