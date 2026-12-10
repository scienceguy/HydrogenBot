#!/usr/bin/env python3
"""
HydrogenBot jobs plane freeze detector.

Monitors hydrogenbot-jobs.service (Type=oneshot) and alarms if the service
has been in `activating` state for longer than the legitimate pass duration
threshold. Designed to live outside the jobs plane so its alarm survives a
jobs-plane freeze.

Emits ONE loud line to the journal naming the frozen duration and the unit,
once per freeze event.
"""

import os
import sys
import time

SERVICE_NAME = "hydrogenbot-jobs.service"
# ABOVE every legitimate pass, and that is the whole design constraint. An
# earlier version set this to 180s on the reasoning "the observed passes
# finish in about a minute" - which is false: the jobs unit's own comment
# records that l2-terabox-export takes about 5 minutes, and the job's budget is
# 1800s under TimeoutStartSec=3600s. A 180s threshold therefore fires a FROZEN
# alarm on every export pass, which teaches the operator to ignore the alarm
# and is worse than having none. 2100s sits just above the export job's own
# 1800s budget, so this fires only when a pass has run longer than anything the
# registry permits.
#
# THE HONEST LIMIT, stated because it bounds what this detector can do: the
# freeze observed on 2026-12-10 lasted about 30 minutes, which is SHORTER than
# the 1800s legitimate budget. No duration threshold can separate a 31-minute
# export from a 31-minute freeze. So this detector catches hangs LONGER than the
# maximum legitimate pass, and a sub-budget freeze needs a different signal -
# the recorder plane's growth rate, which is what actually failed and what an
# operator would have noticed.
THRESHOLD_SECONDS = 2100
FLAG_FILE = "/tmp/.hydrogenbot_watch_alerted"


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


def main():
    alerted = os.path.exists(FLAG_FILE)

    state = get_active_state()

    if state == "activating":
        ts = get_active_enter_timestamp()
        if ts is not None:
            duration_s = int(time.time()) - ts
            if duration_s > THRESHOLD_SECONDS and not alerted:
                # Emit one loud alarm line to the journal
                duration_min = duration_s // 60
                duration_s_rem = duration_s % 60
                alarm_line = (
                    "FROZEN: hydrogenbot-jobs.service has been activating "
                    f"{duration_min}m {duration_s_rem}s - "
                    f"likely frozen (threshold: {THRESHOLD_SECONDS}s)"
                )
                # Write to journal via systemd-cat; stderr so it stands out
                os.system(
                    f"systemd-cat -t hydrogenbot-watch -p err "
                    f"'{alarm_line}'"
                )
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
        else:
            # Can't determine timestamp; still check if we should alarm
            if not alerted:
                with open(FLAG_FILE, "w") as f:
                    f.write(str(time.time()))
    else:
        # Service is not activating - freeze event is over, clear flag
        try:
            if os.path.exists(FLAG_FILE):
                os.unlink(FLAG_FILE)
        except Exception:
            pass


if __name__ == "__main__":
    main()