#!/usr/bin/env python3
"""Gap65-06 audit: scripts/orch_rm.py trade_to_plan (settled trade -> plan record).

Pure fixtures only: plain dicts, no DB/network/keys/services, no production
edits. Contracts under test (verified against the shipped script at repo root):

  trade_to_plan(trade) -> dict with exactly these 16 keys:
    plan_id=f"trade_{trade_id}", from_agent="kalshi_trader",
    task_type="trade_outcome",
    target_hypothesis=f"{ticker} {side} @ {price_cents}c" (the RAW price value,
      not the float key),
    verdict=APPROVE iff net_pnl_cents > 0, REJECT iff < 0, else NEUTRAL,
    files_reviewed=[], evidence_summary=f"net_pnl_cents={net_pnl_cents:.2f}",
    commit_sha="", artifact_sources=[f"trade_{trade_id}"],
    trade_id, price_cents=float(raw or 0.0), minutes_left=float(raw or 0.0),
    claimed_edge_cents=float(raw or 0.0),
    claimed_net_ev_cents=float(raw) if claimed_edge is not None else None,
    realized_pnl=float(pnl_dollars or 0.0),
    net_pnl_cents=round(float(pnl_dollars or 0.0)*100.0, 4).

  Boundaries pinned: missing/None pnl_dollars -> 0.0 (NEUTRAL); numeric-string
  pnl_dollars parsed; claimed_edge None -> claimed_edge_cents 0.0 but
  claimed_net_ev_cents None (the two keys diverge); claimed_edge 0 -> 0.0 in
  both; non-numeric claimed_edge raises ValueError (no validation, a gap);
  price_cents as a string renders unquoted in the hypothesis but is coerced to
  float in the key (a quirk); trade_id None -> "trade_None".

If a contract is not testable or the file does not carry it, the exact gap is
reported by a failing assertion -- not silently weakened.
"""
from __future__ import annotations

import pytest

from scripts import orch_rm  # noqa: E402

EXPECTED_KEYS = {
    "plan_id", "from_agent", "task_type", "target_hypothesis", "verdict",
    "files_reviewed", "evidence_summary", "commit_sha", "artifact_sources",
    "trade_id", "price_cents", "minutes_left", "claimed_edge_cents",
    "claimed_net_ev_cents", "realized_pnl", "net_pnl_cents",
}


def _trade(**over):
    base = {
        "trade_id": "t1",
        "ticker": "KXBTC15M",
        "side": "yes",
        "price_cents": 55,
        "minutes_left": 30,
        "claimed_edge_cents": 100,
        "pnl_dollars": 1.2345,
    }
    base.update(over)
    return base


# ---------------------------------------------------------------------------
# Core mapping
# ---------------------------------------------------------------------------

def test_trade_to_plan_profit_is_approve_and_maps_every_field():
    plan = orch_rm.trade_to_plan(_trade())
    assert plan["plan_id"] == "trade_t1"
    assert plan["from_agent"] == "kalshi_trader"
    assert plan["task_type"] == "trade_outcome"
    assert plan["verdict"] == "APPROVE"
    assert plan["target_hypothesis"] == "KXBTC15M yes @ 55c"
    assert plan["evidence_summary"] == "net_pnl_cents=123.45"
    assert plan["files_reviewed"] == []
    assert plan["commit_sha"] == ""
    assert plan["artifact_sources"] == ["trade_t1"]
    assert plan["trade_id"] == "t1"
    assert plan["price_cents"] == 55.0
    assert plan["minutes_left"] == 30.0
    assert plan["claimed_edge_cents"] == 100.0
    assert plan["claimed_net_ev_cents"] == 100.0
    assert plan["realized_pnl"] == 1.2345
    assert plan["net_pnl_cents"] == 123.45


def test_trade_to_plan_exactly_sixteen_keys_no_extras():
    plan = orch_rm.trade_to_plan(_trade())
    assert set(plan) == EXPECTED_KEYS
    assert len(plan) == 16


def test_trade_to_plan_loss_is_reject_and_zero_is_neutral():
    assert orch_rm.trade_to_plan(_trade(pnl_dollars=-0.50))["verdict"] == "REJECT"
    assert orch_rm.trade_to_plan(_trade(pnl_dollars=-0.50))["net_pnl_cents"] == -50.0
    assert orch_rm.trade_to_plan(_trade(pnl_dollars=0.0))["verdict"] == "NEUTRAL"
    assert orch_rm.trade_to_plan(_trade(pnl_dollars=0.0))["net_pnl_cents"] == 0.0


def test_trade_to_plan_verdict_boundary_is_strictly_positive():
    # exactly 0.0 cents is NEUTRAL, not REJECT; the smallest positive is APPROVE
    assert orch_rm.trade_to_plan(_trade(pnl_dollars=0.0))["verdict"] == "NEUTRAL"
    assert orch_rm.trade_to_plan(_trade(pnl_dollars=0.00001))["verdict"] == "APPROVE"
    assert orch_rm.trade_to_plan(_trade(pnl_dollars=-0.00001))["verdict"] == "REJECT"


