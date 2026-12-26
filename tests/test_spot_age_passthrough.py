"""spot_with_age returns (price, age_seconds) - callers must pass the age
through, never re-derive it from time.monotonic() (double conversion made the
tick-bus branch return huge ages / dead code via swallowed NameError).

Regression for the 2026-12-13 gate5 spot-age repair (ledger 138).
"""

import pytest
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import crossvenue_edge
import gates


@pytest.fixture(autouse=True)
def _no_shm(monkeypatch):
    monkeypatch.setattr(gates, "SHM_SPOT_AVAILABLE", False)
    gates._spot_cache.clear()
    gates._spot_cache_cb.clear()
    yield
    gates._spot_cache.clear()
    gates._spot_cache_cb.clear()


class FakeBus:
    def __init__(self, price, age):
        self._p, self._a = price, age
        self.symbols = []

    def spot_with_age(self, symbol):
        self.symbols.append(symbol)
        return self._p, self._a


def _patch_gates(monkeypatch, bus):
    monkeypatch.setattr(gates, "TICK_BUS_AVAILABLE", True)
    monkeypatch.setattr(gates, "tick_bus", bus)


def test_gates_spot_with_age_passes_tick_bus_age_through(monkeypatch):
    bus = FakeBus(50000.0, 0.2)
    _patch_gates(monkeypatch, bus)
    price, age = gates.spot_with_age("BTC")
    assert bus.symbols == ["BTC"]
    assert price == 50000.0
    # The tick bus age must arrive unchanged, not monotonic-derived (~uptime).
    assert age == 0.2


def test_gates_spot_with_age_none_age_passes_through(monkeypatch):
    _patch_gates(monkeypatch, FakeBus(50000.0, None))
    price, age = gates.spot_with_age("BTCUSDT")
    assert price == 50000.0
    assert age is None


def test_crossvenue_get_spot_with_age_passes_age_through(monkeypatch):
    bus = FakeBus(50000.0, 0.3)
    monkeypatch.setattr(crossvenue_edge, "TICK_BUS_AVAILABLE", True)
    monkeypatch.setattr(crossvenue_edge, "tick_bus", bus)
    price, age = crossvenue_edge.get_spot_with_age("BTC")
    assert bus.symbols == ["BTC"]
    assert price == 50000.0
    assert age == 0.3


def test_crossvenue_get_spot_with_age_stale_tick_fails_closed(monkeypatch):
    # A tick bus age of 999s is far past max_age_s=1.5: (None, age), and the
    # age must be 999.0, not monotonic()-999.
    monkeypatch.setattr(crossvenue_edge, "TICK_BUS_AVAILABLE", True)
    monkeypatch.setattr(crossvenue_edge, "tick_bus", FakeBus(50000.0, 999.0))
    price, age = crossvenue_edge.get_spot_with_age("BTC")
    assert price is None
    assert age == 999.0
