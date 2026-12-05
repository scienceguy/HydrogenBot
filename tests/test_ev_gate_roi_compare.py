"""The gate-shape comparison must distinguish the two admission rules.

Research round 5 (2026-12-05): a fixed absolute-EV floor is blind to capital at
risk, so a minimum-ROI filter can admit a different set. On our recorded tape it
does not - every rejected candidate has negative net EV - and this test pins the
arithmetic so the next run cannot claim a divergence that does not exist.
"""
import json
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "tools"))
import ev_gate_roi_compare as C  # noqa: E402


def _row(price_cents, net_ev):
    return {"entry_price_cents": price_cents, "net_ev": net_ev}


def test_a_cheap_contract_with_high_roi_is_admitted_only_by_roi():
    # 4c EV on a 20c contract = 20% ROI: passes ROI, fails a 5c absolute floor.
    out = C.compare([_row(20, 0.04)], min_ev=0.05, roi_floor=0.15)
    assert out["admitted_by_absolute_ev"] == 0
    assert out["admitted_by_roi"] == 1
    assert out["only_roi"]["n"] == 1
    assert out["only_roi"]["median_price_cents"] == 20


def test_an_expensive_contract_passes_absolute_but_fails_roi():
    # 6c EV on a 90c contract = 6.7% ROI: passes absolute EV, fails 15% ROI.
    out = C.compare([_row(90, 0.06)], min_ev=0.05, roi_floor=0.15)
    assert out["admitted_by_absolute_ev"] == 1
    assert out["admitted_by_roi"] == 0
    assert out["only_absolute_ev"]["n"] == 1


def test_negative_ev_is_admitted_by_neither():
    out = C.compare([_row(76, -0.0951)], min_ev=0.05, roi_floor=0.15)
    assert out["admitted_by_absolute_ev"] == 0
    assert out["admitted_by_roi"] == 0
    assert out["neither"]["n"] == 1
    # the tool must always state its limit
    assert "admission only" in out["limit"]


def test_the_tool_never_claims_an_edge():
    out = C.compare([_row(15, 0.23)], min_ev=0.05, roi_floor=0.15)
    assert "settled outcomes" in out["limit"]
