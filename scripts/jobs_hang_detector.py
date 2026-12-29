#!/usr/bin/env python3
"""HydrogenBot jobs plane hung-pass detector.

Monitors hydrogenbot-jobs.service and alarms if the service has been in
`activating` state for longer than the legitimate pass duration threshold.
Designed to live outside the jobs plane so its alarm survives a jobs-plane
freeze. Emits ONE loud line to the journal per freeze event, using a
distinct tag so it does not interfere with jobs-plane logging.

Threshold: 2100 seconds (above the longest legitimate pass timeout of 1800s
for the l2-terabox-export job, so the alarm never fires on a legitimate long
pass and never fires when the unit is inactive/healthy idle).
"""

import calendar
import os
import subprocess
import sys
import time

SERVICE_NAME = "hydrogenbot-jobs.service"
THRESHOLD_SECONDS = 2100  # Above 1800s export job timeout, below which no
  # legitimate pass alarms
FLAG_FILE = "/tmp/.hydrogenbot_hang_alerted"
JOURNAL_TAG = "hydrogenbot-hang-watch"
ALARM_LOG = "/tmp/opencode/collected/hang_alert.log"


def _read_flag_timestamp():
    """Read the ActiveEnterTimestamp from the flag file, if it exists."""
    try:
        with open(FLAG_FILE, "r") as f:
            return int(f.read().strip())
    except Exception:
        return None


def _write_flag_timestamp(ts):
    """Write the ActiveEnterTimestamp to the flag file, invalidating stale flags."""
    try:
        with open(FLAG_FILE, "w") as f:
            f.write(str(ts))
    except Exception:
        pass


def _parse_timestamp(value):
    """Parse systemd timestamp (epoch, @epoch, or human UTC date)."""
    value = value.strip()
    if value.startswith("@"):
        value = value[1:]
    try:
        return int(float(value))
    except ValueError:
        pass
    for fmt in ("%a %Y-%m-%d %H:%M:%S %Z", "%Y-%m-%d %H:%M:%S %Z"):
        try:
            return int(calendar.timegm(time.strptime(" ".join(value.split()), fmt)))
        except ValueError:
            continue
    return None


def get_active_enter_timestamp():
    """Get the timestamp when the service entered its current ActiveState."""
    try:
        result = subprocess.run(
            ["systemctl", "show", SERVICE_NAME, "--property=ActiveEnterTimestamp",
             "--timestamp=unix"],
            capture_output=True, text=True, timeout=10,
        )
        output = result.stdout.strip()
        if "=" in output:
            return _parse_timestamp(output.split("=", 1)[1])
    except Exception:
        pass
    return None


def get_active_state():
    """Get the current ActiveState of the service."""
    try:
        result = subprocess.run(
            ["systemctl", "show", SERVICE_NAME, "--property=ActiveState"],
            capture_output=True, text=True, timeout=10,
        )
        output = result.stdout.strip()
        if "=" in output:
            return output.split("=", 1)[1].strip()
    except Exception:
        pass
    return None


def alarm(duration_s):
    """Emit one alarm line to the journal for this freeze event.

    Two paths are used idempotently per freeze event:
      1. systemd-cat to the journal (primary)
      2. append one line to a durable local log file (secondary,
         survives container/journal failures)
    """
    duration_min = duration_s // 60
    duration_s_rem = duration_s % 60
    alarm_line = (
        "FROZEN: hydrogenbot-jobs.service has been activating "
        f"{duration_min}m {duration_s_rem}s - "
        f"likely frozen (threshold: {THRESHOLD_SECONDS}s)"
    )
    # Primary path: systemd-cat to journal
    try:
        subprocess.run(
            ["systemd-cat", "-t", JOURNAL_TAG, "-p", "err", alarm_line],
            capture_output=True, text=True, timeout=10,
        )
    except Exception:
        pass
    # Secondary durable local record (idempotent per freeze event)
    try:
        with open(ALARM_LOG, "a") as f:
            f.write(f"{alarm_line}\n")
    except Exception:
        pass


def clear_alert():
    """Clear the alert flag since the freeze event is over."""
    try:
        if os.path.exists(FLAG_FILE):
            os.unlink(FLAG_FILE)
    except Exception:
        pass


def main():
    # Invalidate stale flag: compare stored ActiveEnterTimestamp with the
    # current one. If they differ (reboot, new freeze event), treat as not
    # alerted so the alarm will fire.
    current_ts = get_active_enter_timestamp()
    stored_ts = _read_flag_timestamp()
    alerted = (stored_ts is not None
               and current_ts is not None
               and stored_ts == current_ts)

    state = get_active_state()

    if state == "activating":
        ts = get_active_enter_timestamp()
        if ts is not None:
            duration_s = int(time.time()) - ts
            if duration_s > THRESHOLD_SECONDS and not alerted:
                # Emit one loud alarm line to the journal
                alarm(duration_s)
                # Set flag using the ActiveEnterTimestamp so it survives
                # a reboot check but invalidates when the freeze event changes
                _write_flag_timestamp(ts)
            elif duration_s > THRESHOLD_SECONDS and alerted:
                # Already alarmed this event — ensure flag bears the
                # current timestamp (in case of service restart)
                _write_flag_timestamp(ts)
            # If duration_s <= THRESHOLD_SECONDS and we're still activating,
            # do nothing — legitimate short activating periods are normal
        else:
            # Can't determine timestamp; still check if we should alarm
            if not alerted:
                # Fallback: write wall-clock time so the flag exists
                with open(FLAG_FILE, "w") as f:
                    f.write(str(time.time()))
    else:
        # Service is not activating — freeze event is over, clear flag
        clear_alert()


if __name__ == "__main__":
    main()