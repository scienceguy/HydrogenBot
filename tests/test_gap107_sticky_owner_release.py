#!/usr/bin/env python3
"""GAP107-OWN2: Sticky-owner starvation fix for greek_slot_scheduler.py.

Fixes: when tick() requeues an orphaned/stale IN_PROGRESS task, clear owner_agent
when the owner slot is RUNNING on a DIFFERENT task, so any idle slot can take it.
Keep sticky ownership when the owner is idle or still holds the same task.

Fix applied at every requeue/block site:
  * Orphan requeue (IN_PROGRESS but not running on any slot)
  * Stale-heartbeat requeue (heartbeat older than HEARTBEAT_STALE_SEC)
  * Max-requeue blocking path (requeue_count >= MAX_TASK_REQUEUES)

Tests cover:
  * _release_sticky_owner_if_busy_elsewhere: clears owner when owner busy elsewhere,
    keeps sticky when owner idle or holds same task
  * tick() orphan requeue: owner cleared when busy elsewhere, idle slot can take it
  * tick() sticky preserved: owner idle or same task keeps owner_agent
  * End-to-end: requeued task dispatched to previously-starved idle slot

Pure/mocked fixtures, no live network/keys/services.
"""

import sys
import types
from unittest.mock import MagicMock, patch

# Create mock modules BEFORE importing pytest/conftest to avoid import issues
mock_trader = types.ModuleType('trader')
mock_trader.get_state = lambda: None
mock_trader.state = types.SimpleNamespace()
sys.modules['trader'] = mock_trader

mock_binance = types.ModuleType('binance_feed')
mock_binance._ws_prices = {}
sys.modules['binance_feed'] = mock_binance

mock_poly = types.ModuleType('poly_us_trader')
sys.modules['poly_us_trader'] = mock_poly

mock_markout = types.ModuleType('markout_recorder')
sys.modules['markout_recorder'] = mock_markout

mock_n8n_client = types.ModuleType('n8n_client')
mock_n8n_client.execute_webhook = lambda *args, **kwargs: None
mock_n8n_client.OutboxSender = MagicMock()
mock_n8n_client._outbox_stop = MagicMock()
mock_n8n_client._outbox_stop.set = MagicMock()
mock_n8n_client._telemetry_pending = MagicMock()
mock_n8n_client._telemetry_pending.clear = MagicMock()
sys.modules['n8n_client'] = mock_n8n_client

mock_n8n_webhook_auth = types.ModuleType('n8n_webhook_auth')
mock_n8n_webhook_auth.verify_request = lambda *args, **kwargs: True
sys.modules['n8n_webhook_auth'] = mock_n8n_webhook_auth

mock_rate_limit = types.ModuleType('rate_limit')
sys.modules['rate_limit'] = mock_rate_limit

mock_events = types.ModuleType('events')
mock_events.delivery_class = MagicMock()
sys.modules['events'] = mock_events

mock_config = types.ModuleType('config')
mock_config.MAKER_DEPTH_MARKOUT_OFFSETS_S = "0,1,5,30"
mock_config.MAKER_DEPTH_DEPTH_TIERS = "0,1,2,3-5,>5"
mock_config.DRY_RUN = True
mock_config.CONFIRM_LIVE = False
mock_config.KALSHI_MODE = "momentum_maker"
mock_config.RETENTION_LATENCY_MEASUREMENTS_DAYS = 30
mock_config.RETENTION_MARKOUT_MEASUREMENTS_DAYS = 30
mock_config.RETENTION_TRADE_RECORDINGS_DAYS = 30
mock_config.MARKOUT_LOG_FILE = "/tmp/markout.log"
mock_config.MAKER_DEPTH_ENABLED = False
mock_config.MAX_TRADE_RISK_DOLLARS = 50
mock_config.MIN_EV_EDGE_PCT = 0.5
mock_config.GATES_MIN_CUSHION_Z = 1.0
mock_config.MIN_DEPTH_CONTRACTS = 10
mock_config.PER_TRADE_PCT = 0.01
mock_config.BOOTSTRAP_MAX_FRACTION = 0.1
mock_config.MIN_CONTRACTS = 1
mock_config.WS_SPOT_STALE_SECONDS = 1.0
mock_config.LLM_EVAL_ENFORCE = False
mock_config.LLM_MODEL_OVERRIDE_ENABLED = False
mock_config.LLM_LAYER_BUDGET_SECONDS = 5.0
mock_config.MAKER_MIN_SPOT_CUSHION_PCT = 0.0012
mock_config.MAKER_DEPTH_CUSHION_Z = 1.0
mock_config.MAKER_DEPTH_MAX_SPREAD = 0.1
mock_config.MAKER_DEPTH_MIN_SIZE = 10
mock_config.CYCLE_TIMEOUT_SECONDS = 60
mock_config.N8N_BASE_URL = "http://127.0.0.1:5678"
mock_config.SUPERBOT_WEBHOOK_SECRET = "test-secret"
mock_config.N8N_API_KEY = "test-key"
sys.modules['config'] = mock_config

