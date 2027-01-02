#!/usr/bin/env python3
"""Third-pass edge audit for paper_mode.py (GAP108-10).

DRY only. Pure/mocked fixtures; no live keys, network or services. ASCII only.

Existing coverage (NOT duplicated): tests/test_paper_mode.py (14) and
tests/test_gap45_05_gap45_paper_mode_state_persistence.py (4) cover basic
add_pnl/settlement accumulation, 6-decimal total rounding, the MAX_LEDGER_ROWS
cap with totals preserved, reset clearing the file under pytest, corrupted
JSON raising, missing-file reseeding, negative cash, the mark_to_market
override with a non-zero value, config DRY_STARTING_BALANCE, and the state
file structure.

Gaps filled here (new):
  1. _parse_float edges: None/blank/"1,000"/list/dict default to 0.0; bools
     coerce (True -> 1.0, False -> 0.0); " 12.5 " strips; and non-finite
     strings PASS THROUGH as nan/inf (no rejection).
  2. _seed: a configured 0.0 is falsy and replaced by 10.0; negative
     starting balances pass through (-5.0); 4-dp rounding (10.123456 ->
     10.1235); None -> 10.0; and a non-numeric value raises ValueError
     instead of defaulting.
  3. add_pnl with an unknown or capital-case pnl_type ("foo", "Settlement")
     credits pnl but NEITHER settlement_pnl NOR exit_pnl - a silent split.
  4. add_pnl rounds the TOTAL to 6 dp but stores the RAW value in the ledger:
     1e-7/5e-7 vanish from the total (0.0) while the ledger keeps 1e-07/
     5e-07; -1e-7 makes the total -0.0; 0.123456789 totals 0.123457 but the
     ledger keeps 0.123456789. Sub-micro P&L is lost from the total.
  5. add_pnl non-finite realized: nan -> pnl nan; inf -> pnl inf (not
     fail-closed). Huge 1e308 passes through finite.
  6. cash edges: mark_to_market_exposure=0.0 is used INSTEAD of open_risk
     (start+pnl, not start+pnl-open_risk); negative open_risk gives cash
     above start+pnl; cash(None) raises TypeError; cash(0, mtm=0.0) ==
     start+pnl.
  7. _load does not validate the ledger schema: a dict ledger loads fine and
     the next add_pnl raises AttributeError ('dict' has no append). Missing
     optional keys default (pnl/settlement/exit 0.0, ledger []), but a MISSING
     or NULL start_balance raises (KeyError/TypeError) and refuses to reseed.
  8. reset() in the PRODUCTION path (local_db backup present) does not reset:
     it returns the fresh seed but resurrects the OLD pnl from the backup
     (42.5) and leaves the backup unchanged. Under pytest (_IS_TEST) the
     backup is skipped, which is why existing reset tests pass.
  9. _save swallows write/replace failures (no raise) but leaves a .tmp
     behind when os.replace fails onto a directory.
"""

from __future__ import annotations

import json
import math

import pytest

import config
import paper_mode


@pytest.fixture(autouse=True)
def isolate_paper_state(tmp_path, monkeypatch):
    monkeypatch.setattr(paper_mode, "STATE_FILE", tmp_path / "paper_state.json")
    # Force the no-local_db path so tests never depend on external state
    monkeypatch.setattr(paper_mode, "_IS_TEST", True)
    monkeypatch.setattr(paper_mode, "_local_db", lambda: None)
    paper_mode._state = None
    if paper_mode.STATE_FILE.exists():
        paper_mode.STATE_FILE.unlink()
    yield
    paper_mode._state = None
    if paper_mode.STATE_FILE.exists():
        paper_mode.STATE_FILE.unlink()


