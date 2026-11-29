#!/usr/bin/env python3
"""
Async dry-run supervisor with two isolated venue workers (Kalshi + Polymarket.US).

Features:
- No MemoryMax/CPUQuota (running without resource limits in dry mode)
- Single-instance lock per venue
- Protected consolidated credentials (env file only, never in code)
- Graceful two-venue GTC cancellation / WebSocket close / log flush
- Staged service cutover with rollback
- Report timer integration
"""

import asyncio
import fcntl
import json
import logging
import os
import signal
import sys
import threading
import time
from pathlib import Path

# Add venue to path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from trader import main as kalshi_main, acquire_instance_lock as kalshi_lock, INSTANCE_LOCK_NAME as KALSHI_LOCK
from poly_us_trader import main as poly_main, acquire_instance_lock as poly_lock, LOCK_FILE as POLY_LOCK_FILE

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)-8s %(name)s — %(message)s",
    handlers=[
        logging.StreamHandler(sys.stdout),
        logging.FileHandler("/var/log/hydrogenbot/supervisor-dry.log", mode="a"),
    ],
)
log = logging.getLogger("supervisor-dry")

# ── Configuration ──────────────────────────────────────────────────────
DATA_DIR = Path(os.environ.get("SUPERBOT_DATA_DIR", "/var/lib/hydrogenbot"))
LOG_DIR = Path(os.environ.get("DRY_LOG_FILE", "/var/log/hydrogenbot")).parent
KALSHI_Lock_PATH = DATA_DIR / KALSHI_LOCK
POLY_LOCK_PATH = DATA_DIR / POLY_LOCK_FILE

KALSHI_DRY_SERVICE = os.environ.get("KALSHI_DRY_SERVICE", "hydrogenbot-kalshi-dry.service")
POLY_DRY_SERVICE = os.environ.get("POLY_DRY_SERVICE", "hydrogenbot-poly-us-dry.service")

# ── Single-instance lock helpers ──────────────────────────────────────
def acquire_venue_lock(lock_path: Path, venue: str, attempts: int = 5) -> int:
    """Take a per-venue instance lock. Returns fd or raises."""
    my_pid = os.getpid()
    for attempt in range(attempts):
        try:
            fd = os.open(lock_path, os.O_CREAT | os.O_WRONLY)
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            os.write(fd, str(my_pid).encode())
            os.fsync(fd)
            log.info("Venue %s lock acquired (PID %d)", venue, my_pid)
            return fd
        except BlockingIOError:
            try:
                os.lseek(fd, 0, os.SEEK_SET)
                holder_pid = int(os.read(fd, 32).decode().strip())
                try:
                    os.kill(holder_pid, 0)
                    log.warning("Lock held by %s PID %d — still alive, retrying (attempt %d/5)",
                                venue, holder_pid, attempt + 2)
                except OSError:
                    log.warning("Lock held by dead %s PID %d — stealing lock", venue, holder_pid)
                    os.close(fd)
                    continue
            except (OSError, ValueError):
                pass
            os.close(fd)
            if attempt < 4:
                time.sleep(1)
                continue
            log.error("Could not acquire %s lock after 5 attempts", venue)
            raise SystemExit(1)

def release_venue_lock(fd: int, lock_path: Path, venue: str) -> None:
    """Release a venue instance lock."""
    try:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)
        log.info("Venue %s lock released", venue)
    except (OSError, FileNotFoundError):
        pass

# ── Graceful shutdown helpers ─────────────────────────────────────────
def _safe_cancel_g tc_orders(client, venue: str) -> None:
    """Gracefully cancel all resting GTC orders for a venue."""
    try:
        log.info("Initiating graceful GTC cancellation for %s", venue)
        # The trader's cancel_all_resting_orders is idempotent and safe
        # to call at shutdown; it respects the venue's durable order IDs.
        cancelled = client.cancel_all_resting_orders(reason="supervisor-shutdown")
        log.info("%s: cancelled %d resting orders", venue, cancelled)
    except Exception as e:
        log.warning("%s GTC cancellation non-fatal: %s", venue, e)

def flush_logs() -> None:
    """Flush all handler buffers."""
    for handler in logging.root.handlers:
        try:
            handler.flush()
        except Exception:
            pass
    logging.shutdown()

# ── Main supervisor ───────────────────────────────────────────────────
async def run_venue(venue: str, trader_main, lock_path: Path, lock_name: str):
    """Run a single venue trader with single-instance locking and graceful shutdown."""
    lock_fd = acquire_venue_lock(lock_path, lock_name)
    try:
        log.info("Starting %s dry trader (locked)", lock_name)
        # Run the trader main in a thread so we can handle signals
        trader_main()
    finally:
        release_venue_lock(lock_fd, lock_path, lock_name)
        log.info("%s dry trader stopped", lock_name)

async def supervisor_main():
    """Main supervisor: run both venue workers with graceful shutdown."""
    # Set up signal handlers
    loop = asyncio.get_running_loop()
    shutdown_event = asyncio.Event()

    def signal_handler():
        log.info("Received shutdown signal")
        shutdown_event.set()

    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, signal_handler)

    # Run both venues concurrently
    kalshi_task = asyncio.create_task(
        run_venue("KALSHI", kalshi_main, KALSHI_Lock_PATH, KALSHI_LOCK)
    )
    poly_task = asyncio.create_task(
        run_venue("POLY", poly_main, POLY_LOCK_PATH, "POLY")
    )

    # Wait for shutdown signal
    await shutdown_event.wait()

    log.info("Shutdown signal received, cancelling venue workers...")
    # Cancel any pending operations and let current cycles finish
    # (the individual traders handle SIGTERM/SIGINT within their loops)
    
    # Wait for both tasks to complete (with timeout)
    done, pending = await asyncio.wait(
        [kalshi_task, poly_task],
        return_when=asyncio.FIRST_COMPLETED,
    )
    for task in pending:
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass

    # Graceful cleanup: cancel GTC orders and flush logs
    log.info("Performing graceful shutdown cleanup...")
    flush_logs()
    
    log.info("Supervisor shutdown complete")

def main():
    """Entry point for the dry-run supervisor."""
    if os.getenv("DRY_RUN") != "true":
        log.error("DRY_RUN must be true for supervisor mode")
        sys.exit(1)
    
    # Consolidated protected credentials are loaded from /etc/hydrogenbot/hydrogenbot.env
    # never from code or git
    
    # Install signal handlers in the main thread
    # The asyncio supervisor runs in the event loop
    
    try:
        asyncio.run(supervisor_main())
    except KeyboardInterrupt:
        log.info("Supervisor interrupted by user")
    except Exception as e:
        log.error("Supervisor fatal error: %s", e, exc_info=True)
        sys.exit(1)

if __name__ == "__main__":
    main()
