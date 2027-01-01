"""GAP61-20: contract tests for scripts/poly_ledger_audit.py.

DRY-only: every fixture is an in-memory temp file; the module is imported,
not executed as a script, and no network/keys/orders are involved.

Contract under test (scripts/poly_ledger_audit.py):
  * load_ledger(path): one JSON object per non-blank line, in file order;
    an empty file is []; a malformed line raises json.JSONDecodeError (loud,
    never silently skipped); a missing file raises FileNotFoundError.
  * audit(state_path, ledger_path): counts opens/settlements/rotate_exits and
    held positions; every open needs its own exit, consuming settlements +
    rotations + held positions PER SLUG (a slug with 2 opens needs 2 claims);
    ledger_realized = sum(settlement pnl) + sum(rotate_exit pnl) rounded 4;
    state_realized/state_lifetime_realized from the state (missing -> 0.0);
    mtm = sum(mtm_value if present else cost) rounded 4; equity = cash + mtm;
    by_day covers SETTLEMENTS only, keyed by timestamp[:10], sorted, with the
    per-day count and rounded pnl sum; unsettled_examples is the LAST 10
    unmatched opens with slug/side/cost/opened_at; start_balance is passed
    through unrounded; state_matches_ledger is |state - ledger| < 0.005.
  * main(argv): prints a summary block and returns 0 on a match, 1 on a
    mismatch; --json prints the raw report indented; the default state/ledger
    paths are the documented relative ones.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
if not (REPO / "scripts" / "poly_ledger_audit.py").exists():
    REPO = Path("/opt/HydrogenBot")
sys.path.insert(0, str(REPO / "scripts"))

import poly_ledger_audit as pla  # noqa: E402


def _files(tmp_path, rows, state):
    ledger = tmp_path / "ledger.jsonl"
    ledger.write_text("".join(json.dumps(r) + "\n" for r in rows))
    state_file = tmp_path / "state.json"
    state_file.write_text(json.dumps(state))
    return str(state_file), str(ledger)


def _open(slug, ts="2026-12-01T00:00:00Z", side="up", cost=0.5):
    return {"event": "open", "slug": slug, "side": side, "cost": cost,
            "timestamp": ts}


def _settle(slug, pnl, ts="2026-12-01T01:00:00Z"):
    return {"event": "settlement", "slug": slug, "pnl": pnl, "timestamp": ts}


def _rotate(slug, pnl, ts="2026-12-01T02:00:00Z"):
    return {"event": "rotate_exit", "slug": slug, "pnl": pnl, "timestamp": ts}


def _state(positions=(), realized=0.0, lifetime=None, cash=100.0,
           start_balance=100.0):
    st = {"cash": cash, "positions": list(positions),
          "realized_pnl": realized, "start_balance": start_balance}
    if lifetime is not None:
        st["lifetime_realized_pnl"] = lifetime
    return st


# --- load_ledger -------------------------------------------------------------


def test_load_ledger_parses_lines_in_order_and_skips_blanks(tmp_path):
    ledger = tmp_path / "l.jsonl"
    ledger.write_text('\n{"event": "open", "slug": "a"}\n\n   \n'
                      '{"event": "settlement", "slug": "a", "pnl": 1.0}\n')
    rows = pla.load_ledger(str(ledger))
    assert [r["event"] for r in rows] == ["open", "settlement"]
    assert rows[0]["slug"] == "a"


def test_load_ledger_empty_file_is_empty_list(tmp_path):
    ledger = tmp_path / "l.jsonl"
    ledger.write_text("")
    assert pla.load_ledger(str(ledger)) == []


def test_load_ledger_malformed_line_raises_loudly(tmp_path):
    ledger = tmp_path / "l.jsonl"
    ledger.write_text('{"event": "open"}\nnot json\n')
    with pytest.raises(json.JSONDecodeError):
        pla.load_ledger(str(ledger))


def test_load_ledger_missing_file_raises(tmp_path):
    with pytest.raises(FileNotFoundError):
        pla.load_ledger(str(tmp_path / "nope.jsonl"))


# --- audit: counts and matching ----------------------------------------------


def test_audit_basic_counts_and_match(tmp_path):
    sp, lp = _files(tmp_path,
                    [_open("a"), _settle("a", 0.05), _open("b"),
                     _rotate("b", -0.94)],
                    _state(positions=[{"slug": "b", "cost": 0.94}],
                           realized=-0.89, lifetime=-0.89, cash=34.0))
    rep = pla.audit(sp, lp)
    assert rep["opens"] == 2
    assert rep["settlements"] == 1
    assert rep["rotated"] == 1
    assert rep["held"] == 1
    assert rep["unsettled_opens"] == 0
    assert rep["ledger_realized"] == pytest.approx(-0.89)
    assert rep["state_realized"] == pytest.approx(-0.89)
    assert rep["state_lifetime_realized"] == pytest.approx(-0.89)
    assert rep["state_matches_ledger"] is True


def test_audit_counts_unknown_event_types_in_events_but_not_in_totals(tmp_path):
    sp, lp = _files(tmp_path,
                    [_open("a"), _settle("a", 1.0),
                     {"event": "mystery", "slug": "z", "pnl": 99.0}],
                    _state(realized=1.0))
    rep = pla.audit(sp, lp)
    assert rep["events"] == {"open": 1, "settlement": 1, "mystery": 1}
    assert rep["opens"] == 1
    assert rep["settlements"] == 1
    assert rep["rotated"] == 0
    # an unknown event's pnl is NOT in ledger_realized
    assert rep["ledger_realized"] == pytest.approx(1.0)


def test_audit_unmatched_open_with_no_exit(tmp_path):
    sp, lp = _files(tmp_path, [_open("a"), _open("b")],
                    _state(positions=[{"slug": "c"}], realized=0.0))
    rep = pla.audit(sp, lp)
    assert rep["unsettled_opens"] == 2
    assert len(rep["unsettled_examples"]) == 2
    for ex in rep["unsettled_examples"]:
        assert set(ex) == {"slug", "side", "cost", "opened_at"}
    assert {ex["slug"] for ex in rep["unsettled_examples"]} == {"a", "b"}


def test_audit_consumes_one_claim_per_open_per_slug(tmp_path):
    # two opens of the same slug, only one exit -> exactly one unmatched
    sp, lp = _files(tmp_path, [_open("a"), _open("a"), _settle("a", 0.5)],
                    _state(realized=0.5))
    rep = pla.audit(sp, lp)
    assert rep["opens"] == 2
    assert rep["unsettled_opens"] == 1


def test_audit_held_position_counts_as_a_claim(tmp_path):
    # one open, one settlement, one held position of the same slug: the open
    # is fully claimed, so nothing is unmatched
    sp, lp = _files(tmp_path, [_open("a"), _settle("a", 0.5)],
                    _state(positions=[{"slug": "a", "cost": 0.5}],
                           realized=0.5))
    rep = pla.audit(sp, lp)
    assert rep["held"] == 1
    assert rep["unsettled_opens"] == 0


def test_audit_held_position_without_open_is_not_an_unmatched_open(tmp_path):
    # a position with no corresponding open adds to the claim but never
    # creates an unmatched open of its own
    sp, lp = _files(tmp_path, [_open("a"), _settle("a", 1.0)],
                    _state(positions=[{"slug": "ghost"}, {"slug": "a"}],
                           realized=1.0))
    rep = pla.audit(sp, lp)
    assert rep["held"] == 2
    assert rep["unsettled_opens"] == 0


def test_audit_all_unmatched_when_state_has_no_positions(tmp_path):
    sp, lp = _files(tmp_path, [_open("a"), _open("b")],
                    _state(positions=[], realized=0.0))
    rep = pla.audit(sp, lp)
    assert rep["unsettled_opens"] == 2
    assert rep["held"] == 0


# --- audit: realised P&L, equity, by_day -------------------------------------


def test_audit_ledger_realized_includes_rotations_and_rounds(tmp_path):
    sp, lp = _files(tmp_path,
                    [_settle("a", 0.1), _settle("b", 0.2), _rotate("c", -0.3)],
                    _state(realized=0.0))
    rep = pla.audit(sp, lp)
    # 0.1 + 0.2 - 0.3 == 0 exactly; rounding at 4dp keeps it clean
    assert rep["ledger_realized"] == pytest.approx(0.0)


def test_audit_mtm_prefers_mtm_value_and_falls_back_to_cost(tmp_path):
    sp, lp = _files(tmp_path, [_settle("a", 1.0)],
                    _state(positions=[{"slug": "a", "mtm_value": 5.0, "cost": 10.0},
                                     {"slug": "b", "cost": 3.0}],
                           realized=1.0, cash=100.0))
    rep = pla.audit(sp, lp)
    assert rep["mtm"] == pytest.approx(8.0)  # 5.0 (mtm_value) + 3.0 (cost)
    assert rep["equity"] == pytest.approx(108.0)
    assert rep["cash"] == pytest.approx(100.0)


def test_audit_empty_positions_gives_zero_mtm_and_equity_equals_cash(tmp_path):
    sp, lp = _files(tmp_path, [_settle("a", 1.0)],
                    _state(positions=[], realized=1.0, cash=42.5))
    rep = pla.audit(sp, lp)
    assert rep["mtm"] == 0.0
    assert rep["equity"] == pytest.approx(42.5)


def test_audit_state_defaults_when_keys_missing(tmp_path):
    sp, lp = _files(tmp_path, [_open("a")], {})
    rep = pla.audit(sp, lp)
    assert rep["state_realized"] == 0.0
    assert rep["state_lifetime_realized"] == 0.0
    assert rep["cash"] == 0.0
    assert rep["equity"] == 0.0
    assert rep["mtm"] == 0.0
    assert rep["held"] == 0
    assert rep["unsettled_opens"] == 1
    assert rep["start_balance"] is None
    assert rep["state_matches_ledger"] is True  # 0.0 == 0.0


def test_audit_start_balance_is_not_rounded(tmp_path):
    sp, lp = _files(tmp_path, [], _state(positions=[], cash=0.0,
                                        start_balance=100.123456))
    rep = pla.audit(sp, lp)
    assert rep["start_balance"] == 100.123456


def test_audit_by_day_counts_settlements_only_and_sums_pnl(tmp_path):
    rows = [_settle("a", 1.0, "2026-12-01T01:00:00Z"),
            _settle("b", 2.0, "2026-12-01T05:00:00Z"),
            _rotate("c", -3.0, "2026-12-02T05:00:00Z"),
            _settle("d", 4.0, "2026-12-03T05:00:00Z")]
    sp, lp = _files(tmp_path, rows, _state(positions=[], realized=4.0))
    rep = pla.audit(sp, lp)
    # by_day is built from settlements only, so a rotation-only day is absent
    assert list(rep["by_day"]) == ["2026-12-01", "2026-12-03"]
    assert "2026-12-02" not in rep["by_day"]
    assert rep["by_day"]["2026-12-01"] == {"settled": 2, "pnl": pytest.approx(3.0)}
    assert rep["by_day"]["2026-12-03"] == {"settled": 1, "pnl": pytest.approx(4.0)}


def test_audit_by_day_skips_settlements_without_timestamp(tmp_path):
    sp, lp = _files(tmp_path, [{"event": "settlement", "slug": "a", "pnl": 1.0}],
                    _state(positions=[], realized=1.0))
    rep = pla.audit(sp, lp)
    assert "" in rep["by_day"]
    assert rep["by_day"][""]["settled"] == 1


def test_audit_unsettled_examples_are_the_last_ten(tmp_path):
    rows = [_open(f"M{i}") for i in range(15)]
    sp, lp = _files(tmp_path, rows, _state(positions=[], realized=0.0))
    rep = pla.audit(sp, lp)
    assert rep["unsettled_opens"] == 15
    assert len(rep["unsettled_examples"]) == 10
    # ledger order, last 10: M5..M14
    assert [e["slug"] for e in rep["unsettled_examples"]] == [f"M{i}" for i in range(5, 15)]


def test_audit_unsettled_examples_empty_when_all_closed(tmp_path):
    sp, lp = _files(tmp_path, [_open("a"), _settle("a", 1.0)],
                    _state(positions=[], realized=1.0))
    assert pla.audit(sp, lp)["unsettled_examples"] == []


# --- audit: match tolerance ---------------------------------------------------


def test_audit_tolerance_is_five_b_thousandths(tmp_path):
    for delta, expected in [(0.004, True), (0.006, False), (0.0, True)]:
        sp, lp = _files(tmp_path, [_settle("a", 1.0)],
                        _state(positions=[], realized=1.0 + delta))
        assert pla.audit(sp, lp)["state_matches_ledger"] is expected, delta


# --- main ---------------------------------------------------------------------


def test_main_prints_summary_and_returns_0_on_match(tmp_path, capsys):
    sp, lp = _files(tmp_path, [_open("a"), _settle("a", 1.0)],
                    _state(positions=[], realized=1.0))
    sys.argv = ["poly_ledger_audit.py", "--state", sp, "--ledger", lp]
    assert pla.main() == 0
    out = capsys.readouterr().out
    assert "opens 1" in out
    assert "settlements 1" in out
    assert "rotated 0" in out
    assert "held 0" in out
    assert "UNSETTLED OPENS 0" in out
    assert "MATCH" in out
    assert "MISMATCH" not in out
    assert "equity" in out and "start 100.0" in out
    assert " 2026-12-01: 1 settlements, P&L" in out


def test_main_returns_1_and_prints_mismatch(tmp_path, capsys):
    sp, lp = _files(tmp_path, [_settle("a", 1.0)],
                    _state(positions=[], realized=99.0))
    sys.argv = ["poly_ledger_audit.py", "--state", sp, "--ledger", lp]
    assert pla.main() == 1
    out = capsys.readouterr().out
    import re
    assert "MISMATCH" in out
    assert re.search(r"\bMATCH\b", out) is None  # MISMATCH is not a MATCH token


def test_main_json_flag_prints_the_report_indented(tmp_path, capsys):
    sp, lp = _files(tmp_path, [_open("a"), _settle("a", 2.0)],
                    _state(positions=[], realized=2.0))
    sys.argv = ["poly_ledger_audit.py", "--state", sp, "--ledger", lp, "--json"]
    assert pla.main() == 0
    out = capsys.readouterr().out
    assert out.startswith("{\n  ")  # indented JSON, nothing else on stdout
    rep = json.loads(out)
    assert rep["opens"] == 1
    assert rep["settlements"] == 1
    assert rep["ledger_realized"] == pytest.approx(2.0)
    assert rep["state_matches_ledger"] is True


def test_main_defaults_are_the_documented_relative_paths(tmp_path, monkeypatch):
    seen = {}

    def fake_audit(state_path, ledger_path):
        seen["state"] = state_path
        seen["ledger"] = ledger_path
        return {"state_matches_ledger": True, "opens": 0, "settlements": 0,
                "rotated": 0, "held": 0, "unsettled_opens": 0,
                "ledger_realized": 0.0, "state_realized": 0.0,
                "state_lifetime_realized": 0.0, "equity": 0.0, "cash": 0.0,
                "mtm": 0.0, "start_balance": None, "by_day": {},
                "unsettled_examples": []}

    monkeypatch.setattr(pla, "audit", fake_audit)
    monkeypatch.setattr(sys, "argv",
                        ["poly_ledger_audit.py", "--json"])
    assert pla.main() == 0
    assert seen == {"state": "local_data/poly_us_state.json",
                    "ledger": "local_data/poly_us_paper_ledger.jsonl"}