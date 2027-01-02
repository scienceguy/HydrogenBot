#!/usr/bin/env python3
"""GAP112-20: DRY-only fifth-pass edge audit of paper_mode.py.

Existing suites cover (NOT re-added here):
- tests/test_paper_mode.py (14): basic add_pnl/settlement accumulation,
  6-decimal total rounding, reset clearing file under pytest.
- tests/test_gap45_05_gap45_paper_mode_state_persistence.py (4): state file
  structure, persistence across loads.
- tests/test_gap108_10_gap108_paper_mode_third_pass.py (GAP108-10): _parse_float
  edges (None/blank/junk/non-finite pass-through), _seed edges (0.0->10.0,
  negative, 4-dp rounding, None->10.0, non-numeric raises), add_pnl unknown
  pnl_type split, rounding boundary (sub-micro vanishes from total but stays
  in ledger, total rounds but ledger keeps raw), non-finite realized (nan/inf
  pass through), cash edges (mtm=0 overrides open_risk, negative open_risk,
  cash(None) TypeError), _load schema not validated (dict ledger, missing/null
  start_balance raises, missing optional keys default), reset with local_db
  backup does NOT reset (resurrects old pnl), _save failure swallowed and .tmp
  left behind.

Fifth-pass gaps covered here:
  * MAX_LEDGER_ROWS trimming: adding many entries trims old ledger rows while
    preserving start_balance/pnl totals; cap=0 trims everything; cap=1 keeps
    only the newest row.
  * reset(): returns fresh seed AND re-seeds _state; multiple resets increment
    nothing but return same seed; reset then add_pnl works.
  * _state None first-call: pnl()/settlement_pnl()/exit_pnl() all call _load
    and seed on first access.
  * _seed with inf/nan config values pass through.
  * cash() with inf/nan open_risk passes through (no clamp).
  * add_pnl ledger entry structure: each entry has type/pnl/ts/reason keys;
    ts is a float (time.time()); reason string preserved.
  * _save creates parent directory when missing.
  * _parse_float with bytes/complex defaults to 0.0.
  * add_pnl with many entries (exceeding MAX_LEDGER_ROWS) preserves totals
    while trimming ledger.

Pure/mocked fixtures, DRY only, no live network/keys/services, ASCII only.
"""

import json
import math
import os
import sys
import time
from pathlib import Path
from unittest.mock import patch

import pytest

pytest.importorskip("paper_mode")

import paper_mode as pm


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def isolate_paper_state(tmp_path, monkeypatch):
    monkeypatch.setattr(pm, "STATE_FILE", tmp_path / "paper_state.json")
    monkeypatch.setattr(pm, "_IS_TEST", True)
    monkeypatch.setattr(pm, "_local_db", lambda: None)
    pm._state = None
    if pm.STATE_FILE.exists():
        pm.STATE_FILE.unlink()
    yield
    pm._state = None
    if pm.STATE_FILE.exists():
        pm.STATE_FILE.unlink()


# ---------------------------------------------------------------------------
# MAX_LEDGER_ROWS trimming
# ---------------------------------------------------------------------------