def test_trade_to_plan_net_cents_rounds_to_four_decimals():
    # 1.23456 dollars -> 123.456 cents -> round(...,4) keeps 123.456
    plan = orch_rm.trade_to_plan(_trade(pnl_dollars=1.23456))
    assert plan["net_pnl_cents"] == 123.456
    assert plan["evidence_summary"] == "net_pnl_cents=123.46"  # 2dp display


def test_trade_to_plan_accepts_numeric_string_pnl():
    plan = orch_rm.trade_to_plan(_trade(pnl_dollars="1.5"))
    assert plan["realized_pnl"] == 1.5
    assert plan["net_pnl_cents"] == 150.0
    assert plan["verdict"] == "APPROVE"


# ---------------------------------------------------------------------------
# Empty / missing / malformed input
# ---------------------------------------------------------------------------

def test_trade_to_plan_empty_dict_uses_defaults():
    plan = orch_rm.trade_to_plan({})
    assert plan["plan_id"] == "trade_None"
    assert plan["artifact_sources"] == ["trade_None"]
    assert plan["trade_id"] is None
    assert plan["price_cents"] == 0.0
    assert plan["minutes_left"] == 0.0
    assert plan["claimed_edge_cents"] == 0.0
    assert plan["claimed_net_ev_cents"] is None
    assert plan["realized_pnl"] == 0.0
    assert plan["net_pnl_cents"] == 0.0
    assert plan["verdict"] == "NEUTRAL"
    # the hypothesis concatenates two f-strings, so the empty case renders
    # two spaces before '@' (one separator + one trailing) and one after
    assert plan["target_hypothesis"] == "  @ c"


def test_trade_to_plan_none_pnl_is_zero_not_error():
    plan = orch_rm.trade_to_plan(_trade(pnl_dollars=None))
    assert plan["realized_pnl"] == 0.0
    assert plan["net_pnl_cents"] == 0.0
    assert plan["verdict"] == "NEUTRAL"


def test_trade_to_plan_missing_optional_fields_defaults():
    plan = orch_rm.trade_to_plan({"trade_id": "t2", "pnl_dollars": 0.25})
    assert plan["price_cents"] == 0.0
    assert plan["minutes_left"] == 0.0
    assert plan["claimed_edge_cents"] == 0.0
    assert plan["claimed_net_ev_cents"] is None
    assert plan["target_hypothesis"] == "  @ c"   # two-space join, see empty case


def test_trade_to_plan_none_trade_id_renames_plan_and_source():
    plan = orch_rm.trade_to_plan(_trade(trade_id=None))
    assert plan["plan_id"] == "trade_None"
    assert plan["artifact_sources"] == ["trade_None"]
    assert plan["trade_id"] is None


def test_trade_to_plan_non_numeric_claimed_edge_raises_value_error():
    # pinned gap: claimed_edge is coerced without validation
    with pytest.raises(ValueError):
        orch_rm.trade_to_plan(_trade(claimed_edge_cents="not-a-number"))


def test_trade_to_plan_non_numeric_pnl_raises_value_error():
    with pytest.raises(ValueError):
        orch_rm.trade_to_plan(_trade(pnl_dollars="not-a-number"))


# ---------------------------------------------------------------------------
# claimed_edge None vs 0 (the two keys diverge)
# ---------------------------------------------------------------------------

def test_trade_to_plan_claimed_edge_none_diverges_between_keys():
    plan = orch_rm.trade_to_plan(_trade(claimed_edge_cents=None))
    assert plan["claimed_edge_cents"] == 0.0
    assert plan["claimed_net_ev_cents"] is None


def test_trade_to_plan_claimed_edge_zero_is_zero_in_both_keys():
    plan = orch_rm.trade_to_plan(_trade(claimed_edge_cents=0))
    assert plan["claimed_edge_cents"] == 0.0
    assert plan["claimed_net_ev_cents"] == 0.0


def test_trade_to_plan_claimed_edge_numeric_string_coerced():
    plan = orch_rm.trade_to_plan(_trade(claimed_edge_cents="50"))
    assert plan["claimed_edge_cents"] == 50.0
    assert plan["claimed_net_ev_cents"] == 50.0


# ---------------------------------------------------------------------------
# Quirks: raw price in the hypothesis, coerced in the key
# ---------------------------------------------------------------------------

def test_trade_to_plan_price_string_renders_raw_in_hypothesis_but_float_in_key():
    plan = orch_rm.trade_to_plan(_trade(price_cents="55"))
    assert plan["price_cents"] == 55.0
    # the hypothesis interpolates the raw value, so "55" (not "55.0")
    assert plan["target_hypothesis"] == "KXBTC15M yes @ 55c"


def test_trade_to_plan_price_float_renders_with_decimal_point():
    plan = orch_rm.trade_to_plan(_trade(price_cents=55.0))
    assert plan["price_cents"] == 55.0
    assert plan["target_hypothesis"] == "KXBTC15M yes @ 55.0c"


def test_trade_to_plan_minutes_left_string_coerced():
    plan = orch_rm.trade_to_plan(_trade(minutes_left="45"))
    assert plan["minutes_left"] == 45.0


def test_trade_to_plan_extra_trade_keys_are_ignored():
    plan = orch_rm.trade_to_plan(
        _trade(slug="extra", yes_price="0.4", no_price="0.6", unknown=1),
    )
    assert set(plan) == EXPECTED_KEYS
    assert plan["price_cents"] == 55.0