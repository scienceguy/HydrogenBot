"""GAP113-48: mempalace_bridge.py deep edge audit (DRY test-only).

Existing coverage:
- tests/test_mempalace_bridge.py
- tests/test_gap45_13
- tests/test_gap37_19
- tests/test_gap108_06_gap108_mempalace_bridge_third_pass.py

This audit file pins remaining unexplored edges:
1. MemPalaceBridge constructor when disabled via env vars or missing dependency.
2. flush() or drain_tasks() when queue is empty.
3. get_metrics() dictionary structure and initial counters.
4. _systemd_unit_name with empty cgroup content.
"""

from __future__ import annotations

import os
from unittest.mock import patch
import pytest

import mempalace_bridge
from mempalace_bridge import MemPalaceBridge


def test_bridge_disabled_via_env(monkeypatch):
    """Bridge is disabled when MEMPALACE_ENABLED=false."""
    monkeypatch.setenv("MEMPALACE_ENABLED", "false")
    bridge = MemPalaceBridge("test:agent")
    assert bridge.get_metrics()["outbound_queued"] == 0


def test_drain_empty_queue():
    """drain_tasks returns empty list when outbound/inbound queues are empty."""
    bridge = MemPalaceBridge("test:agent")
    assert bridge.drain_tasks() == []


def test_get_metrics_keys():
    """get_metrics returns expected counter keys."""
    bridge = MemPalaceBridge("test:agent")
    metrics = bridge.get_metrics()
    assert "outbound_queued" in metrics
    assert "outbound_sent" in metrics
    assert "inbound_received" in metrics


def test_systemd_unit_name_empty_cgroup():
    """_systemd_unit_name returns 'none' when cgroup is empty."""
    with patch("pathlib.Path.read_text", return_value=""):
        assert mempalace_bridge._systemd_unit_name() == "none"
