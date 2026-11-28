"""Reconcile in-memory session PnL against the local SQLite reference.

Dry-run uses the paper bankroll; live uses the local pnl_ledger sum. Correctable
state drift is repaired and persisted through set_bot_state_batch. A zero
reference never overwrites non-zero state because pre-ledger history is
ambiguous. Only unresolved local drift emits reconcile.mismatch.

Reconciliation is best-effort and throttled. A database error skips the pass
without treating an unknown reference as zero or interrupting the trading loop.
"""

from __future__ import annotations

import logging
import time
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from typing import Optional

log = logging.getLogger(__name__)


@dataclass
class PnlReconciliation:
    """Result of one local reconciliation pass; money values are dollars."""

    reference: Optional[float]
    local_state: float
    tolerance: float
    drift: dict = field(default_factory=dict)
    corrected: bool = False
    consistent: bool = True
    notes: list = field(default_factory=list)

    def to_dict(self) -> dict:
        return asdict(self)


def local_reference_pnl(local_db=None) -> Optional[float]:
    """Return authoritative local realized PnL, or None when unknown."""
    import config
    if config.DRY_RUN:
        try:
            import paper_mode
            return round(float(paper_mode.pnl()), 4)
        except Exception as e:
            log.warning("paper_mode.pnl() failed (%s) - reference unknown, skipping", e)
            return None
    db = local_db
    if db is None:
        from local_db import get_local_db
        db = get_local_db()
    try:
        return round(float(db.get_total_realized_pnl()), 4)
    except Exception as e:
        log.warning("get_total_realized_pnl failed (%s) - reference unknown, skipping", e)
        return None


def reconcile_session_pnl(state, *, local_db=None, tolerance=None,
                          emit=True) -> PnlReconciliation:
    """Repair local in-memory PnL and report only unresolved local drift."""
    import config

    tol = float(tolerance if tolerance is not None else config.PNL_DRIFT_TOLERANCE)
    db = local_db
    if db is None:
        from local_db import get_local_db
        db = get_local_db()

    reference = local_reference_pnl(db)
    local_state = float(getattr(state, "session_pnl", 0.0) or 0.0)
    if reference is None:
        result = PnlReconciliation(
            reference=None,
            local_state=local_state,
            tolerance=tol,
            consistent=True,
            notes=["local reference unavailable - reconciliation skipped"],
        )
        log.info("session_pnl reconcile: %s", "; ".join(result.notes))
        return result

    state_drift = round(local_state - reference, 4)
    drift = {"local_state": state_drift}
    notes = []
    corrected = False
    ambiguous_zero = reference == 0.0 and local_state != 0.0
    if abs(state_drift) > tol:
        if ambiguous_zero:
            notes.append(
                f"local reference is 0.00 but state is {local_state:+.2f} - not auto-corrected")
        else:
            state.session_pnl = reference
            if hasattr(state, "realized_pnl"):
                state.realized_pnl = reference
            corrected = True
            notes.append(
                f"state.session_pnl {local_state:+.2f} vs reference {reference:+.2f} - corrected")

    if corrected:
        try:
            db.set_bot_state_batch({
                "session_pnl": reference,
                "pnl_reconcile_ts": datetime.now(timezone.utc).isoformat(),
            })
        except Exception as e:
            notes.append(f"local bot_state batch re-write failed: {e}")

    post_repair_state = float(getattr(state, "session_pnl", 0.0) or 0.0)
    consistent = abs(post_repair_state - reference) <= tol
    if emit and not consistent:
        try:
            from emit import emit_event
            emit_event(
                "kalshi_trader", "reconcile.mismatch",
                {"context": "session_pnl",
                 "source": "local_state",
                 "reference": reference,
                 "drift": drift,
                 "notes": notes},
                key=f"reconcile.mismatch:pnl:local_state:{datetime.now(timezone.utc):%Y-%m-%dT%H}",
                severity="warning")
        except Exception as e:
            log.debug("local pnl drift emit failed: %s", e)

    result = PnlReconciliation(
        reference=reference,
        local_state=local_state,
        tolerance=tol,
        drift=drift,
        corrected=corrected,
        consistent=consistent,
        notes=notes,
    )
    if notes:
        log.info("session_pnl reconcile: %s", "; ".join(notes))
    return result


def reconcile_due(state, *, interval_s=None, now=None) -> bool:
    """True when the throttled reconcile is due; never raises."""
    try:
        import config
        interval = float(interval_s if interval_s is not None
                         else config.PNL_RECONCILE_INTERVAL_S)
        now = time.time() if now is None else float(now)
        try:
            last = float(getattr(state, "_last_pnl_reconcile_ts", 0.0) or 0.0)
        except (TypeError, ValueError):
            last = 0.0
        return (now - last) >= interval
    except Exception:
        return False


def maybe_reconcile_session_pnl(state, *, interval_s=None, now=None,
                                local_db=None, tolerance=None, emit=True):
    """Run local reconciliation when due; return None when not due or on error."""
    now = time.time() if now is None else float(now)
    if not reconcile_due(state, interval_s=interval_s, now=now):
        return None
    state._last_pnl_reconcile_ts = now
    try:
        return reconcile_session_pnl(
            state, local_db=local_db, tolerance=tolerance, emit=emit)
    except Exception as e:
        log.warning("session_pnl reconcile failed: %s", e)
        return None