class TestParseFloatEdges:
    @pytest.mark.parametrize(
        "value", [None, "", "   ", "1,000", ["1"], {"a": 1}, object()]
    )
    def test_junk_defaults_to_zero(self, value):
        assert paper_mode._parse_float(value) == 0.0

    @pytest.mark.parametrize(
        "value,expected",
        [(" 12.5 ", 12.5), (True, 1.0), (False, 0.0), ("-0.0", 0.0)],
    )
    def test_numeric_strings_and_bool_coerce(self, value, expected):
        assert paper_mode._parse_float(value) == expected

    def test_negative_zero_keeps_sign(self):
        assert math.copysign(1.0, paper_mode._parse_float("-0.0")) == -1.0

    @pytest.mark.parametrize("value", ["nan", "inf", "-inf"])
    def test_non_finite_strings_pass_through_not_defaulted(self, value):
        result = paper_mode._parse_float(value)
        assert isinstance(result, float)
        assert math.isinf(result) or math.isnan(result)


class TestSeedEdges:
    @pytest.mark.parametrize(
        "value,expected",
        [
            (0.0, 10.0),  # falsy zero replaced by the default
            (-5.0, -5.0),  # negative accepted
            (10.123456, 10.1235),  # 4-dp rounding
            (None, 10.0),
        ],
    )
    def test_seed_boundaries(self, monkeypatch, value, expected):
        monkeypatch.setattr(config, "DRY_STARTING_BALANCE", value, raising=False)
        assert paper_mode._seed() == expected

    def test_non_numeric_seed_raises_value_error(self, monkeypatch):
        monkeypatch.setattr(config, "DRY_STARTING_BALANCE", "abc", raising=False)
        with pytest.raises(ValueError):
            paper_mode._seed()


class TestAddPnlUnknownType:
    @pytest.mark.parametrize("pnl_type", ["foo", "Settlement"])
    def test_unknown_type_splits_only_into_pnl(self, pnl_type):
        paper_mode.add_pnl(5.0, pnl_type=pnl_type)
        assert paper_mode.pnl() == 5.0
        assert paper_mode.settlement_pnl() == 0.0
        assert paper_mode.exit_pnl() == 0.0


class TestAddPnlRoundingBoundary:
    def test_sub_micro_vanishes_from_total_but_stays_in_ledger(self):
        paper_mode.add_pnl(1e-7)
        assert paper_mode.pnl() == 0.0
        assert paper_mode._load()["ledger"][-1]["pnl"] == 1e-7

    def test_half_micro_tie_rounds_to_zero(self):
        paper_mode.add_pnl(5e-7)
        assert paper_mode.pnl() == 0.0
        assert paper_mode._load()["ledger"][-1]["pnl"] == 5e-7

    def test_negative_sub_micro_total_is_negative_zero(self):
        paper_mode.add_pnl(-1e-7)
        assert paper_mode.pnl() == 0.0
        assert paper_mode._load()["ledger"][-1]["pnl"] == -1e-7

    def test_total_rounds_but_ledger_keeps_raw(self):
        paper_mode.add_pnl(0.123456789)
        assert paper_mode.pnl() == 0.123457
        assert paper_mode._load()["ledger"][-1]["pnl"] == 0.123456789


class TestAddPnlNonFiniteAndHuge:
    def test_nan_realized_poisons_pnl(self):
        paper_mode.add_pnl(float("nan"))
        assert math.isnan(paper_mode.pnl())

    def test_inf_realized_passes_through(self):
        paper_mode.add_pnl(float("inf"))
        assert paper_mode.pnl() == float("inf")

    def test_huge_finite_realized_passes_through(self):
        paper_mode.add_pnl(1e308)
        assert paper_mode.pnl() == 1e308


class TestCashEdges:
    def test_zero_mtm_overrides_open_risk(self):
        start = paper_mode.start_balance()
        paper_mode.add_pnl(5.0)
        # mtm=0.0 is not None, so it replaces open_risk entirely
        assert paper_mode.cash(1000.0, mark_to_market_exposure=0.0) == start + 5.0
        assert paper_mode.cash(1000.0) == start + 5.0 - 1000.0

    def test_negative_open_risk_gives_cash_above_start_plus_pnl(self):
        start = paper_mode.start_balance()
        paper_mode.add_pnl(5.0)
        assert paper_mode.cash(-5.0) == start + 5.0 + 5.0

    def test_zero_open_risk_and_zero_mtm(self):
        start = paper_mode.start_balance()
        paper_mode.add_pnl(5.0)
        assert paper_mode.cash(0.0, mark_to_market_exposure=0.0) == start + 5.0

    def test_none_open_risk_raises_type_error(self):
        with pytest.raises(TypeError):
            paper_mode.cash(None)


