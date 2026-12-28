"""Dual-Channel CF Benchmarks WebSocket Client & Cold-Start Seeder.

Maintains 5Hz + 1Hz Kalshi WebSocket connections for BRTI/ETHUSD/SOLUSD/XRPUSD/DOGEUSD RTI,
writes packed binary structs to /dev/shm shared memory for zero-copy access by
HydrogenBot strategy workers.
"""

import asyncio
import base64
import os
import socket
import sys
import time
from collections import deque
from datetime import datetime, timezone
from pathlib import Path
from typing import Deque, Dict, Tuple

# Ensure the HydrogenBot root is on sys.path so `core.shm_spot_bus` resolves
# when this script is executed directly (e.g. via systemd).
_ROOT = Path(__file__).resolve().parents[1]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

import aiohttp
import orjson
import uvloop
import websockets
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding

from core.shm_spot_bus import INDEX_SLOTS, ShmSpotBus

KALSHI_WS_URL = os.getenv("KALSHI_WS_URL", "wss://external-api-ws.kalshi.com/trade-api/ws/v2")
KALSHI_REST_BASE = os.getenv("KALSHI_REST_BASE", "https://api.elections.kalshi.com")
KALSHI_KEY_ID = os.environ.get("KALSHI_KEY_ID", "")
_KALSHI_KEY_ID_FILE = os.environ.get("KALSHI_KEY_ID_FILE", "")
if _KALSHI_KEY_ID_FILE:
    try:
        KALSHI_KEY_ID = Path(_KALSHI_KEY_ID_FILE).read_text(encoding="utf-8").strip()
    except OSError:
        pass
KALSHI_KEY_PATH = os.environ.get("KALSHI_PRIVATE_KEY_PATH", "")

FIVE_HZ_INDICES = ["BRTI", "ETHUSD_RTI", "SOLUSD_RTI", "XRPUSD_RTI", "DOGEUSD_RTI"]


def load_private_key(path: str):
    with open(path, "rb") as f:
        return serialization.load_pem_private_key(f.read(), password=None)


def sign_kalshi_request(private_key, timestamp_ms: str, method: str, path_no_query: str) -> str:
    msg = f"{timestamp_ms}{method}{path_no_query}".encode("utf-8")
    sig = private_key.sign(
        msg,
        padding.PSS(mgf=padding.MGF1(hashes.SHA256()), salt_length=padding.PSS.DIGEST_LENGTH),
        hashes.SHA256(),
    )
    return base64.b64encode(sig).decode("ascii")


def build_auth_headers(private_key, method: str, path_no_query: str) -> Dict[str, str]:
    ts_ms = str(int(time.time() * 1000))
    return {
        "KALSHI-ACCESS-KEY": KALSHI_KEY_ID,
        "KALSHI-ACCESS-TIMESTAMP": ts_ms,
        "KALSHI-ACCESS-SIGNATURE": sign_kalshi_request(private_key, ts_ms, method, path_no_query),
    }


