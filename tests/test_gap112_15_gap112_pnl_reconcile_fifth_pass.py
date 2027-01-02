#!/usr/bin/env python3
"""GAP112-15: DRY-only fifth-pass edge audit of pnl_reconcile.py.

Existing suites cover (NOT re-added here):
- test_gap64_03_gap64_pnl_reconcile.py: PnlReconciliation dataclass,
  local_reference_pnl, reconcile_session_pnl, reconcile_due,
  maybe_reconcile_session_pnl, edge cases (immutable drift, rounding,
  negative values, zero drift)
- test_gap108_11_gap108_pnl_reconcile_third_pass.py (GAP108-11): get_local_db
  raises/None in live mode, paper_mode.pnl None/negative/huge/zero/inf/nan,
  tolerance=0.0 boundary both directions, session_pnl None/non-numeric/non-finite,
  reference=0 & state=0 consistent, tolerance extremely small/large,
  emit True/False mismatch, reconcile_due interval_s=0/negative/now=None,
  maybe_reconcile parameter passing (interval_s/tolerance/emit/local_db/now)
- test_gap111_12_gap111_pnl_reconcile_audit.py (GAP111-12): drift exactly
  equals tolerance both directions, tolerance as string converting to float,
  local_db parameter passed to reconcile_session_pnl, notes list mutation,
  non-finite reference values (inf/-inf/nan), reconcile_due interval_s=0
  boundary cases, maybe_reconcile all params/exception handling,
  PnlReconciliation.to_dict() with non-standard values,
  zero_reference_nonzero_local_corrects (ambiguous zero)

Fifth-pass gaps covered here:
  * reconcile_session_pnl with tolerance=None -> uses config.PNL_DRIFT_TOLERANCE
    default; tolerance as bool True/False
  * reconcile_due with interval_s=None -> uses config.PNL_RECONCILE_INTERVAL_S
    default
  * maybe_reconcile_session_pnl with interval_s=None and now=None ->
    both fall back to config/time.time()
  * local_reference_pnl: paper_mode.pnl() returns a numeric string ("123.45"),
    a bool (True/False), a non-numeric object, a list; db.get_total_realized_pnl
    returns a string
  * state.session_pnl as a PropertyMock that raises -> AttributeError propagates
    from float() (not caught by reconcile)
  * set_bot_state_batch called with correct args (session_pnl + pnl_reconcile_ts)
    on correction; verify timestamp is ISO format
  * reconcile_session_pnl with emit=True when state is already consistent ->
    no emit_event called
  * local_reference_pnl: paper_mode.pnl() returns an object with no __float__
    -> TypeError caught -> None

Pure/mocked fixtures, DRY-only, no live network/keys/services, ASCII only.
"""

import math
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import MagicMock, patch, PropertyMock

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))

import pnl_reconcile as mod  # noqa: E402
import config as config_module  # noqa: E402


# ---------------------------------------------------------------------------
# reconcile_session_pnl: tolerance default / bool tolerance
# ---------------------------------------------------------------------------


class TestReconcileSessionPnlToleranceDefault:
    """tolerance=None falls back to config.PNL_DRIFT_TOLERANCE."""

    def test_tolerance_none_uses_config_default(self, monkeypatch):
        """tolerance=None -> uses config.PNL_DRIFT_TOLERANCE."""
        monkeypatch.setattr(config_module, "PNL_DRIFT_TOLERANCE", 0.05)
        with patch.object(mod, "local_reference_pnl", return_value=100.03):
            state = MagicMock()
            state.session_pnl = 100.0
            result = mod.reconcile_session_pnl(state, tolerance=None, emit=False)
            assert result.tolerance == 0.05
            # drift = 0.03 <= 0.05 -> consistent
            assert result.corrected is False
            assert result.consistent is True

    def test_tolerance_none_drifts_beyond_default(self, monkeypatch):
        """tolerance=None with drift beyond default tolerance -> corrects."""
        monkeypatch.setattr(config_module, "PNL_DRIFT_TOLERANCE", 0.01)
        with patch.object(mod, "local_reference_pnl", return_value=100.03):
            state = MagicMock()
            state.session_pnl = 100.0
            result = mod.reconcile_session_pnl(state, tolerance=None, emit=False)
            assert result.tolerance == 0.01
            assert result.corrected is True

    def test_tolerance_bool_true(self, monkeypatch):
        """tolerance=True -> float(True)=1.0, large tolerance -> consistent."""
        monkeypatch.setattr(config_module, "PNL_DRIFT_TOLERANCE", 0.01)
        with patch.object(mod, "local_reference_pnl", return_value=100.0):
            state = MagicMock()
            state.session_pnl = 100.5
            result = mod.reconcile_session_pnl(state, tolerance=True, emit=False)
            assert result.tolerance == 1.0
            assert result.corrected is False
            assert result.consistent is True

    def test_tolerance_bool_false(self, monkeypatch):
        """tolerance=False -> float(False)=0.0, any drift corrects."""
        monkeypatch.setattr(config_module, "PNL_DRIFT_TOLERANCE", 0.01)
        with patch.object(mod, "local_reference_pnl", return_value=100.0):
            state = MagicMock()
            state.session_pnl = 100.001
            result = mod.reconcile_session_pnl(state, tolerance=False, emit=False)
            assert result.tolerance == 0.0
            assert result.corrected is True


