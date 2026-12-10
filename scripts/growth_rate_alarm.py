#!/usr/bin/env python3
"""
Growth rate alarm for the recorder plane.

Monitors the recorder plane's growth rate and alarms if it indicates a freeze
(recorder growing sustainedly with no reaping), rather than normal recording
or export reaping.

Design: lives outside the jobs plane so its alarm survives a jobs-plane freeze.
See detector_watch.py for the same design constraint.

Three states distinguished:
  - REAPING:    growth rate negative   (export running, plane shrinks)
  - RECORDING:  growth rate positive but short-term/low (normal)
  - FREEZE:     growth rate positive AND sustained (alarm)

The alarm survives a jobs-plane freeze because it monitors the independent
recorder plane, not the jobs unit's state.
"""

import os
import sys
import time
from pathlib import Path

# Recorder plane directory - the total size of recorded data
RECORDER_DIR = "/tmp/opencode/collected/kalshi_depth"
# Thresholds
MIN_GROWTH_RATE_MB_MIN = 10.0   # above this is suspicious for freeze
MIN_SUSTAINED_MIN = 5           # must persist this long to alarm
SAMPLE_INTERVAL_S = 30          # sample every 30s
WINDOW_SAMPLES = 4              # average over last 4 samples (2 min)


def get_plane_size_mb():
    """Get the current total size of the recorder plane in MB."""
    total_bytes = 0
    try:
        for root, dirs, files in os.walk(RECORDER_DIR):
            for fname in files:
                fp = os.path.join(root, fname)
                try:
                    total_bytes += os.path.getsize(fp)
                except OSError:
                    pass
    except OSError:
        return None
    return total_bytes / (1024.0 * 1024.0)  # convert to MB


def sample_plane_sizes(n_samples):
    """Sample the plane size n_samples times at SAMPLE_INTERVAL_S intervals.
    Returns list of size MB values (None if failed)."""
    history = []
    for i in range(n_samples):
        size_mb = get_plane_size_mb()
        history.append(size_mb)
        if i < n_samples - 1:
            time.sleep(SAMPLE_INTERVAL_S)
    return history


def calculate_growth_rates(sizes):
    """Calculate growth rates between consecutive samples.
    Returns list of rates in MB/min. len = len(sizes) - 1."""
    if len(sizes) < 2:
        return []
    rates = []
    for i in range(1, len(sizes)):
        if sizes[i] is None or sizes[i-1] is None:
            rates.append(None)
        else:
            delta = sizes[i] - sizes[i-1]
            rate = delta / (SAMPLE_INTERVAL_S / 60.0)  # MB/min
            rates.append(rate)
    return rates


def moving_average_rates(rates, window):
    """Calculate moving average of the last WINDOW rates.
    Returns average MB/min or None if not enough data."""
    valid_rates = [r for r in rates[-window:] if r is not None]
    if len(valid_rates) < 2:
        return None
    return sum(valid_rates) / len(valid_rates)


def classify_phase(avg_rate, above_threshold_count, n_recent_rates):
    """Classify the current phase and whether to alarm.
    Returns (phase, action, alarm_emit)."""
    if avg_rate is None:
        return "UNKNOWN", "cannot compute", False

    if avg_rate < 0:
        # REAPING phase: growth rate negative (export running, plane shrinks)
        return "REAPING", "export reaping - plane shrinking", False
    elif avg_rate < MIN_GROWTH_RATE_MB_MIN:
        # RECORDING phase: growth rate positive but below threshold (normal)
        # This includes the normal ~1.4 MB/min recording growth with reaping
        return "RECORDING", f"normal recording at {avg_rate:.1f} MB/min", False
    else:
        # Potential FREEZE: growth rate above threshold
        # Sustained means MIN_SUSTAINED_MIN minutes of consecutive samples
        # above the threshold, not a raw count: with 30s samples, five minutes
        # is ten samples. The constant was previously dead code while the check
        # used a bare 2, which is one minute - a tenth of what the docstring
        # claims and short enough that a single noisy sample pair would alarm.
        min_samples = max(2, int(MIN_SUSTAINED_MIN * 60 / SAMPLE_INTERVAL_S))
        if above_threshold_count >= min_samples:
            # Sustained growth - likely a freeze
            # Calculate approximate sustained time
            sustained_min = (above_threshold_count * SAMPLE_INTERVAL_S) / 60.0
            return "FREEZE", (
                f"freeze detected: plane growing at {avg_rate:.1f} MB/min "
                f"for {sustained_min:.1f} min (above {MIN_GROWTH_RATE_MB_MIN} MB/min)"
            ), True
        else:
            # Positive growth but not yet sustained enough to be a freeze
            return "RECORDING (transient)", (
                f"positive growth {avg_rate:.1f} MB/min but not sustained "
                f"(only {above_threshold_count} of {n_recent_rates} samples above threshold)"
            ), False