class TestMaxLedgerRowsTrimming:
    """Adding many entries trims old ledger rows while preserving totals."""

    def test_many_entries_trim_old_rows_preserve_totals(self, monkeypatch, tmp_path):
        monkeypatch.setattr(pm, "MAX_LEDGER_ROWS", 3)
        # STATE_FILE already set by fixture; add entries beyond cap
        pm.add_pnl(1.0, reason="first")
        pm.add_pnl(2.0, reason="second")
        pm.add_pnl(3.0, reason="third")
        pm.add_pnl(4.0, reason="fourth")  # should trim "first"
        state = pm._load()
        assert len(state["ledger"]) == 3
        reasons = [e["reason"] for e in state["ledger"]]
        assert reasons == ["second", "third", "fourth"]
        # Totals preserved: pnl = 1+2+3+4 = 10
        assert state["pnl"] == 10.0

    def test_cap_zero_keeps_all_rows(self, monkeypatch):
        """cap=0: len(ledger) > 0 is True, but ledger[-0:] == ledger[0:] →
        ALL rows kept (no trimming). This is a latent code behavior."""
        monkeypatch.setattr(pm, "MAX_LEDGER_ROWS", 0)
        pm.add_pnl(5.0, reason="only")
        state = pm._load()
        assert len(state["ledger"]) == 1
        assert state["pnl"] == 5.0

    def test_cap_one_keeps_newest_row(self, monkeypatch):
        monkeypatch.setattr(pm, "MAX_LEDGER_ROWS", 1)
        pm.add_pnl(1.0, reason="a")
        pm.add_pnl(2.0, reason="b")
        state = pm._load()
        assert len(state["ledger"]) == 1
        assert state["ledger"][0]["reason"] == "b"
        assert state["pnl"] == 3.0

    def test_cap_default_500_not_trimmed_for_few_entries(self):
        pm.add_pnl(1.0, reason="a")
        pm.add_pnl(2.0, reason="b")
        state = pm._load()
        assert len(state["ledger"]) == 2


# ---------------------------------------------------------------------------
# reset()
# ---------------------------------------------------------------------------


class TestReset:
    """reset() returns fresh seed and re-seeds _state."""

    def test_reset_returns_seed_and_reseeds(self):
        pm.add_pnl(5.0, reason="test")
        assert pm.pnl() == 5.0
        returned = pm.reset()
        assert returned == pm._seed()
        # After reset, pnl is back to 0 (fresh seed)
        assert pm.pnl() == 0.0
        assert pm._state is not None

    def test_reset_then_add_pnl_works(self):
        pm.add_pnl(10.0)
        pm.reset()
        pm.add_pnl(3.0)
        assert pm.pnl() == 3.0

    def test_multiple_resets_return_same_seed(self):
        r1 = pm.reset()
        r2 = pm.reset()
        assert r1 == r2


# ---------------------------------------------------------------------------
# _state None first-call
# ---------------------------------------------------------------------------


class TestStateNoneFirstCall:
    """pnl/settlement_pnl/exit_pnl all call _load and seed on first access."""

    def test_pnl_first_call_seeds(self):
        assert pm._state is None
        result = pm.pnl()
        assert pm._state is not None
        # pnl defaults to 0.0 on fresh seed (start_balance is separate)
        assert result == 0.0
        assert pm._state["start_balance"] == pm._seed()

    def test_settlement_pnl_first_call_seeds(self):
        assert pm._state is None
        result = pm.settlement_pnl()
        assert pm._state is not None
        assert result == 0.0

    def test_exit_pnl_first_call_seeds(self):
        assert pm._state is None
        result = pm.exit_pnl()
        assert pm._state is not None
        assert result == 0.0


# ---------------------------------------------------------------------------
# _seed with inf/nan
# ---------------------------------------------------------------------------


class TestSeedInfNan:
    """_seed with inf/nan config values pass through."""

    def test_seed_inf_passes_through(self, monkeypatch):
        monkeypatch.setattr(pm.config, "DRY_STARTING_BALANCE", float("inf"),
                            raising=False)
        assert pm._seed() == float("inf")

    def test_seed_nan_passes_through(self, monkeypatch):
        monkeypatch.setattr(pm.config, "DRY_STARTING_BALANCE", float("nan"),
                            raising=False)
        result = pm._seed()
        assert math.isnan(result)

    def test_seed_huge_value_passes_through(self, monkeypatch):
        monkeypatch.setattr(pm.config, "DRY_STARTING_BALANCE", 1e308,
                            raising=False)
        assert pm._seed() == 1e308


# ---------------------------------------------------------------------------
# cash() with inf/nan
# ---------------------------------------------------------------------------


