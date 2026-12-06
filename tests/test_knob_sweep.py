"""Multi-knob sweep: units, filters, and the directive objective (offline).

Covers tools/edge_floor_sweep.py's two-stage mode with a FAKE tape: no network,
no /var/lib path, no repo config read. Every case is hand-computed.
"""

import math
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

from tools.edge_floor_sweep import (  # noqa: E402
    DEFAULT_KNOBS,
    admit_row,
    edge_floor_c,
    knobs_stats,
    load_rows,
    momentum_threshold,
    percentile,
)

TAPE = Path("/tmp/knob_sweep_fake_tape.jsonl")


def _row(net_ev_c, price_c, **kw):
    """One tape row: net_ev in DOLLARS per contract (already net of fees)."""
    row = {
        "net_ev": net_ev_c / 100.0,
        "q": 0.9,
        "breakeven_q": 0.8,
        "entry_price_cents": price_c,
        "fee": 0.0,
        "cushion_z": 0.30,
        "momentum_velocity_1m": 0.00005,
    }
    row.update(kw)
    return row


@pytest.fixture(autouse=True)
def _tape():
    rows = [
        _row(3.0, 20),
        _row(1.0, 30),
        _row(5.0, 25),
        _row(0.4, 60, cushion_z=0.60),
        _row(2.0, 15, momentum_velocity_1m=0.0004),
    ]
    TAPE.write_text("".join(
        __import__("json").dumps(r) + "\n" for r in rows))
    yield TAPE
    TAPE.unlink(missing_ok=True)


# -- 1. MIN_EV_EDGE_PCT is a DOLLAR fraction, not a percent ------------------

def test_min_ev_edge_pct_is_a_decimal_fraction_of_a_dollar():
    """risk.py:302 compares net_ev (dollars) to config.MIN_EV_EDGE_PCT, so
    0.025 is TWO AND A HALF CENTS, never 25 cents. 0.05 (the repo default) is
    5 cents, and 1.0 would be a whole dollar per contract."""
    assert edge_floor_c({"model_min_edge_cents": 1.0,
                         "min_ev_edge_pct": 0.025}) == pytest.approx(2.5)
    assert edge_floor_c({"model_min_edge_cents": 6.0,
                         "min_ev_edge_pct": 0.025}) == pytest.approx(6.0)
    # the two knobs are the same quantity in different units: the binding one
    # is the maximum, so a percent floor cannot be undercut by a cents floor.
    assert edge_floor_c({"model_min_edge_cents": 1.25,
                         "min_ev_edge_pct": 0.0125}) == pytest.approx(1.25)


def test_percent_floor_rejects_rows_below_it_in_dollars():
    rows = load_rows(str(TAPE))
    knobs = dict(DEFAULT_KNOBS, min_ev_edge_pct=0.025,
                 model_min_edge_cents=1.0)
    s = knobs_stats(rows, knobs, contracts=1.0, bankroll=12.55)
    # floors at 2.5c: rows at 3.0c, 5.0c, 2.0c? -> 2.0c is below 2.5c.
    assert s["admitted"] == 2
    assert s["min_edge_c"] == pytest.approx(3.0)
    assert all(r["net_ev"] >= 0.0 for r in rows if r["net_ev"] * 100.0 >= 2.5)


# -- 2. depth filter --------------------------------------------------------

def test_depth_filter_rejects_thin_rows():
    rows = load_rows(str(TAPE))
    thin = [r for r in rows
            if admit_row(r, dict(DEFAULT_KNOBS, min_depth_contracts=25.0,
                                 depth_contracts=10))[0] is False]
    assert thin, "a 10-contract row must be rejected by a 25-contract floor"


def test_depth_column_absent_is_reported_unmeasurable():
    rows = load_rows(str(TAPE))
    s = knobs_stats(rows, dict(DEFAULT_KNOBS), bankroll=12.55)
    assert s["depth_measurable"] is False, (
        "this tape has no depth column; the depth gate must be reported as "
        "unmeasurable, never as satisfied")


# -- 3. cushion_z filter ----------------------------------------------------

def test_cushion_z_filter_admits_only_rows_at_or_above():
    rows = load_rows(str(TAPE))
    s = knobs_stats(rows, dict(DEFAULT_KNOBS, gates_min_cushion_z=0.50,
                               model_min_edge_cents=0.3,
                               min_ev_edge_pct=0.003),
                    bankroll=12.55)
    # the 0.60-cushion row (0.4c edge) is the only one at or above 0.50.
    assert s["admitted"] == 1
    assert s["min_edge_c"] == pytest.approx(0.4)


def test_cushion_z_above_the_measured_max_admits_nothing():
    rows = load_rows(str(TAPE))
    s = knobs_stats(rows, dict(DEFAULT_KNOBS, gates_min_cushion_z=0.61),
                    bankroll=12.55)
    assert s["admitted"] == 0
    assert s["constraints"]["n_admitted_ge_20"] is False


# -- 4. momentum percentile gate --------------------------------------------

def test_momentum_percentile_threshold_is_the_recorded_distribution():
    rows = load_rows(str(TAPE))
    thr = momentum_threshold(rows, "momentum_velocity_1m", 0.50)
    assert thr == pytest.approx(percentile(
        [abs(r["momentum_velocity_1m"]) for r in rows], 0.50))
    s = knobs_stats(rows, dict(DEFAULT_KNOBS, momentum_field="momentum_velocity_1m",
                               momentum_pct=0.75), bankroll=12.55)
    assert s["admitted"] == 3  # the 0.0004 row is above p75, three are below


# -- 5. Calmar*ln(1+N) arithmetic, hand-computed ----------------------------

