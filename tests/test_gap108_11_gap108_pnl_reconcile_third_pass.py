#!/usr/bin/env python3
"""
GAP108-11: Third-pass edge audit of pnl_reconcile.py.

Existing test_gap64_03_gap64_pnl_reconcile.py covers:
  * PnlReconciliation dataclass (creation, defaults, to_dict)
  * local_reference_pnl (dry run paper_mode, paper_mode fails, live mode with/without db)
  * reconcile_session_pnl (reference none skips, drift within/exceeds tolerance,
    ambiguous zero not corrected, ambiguous zero within tolerance,
    db batch write on correction/failure, realized_pnl also corrected,
    realized_pnl attribute missing, zero drift)
  * reconcile_due (due/not due/first run/default interval/invalid last_ts/exception)
  * maybe_reconcile_session_pnl (not due/due/exception/updates ts/passes all params)
  * Edge cases (immutable drift, rounding, negative values, zero drift)

New coverage (gaps):
  * local_reference_pnl: get_local_db raises in live mode (propagates),
    get_local_db returns None (AttributeError caught -> None),
    paper_mode.pnl returns None/negative/huge/zero/inf/nan
  * reconcile_session_pnl: tolerance=0.0 exact boundary (both directions),
    state.session_pnl=None (-> 0.0), state.session_pnl non-numeric (ValueError),
    reference=0.0 & local_state=0.0 consistent, tolerance extremely small/large,
    emit=True mismatch calls emit_event, emit=False suppresses,
    non-finite session_pnl (inf corrects, nan doesn't correct)
  * reconcile_due: interval_s=0 always due, now equals last_ts not due,
    now=None uses time.time(), interval_s negative always due
  * maybe_reconcile_session_pnl: interval_s=0, interval_s negative, emit=False,
    parameter passing (interval_s/tolerance/emit/local_db/now)

Pure/mocked fixtures, no live network/keys/services, ASCII only.
"""

import math
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

import config as config_module  # noqa: E402
import pytest  # noqa: E402

sys.path.insert(0, str(Path(__file__).parent.parent))
import pnl_reconcile as mod  # noqa: E402


class TestLocalReferencePnlEdgeCases:
    """Tests for local_reference_pnl edge cases not covered by existing suite."""

    def test_get_local_db_raises_in_live_mode_propagates(self):
        """get_local_db() raising in live mode propagates out of local_reference_pnl."""
        with patch.object(config_module, "DRY_RUN", False), \
             patch("local_db.get_local_db",
                   side_effect=Exception("db connection failed")):
            with pytest.raises(Exception):
                mod.local_reference_pnl()

    def test_get_local_db_returns_none_in_live_mode(self):
        """get_local_db() returning None -> AttributeError caught -> None."""
        with patch.object(config_module, "DRY_RUN", False), \
             patch("local_db.get_local_db", return_value=None):
            result = mod.local_reference_pnl()
            assert result is None

    def test_paper_mode_pnl_returns_none(self):
        """paper_mode.pnl() returns None -> float(None) TypeError caught -> None."""
        with patch.object(config_module, "DRY_RUN", True), \
             patch("paper_mode.pnl", return_value=None):
            result = mod.local_reference_pnl()
            assert result is None

    def test_paper_mode_pnl_negative(self):
        """paper_mode.pnl() returns negative value, rounded to 4 dp."""
        with patch.object(config_module, "DRY_RUN", True), \
             patch("paper_mode.pnl", return_value=-500.123456):
            result = mod.local_reference_pnl()
            assert result == -500.1235

    def test_paper_mode_pnl_huge(self):
        """paper_mode.pnl() returns huge value."""
        with patch.object(config_module, "DRY_RUN", True), \
             patch("paper_mode.pnl", return_value=1e12):
            result = mod.local_reference_pnl()
            assert result == 1000000000000.0

    def test_paper_mode_pnl_zero(self):
        """paper_mode.pnl() returns zero."""
        with patch.object(config_module, "DRY_RUN", True), \
             patch("paper_mode.pnl", return_value=0.0):
            result = mod.local_reference_pnl()
            assert result == 0.0

    def test_paper_mode_pnl_inf(self):
        """paper_mode.pnl() returns inf -> round(inf, 4) = inf."""
        with patch.object(config_module, "DRY_RUN", True), \
             patch("paper_mode.pnl", return_value=float("inf")):
            result = mod.local_reference_pnl()
            assert math.isinf(result)

    def test_paper_mode_pnl_nan(self):
        """paper_mode.pnl() returns nan -> round(nan, 4) = nan."""
        with patch.object(config_module, "DRY_RUN", True), \
             patch("paper_mode.pnl", return_value=float("nan")):
            result = mod.local_reference_pnl()
            assert math.isnan(result)


