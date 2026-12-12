#!/usr/bin/env python3
"""
seq_gap_watch.py - Monitor seq_gaps in recorder heartbeats.

Alarms if seq_gaps increments by more than MAX_INCREMENT in the last N heartbeats
OF A SINGLE WRITER, indicating a deteriorating WebSocket connection for that writer.

Usage: ./seq_gap_watch.py [--max-increment N] [--window HEARTBEATS] [--interval SECONDS]

Default: alarms if seq_gaps increments by more than 1 in any 10-heartbeat window of a single writer.
"""

import argparse
import sys
import time
import re
import signal
import os

HEARTBEAT_RE = re.compile(r"^(\d+) HEARTBEAT.*mode=(\w+).*seq_gaps=(\d+)")

MAX_DEFAULT_INCREMENT = 1
DEFAULT_WINDOW = 10
LOG_PATH = "/tmp/opencode/collected/kalshi_depth/recorder.log"


def parse_heartbeats(log_lines):
    """Parse heartbeat lines from the recorder log, grouped by writer mode.

    Returns dict mapping mode -> list of (timestamp, seq_gaps) tuples.
    """
    heartbeats_by_mode = {"primary": [], "standby": []}
    for line in log_lines:
        m = HEARTBEAT_RE.match(line.strip())
        if m:
            ts = int(m.group(1))
            mode = m.group(2)  # primary or standby
            sg = int(m.group(3))
            if mode in heartbeats_by_mode:
                heartbeats_by_mode[mode].append((ts, sg))
    return heartbeats_by_mode


def check_writer_alert(heartbeats_by_mode, mode, max_increment, window):
    """Check if a single writer's seq_gaps has incremented beyond the threshold.

    Args:
        heartbeats_by_mode: dict from parse_heartbeats
        mode: "primary" or "standby"
        max_increment: max allowed increment (alert if increment > max_increment)
        window: number of recent heartbeats to check

    Returns:
        True if alert should fire (seq_gaps increment > max_increment in window),
        False otherwise.
    """
    history = heartbeats_by_mode.get(mode, [])
    # Deduplicate by timestamp, keep latest seq_gaps for each timestamp
    by_ts = {}
    for ts, sg in history:
        by_ts[ts] = sg
    history = sorted(by_ts.items())
    # Keep only last N heartbeats for this writer
    history = history[-window:]
    
    if len(history) < 2:
        return False
    
    # Check increment between oldest and newest in window
    oldest_ts, oldest_sg = history[0]
    newest_ts, newest_sg = history[-1]
    increment = newest_sg - oldest_sg
    
    if increment > max_increment:
        return True
    return False


def parse_args():
    parser = argparse.ArgumentParser(description="Monitor seq_gaps in recorder heartbeats")
    parser.add_argument("--max-increment", type=int, default=MAX_DEFAULT_INCREMENT,
                        help="Max allowed seq_gaps increment in window (default: 1)")
    parser.add_argument("--window", type=int, default=DEFAULT_WINDOW,
                        help="Number of heartbeats to look back per writer (default: 10)")
    parser.add_argument("--interval", type=float, default=1.0,
                        help="Polling interval in seconds (default: 1.0, matches HEARTBEAT_S)")
    parser.add_argument("--log-path", type=str, default=LOG_PATH,
                        help="Path to recorder log file")
    return parser.parse_args()


def main():
    args = parse_args()
    
    # Track seq_gaps history SEPARATELY per writer (mode=)
    # history_by_mode[mode] = list of (timestamp, seq_gaps)
    history_by_mode = {"primary": [], "standby": []}
    last_alert = 0
    
    running = [True]
    
    def handle_signal(signum, frame):
        running[0] = False
    
    signal.signal(signal.SIGINT, handle_signal)
    signal.signal(signal.SIGTERM, handle_signal)
    
    print(f"Monitoring seq_gaps from {args.log_path}")
    print(f"Alert: seq_gaps increment > {args.max_increment} in any {args.window}-heartbeat window per writer")
    print(f"Poll interval: {args.interval}s")
    print(f"Writers: primary, standby")
    print("-" * 60)
    
    while running[0]:
        # Read the last line from the log
        try:
            with open(args.log_path, 'r') as f:
                lines = f.readlines()
        except FileNotFoundError:
            time.sleep(args.interval)
            continue
        
        # Find heartbeat lines, grouped by mode
        heartbeats_by_mode = {"primary": [], "standby": []}
        for line in lines:
            m = HEARTBEAT_RE.match(line.strip())
            if m:
                ts = int(m.group(1))
                mode = m.group(2)  # primary or standby
                sg = int(m.group(3))
                if mode in heartbeats_by_mode:
                    heartbeats_by_mode[mode].append((ts, sg))
        
        # Update history for each writer, keep only recent entries per writer
        for mode in ["primary", "standby"]:
            history_by_mode[mode].extend(heartbeats_by_mode[mode])
            # Deduplicate by timestamp (keep latest seq_gaps for each timestamp)
            by_ts = {}
            for ts, sg in heartbeats_by_mode[mode]:
                by_ts[ts] = sg
            history_by_mode[mode] = sorted(by_ts.items())
            # Keep only last N heartbeats FOR THIS WRITER
            history_by_mode[mode] = history_by_mode[mode][-args.window:]
        
        # Check each writer independently for alerts
        for mode in ["primary", "standby"]:
            history = history_by_mode[mode]
            if len(history) >= 2:
                # Check increment between oldest and newest in window for this writer
                oldest_ts, oldest_sg = history[0]
                newest_ts, newest_sg = history[-1]
                increment = newest_sg - oldest_sg
                
                if increment > args.max_increment:
                    age_s = (newest_ts - oldest_ts) / 1000.0
                    print(f"ALERT ({mode}): seq_gaps incremented by {increment} over {age_s:.1f}s "
                          f"(heartbeats: {oldest_ts} -> {newest_ts}), "
                          f"last_alert={time.time() - last_alert:.1f}s ago")
                    last_alert = time.time()
                elif increment > 0:
                    # Normal increment, just informational (per-writer)
                    pass
        
        # Display current state for both writers
        parts = []
        for mode in ["primary", "standby"]:
            history = history_by_mode[mode]
            if history:
                latest_ts, latest_sg = history[-1]
                oldest_ts, oldest_sg = history[0]
                age_s = (latest_ts - oldest_ts) / 1000.0
                inc = latest_sg - oldest_sg
                parts.append(f"{mode}: seq_gaps={latest_sg} | Window: {oldest_ts} -> {newest_ts} increment={inc} | Age: {age_s:.1f}s")
            else:
                parts.append(f"{mode}: no data")
        
        print(f"\rLatest: {' | '.join(parts)}", end="", flush=True)
        
        time.sleep(args.interval)


if __name__ == "__main__":
    main()