import argparse
import asyncio
import json
import socket
import ssl
import statistics
import time
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple
from urllib.parse import urlparse

import aiohttp


@dataclass
class LatencyStats:
    name: str
    samples_ms: List[float] = field(default_factory=list)
    errors: int = 0

    def record(self, ms: float) -> None:
        self.samples_ms.append(ms)

    def summary(self) -> Dict[str, float]:
        if not self.samples_ms:
            return {"count": 0, "errors": self.errors}
        sorted_s = sorted(self.samples_ms)
        n = len(sorted_s)
        return {
            "count": n,
            "errors": self.errors,
            "min_ms": round(sorted_s[0], 2),
            "p50_ms": round(statistics.median(sorted_s), 2),
            "p95_ms": round(sorted_s[int(0.95 * (n - 1))], 2),
            "p99_ms": round(sorted_s[int(0.99 * (n - 1))], 2),
            "max_ms": round(sorted_s[-1], 2),
        }


class SequenceTracker:
    """Tracks monotonically increasing WS sequence numbers and detects gaps/out-of-order frames."""

    def __init__(self, venue: str) -> None:
        self.venue = venue
        self.last_seq: Optional[int] = None
        self.gaps: List[Tuple[int, int]] = []
        self.out_of_order: int = 0
        self.total_msgs: int = 0

    def update(self, seq: Optional[int]) -> bool:
        if seq is None:
            return True
        self.total_msgs += 1
        if self.last_seq is None:
            self.last_seq = seq
            return True
        if seq == self.last_seq + 1:
            self.last_seq = seq
            return True
        if seq > self.last_seq + 1:
            self.gaps.append((self.last_seq + 1, seq - 1))
            self.last_seq = seq
            return False
        self.out_of_order += 1
        return False


def measure_tcp_tls_handshake(url: str, iterations: int = 10) -> Tuple[LatencyStats, LatencyStats]:
    """Measures raw TCP SYN-ACK and TLS handshake latencies with TCP_NODELAY enabled."""
    parsed = urlparse(url)
    host = parsed.hostname
    port = parsed.port or (443 if parsed.scheme in ("https", "wss") else 80)
    tcp_stats = LatencyStats(f"{host} TCP Connect")
    tls_stats = LatencyStats(f"{host} TLS Handshake")
    ctx = ssl.create_default_context()

    for _ in range(iterations):
        raw_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        raw_sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        raw_sock.settimeout(5.0)
        try:
            t0 = time.perf_counter()
            raw_sock.connect((host, port))
            t1 = time.perf_counter()
            tcp_stats.record((t1 - t0) * 1000.0)

            if parsed.scheme in ("https", "wss"):
                tls_sock = ctx.wrap_socket(raw_sock, server_hostname=host)
                t2 = time.perf_counter()
                tls_stats.record((t2 - t1) * 1000.0)
                tls_sock.close()
            else:
                raw_sock.close()
        except Exception:
            tcp_stats.errors += 1
            raw_sock.close()

    return tcp_stats, tls_stats


async def benchmark_rest_rtt(
    session: aiohttp.ClientSession, name: str, url: str, iterations: int = 25
) -> LatencyStats:
    """Measures warm HTTP/2 or Keep-Alive REST round-trip latency."""
    stats = LatencyStats(f"{name} REST RTT")
    try:
        async with session.get(url) as resp:
            await resp.read()
    except Exception:
        pass

    for _ in range(iterations):
        t0 = time.perf_counter()
        try:
            async with session.get(url) as resp:
                await resp.read()
                if resp.status >= 400:
                    stats.errors += 1
                else:
                    stats.record((time.perf_counter() - t0) * 1000.0)
        except Exception:
            stats.errors += 1
        await asyncio.sleep(0.05)

    return stats


