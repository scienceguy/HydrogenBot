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

import os
import sys
import time

SERVICE_NAME = "hydrogenbot-jobs.service"
THRESHOLD_SECONDS = 2100  # Above 1800s export job timeout, below which no
  # legitimate pass alarms
FLAG_FILE = "/tmp/.hydrogenbot_hang_alerted"
JOURNAL_TAG = "hydrogenbot-hang-watch"


def get_active_enter_timestamp():
    """Get the timestamp when the service entered its current ActiveState."""
    try:
        result = os.popen(
            f"systemctl show {SERVICE_NAME} --property=ActiveEnterTimestamp"
        ).read().strip()
        # Property format: ActiveEnterTimestamp=NNNNNNNNNNN.NNNNNNNN+TZ
        if "=" in result:
            value = result.split("=", 1)[1].strip()
            # Extract epoch seconds (before any fractional part or timezone)
            epoch = value.split(".")[0].split("+")[0].split("-")[0]
            return int(epoch)
    except Exception:
        pass
    return None


def get_active_state():
    """Get the current ActiveState of the service."""
    try:
        result = os.popen(
            f"systemctl show {SERVICE_NAME} --property=ActiveState"
        ).read().strip()
        if "=" in result:
            return result.split("=", 1)[1].strip()
    except Exception:
        pass
    return None


def alarm(duration_s):
    """Emit one alarm line to the journal for this freeze event."""
    duration_min = duration_s // 60
    duration_s_rem = duration_s % 60
    alarm_line = (
        "FROZEN: hydrogenbot-jobs.service has been activating "
        f"{duration_min}m {duration_s_rem}s - "
        f"likely frozen (threshold: {THRESHOLD_SECONDS}s)"
    )
    # Write to journal via systemd-cat; stderr so it stands out,
    # using a unique tag so it does not mingle with jobs-plane logs.
    os.system(
        f"systemd-cat -t {JOURNAL_TAG} -p err '{alarm_line}'"
    )


def alarm_unknown():
    """Emit one alarm line when the activating timestamp cannot be read."""
    os.system(
        f"systemd-cat -t {JOURNAL_TAG} -p err "
        f"'UNKNOWN: {SERVICE_NAME} is activating but its "
        f"ActiveEnterTimestamp cannot be read - alarming rather than "
        f"arming the suppression flag'"
    )


def clear_alert():
    """Clear the alert flag since the freeze event is over."""
    try:
        if os.path.exists(FLAG_FILE):
            os.unlink(FLAG_FILE)
    except Exception:
        pass


def main():
    alerted = os.path.exists(FLAG_FILE)

    state = get_active_state()

    if state == "activating":
        ts = get_active_enter_timestamp()
        if ts is not None:
            duration_s = int(time.time()) - ts
            if duration_s > THRESHOLD_SECONDS and not alerted:
                # Emit one loud alarm line to the journal
                alarm(duration_s)
                # Set flag to prevent repeated alarms on same freeze event
                try:
                    with open(FLAG_FILE, "w") as f:
                        f.write(str(time.time()))
                except Exception:
                    pass
            elif duration_s > THRESHOLD_SECONDS and alerted:
                # Already alarmed this event - just ensure flag exists
                try:
                    with open(FLAG_FILE, "w") as f:
                        f.write(str(time.time()))
                except Exception:
                    pass
            # If duration_s <= THRESHOLD_SECONDS and we're still activating,
            # do nothing - legitimate short activating periods are normal
        else:
            # Activating but the timestamp cannot be read: fail LOUD once.
            # The previous behaviour here wrote the suppression flag WITHOUT
            # alarming, which arms the watchdog against itself - it silences
            # exactly the freeze it exists to report. An unreadable timestamp
            # during a long activation is the failure, not a reason to wait.
            if not alerted:
                alarm_unknown()
                try:
                    with open(FLAG_FILE, "w") as f:
                        f.write(str(time.time()))
                except Exception:
                    pass
    else:
        # Service is not activating - freeze event is over, clear flag
        clear_alert()


if __name__ == "__main__":
    main()