import pytest

# Disable the problematic autouse fixtures from conftest.py
@pytest.fixture(autouse=True)
def _trader_state_singleton():
    """Override the conftest fixture - do nothing."""
    pass

@pytest.fixture(autouse=True)
def _empty_ws_price_cache():
    """Override the conftest fixture - do nothing."""
    pass

@pytest.fixture(autouse=True)
def _empty_poly_book_ttl_caches():
    """Override the conftest fixture - do nothing."""
    pass

import os
import json
import time
import tempfile
from pathlib import Path
from unittest.mock import MagicMock, patch

# Import the module under test
sys.path.insert(0, str(Path(__file__).parent.parent / "scheduler"))
import greek_slot_scheduler as mod


class TestReleaseStickyOwnerIfBusyElsewhere:
    """Tests for _release_sticky_owner_if_busy_elsewhere helper."""

    def test_owner_busy_on_different_task_releases_ownership(self):
        """owner_agent cleared when owner slot is RUNNING on a different task."""
        sched = mod.GreekSlotScheduler()
        sched.slots = {
            "Alpha": mod.SlotRecord(slot_id=0, agent="Alpha", status="RUNNING",
                                    current_task_id="T2"),
            "Eta": mod.SlotRecord(slot_id=6, agent="Eta", status="IDLE"),
        }
        task = mod.TaskItem(task_id="T1", title="Test", prompt="Test",
                            owner_agent="Alpha", assigned_agent=None,
                            status="IN_PROGRESS")
        sched.tasks = [task]

        sched._release_sticky_owner_if_busy_elsewhere(task)

        assert task.owner_agent is None
        assert task.assigned_agent is None

    def test_owner_idle_keeps_sticky_ownership(self):
        """owner_agent kept when owner slot is IDLE (available to retry)."""
        sched = mod.GreekSlotScheduler()
        sched.slots = {
            "Alpha": mod.SlotRecord(slot_id=0, agent="Alpha", status="IDLE"),
        }
        task = mod.TaskItem(task_id="T1", title="Test", prompt="Test",
                            owner_agent="Alpha", assigned_agent=None,
                            status="IN_PROGRESS")
        sched.tasks = [task]

        sched._release_sticky_owner_if_busy_elsewhere(task)

        assert task.owner_agent == "Alpha"

    def test_owner_holds_same_task_keeps_sticky_ownership(self):
        """owner_agent kept when owner slot is RUNNING on the same task."""
        sched = mod.GreekSlotScheduler()
        sched.slots = {
            "Alpha": mod.SlotRecord(slot_id=0, agent="Alpha", status="RUNNING",
                                    current_task_id="T1"),
        }
        task = mod.TaskItem(task_id="T1", title="Test", prompt="Test",
                            owner_agent="Alpha", assigned_agent="Alpha",
                            status="IN_PROGRESS")
        sched.tasks = [task]

        sched._release_sticky_owner_if_busy_elsewhere(task)

        assert task.owner_agent == "Alpha"

    def test_no_owner_no_change(self):
        """No change when owner_agent is None."""
        sched = mod.GreekSlotScheduler()
        task = mod.TaskItem(task_id="T1", title="Test", prompt="Test",
                            owner_agent=None, assigned_agent=None,
                            status="IN_PROGRESS")
        sched.tasks = [task]

        sched._release_sticky_owner_if_busy_elsewhere(task)

        assert task.owner_agent is None

    def test_owner_not_in_slots_no_change(self):
        """No change when owner_agent's slot doesn't exist."""
        sched = mod.GreekSlotScheduler()
        task = mod.TaskItem(task_id="T1", title="Test", prompt="Test",
                            owner_agent="UnknownAgent", assigned_agent=None,
                            status="IN_PROGRESS")
        sched.tasks = [task]

        sched._release_sticky_owner_if_busy_elsewhere(task)

        assert task.owner_agent == "UnknownAgent"