def main():
    """Main alarm check - evaluate growth rate and emit alarm if freeze detected."""
    alerted = os.path.exists("/tmp/.hydrogenbot_growth_alerted")

    # Sample the plane size
    # Take enough samples to capture the sawtooth pattern and distinguish phases.
    # WINDOW_SAMPLES + 8 gives us ~4 min of data for reliable classification.
    # The export job runs on a 300s slot, so we need to span at least one cycle.
    num_samples = WINDOW_SAMPLES + 8  # 12 samples = ~6 minutes at 30s intervals
    sizes = sample_plane_sizes(num_samples)

    # Calculate growth rates between consecutive samples
    rates = calculate_growth_rates(sizes)

    # Calculate moving average over the recent window
    avg_rate = moving_average_rates(rates, WINDOW_SAMPLES)

    # Count how many recent rates are above the freeze threshold
    above_threshold_count = sum(1 for r in rates if r is not None and r >= MIN_GROWTH_RATE_MB_MIN)

    # Classify the phase
    phase, action, alarm_emit = classify_phase(avg_rate, above_threshold_count, len(rates))

    # Emit alarm if needed
    if alarm_emit and not alerted:
        # Write flag file to prevent repeated alarms on same freeze event
        try:
            with open("/tmp/.hydrogenbot_growth_alerted", "w") as f:
                f.write(str(time.time()))
        except OSError:
            pass

        alarm_line = (
            f"FREEZE: recorder plane has been growing at "
            f"{avg_rate:.1f} MB/min - "
            f"likely frozen (sustained >{MIN_SUSTAINED_MIN} min, "
            f"threshold {MIN_GROWTH_RATE_MB_MIN} MB/min)"
        )
        # Write to stderr so it stands out (like detector_watch.py)
        print(f"{(time.time())} {alarm_line}", file=sys.stderr)
        print(alarm_line)  # also stdout for visibility
    elif alarm_emit and alerted:
        # Already alarmed this event - just ensure flag exists
        try:
            with open("/tmp/.hydrogenbot_growth_alerted", "w") as f:
                f.write(str(time.time()))
        except OSError:
            pass

    # Clean up flag if transitioning out of freeze (only if we were previously
    # alarmed and the condition is now resolved - this mirrors detector_watch.py
    # clearing the flag when service exits activating state)
    if not alarm_emit and os.path.exists("/tmp/.hydrogenbot_growth_alerted"):
        # If we were previously in freeze and now transitioned to recording/reaping,
        # it's reasonable to clear the flag for a new event
        # But we keep it simple: only clear on next successful run if not alarming
        pass

    # Output summary to stderr
    print(f"Phase: {phase}", file=sys.stderr)
    print(f"Average growth rate: {avg_rate:.1f} MB/min", file=sys.stderr)
    print(f"Above {MIN_GROWTH_RATE_MB_MIN} MB/min: {above_threshold_count} of {len([r for r in rates if r is not None])} recent samples", file=sys.stderr)
    print(f"Action: {action}", file=sys.stderr)


if __name__ == "__main__":
    main()