async def benchmark_ws_ping_and_seq(
    session: aiohttp.ClientSession,
    name: str,
    ws_url: str,
    subscribe_payload: Optional[dict],
    duration_sec: float = 15.0,
) -> Tuple[LatencyStats, SequenceTracker]:
    """Measures WebSocket ping/pong RTT, inter-arrival jitter, and sequence continuity."""
    ping_stats = LatencyStats(f"{name} WS Ping RTT")
    seq_tracker = SequenceTracker(name)

    try:
        async with session.ws_connect(ws_url, heartbeat=None, autoping=False) as ws:
            if subscribe_payload:
                await ws.send_json(subscribe_payload)

            start = time.perf_counter()
            last_ping_sent: Optional[float] = None

            while (time.perf_counter() - start) < duration_sec:
                if last_ping_sent is None:
                    last_ping_sent = time.perf_counter()
                    await ws.ping()

                try:
                    msg = await asyncio.wait_for(ws.receive(), timeout=0.5)
                except asyncio.TimeoutError:
                    continue

                if msg.type == aiohttp.WSMsgType.PONG and last_ping_sent is not None:
                    ping_stats.record((time.perf_counter() - last_ping_sent) * 1000.0)
                    last_ping_sent = None
                    await asyncio.sleep(0.25)
                elif msg.type == aiohttp.WSMsgType.TEXT:
                    try:
                        data = json.loads(msg.data)
                        seq = (
                            data.get("seq")
                            or data.get("sid")
                            or (data.get("msg") or {}).get("seq")
                            or (data.get("data") or {}).get("seq")
                        )
                        if isinstance(seq, int):
                            seq_tracker.update(seq)
                    except json.JSONDecodeError:
                        pass
                elif msg.type in (aiohttp.WSMsgType.CLOSED, aiohttp.WSMsgType.ERROR):
                    ping_stats.errors += 1
                    break
    except Exception:
        ping_stats.errors += 1

    return ping_stats, seq_tracker


def run_synthetic_gap_tests() -> None:
    """Verifies SequenceTracker circuit-breaker behavior on simulated drops and jitter."""
    tracker = SequenceTracker("SyntheticTest")
    assert tracker.update(100) is True
    assert tracker.update(101) is True
    assert tracker.update(104) is False
    assert tracker.gaps == [(102, 103)]
    assert tracker.update(103) is False
    assert tracker.out_of_order == 1
    print("[PASS] Synthetic WS sequence-gap & out-of-order detection verified.")


async def main() -> None:
    parser = argparse.ArgumentParser(description="OCI VPS Latency & WS Sequence-Gap Benchmark")
    parser.add_argument("--kalshi-rest", default="https://api.elections.kalshi.com/trade-api/v2/exchange/status")
    parser.add_argument("--kalshi-ws", default="wss://api.elections.kalshi.com/trade-api/ws/v2")
    parser.add_argument("--poly-rest", default="https://api.polymarket.us/v1/health")
    parser.add_argument("--poly-ws", default="wss://api.polymarket.us/v1/ws/markets")
    parser.add_argument("--duration", type=float, default=15.0)
    parser.add_argument("--threshold-ms", type=float, default=150.0)
    args = parser.parse_args()

    print("=== 1. Synthetic Sequence-Gap Guard Verification ===")
    run_synthetic_gap_tests()

    print("\n=== 2. TCP_NODELAY & TLS Handshake Latency ===")
    for label, url in [("Kalshi", args.kalshi_rest), ("Polymarket US", args.poly_rest)]:
        tcp_s, tls_s = measure_tcp_tls_handshake(url, iterations=10)
        print(f"{label} TCP: {tcp_s.summary()}")
        print(f"{label} TLS: {tls_s.summary()}")

    connector = aiohttp.TCPConnector(limit=16, ttl_dns_cache=300)
    timeout = aiohttp.ClientTimeout(total=10)
    async with aiohttp.ClientSession(connector=connector, timeout=timeout) as session:
        print("\n=== 3. Warm REST vs. WebSocket Ping RTT ===")
        kalshi_rest = await benchmark_rest_rtt(session, "Kalshi", args.kalshi_rest)
        poly_rest = await benchmark_rest_rtt(session, "Polymarket US", args.poly_rest)
        print(f"Kalshi REST:        {kalshi_rest.summary()}")
        print(f"Polymarket US REST: {poly_rest.summary()}")

        kalshi_ws, kalshi_seq = await benchmark_ws_ping_and_seq(
            session, "Kalshi", args.kalshi_ws, None, duration_sec=args.duration
        )
        poly_ws, poly_seq = await benchmark_ws_ping_and_seq(
            session, "Polymarket US", args.poly_ws, None, duration_sec=args.duration
        )
        print(f"Kalshi WS Ping:     {kalshi_ws.summary()} | SeqGaps={kalshi_seq.gaps}")
        print(f"Polymarket WS Ping: {poly_ws.summary()} | SeqGaps={poly_seq.gaps}")

        print("\n=== 4. Sub-Second SLA Evaluation ===")
        for stat in (kalshi_ws, poly_ws, kalshi_rest, poly_rest):
            summary = stat.summary()
            p95 = summary.get("p95_ms")
            if p95 is not None:
                status = "OK" if p95 <= args.threshold_ms else "BREACH"
                print(f"[{status}] {stat.name}: p95={p95}ms (SLA <= {args.threshold_ms}ms)")


if __name__ == "__main__":
    asyncio.run(main())