class TestTickOrphanRequeueStickyOwner:
    """Tests for sticky-owner handling during tick() orphan requeue."""

    def test_orphan_requeue_clears_owner_when_busy_elsewhere(self):
        """Task owned by Alpha requeued while Alpha runs T2 -> owner cleared."""
        sched = mod.GreekSlotScheduler()
        sched.slots = {
            "Alpha": mod.SlotRecord(slot_id=0, agent="Alpha", status="RUNNING",
                                    current_task_id="T2"),
            "Eta": mod.SlotRecord(slot_id=6, agent="Eta", status="IDLE"),
        }
        sched.tasks = [
            mod.TaskItem(task_id="T1", title="Test", prompt="Test",
                         owner_agent="Alpha", assigned_agent=None,
                         status="IN_PROGRESS"),
            mod.TaskItem(task_id="T2", title="Test 2", prompt="Test 2",
                         owner_agent="Alpha", assigned_agent="Alpha",
                         status="IN_PROGRESS"),
        ]

        with patch.object(sched, "poll_session_liveness", return_value=None):
            with patch.object(sched, "dispatch_to_opencode"):
                with patch("time.sleep"):
                    sched.tick(max_launches=10)

        task_t1 = sched.tasks[0]
        task_t2 = sched.tasks[1]
        assert task_t1.owner_agent is None, \
            "owner should be cleared when busy on different task"
        assert task_t1.status == "READY"
        assert task_t1.requeue_count == 1
        assert task_t2.owner_agent == "Alpha"  # T2 still running, not requeued

    def test_orphan_requeue_keeps_owner_when_idle(self):
        """Task owned by Alpha requeued while Alpha is IDLE -> sticky preserved."""
        sched = mod.GreekSlotScheduler()
        sched.slots = {
            "Alpha": mod.SlotRecord(slot_id=0, agent="Alpha", status="IDLE"),
        }
        sched.tasks = [
            mod.TaskItem(task_id="T1", title="Test", prompt="Test",
                         owner_agent="Alpha", assigned_agent=None,
                         status="IN_PROGRESS"),
        ]

        with patch.object(sched, "poll_session_liveness", return_value=None):
            sched.tick(max_launches=10)

        task_t1 = sched.tasks[0]
        assert task_t1.owner_agent == "Alpha", \
            "owner should be kept when idle"
        assert task_t1.status == "READY"

    def test_orphan_requeue_keeps_owner_when_running_same_task(self):
        """Task owned by Alpha not requeued when Alpha runs T1 itself."""
        sched = mod.GreekSlotScheduler()
        sched.slots = {
            "Alpha": mod.SlotRecord(slot_id=0, agent="Alpha", status="RUNNING",
                                    current_task_id="T1"),
        }
        sched.tasks = [
            mod.TaskItem(task_id="T1", title="Test", prompt="Test",
                         owner_agent="Alpha", assigned_agent="Alpha",
                         status="IN_PROGRESS"),
        ]

        with patch.object(sched, "poll_session_liveness", return_value=None):
            sched.tick(max_launches=10)

        task_t1 = sched.tasks[0]
        assert task_t1.owner_agent == "Alpha", \
            "owner should be kept when running same task"
        assert task_t1.status == "IN_PROGRESS"  # Not requeued since it's running

    def test_end_to_end_idle_slot_takes_requeued_task(self):
        """After requeue clears owner, an idle slot can dispatch the task."""
        sched = mod.GreekSlotScheduler()
        sched.slots = {
            "Alpha": mod.SlotRecord(slot_id=0, agent="Alpha", status="RUNNING",
                                    current_task_id="T2"),
            "Eta": mod.SlotRecord(slot_id=6, agent="Eta", status="IDLE"),
        }
        sched.tasks = [
            mod.TaskItem(task_id="T1", title="Test", prompt="Test",
                         target_paths=["tests/a.py"],
                         owner_agent="Alpha", assigned_agent=None,
                         status="IN_PROGRESS"),
            mod.TaskItem(task_id="T2", title="Test 2", prompt="Test 2",
                         target_paths=["tests/b.py"],
                         owner_agent="Alpha", assigned_agent="Alpha",
                         status="IN_PROGRESS"),
        ]

        # Tick 1: T1 requeued (owner cleared because Alpha busy on T2).
        # T1 added to requeued_ids, so Eta cannot take it in the same tick.
        with patch.object(sched, "poll_session_liveness", return_value=None):
            with patch.object(sched, "dispatch_to_opencode") as mock_dispatch:
                with patch("time.sleep"):
                    launched = sched.tick(max_launches=10)

        task_t1 = sched.tasks[0]
        assert task_t1.owner_agent is None, "owner cleared after requeue"
        assert task_t1.status == "READY"

        # Tick 2: Eta (IDLE) can now take T1 since owner is cleared.
        with patch.object(sched, "poll_session_liveness", return_value=None):
            with patch.object(sched, "dispatch_to_opencode") as mock_dispatch:
                with patch("time.sleep"):
                    sched.tick(max_launches=10)

        mock_dispatch.assert_called_once()
        dispatched_slot, dispatched_task = mock_dispatch.call_args[0]
        assert dispatched_slot.agent == "Eta", \
            "idle slot Eta should take the requeued task"
        assert dispatched_task.task_id == "T1"


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