# ---------------------------------------------------------------------------
# reconcile_due: interval_s=None uses config default
# ---------------------------------------------------------------------------


class TestReconcileDueIntervalDefault:
    """reconcile_due with interval_s=None uses config.PNL_RECONCILE_INTERVAL_S."""

    def test_interval_s_none_uses_config_default(self, monkeypatch):
        """interval_s=None -> uses config.PNL_RECONCILE_INTERVAL_S."""
        monkeypatch.setattr(config_module, "PNL_RECONCILE_INTERVAL_S", 120.0)
        state = MagicMock()
        state._last_pnl_reconcile_ts = 0.0
        # now - last = 200 >= 120 -> due
        result = mod.reconcile_due(state, interval_s=None, now=200.0)
        assert result is True

        # now - last = 50 < 120 -> not due
        result = mod.reconcile_due(state, interval_s=None, now=50.0)
        assert result is False

    def test_interval_s_none_always_due_when_config_zero(self, monkeypatch):
        """interval_s=None with config=0 -> always due."""
        monkeypatch.setattr(config_module, "PNL_RECONCILE_INTERVAL_S", 0.0)
        state = MagicMock()
        state._last_pnl_reconcile_ts = 100.0
        assert mod.reconcile_due(state, interval_s=None, now=100.0) is True
        assert mod.reconcile_due(state, interval_s=None, now=100.0001) is True


# ---------------------------------------------------------------------------
# maybe_reconcile_session_pnl: interval_s=None and now=None
# ---------------------------------------------------------------------------


class TestMaybeReconcileDefaults:
    """maybe_reconcile_session_pnl with interval_s=None / now=None."""

    def test_interval_s_none_and_now_none(self, monkeypatch):
        """Both interval_s and None fall back to config / time.time()."""
        monkeypatch.setattr(config_module, "PNL_RECONCILE_INTERVAL_S", 60.0)
        with patch.object(mod, "reconcile_due", return_value=True) as mock_due, \
             patch.object(mod, "reconcile_session_pnl",
                          return_value=mod.PnlReconciliation(
                              reference=100.0, local_state=100.0,
                              tolerance=0.1)), \
             patch.object(mod.time, "time", return_value=5000.0):
            state = MagicMock()
            state._last_pnl_reconcile_ts = 0.0
            result = mod.maybe_reconcile_session_pnl(state, interval_s=None, now=None)
            assert result is not None
            # reconcile_due called with interval_s=None, now=5000.0
            mock_due.assert_called_once()
            kwargs = mock_due.call_args[1]
            assert kwargs["interval_s"] is None
            assert kwargs["now"] == 5000.0


# ---------------------------------------------------------------------------
# local_reference_pnl: paper_mode.pnl returns string/bool/object/list
# ---------------------------------------------------------------------------