class TestReconcileSessionPnlEdgeCases:
    """Tests for reconcile_session_pnl edge cases not covered."""

    def _patch_ref(self, value, tol):
        patcher_ref = patch.object(mod, "local_reference_pnl", return_value=value)
        patcher_tol = patch.object(config_module, "PNL_DRIFT_TOLERANCE", tol)
        patcher_ref.start()
        patcher_tol.start()
        return patcher_ref, patcher_tol

    def test_tolerance_zero_exact_match_required(self):
        """tolerance=0.0 means any non-zero drift triggers correction."""
        pref, ptol = self._patch_ref(100.01, 0.0)
        try:
            state = MagicMock()
            state.session_pnl = 100.0
            result = mod.reconcile_session_pnl(state, emit=False)
            assert result.corrected is True
            assert result.reference == 100.01
        finally:
            pref.stop(); ptol.stop()

    def test_tolerance_zero_exact_match_no_drift(self):
        """tolerance=0.0 with exact match - no correction needed."""
        pref, ptol = self._patch_ref(100.0, 0.0)
        try:
            state = MagicMock()
            state.session_pnl = 100.0
            result = mod.reconcile_session_pnl(state, emit=False)
            assert result.corrected is False
            assert result.consistent is True
            assert result.drift == {"local_state": 0.0}
        finally:
            pref.stop(); ptol.stop()

    def test_state_session_pnl_none(self):
        """state.session_pnl is None -> treated as 0.0."""
        pref, ptol = self._patch_ref(100.0, 0.01)
        try:
            state = MagicMock()
            state.session_pnl = None
            result = mod.reconcile_session_pnl(state, emit=False)
            assert result.local_state == 0.0
            assert result.drift == {"local_state": -100.0}
            assert result.corrected is True
        finally:
            pref.stop(); ptol.stop()

    def test_state_session_pnl_non_numeric_raises(self):
        """state.session_pnl non-numeric string -> ValueError from float()."""
        pref, ptol = self._patch_ref(100.0, 0.01)
        try:
            state = MagicMock()
            state.session_pnl = "not_a_number"
            with pytest.raises(ValueError):
                mod.reconcile_session_pnl(state, emit=False)
        finally:
            pref.stop(); ptol.stop()

    def test_zero_reference_zero_state_consistent(self):
        """reference=0.0 and local_state=0.0 -> consistent, no correction."""
        pref, ptol = self._patch_ref(0.0, 0.01)
        try:
            state = MagicMock()
            state.session_pnl = 0.0
            result = mod.reconcile_session_pnl(state, emit=False)
            assert result.corrected is False
            assert result.consistent is True
            assert result.drift == {"local_state": 0.0}
        finally:
            pref.stop(); ptol.stop()

    def test_tolerance_extremely_small(self):
        """Tolerance 1e-12: a drift that survives 4dp rounding exceeds it and corrects."""
        pref, ptol = self._patch_ref(100.0, 1e-12)
        try:
            state = MagicMock()
            state.session_pnl = 100.0 + 0.001   # drift rounds to 0.001 > 1e-12
            result = mod.reconcile_session_pnl(state, emit=False)
            assert result.corrected is True
        finally:
            pref.stop(); ptol.stop()

    def test_tolerance_extremely_large(self):
        """Tolerance 1e12: huge drift is within it, no correction."""
        pref, ptol = self._patch_ref(100.0, 1e12)
        try:
            state = MagicMock()
            state.session_pnl = 100.0 + 1e6
            result = mod.reconcile_session_pnl(state, emit=False)
            assert result.corrected is False
            assert result.consistent is True
        finally:
            pref.stop(); ptol.stop()

    def test_emit_true_with_mismatch_emits_event(self):
        """emit=True with unresolved (uncorrected) mismatch calls emit_event."""
        # Ambiguous zero (reference=0.0, local_state=10.0): not auto-corrected,
        # so post-repair drift stays > tol → inconsistent → emit_event fires.
        pref, ptol = self._patch_ref(0.0, 0.01)
        try:
            with patch("local_db.get_local_db", return_value=MagicMock()), \
                 patch("emit.emit_event") as mock_emit_event:
                state = MagicMock()
                state.session_pnl = 10.0
                result = mod.reconcile_session_pnl(state, emit=True)
                assert result.corrected is False
                assert result.consistent is False
                mock_emit_event.assert_called_once()
                payload = mock_emit_event.call_args[0][2]
                assert payload["context"] == "session_pnl"
                assert payload["source"] == "local_state"
        finally:
            pref.stop(); ptol.stop()

    def test_emit_false_no_emit_event(self):
        """emit=False does not call emit_event even on mismatch."""
        pref, ptol = self._patch_ref(105.0, 0.01)
        try:
            with patch("local_db.get_local_db", return_value=MagicMock()), \
                 patch("emit.emit_event") as mock_emit_event:
                state = MagicMock()
                state.session_pnl = 100.0
                result = mod.reconcile_session_pnl(state, emit=False)
                assert result.corrected is True
                mock_emit_event.assert_not_called()
        finally:
            pref.stop(); ptol.stop()

    def test_non_finite_session_pnl_inf(self):
        """session_pnl=inf -> drift=inf, corrected (reference replaces state)."""
        pref, ptol = self._patch_ref(100.0, 0.01)
        try:
            state = MagicMock()
            state.session_pnl = float("inf")
            result = mod.reconcile_session_pnl(state, emit=False)
            assert result.corrected is True
            assert result.reference == 100.0
        finally:
            pref.stop(); ptol.stop()

    def test_non_finite_session_pnl_nan(self):
        """session_pnl=nan -> nan comparisons are False: not corrected, not consistent."""
        pref, ptol = self._patch_ref(100.0, 0.01)
        try:
            state = MagicMock()
            state.session_pnl = float("nan")
            result = mod.reconcile_session_pnl(state, emit=False)
            assert result.corrected is False
            assert result.consistent is False
        finally:
            pref.stop(); ptol.stop()


