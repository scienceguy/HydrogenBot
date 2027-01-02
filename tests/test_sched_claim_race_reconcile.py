"""Claim-race reconcile tests - test the READY-vs-lane-progress race in the scheduler.

Race: a lane claims a task (dispatch sets IN_PROGRESS + slot.current_task_id), then a
concurrent requeue/stale-copy write marks the task READY with assigned_agent cleared
while the lane keeps working. select_next_task then re-dispatches the same task/path
to another idle slot -> duplicate work (the GAP107-01 incident).

reconcile_claim_races() trusts live lane progress: a READY task claimed by a RUNNING
slot's current_task_id is restored to IN_PROGRESS with that slot as assignee.

DRY only; no live sessions are started.
"""
from __future__ import annotations

import sys
import time

sys.path.insert(0, "/opt/HydrogenBot")

from scheduler.greek_slot_scheduler import GreekSlotScheduler, SlotRecord, TaskItem


def _scheduler():
    s = GreekSlotScheduler()
    s.slots = {}
    s.tasks = []
    return s


def test_ready_task_claimed_by_running_slot_restored_to_in_progress():
    s = _scheduler()
    slot = SlotRecord(slot_id=1, agent="Mu", status="RUNNING", current_task_id="T1")
    s.slots["Mu"] = slot
    task = TaskItem(task_id="T1", title="t", prompt="p", status="READY", assigned_agent=None)
    s.tasks.append(task)

    s.reconcile_claim_races()

    assert task.status == "IN_PROGRESS"
    assert task.assigned_agent == "Mu"
    assert task.owner_agent == "Mu"


def test_reconcile_preserves_existing_sticky_owner():
    s = _scheduler()
    slot = SlotRecord(slot_id=2, agent="Beta", status="RUNNING", current_task_id="T2")
    s.slots["Beta"] = slot
    task = TaskItem(task_id="T2", title="t", prompt="p", status="READY",
                    assigned_agent=None, owner_agent="Beta")
    s.tasks.append(task)

    s.reconcile_claim_races()

    assert task.status == "IN_PROGRESS"
    assert task.owner_agent == "Beta"


def test_unclaimed_ready_task_untouched():
    s = _scheduler()
    task = TaskItem(task_id="T3", title="t", prompt="p", status="READY", assigned_agent=None)
    s.tasks.append(task)

    s.reconcile_claim_races()

    assert task.status == "READY"
    assert task.assigned_agent is None


def test_idle_slot_claim_does_not_revive_task():
    """A slot that already released the task (IDLE) must not resurrect it."""
    s = _scheduler()
    slot = SlotRecord(slot_id=3, agent="Xi", status="IDLE", current_task_id="T4")
    s.slots["Xi"] = slot
    task = TaskItem(task_id="T4", title="t", prompt="p", status="READY", assigned_agent=None)
    s.tasks.append(task)

    s.reconcile_claim_races()

    assert task.status == "READY"


def test_running_slot_on_different_task_does_not_revive():
    s = _scheduler()
    slot = SlotRecord(slot_id=4, agent="Kappa", status="RUNNING", current_task_id="OTHER")
    s.slots["Kappa"] = slot
    task = TaskItem(task_id="T5", title="t", prompt="p", status="READY", assigned_agent=None)
    s.tasks.append(task)

    s.reconcile_claim_races()

    assert task.status == "READY"


def test_in_progress_task_untouched():
    s = _scheduler()
    slot = SlotRecord(slot_id=5, agent="Delta", status="RUNNING", current_task_id="T6")
    s.slots["Delta"] = slot
    task = TaskItem(task_id="T6", title="t", prompt="p", status="IN_PROGRESS",
                    assigned_agent="Delta")
    s.tasks.append(task)

    before = task.updated_ts
    s.reconcile_claim_races()

    assert task.status == "IN_PROGRESS"
    assert task.assigned_agent == "Delta"
    assert task.updated_ts == before


def test_backoff_slot_claim_does_not_revive():
    s = _scheduler()
    slot = SlotRecord(slot_id=6, agent="Rho", status="BACKOFF",
                      current_task_id="T7", backoff_until_ts=time.time() + 3600)
    s.slots["Rho"] = slot
    task = TaskItem(task_id="T7", title="t", prompt="p", status="READY", assigned_agent=None)
    s.tasks.append(task)

    s.reconcile_claim_races()

    assert task.status == "READY"