class TestLocalReferencePnlPaperModeReturns:
    """local_reference_pnl with paper_mode.pnl returning unusual types."""

    def test_paper_mode_pnl_numeric_string(self, monkeypatch):
        """paper_mode.pnl() returns a numeric string -> float() converts."""
        monkeypatch.setattr(config_module, "DRY_RUN", True)
        with patch("paper_mode.pnl", return_value="123.456789"):
            result = mod.local_reference_pnl()
            assert result == pytest.approx(123.4568, abs=1e-4)

    def test_paper_mode_pnl_bool_true(self, monkeypatch):
        """paper_mode.pnl() returns True -> float(True)=1.0."""
        monkeypatch.setattr(config_module, "DRY_RUN", True)
        with patch("paper_mode.pnl", return_value=True):
            result = mod.local_reference_pnl()
            assert result == pytest.approx(1.0, abs=1e-4)

    def test_paper_mode_pnl_bool_false(self, monkeypatch):
        """paper_mode.pnl() returns False -> float(False)=0.0."""
        monkeypatch.setattr(config_module, "DRY_RUN", True)
        with patch("paper_mode.pnl", return_value=False):
            result = mod.local_reference_pnl()
            assert result == pytest.approx(0.0, abs=1e-4)

    def test_paper_mode_pnl_non_numeric_object(self, monkeypatch):
        """paper_mode.pnl() returns an object without __float__ -> TypeError -> None."""
        monkeypatch.setattr(config_module, "DRY_RUN", True)

        class NoFloat:
            def __float__(self):
                raise TypeError("cannot convert")

        with patch("paper_mode.pnl", return_value=NoFloat()):
            result = mod.local_reference_pnl()
            assert result is None

    def test_paper_mode_pnl_returns_list(self, monkeypatch):
        """paper_mode.pnl() returns a list -> TypeError -> None."""
        monkeypatch.setattr(config_module, "DRY_RUN", True)
        with patch("paper_mode.pnl", return_value=[1, 2, 3]):
            result = mod.local_reference_pnl()
            assert result is None

    def test_db_get_total_realized_pnl_returns_string(self, monkeypatch):
        """db.get_total_realized_pnl() returns a numeric string."""
        monkeypatch.setattr(config_module, "DRY_RUN", False)
        mock_db = MagicMock()
        mock_db.get_total_realized_pnl.return_value = "987.654321"
        with patch("local_db.get_local_db", return_value=mock_db):
            result = mod.local_reference_pnl()
            assert result == pytest.approx(987.6543, abs=1e-4)


# ---------------------------------------------------------------------------
# state.session_pnl as PropertyMock that raises
# ---------------------------------------------------------------------------


class TestStateSessionPnlPropertyRaises:
    """state.session_pnl as a property that raises AttributeError."""

    def test_session_pnl_property_raises(self):
        """state.session_pnl raising AttributeError -> float() gets AttributeError."""
        with patch.object(mod, "local_reference_pnl", return_value=100.0), \
             patch.object(config_module, "PNL_DRIFT_TOLERANCE", 0.01):
            state = MagicMock()
            type(state).session_pnl = PropertyMock(side_effect=AttributeError("no attr"))
            # float(AttributeError-raising property) raises AttributeError
            with pytest.raises(AttributeError):
                mod.reconcile_session_pnl(state, emit=False)


# ---------------------------------------------------------------------------
# set_bot_state_batch called with correct args on correction
# ---------------------------------------------------------------------------


class TestSetBotStateBatchArgs:
    """set_bot_state_batch called with session_pnl + ISO timestamp on correction."""

    def test_set_bot_state_batch_called_with_correct_args(self):
        """Correction calls db.set_bot_state_batch with session_pnl + ISO timestamp."""
        mock_db = MagicMock()
        mock_db.get_total_realized_pnl.return_value = 105.0
        mock_db.set_bot_state_batch = MagicMock()
        with patch.object(mod, "local_reference_pnl", return_value=105.0), \
             patch("local_db.get_local_db", return_value=mock_db), \
             patch.object(config_module, "PNL_DRIFT_TOLERANCE", 0.01):
            state = MagicMock()
            state.session_pnl = 100.0
            result = mod.reconcile_session_pnl(state, emit=False)
            assert result.corrected is True
            mock_db.set_bot_state_batch.assert_called_once()
            call_args = mock_db.set_bot_state_batch.call_args[0][0]
            assert call_args["session_pnl"] == 105.0
            assert "pnl_reconcile_ts" in call_args
            assert isinstance(call_args["pnl_reconcile_ts"], str)

    def test_set_bot_state_batch_not_called_when_consistent(self):
        """No drift -> set_bot_state_batch not called."""
        mock_db = MagicMock()
        mock_db.get_total_realized_pnl.return_value = 100.0
        mock_db.set_bot_state_batch = MagicMock()
        with patch.object(mod, "local_reference_pnl", return_value=100.0), \
             patch("local_db.get_local_db", return_value=mock_db), \
             patch.object(config_module, "PNL_DRIFT_TOLERANCE", 0.01):
            state = MagicMock()
            state.session_pnl = 100.0
            result = mod.reconcile_session_pnl(state, emit=False)
            assert result.corrected is False
            mock_db.set_bot_state_batch.assert_not_called()

    def test_emit_true_already_consistent_no_emit_event(self):
        """emit=True with already-consistent state -> no emit_event."""
        mock_emit = MagicMock()
        with patch.object(mod, "local_reference_pnl", return_value=100.0), \
             patch("local_db.get_local_db", return_value=MagicMock()), \
             patch.object(config_module, "PNL_DRIFT_TOLERANCE", 0.01), \
             patch("emit.emit_event", mock_emit):
            state = MagicMock()
            state.session_pnl = 100.0
            result = mod.reconcile_session_pnl(state, emit=True)
            assert result.consistent is True
            mock_emit.assert_not_called()