def test_score_is_calmar_bound_times_ln_one_plus_n():
    """Three admitted rows: net_ev 3c/1c/5c at 20c/30c/25c, 1 contract each.
    net PnL = 0.09; all-lose premium = 0.20+0.30+0.25 = 0.75;
    Calmar_bound = 0.09/0.75 = 0.12; ln(1+3) = ln 4 = 1.386294;
    score = 0.12 * 1.386294 = 0.1663553."""
    import json
    rows = [_row(3.0, 20), _row(1.0, 30), _row(5.0, 25)]
    path = Path("/tmp/knob_sweep_3row.jsonl")
    path.write_text("".join(json.dumps(r) + "\n" for r in rows))
    try:
        s = knobs_stats(load_rows(str(path)),
                        dict(DEFAULT_KNOBS, model_min_edge_cents=0.5,
                             min_ev_edge_pct=0.005,
                             momentum_field=None), bankroll=12.55)
    finally:
        path.unlink(missing_ok=True)
    assert s["admitted"] == 3
    assert s["net_pnl"] == pytest.approx(0.09)
    assert s["all_lose_pnl"] == pytest.approx(-0.75)
    assert s["calmar_bound"] == pytest.approx(0.12)
    assert s["score"] == pytest.approx(0.12 * math.log(4.0))
    # the Net-EV curve is monotone, so its drawdown is 0 and its Calmar is
    # undefined -- which is exactly why the bound Calmar is reported.
    assert s["max_dd"] == 0.0
    assert s["calmar"] is None


def test_drawdown_constraint_uses_the_4pct_budget():
    rows = load_rows(str(TAPE))
    # at the default 1.25c floor, 3 rows are admitted: 20c+25c+15c = 0.60
    # premium at risk. 4% of a 100 bankroll is 4.00 (pass), 4% of 10 is 0.40
    # (fail): the same admitted set is safe at one bankroll and not at another.
    s = knobs_stats(rows, dict(DEFAULT_KNOBS), bankroll=100.0)
    assert s["all_lose_pnl"] == pytest.approx(-0.60)
    assert s["constraints"]["dd_le_4pct"] is True
    s_small = knobs_stats(rows, dict(DEFAULT_KNOBS), bankroll=10.0)
    assert s_small["constraints"]["dd_le_4pct"] is False


# -- 6. no recommended value admits a negative-net-EV row -------------------

RECOMMENDED = [
    dict(model_min_edge_cents=2.00, min_ev_edge_pct=0.020),
    dict(model_min_edge_cents=1.25, min_ev_edge_pct=0.0125),
]


@pytest.mark.parametrize("knobs", RECOMMENDED)
def test_recommended_knobs_admit_no_negative_net_ev(knobs):
    rows = load_rows(str(TAPE))
    s = knobs_stats(rows, dict(DEFAULT_KNOBS, **knobs), bankroll=12.55)
    assert s["constraints"]["no_negative_ev_row"] is True
    assert s["min_edge_c"] > 0.0, "an admitted row at or below zero net EV"
    assert s["net_pnl"] > 0.0


def test_recommended_sets_clear_the_n_admitted_floor_on_a_20_row_tape():
    """The N>=20 hard constraint is what the floor must not break: at 20 rows
    whose minimum edge is 2.4c, the 2.00c floor keeps all 20."""
    rows = [_row(2.4, 15) for _ in range(20)]
    path = Path("/tmp/knob_sweep_20row.jsonl")
    import json
    path.write_text("".join(json.dumps(r) + "\n" for r in rows))
    try:
        loaded = load_rows(str(path))
        s = knobs_stats(loaded, dict(DEFAULT_KNOBS, **RECOMMENDED[0]),
                        bankroll=12.55)
        assert s["admitted"] == 20
        assert s["constraints"]["n_admitted_ge_20"] is True
    finally:
        path.unlink(missing_ok=True)


# -- 7. the tool runs offline through its CLI -------------------------------

def test_cli_stage_modes_run_on_the_fake_tape():
    for stage in ("1", "2"):
        out = subprocess.run(
            [sys.executable, str(REPO / "tools" / "edge_floor_sweep.py"),
             "--tape", str(TAPE), "--stage", stage],
            capture_output=True, text=True, timeout=120, cwd=str(REPO))
        assert out.returncode == 0, out.stderr
        import json
        payload = json.loads(out.stdout)
        assert payload["ok"] is True
        assert payload["rows"] == 5
        assert payload["top"], "stage %s produced no ranked candidates" % stage


def test_cli_sizing_grid_runs_and_reports_the_bound():
    """The --sizing-grid branch is the one that produced the measured 0.18%
    drawdown bound, so it must run end to end. This branch previously raised
    TypeError: 'function' object is not iterable because a local `sizing_grid`
    rename was left incomplete at one list comprehension - the exact defect
    class the ponytail-review pass exists to catch, and the reason this CLI
    branch now has its own test rather than being covered only by --stage.
    """
    import json
    out = subprocess.run(
        [sys.executable, str(REPO / "tools" / "edge_floor_sweep.py"),
         "--tape", str(TAPE), "--sizing-grid"],
        capture_output=True, text=True, timeout=120, cwd=str(REPO))
    assert out.returncode == 0, out.stderr
    payload = json.loads(out.stdout)
    assert payload["ok"] is True
    assert payload["mode"] == "sizing_grid"
    assert payload["grid"], "the sizing grid produced no rows"
    # every row must carry the fields the bound is derived from
    for row in payload["grid"]:
        for key in ("fraction", "bankroll", "traded", "premium_pct", "n_ok"):
            assert key in row, "sizing-grid row missing %s" % key
    # and the derived lists keyed off that same grid must be populated, which is
    # what the incomplete rename actually broke
    assert "satisfies_dd_and_n" in payload
    assert isinstance(payload["satisfies_dd_and_n"], list)