#!/usr/bin/env python3
"""GAP65-07: scripts/settlement_recorder.py - start_heartbeat.

Pure/mocked: threading.Thread is replaced by a recorder and the heartbeat loop
is driven with a fake sleep/log, so no real daemon thread, sleep or log side
effects occur. Covers the public start_heartbeat (no prior test referenced it;
test_settlement_recorder_seamless only pre-sets the flag to avoid spawning a
thread).

Pins:
  * first call starts exactly one daemon thread named "settlement-heartbeat"
    targeting _heartbeat_loop, returns None, and sets the flag
  * second call is a no-op (no second thread, no restart)
  * a pre-set flag spawns nothing at all
  * resetting the flag allows a new thread
  * CURRENT BEHAVIOR (audit observation, not a desired contract): the flag is
    set before Thread.start, so a start() failure propagates, leaves the flag
    set, and the next call returns early without retrying
  * _heartbeat_loop sleeps HEARTBEAT_S then logs, swallowing log errors and
    continuing; the sleep is what ends the loop

DRY-only: no production edits, no live services/keys/network.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
SCRIPT = REPO / "scripts" / "settlement_recorder.py"
SPEC = importlib.util.spec_from_file_location("settlement_recorder_ut", SCRIPT)
MOD = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MOD)


class FakeThread:
    instances = []

    def __init__(self, target=None, name=None, daemon=None):
        self.target = target
        self.name = name
        self.daemon = daemon
        self.started = False
        FakeThread.instances.append(self)

    def start(self):
        self.started = True


@pytest.fixture
def fake_thread(monkeypatch):
    FakeThread.instances = []
    monkeypatch.setattr(MOD.threading, "Thread", FakeThread)
    monkeypatch.setattr(MOD, "_heartbeat_started", False)
    return FakeThread


class TestStartHeartbeat:
    def test_starts_one_daemon_thread_named_and_targeted(self, fake_thread):
        result = MOD.start_heartbeat()
        assert result is None
        assert len(fake_thread.instances) == 1
        thread = fake_thread.instances[0]
        assert thread.name == "settlement-heartbeat"
        assert thread.daemon is True
        assert thread.target is MOD._heartbeat_loop
        assert thread.started is True
        assert MOD._heartbeat_started is True

    def test_second_call_is_noop(self, fake_thread):
        MOD.start_heartbeat()
        MOD.start_heartbeat()
        assert len(fake_thread.instances) == 1

    def test_preset_flag_spawns_nothing(self, fake_thread, monkeypatch):
        monkeypatch.setattr(MOD, "_heartbeat_started", True)
        MOD.start_heartbeat()
        assert fake_thread.instances == []

    def test_reset_flag_allows_new_thread(self, fake_thread, monkeypatch):
        MOD.start_heartbeat()
        monkeypatch.setattr(MOD, "_heartbeat_started", False)
        MOD.start_heartbeat()
        assert len(fake_thread.instances) == 2

    def test_start_failure_leaves_flag_set_current_behavior(self, monkeypatch):
        # CURRENT BEHAVIOR (audit observation, not a desired contract): the
        # flag is set before Thread.start, so a start() failure propagates,
        # leaves the flag set, and the next call returns early without retry.
        created = []

        class BoomThread(FakeThread):
            def __init__(self, *args, **kwargs):
                super().__init__(*args, **kwargs)
                created.append(self)

            def start(self):
                raise RuntimeError("cannot start thread")

        monkeypatch.setattr(MOD.threading, "Thread", BoomThread)
        monkeypatch.setattr(MOD, "_heartbeat_started", False)
        with pytest.raises(RuntimeError, match="cannot start thread"):
            MOD.start_heartbeat()
        assert MOD._heartbeat_started is True
        MOD.start_heartbeat()  # flag set -> early return, no second attempt
        assert len(created) == 1


class TestHeartbeatLoop:
    def test_sleeps_interval_logs_and_swallows_log_errors(self, monkeypatch):
        sleeps = []
        warns = []

        def fake_sleep(seconds):
            sleeps.append(seconds)
            if len(sleeps) >= 2:
                raise StopIteration("done")
            return None

        def fake_warn(*args, **kwargs):
            warns.append(args)
            raise RuntimeError("log boom")

        monkeypatch.setattr(MOD.time, "sleep", fake_sleep)
        monkeypatch.setattr(MOD.log, "warning", fake_warn)

        with pytest.raises(StopIteration):
            MOD._heartbeat_loop()

        assert sleeps == [MOD.HEARTBEAT_S, MOD.HEARTBEAT_S]
        # the log error was swallowed and the loop continued to the next tick
        assert len(warns) == 1