class CfbSpotDaemon:
    def __init__(self) -> None:
        self.private_key = load_private_key(KALSHI_KEY_PATH)
        self.bus = ShmSpotBus(create=True)
        # Per-index trailing 120s ring buffer: deque[(source_ts_ms, price_usd)]
        self.ring: Dict[str, Deque[Tuple[int, float]]] = {idx: deque(maxlen=1200) for idx in INDEX_SLOTS}
        self.server_avg_60s: Dict[str, float] = {}
        self.server_avg_15m_60s: Dict[str, float] = {}
        self.last_seq_by_sid: Dict[int, int] = {}

    def _compute_local_60s_avg(self, index_id: str, now_ts_ms: int) -> float:
        buf = self.ring[index_id]
        cutoff = now_ts_ms - 60_000
        while buf and buf[0][0] < cutoff:
            buf.popleft()
        if not buf:
            return 0.0
        return sum(p for _, p in buf) / len(buf)

    async def seed_cold_start(self, session: aiohttp.ClientSession, index_id: str) -> None:
        path = "/trade-api/v2/cfbenchmarks/history/values"
        headers = build_auth_headers(self.private_key, "GET", path)
        iso_ts = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        params = {"id": index_id, "timespan": "HOUR", "timestamp": iso_ts}
        async with session.get(f"{KALSHI_REST_BASE}{path}", headers=headers, params=params, timeout=5) as resp:
            if resp.status != 200:
                return
            data = orjson.loads(await resp.read())
            payload = data.get("payload", data.get("values", []))
            buf = self.ring[index_id]
            buf.clear()
            for item in sorted(payload, key=lambda x: int(x.get("time", 0))):
                ts_ms = int(item["time"])
                val = float(item["value"])
                buf.append((ts_ms, val))
            if buf:
                last_ts, last_val = buf[-1]
                avg60 = self._compute_local_60s_avg(index_id, last_ts)
                self.bus.write_slot(
                    slot_id=INDEX_SLOTS[index_id],
                    source_ts_ms=last_ts,
                    recv_mono_ns=time.monotonic_ns(),
                    spot_usd=last_val,
                    avg_60s_usd=avg60,
                    avg_15m_60s_usd=avg60,
                    ws_seq=0,
                    degraded=False,
                )

    async def bootstrap(self) -> None:
        connector = aiohttp.TCPConnector(ttl_dns_cache=300, keepalive_timeout=60)
        async with aiohttp.ClientSession(connector=connector) as session:
            await asyncio.gather(*(self.seed_cold_start(session, idx) for idx in FIVE_HZ_INDICES))

    async def run(self) -> None:
        await self.bootstrap()
        backoff = 0.25
        while True:
            try:
                ws_headers = build_auth_headers(self.private_key, "GET", "/trade-api/ws/v2")
                async with websockets.connect(
                    KALSHI_WS_URL,
                    additional_headers=ws_headers,
                    compression=None,
                    ping_interval=10,
                    ping_timeout=5,
                    max_queue=2048,
                ) as ws:
                    sock = ws.transport.get_extra_info("socket")
                    if sock is not None:
                        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                        if hasattr(socket, "SO_BUSY_POLL"):
                            sock.setsockopt(socket.SOL_SOCKET, socket.SO_BUSY_POLL, 50)

                    self.last_seq_by_sid.clear()
                    await ws.send(orjson.dumps({
                        "id": 1,
                        "cmd": "subscribe",
                        "params": {"channels": ["cfbenchmarks_value_5hz"], "index_ids": FIVE_HZ_INDICES},
                    }).decode())
                    await ws.send(orjson.dumps({
                        "id": 2,
                        "cmd": "subscribe",
                        "params": {"channels": ["cfbenchmarks_value"], "index_ids": FIVE_HZ_INDICES},
                    }).decode())

                    backoff = 0.25
                    async for raw in ws:
                        recv_ns = time.monotonic_ns()
                        frame = orjson.loads(raw)
                        ftype = frame.get("type")
                        if ftype not in ("cfbenchmarks_value_5hz", "cfbenchmarks_value"):
                            continue

                        sid = frame.get("sid")
                        seq = frame.get("seq")
                        msg = frame.get("msg", {})
                        index_id = msg.get("index_id") or msg.get("id")
                        if index_id not in INDEX_SLOTS:
                            continue

                        slot_id = INDEX_SLOTS[index_id]
                        if sid is not None and seq is not None:
                            prev = self.last_seq_by_sid.get(sid)
                            if prev is not None and seq != prev + 1:
                                self.bus.set_degraded(slot_id, True)
                            else:
                                self.bus.set_degraded(slot_id, False)
                            self.last_seq_by_sid[sid] = seq

                        source_ts_ms = int(msg.get("ts") or msg.get("time") or int(time.time() * 1000))
                        spot_val = float(msg.get("value_usd", msg.get("value", 0)))

                        if ftype == "cfbenchmarks_value":
                            if "avg_60s_data" in msg and msg["avg_60s_data"]:
                                self.server_avg_60s[index_id] = float(msg["avg_60s_data"]["value"])
                            if "last_60s_windowed_average_15min" in msg and msg["last_60s_windowed_average_15min"]:
                                self.server_avg_15m_60s[index_id] = float(
                                    msg["last_60s_windowed_average_15min"]["value"]
                                )

                        self.ring[index_id].append((source_ts_ms, spot_val))
                        local_avg_60s = self._compute_local_60s_avg(index_id, source_ts_ms)
                        avg_60s = self.server_avg_60s.get(index_id, local_avg_60s)
                        avg_15m = self.server_avg_15m_60s.get(index_id, local_avg_60s)

                        now_ms = time.time() * 1000.0
                        degraded = (now_ms - source_ts_ms) > 450.0

                        self.bus.write_slot(
                            slot_id=slot_id,
                            source_ts_ms=source_ts_ms,
                            recv_mono_ns=recv_ns,
                            spot_usd=spot_val,
                            avg_60s_usd=avg_60s,
                            avg_15m_60s_usd=avg_15m,
                            ws_seq=int(seq or 0),
                            degraded=degraded,
                        )
            except Exception:
                for slot_id in INDEX_SLOTS.values():
                    self.bus.set_degraded(slot_id, True)
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2.0, 5.0)


if __name__ == "__main__":
    uvloop.run(CfbSpotDaemon().run())