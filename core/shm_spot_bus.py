"""Zero-Copy Shared-Memory Spot Bus for CF Benchmarks RTI indices.

Provides sub-millisecond read/write access to spot prices and trailing averages
via /dev/shm ring buffer with seqlock synchronization.
"""

import ctypes
import mmap
import os
import time
from dataclasses import dataclass
from typing import Optional

SHM_PATH = "/dev/shm/hbot_cfb_spot"
NUM_SLOTS = 16
MAGIC = 0x48424F5443464231  # "HBOTCFB1"

INDEX_SLOTS = {
    "BRTI": 0,
    "ETHUSD_RTI": 1,
    "SOLUSD_RTI": 2,
    "XRPUSD_RTI": 3,
    "DOGEUSD_RTI": 4,
}


class SpotSlotStruct(ctypes.Structure):
    _pack_ = 1
    _fields_ = [
        ("seq_lock", ctypes.c_uint64),       # odd = write in progress, even = committed
        ("source_ts_ms", ctypes.c_int64),    # CF Benchmarks UTC timestamp (ms)
        ("recv_mono_ns", ctypes.c_int64),    # OCI time.monotonic_ns() on socket read
        ("spot_price_e8", ctypes.c_int64),   # Spot USD * 1e8
        ("avg_60s_e8", ctypes.c_int64),      # 60s rolling average USD * 1e8
        ("avg_15m_60s_e8", ctypes.c_int64),  # 15m trailing 60s window USD * 1e8
        ("ws_seq", ctypes.c_uint64),         # Kalshi WS sequence counter
        ("flags", ctypes.c_uint32),          # bit 0: valid, bit 1: degraded/seq_gap
        ("reserved", ctypes.c_uint32),
    ]


class ShmHeaderStruct(ctypes.Structure):
    _pack_ = 1
    _fields_ = [
        ("magic", ctypes.c_uint64),
        ("version", ctypes.c_uint32),
        ("num_slots", ctypes.c_uint32),
        ("slots", SpotSlotStruct * NUM_SLOTS),
    ]


@dataclass(slots=True)
class SpotSnapshot:
    index_id: str
    source_ts_ms: int
    recv_mono_ns: int
    spot_usd: float
    avg_60s_usd: float
    avg_15m_60s_usd: float
    ws_seq: int
    degraded: bool
    age_ms: float


class ShmSpotBus:
    FLAG_VALID = 1 << 0
    FLAG_DEGRADED = 1 << 1

    def __init__(self, path: str = SHM_PATH, create: bool = False) -> None:
        self.path = path
        size = ctypes.sizeof(ShmHeaderStruct)
        flags = os.O_RDWR | (os.O_CREAT if create else 0)
        self._fd = os.open(path, flags, 0o660)
        if create:
            os.ftruncate(self._fd, size)
        self._mm = mmap.mmap(self._fd, size, mmap.MAP_SHARED, mmap.PROT_READ | mmap.PROT_WRITE)
        self._hdr = ShmHeaderStruct.from_buffer(self._mm)
        if create and self._hdr.magic != MAGIC:
            self._hdr.magic = MAGIC
            self._hdr.version = 1
            self._hdr.num_slots = NUM_SLOTS

    def write_slot(
        self,
        slot_id: int,
        source_ts_ms: int,
        recv_mono_ns: int,
        spot_usd: float,
        avg_60s_usd: float,
        avg_15m_60s_usd: float,
        ws_seq: int,
        degraded: bool = False,
    ) -> None:
        slot = self._hdr.slots[slot_id]
        seq = slot.seq_lock
        if seq & 1:
            seq += 1
        slot.seq_lock = seq + 1  # Begin write (odd)

        slot.source_ts_ms = source_ts_ms
        slot.recv_mono_ns = recv_mono_ns
        slot.spot_price_e8 = int(round(spot_usd * 1e8))
        slot.avg_60s_e8 = int(round(avg_60s_usd * 1e8))
        slot.avg_15m_60s_e8 = int(round(avg_15m_60s_usd * 1e8))
        slot.ws_seq = ws_seq
        slot.flags = self.FLAG_VALID | (self.FLAG_DEGRADED if degraded else 0)

        slot.seq_lock = seq + 2  # Commit write (even)

    def set_degraded(self, slot_id: int, degraded: bool) -> None:
        slot = self._hdr.slots[slot_id]
        seq = slot.seq_lock
        if seq & 1:
            seq += 1
        slot.seq_lock = seq + 1
        if degraded:
            slot.flags |= self.FLAG_DEGRADED
        else:
            slot.flags &= ~self.FLAG_DEGRADED
        slot.seq_lock = seq + 2

    def read_slot(self, index_id: str, max_age_ms: float = 450.0) -> Optional[SpotSnapshot]:
        slot_id = INDEX_SLOTS.get(index_id)
        if slot_id is None or self._hdr.magic != MAGIC:
            return None
        slot = self._hdr.slots[slot_id]

        for _ in range(8):
            seq1 = slot.seq_lock
            if seq1 & 1:
                continue
            flags = slot.flags
            if not (flags & self.FLAG_VALID):
                return None
            source_ts_ms = slot.source_ts_ms
            recv_mono_ns = slot.recv_mono_ns
            spot_e8 = slot.spot_price_e8
            avg60_e8 = slot.avg_60s_e8
            avg15m_e8 = slot.avg_15m_60s_e8
            ws_seq = slot.ws_seq
            seq2 = slot.seq_lock
            if seq1 == seq2:
                now_ms = time.time() * 1000.0
                age_ms = now_ms - source_ts_ms
                degraded = bool(flags & self.FLAG_DEGRADED) or (age_ms > max_age_ms)
                return SpotSnapshot(
                    index_id=index_id,
                    source_ts_ms=source_ts_ms,
                    recv_mono_ns=recv_mono_ns,
                    spot_usd=spot_e8 * 1e-8,
                    avg_60s_usd=avg60_e8 * 1e-8,
                    avg_15m_60s_usd=avg15m_e8 * 1e-8,
                    ws_seq=ws_seq,
                    degraded=degraded,
                    age_ms=age_ms,
                )
        return None

    def close(self) -> None:
        # Release the ctypes structure that references the mmap buffer before
        # closing it, otherwise mmap.close() raises BufferError
        # ("cannot close exported pointers exist").
        self._hdr = None
        self._mm.close()
        os.close(self._fd)