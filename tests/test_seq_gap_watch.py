#!/usr/bin/env python3
"""Test for seq_gap_watch.py - verifies correct per-writer alarm triggering."""

import sys
import os
import tempfile
import shutil
import time

import sys
import os
sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', 'scripts'))
from seq_gap_watch import parse_heartbeats, check_writer_alert


def test_no_alert_on_constant_seq_gaps():
    """Test that alarm does NOT trigger when seq_gaps stays constant per writer."""
    # Two-writer interleaved fixture: primary seq_gaps=3, standby seq_gaps=0
    # This must NOT alarm because each writer is flat
    log_lines = [
        # Primary heartbeats: seq_gaps=3 constant
        "1796891183160 HEARTBEAT mode=primary seq_gaps=3",
        "1796891198190 HEARTBEAT mode=primary seq_gaps=3",
        "1796891243160 HEARTBEAT mode=primary seq_gaps=3",
        "1796891258213 HEARTBEAT mode=primary seq_gaps=3",
        "1796891303197 HEARTBEAT mode=primary seq_gaps=3",
        # Standby heartbeats: seq_gaps=0 constant
        "1796908973665 HEARTBEAT mode=standby seq_gaps=0",
        "1796909033683 HEARTBEAT mode=standby seq_gaps=0",
        "1796909093684 HEARTBEAT mode=standby seq_gaps=0",
        "1796909153684 HEARTBEAT mode=standby seq_gaps=0",
        "1796909213686 HEARTBEAT mode=standby seq_gaps=0",
    ]
    
    heartbeats = parse_heartbeats(log_lines)
    
    # Check primary writer: should have no alert (flat at 3)
    primary_alert = check_writer_alert(heartbeats, mode="primary", max_increment=1, window=10)
    assert primary_alert is False, f"Expected no alert for primary with flat seq_gaps=3, got {primary_alert}"
    
    # Check standby writer: should have no alert (flat at 0)
    standby_alert = check_writer_alert(heartbeats, mode="standby", max_increment=1, window=10)
    assert standby_alert is False, f"Expected no alert for standby with flat seq_gaps=0, got {standby_alert}"
    
    print("PASS: No alert when seq_gaps stays constant per writer")
    return True


def test_alert_on_single_writer_increment():
    """Test that alarm triggers when ONE writer's seq_gaps increments."""
    # Create log where primary's seq_gaps increments from 3 to 5
    log_lines = [
        # Primary: seq_gaps goes 3 -> 4 -> 5 (increment of 2 in 4 heartbeats)
        "1796891183160 HEARTBEAT mode=primary seq_gaps=3",
        "1796891198190 HEARTBEAT mode=primary seq_gaps=4",
        "1796891243160 HEARTBEAT mode=primary seq_gaps=5",
        "1796891258213 HEARTBEAT mode=primary seq_gaps=5",
        # Standby: flat at 0 (should not affect primary check)
        "1796908973665 HEARTBEAT mode=standby seq_gaps=0",
        "1796909033683 HEARTBEAT mode=standby seq_gaps=0",
    ]
    
    heartbeats = parse_heartbeats(log_lines)
    
    # Check primary writer: should alert (increment of 2 in window of 4 < 10)
    primary_alert = check_writer_alert(heartbeats, mode="primary", max_increment=1, window=10)
    assert primary_alert is True, f"Expected alert for primary with seq_gaps incrementing 3->5, got {primary_alert}"
    
    # Check standby writer: should have no alert (flat at 0)
    standby_alert = check_writer_alert(heartbeats, mode="standby", max_increment=1, window=10)
    assert standby_alert is False, f"Expected no alert for standby with flat seq_gaps=0, got {standby_alert}"
    
    print("PASS: Alert triggered when single writer's seq_gaps increments")
    return True


def test_no_alert_on_two_writer_interleaved():
    """Test that alarm does NOT trigger when two writers are interleaved (the refuted case)."""
    # Interleaved primary/standby heartbeats - each writer is flat, but merged would look oscillating
    log_lines = [
        # Primary seq_gaps=3
        "1796891183160 HEARTBEAT mode=primary seq_gaps=3",
        "1797059553154 HEARTBEAT mode=standby seq_gaps=0",
        "1797059577217 HEARTBEAT mode=primary seq_gaps=3",
        "1797059597218 HEARTBEAT mode=standby seq_gaps=0",
        "1797059613156 HEARTBEAT mode=primary seq_gaps=3",
        "1797059637218 HEARTBEAT mode=standby seq_gaps=0",
        "1797059673156 HEARTBEAT mode=primary seq_gaps=3",
        "1797059697219 HEARTBEAT mode=standby seq_gaps=0",
    ]
    
    heartbeats = parse_heartbeats(log_lines)
    
    # Check primary writer: flat at 3, no alert
    primary_alert = check_writer_alert(heartbeats, mode="primary", max_increment=1, window=10)
    assert primary_alert is False, f"Expected no alert for primary flat at 3, got {primary_alert}"
    
    # Check standby writer: flat at 0, no alert
    standby_alert = check_writer_alert(heartbeats, mode="standby", max_increment=1, window=10)
    assert standby_alert is False, f"Expected no alert for standby flat at 0, got {standby_alert}"
    
    # The whole merged series would show alternating 0/3, but per-writer there's no increment
    print("PASS: No alert on two-writer interleaved fixture (each writer flat)")
    return True


def test_alert_window_boundary():
    """Test alarm threshold at window boundary."""
    # Primary seq_gaps increments from 3 to 4 exactly at window size
    log_lines = [
        # 10 heartbeats with seq_gaps going 3,3,3,3,3,3,3,3,3,4
        *["1796891183160 + i * 1000 HEARTBEAT mode=primary seq_gaps=3" if i < 9 else 
          "1796891183160 + i * 1000 HEARTBEAT mode=primary seq_gaps=4"
          for i in range(10)],
        # Standby flat
        "1796908973665 HEARTBEAT mode=standby seq_gaps=0",
    ]
    
    heartbeats = parse_heartbeats(log_lines)
    
    primary_alert = check_writer_alert(heartbeats, mode="primary", max_increment=1, window=10)
    # increment of 1 in 10-heartbeat window should trigger (max_increment=1, increment > 1 triggers)
    # Actually increment=1, and we check increment > max_increment (1), so increment=1 should NOT trigger
    # Let me re-check the logic...
    print(f"  primary_alert={primary_alert} (increment=1, max_increment=1, should be False since increment must be > max_increment)")
    assert primary_alert is False, f"Expected no alert when increment==max_increment (1), got {primary_alert}"
    
    print("PASS: Window boundary test correct")
    return True


if __name__ == "__main__":
    results = []
    
    print("Test 1: No alert on constant seq_gaps per writer")
    results.append(test_no_alert_on_constant_seq_gaps())
    
    print("\nTest 2: Alert on single writer seq_gaps increment")
    results.append(test_alert_on_single_writer_increment())
    
    print("\nTest 3: No alert on two-writer interleaved fixture")
    results.append(test_no_alert_on_two_writer_interleaved())
    
    print("\nTest 4: Window boundary test")
    results.append(test_alert_window_boundary())
    
    print(f"\n{'='*60}")
    print(f"Results: {sum(results)}/{len(results)} tests passed")
    
    if all(results):
        print("ALL TESTS PASSED")
        sys.exit(0)
    else:
        print("SOME TESTS FAILED")
        sys.exit(1)