class TestReconcileDueEdgeCases:
    """Tests for reconcile_due edge cases not covered."""

    def test_interval_s_zero_always_due(self):
        """interval_s=0 means any time difference (including zero) triggers due."""
        state = MagicMock()
        state._last_pnl_reconcile_ts = 1000.0
        assert mod.reconcile_due(state, interval_s=0.0, now=1000.0) is True
        assert mod.reconcile_due(state, interval_s=0.0, now=1000.0001) is True

    def test_now_equals_last_ts_not_due(self):
        """now exactly equals last_ts -> 0 >= interval is False when interval>0."""
        with patch.object(config_module, "PNL_RECONCILE_INTERVAL_S", 60.0):
            state = MagicMock()
            state._last_pnl_reconcile_ts = 1000.0
            assert mod.reconcile_due(state, interval_s=60.0, now=1000.0) is False

    def test_now_is_none_uses_time_time(self):
        """now=None uses time.time()."""
        with patch.object(config_module, "PNL_RECONCILE_INTERVAL_S", 60.0), \
             patch("pnl_reconcile.time.time", return_value=1100.0):
            state = MagicMock()
            state._last_pnl_reconcile_ts = 1000.0
            result = mod.reconcile_due(state, interval_s=60.0, now=None)
            assert result is True  # 1100 - 1000 = 100 >= 60

    def test_interval_s_negative_always_due(self):
        """interval_s negative -> always due."""
        with patch.object(config_module, "PNL_RECONCILE_INTERVAL_S", 60.0):
            state = MagicMock()
            state._last_pnl_reconcile_ts = 1000.0
            assert mod.reconcile_due(state, interval_s=-1.0, now=1000.0) is True