class TestLedgerSchemaNotValidated:
    def test_dict_ledger_loads_then_add_pnl_raises(self, tmp_path):
        paper_mode.STATE_FILE.write_text(
            json.dumps({
                "start_balance": 10.0,
                "pnl": 0.0,
                "settlement_pnl": 0.0,
                "exit_pnl": 0.0,
                "ledger": {"a": 1},
            }),
            encoding="utf-8",
        )
        paper_mode._state = None
        assert isinstance(paper_mode._load()["ledger"], dict)
        with pytest.raises(AttributeError):
            paper_mode.add_pnl(1.0)


class TestLoadSchemaErrors:
    def test_missing_start_balance_raises_keyerror(self, tmp_path):
        paper_mode.STATE_FILE.write_text(json.dumps({"pnl": 0.0}), encoding="utf-8")
        paper_mode._state = None
        with pytest.raises(KeyError):
            paper_mode.start_balance()

    def test_null_start_balance_raises_type_error(self, tmp_path):
        paper_mode.STATE_FILE.write_text(
            json.dumps({"start_balance": None, "pnl": 0.0}), encoding="utf-8"
        )
        paper_mode._state = None
        with pytest.raises(TypeError):
            paper_mode.start_balance()

    def test_missing_optional_keys_default(self, tmp_path):
        paper_mode.STATE_FILE.write_text(
            json.dumps({"start_balance": 10.0}), encoding="utf-8"
        )
        paper_mode._state = None
        loaded = paper_mode._load()
        assert loaded["pnl"] == 0.0
        assert loaded["settlement_pnl"] == 0.0
        assert loaded["exit_pnl"] == 0.0
        assert loaded["ledger"] == []


class _FakeDB:
    def __init__(self, pnl):
        self._pnl = pnl

    def get_bot_state(self, key):
        return self._pnl

    def set_bot_state(self, key, value):
        self._pnl = value


class TestResetWithBackupDoesNotReset:
    def test_reset_returns_seed_but_resurrects_old_pnl(self, monkeypatch):
        fake = _FakeDB("42.5")
        monkeypatch.setattr(paper_mode, "_IS_TEST", False)
        monkeypatch.setattr(paper_mode, "_local_db", lambda: fake)
        paper_mode._state = None
        if paper_mode.STATE_FILE.exists():
            paper_mode.STATE_FILE.unlink()

        returned = paper_mode.reset()

        assert returned == paper_mode._seed()  # returns the fresh seed
        assert paper_mode.pnl() == 42.5  # ...but the old backup is resurrected
        assert fake._pnl == "42.5"  # backup untouched


class TestSaveFailureSwallowed:
    def test_save_failure_does_not_raise_and_leaves_tmp(self, tmp_path, monkeypatch):
        target_dir = tmp_path / "adir"
        target_dir.mkdir()
        monkeypatch.setattr(paper_mode, "STATE_FILE", target_dir)
        paper_mode._state = {
            "start_balance": 10.0,
            "pnl": 1.0,
            "settlement_pnl": 1.0,
            "exit_pnl": 0.0,
            "ledger": [],
        }
        paper_mode._save()  # must not raise
        assert target_dir.exists()
        # os.replace onto a directory fails; the written .tmp is left behind
        assert (tmp_path / "adir.tmp").exists()
        # restore the isolated file path so the autouse teardown's unlink()
        # cannot hit IsADirectoryError on the directory
        paper_mode.STATE_FILE = tmp_path / "paper_state.json"
        paper_mode._state = None
        target_dir.rmdir()