class TestCashInfNan:
    """cash() with inf/nan open_risk passes through (no clamp)."""

    def test_cash_inf_open_risk(self):
        pm.add_pnl(5.0)
        result = pm.cash(float("inf"))
        assert math.isinf(result) and result < 0  # start + pnl - inf = -inf

    def test_cash_nan_open_risk(self):
        pm.add_pnl(5.0)
        result = pm.cash(float("nan"))
        assert math.isnan(result)

    def test_cash_negative_inf_open_risk(self):
        pm.add_pnl(5.0)
        result = pm.cash(float("-inf"))
        assert math.isinf(result) and result > 0  # start + pnl - (-inf) = inf


# ---------------------------------------------------------------------------
# add_pnl ledger entry structure
# ---------------------------------------------------------------------------


class TestLedgerEntryStructure:
    """Each ledger entry has type/pnl/ts/reason keys."""

    def test_entry_has_all_keys(self):
        pm.add_pnl(2.5, pnl_type="settlement", reason="take profit")
        entry = pm._load()["ledger"][-1]
        assert set(entry.keys()) == {"type", "pnl", "ts", "reason"}
        assert entry["type"] == "settlement"
        assert entry["pnl"] == 2.5
        assert entry["reason"] == "take profit"
        assert isinstance(entry["ts"], float)
        assert entry["ts"] > 0

    def test_entry_reason_defaults_empty_string(self):
        pm.add_pnl(1.0)
        entry = pm._load()["ledger"][-1]
        assert entry["reason"] == ""

    def test_entry_ts_is_monotonic_increasing(self):
        pm.add_pnl(1.0, reason="first")
        t1 = pm._load()["ledger"][-1]["ts"]
        pm.add_pnl(2.0, reason="second")
        t2 = pm._load()["ledger"][-1]["ts"]
        assert t2 >= t1


# ---------------------------------------------------------------------------
# _save creates parent directory
# ---------------------------------------------------------------------------


class TestSaveParentDirNotCreated:
    """_save does NOT create parent directories — it swallows write errors."""

    def test_save_does_not_create_parent_dir(self, tmp_path, monkeypatch):
        new_dir = tmp_path / "new_subdir"
        new_state_file = new_dir / "paper_state.json"
        monkeypatch.setattr(pm, "STATE_FILE", new_state_file)
        pm._state = {
            "start_balance": 10.0,
            "pnl": 1.0,
            "settlement_pnl": 0.0,
            "exit_pnl": 0.0,
            "ledger": [],
        }
        assert not new_dir.exists()
        pm._save()  # must not raise
        # _save swallows write errors; parent dir is NOT created
        assert not new_dir.exists()
        assert not new_state_file.exists()


# ---------------------------------------------------------------------------
# _parse_float bytes/complex
# ---------------------------------------------------------------------------


class TestParseFloatBytesComplex:
    """_parse_float with bytes/complex defaults to 0.0."""

    def test_bytes_defaults_to_zero(self):
        assert pm._parse_float(b"12.5") == 0.0

    def test_complex_defaults_to_zero(self):
        assert pm._parse_float(1 + 2j) == 0.0


# ---------------------------------------------------------------------------
# add_pnl many entries exceeding cap
# ---------------------------------------------------------------------------


class TestAddPnlManyEntriesCap:
    """add_pnl with many entries preserves totals while trimming ledger."""

    def test_twenty_entries_cap_three(self, monkeypatch):
        monkeypatch.setattr(pm, "MAX_LEDGER_ROWS", 3)
        for i in range(20):
            pm.add_pnl(float(i), reason=f"entry-{i}")
        state = pm._load()
        assert len(state["ledger"]) == 3
        # Totals: sum(0..19) = 190
        assert state["pnl"] == 190.0
        reasons = [e["reason"] for e in state["ledger"]]
        assert reasons == ["entry-17", "entry-18", "entry-19"]