class TestMaybeReconcileSessionPnlEdgeCases:
    """Tests for maybe_reconcile_session_pnl edge cases not covered."""

    def test_interval_s_zero(self):
        """interval_s=0 -> reconcile always runs."""
        with patch.object(config_module, "PNL_RECONCILE_INTERVAL_S", 60.0), \
             patch.object(mod, "reconcile_due", return_value=True), \
             patch.object(mod, "reconcile_session_pnl",
                          return_value=mod.PnlReconciliation(
                              reference=100.0, local_state=100.0,
                              tolerance=0.1)):
            state = MagicMock()
            state._last_pnl_reconcile_ts = 0.0
            result = mod.maybe_reconcile_session_pnl(state, interval_s=0.0)
            assert result is not None

    def test_interval_s_negative(self):
        """interval_s negative -> reconcile runs."""
        with patch.object(config_module, "PNL_RECONCILE_INTERVAL_S", 60.0), \
             patch.object(mod, "reconcile_due", return_value=True), \
             patch.object(mod, "reconcile_session_pnl",
                          return_value=mod.PnlReconciliation(
                              reference=100.0, local_state=100.0,
                              tolerance=0.1)):
            state = MagicMock()
            state._last_pnl_reconcile_ts = 0.0
            result = mod.maybe_reconcile_session_pnl(state, interval_s=-1.0)
            assert result is not None

    def test_passes_interval_s_to_reconcile_due(self):
        """interval_s parameter is passed to reconcile_due."""
        with patch.object(mod, "reconcile_due", return_value=False) as mock_due, \
             patch.object(mod, "reconcile_session_pnl"):
            state = MagicMock()
            mod.maybe_reconcile_session_pnl(state, interval_s=42.0)
            mock_due.assert_called_once()
            assert mock_due.call_args.kwargs["interval_s"] == 42.0

    def test_passes_tolerance_to_reconcile_session_pnl(self):
        """tolerance parameter is passed to reconcile_session_pnl."""
        with patch.object(mod, "reconcile_due", return_value=True), \
             patch.object(mod, "reconcile_session_pnl") as mock_reconcile:
            mock_reconcile.return_value = mod.PnlReconciliation(
                reference=100.0, local_state=100.0, tolerance=0.05)
            state = MagicMock()
            mod.maybe_reconcile_session_pnl(state, tolerance=0.05)
            assert mock_reconcile.call_args.kwargs["tolerance"] == 0.05

    def test_passes_emit_false_to_reconcile_session_pnl(self):
        """emit=False is passed to reconcile_session_pnl."""
        with patch.object(mod, "reconcile_due", return_value=True), \
             patch.object(mod, "reconcile_session_pnl") as mock_reconcile:
            mock_reconcile.return_value = mod.PnlReconciliation(
                reference=100.0, local_state=100.0, tolerance=0.1)
            state = MagicMock()
            mod.maybe_reconcile_session_pnl(state, emit=False)
            assert mock_reconcile.call_args.kwargs["emit"] is False

    def test_passes_local_db_to_reconcile_session_pnl(self):
        """local_db parameter is passed to reconcile_session_pnl."""
        with patch.object(mod, "reconcile_due", return_value=True), \
             patch.object(mod, "reconcile_session_pnl") as mock_reconcile:
            mock_reconcile.return_value = mod.PnlReconciliation(
                reference=100.0, local_state=100.0, tolerance=0.1)
            state = MagicMock()
            mock_db = MagicMock()
            mod.maybe_reconcile_session_pnl(state, local_db=mock_db)
            assert mock_reconcile.call_args.kwargs["local_db"] is mock_db

    def test_passes_now_to_reconcile_due(self):
        """now parameter is passed to reconcile_due."""
        with patch.object(mod, "reconcile_due", return_value=False) as mock_due, \
             patch.object(mod, "reconcile_session_pnl"):
            state = MagicMock()
            mod.maybe_reconcile_session_pnl(state, now=2000.0)
            assert mock_due.call_args.kwargs["now"] == 2000.0
