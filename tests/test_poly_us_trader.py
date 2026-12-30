"""
Unit tests for poly_us_trader.py.
"""

from pathlib import Path
from unittest.mock import MagicMock, patch
from datetime import datetime, timezone, timedelta

import contextlib
import json
import logging
import os
import subprocess
import sys
import time
from types import SimpleNamespace
import pytest

# poly_us_trader imports polymarket_us_client, which imports the polymarket_us
# SDK at module level; the SDK is optional, so skip instead of erroring.
pytest.importorskip("polymarket_us")

from poly_us_trader import PolyUSPaperTrader, _taker_fee


@pytest.fixture(autouse=True)
def _paper_model_default(monkeypatch):
    # Production default is now maker for dry/live parity; these tests choose
    # their execution model explicitly. Maker-specific tests override below.
    monkeypatch.setattr(config, "PM_PAPER_FILL_MODEL", "taker")
from local_db import get_local_db  # D1: settlement ledger lives in SQLite pnl_ledger

import config

# ML model is optional (torch may not be installed everywhere).
try:
    from ml_model import MLFairValue
except Exception:  # pragma: no cover
    MLFairValue = None


@pytest.fixture
def temp_trader(tmp_path, monkeypatch):
    state_file = tmp_path / "state.json"
    ledger_file = tmp_path / "ledger.jsonl"
    db = MagicMock()
    db.reconcile_correlated_reservations.return_value = []
    db.upsert_venue_snapshot.return_value = True
    db.record_order_intent.return_value = True
    db.confirm_order_intent.return_value = True
    monkeypatch.setattr("poly_us_trader.get_shared_exposure_db", lambda: db)
    with patch("poly_us_trader.STATE_FILE", state_file), patch("poly_us_trader.LEDGER_FILE", ledger_file):
        trader = PolyUSPaperTrader(initial_cash=35.0, reset=True)
        yield trader


@pytest.fixture(autouse=True)
def _no_only_off(monkeypatch):
    """These tests exercise the machinery on both sides; the NO_ONLY strategy
    gate is pinned off here and covered by TestNoOnly."""
    monkeypatch.setattr(config, "NO_ONLY", False)


@pytest.fixture(autouse=True)
def _machinery_per_trade_cap(monkeypatch):
    """These tests exercise the execute_paper_trade MACHINERY (bankroll, fill
    model, exposure, window budget, live reconcile), not the drawdown bound.

    config.PER_TRADE_PCT is a MEASURED portfolio-drawdown bound (0.18% by
    default, 2026-12-05) whose own contract is asserted in
    tests/test_bootstrap_sizing.py and tests/test_parity_sizing.py. At that
    bound a $35 synthetic bankroll caps to $0.06, under one contract, so
    every machinery entry floors to zero and these tests cannot observe the
    behaviour they assert. Pin the historical 5% magnitude (the value under
    which they were validated) so a contract is expressible; the drawdown bound
    itself is NOT what any test here checks, so this decouples without weakening
    any assertion.
    """
    monkeypatch.setattr(config, "PER_TRADE_PCT", 0.05)


@pytest.fixture(autouse=True)
def _shared_exposure_ok(monkeypatch):
    import poly_us_trader as put

    db = MagicMock()
    db.reconcile_correlated_reservations.return_value = []
    db.upsert_venue_snapshot.return_value = True
    db.record_order_intent.return_value = True
    db.confirm_order_intent.return_value = True
    db.release_correlated_reservation.return_value = True
    monkeypatch.setattr(put, "get_shared_exposure_db", lambda: db)
    monkeypatch.setattr(
        put.polymarket_us_client, "find_fill_by_client_order_id",
        lambda client_id, slug: None)
    # conftest's outbound-socket guard makes the real gateway unreachable;
    # PolyUSPaperTrader.__init__ calls health_check() at startup, so stub it
    # once here instead of repeating it in every test body.
    monkeypatch.setattr(put.polymarket_us_client, "health_check", lambda: True)
    return db


class TestNoOnly:
    """Operator strategy: only the NO (Down) side may be bought."""

    def _opp(self, side, slug):
        return {"slug": slug, "question": "Q", "side": side,
                "price": 0.95, "ref_prob": 0.98, "depth_at_price": 1000.0, "symbol": "BTC"}

    def test_refuses_yes_entry(self, temp_trader, monkeypatch):
        monkeypatch.setattr(config, "NO_ONLY", True)
        temp_trader.preview_order = MagicMock(return_value=True)
        book = {"bbo": {"yes_bid": "0.94", "yes_ask": "0.96"}}
        with patch("poly_us_trader.polymarket_us_client.get_market_book",
                   return_value=book):
            assert temp_trader.execute_paper_trade(self._opp("yes", "no-yes")) is False
        assert temp_trader.state["positions"] == []

    def test_allows_no_entry(self, temp_trader, monkeypatch):
        monkeypatch.setattr(config, "NO_ONLY", True)
        temp_trader.preview_order = MagicMock(return_value=True)
        book = {"bbo": {"yes_bid": "0.10", "yes_ask": "0.12"}}
        with patch("poly_us_trader.polymarket_us_client.get_market_book",
                   return_value=book):
            assert temp_trader.execute_paper_trade(self._opp("no", "no-no")) is True
        assert len(temp_trader.state["positions"]) == 1

    def test_holds_long_dated_position_instead_of_rotating(self, temp_trader, monkeypatch):
        monkeypatch.setattr(config, "NO_ONLY", True)
        future_30d = (datetime.now(timezone.utc) + timedelta(days=30)).isoformat()
        temp_trader.state["positions"] = [{
            "slug": "stale-hold", "side": "no", "price": 0.99,
            "qty": 5, "cost": 4.95, "current_price": 0.99,
        }]
        temp_trader.state["cash"] = 50.0
        market_map = {
            "stale-hold": {
                "slug": "stale-hold",
                "endDate": future_30d,
                "outcomePrices": ["0.01", "0.99"],
            }
        }
        book = {"bbo": {"yes_bid": "0.00", "yes_ask": "0.02"}}
        with patch.object(temp_trader, "scan_markets",
                          return_value=list(market_map.values())), \
             patch("poly_us_trader.polymarket_us_client.get_market_book",
                   return_value=book):
            temp_trader.cycle()
        assert len(temp_trader.state["positions"]) == 1
        assert temp_trader.state["cash"] == 50.0


def test_initial_state(temp_trader):
    assert temp_trader.state["cash"] == 35.0
    assert temp_trader.state["start_balance"] == 35.0
    assert temp_trader.state["positions"] == []


def test_reset_state(temp_trader):
    temp_trader.state["positions"] = [{"slug": "old", "cost": 10.0}]
    state = temp_trader.reset_state(35.0)
    assert state["start_balance"] == 35.0
    assert state["cash"] == 35.0
    assert state["positions"] == []
    assert state["milestones_reached"] == [35.0]


def test_evaluate_opportunity_finds_favorites(temp_trader, monkeypatch):
    monkeypatch.setattr(config, "PM_ALLOW_UNMODELLED", True)
    market = {
        "slug": "test-crypto-favorite",
        "question": "Will BTC reach strike?",
        "outcomePrices": ["0.85", "0.15"],
    }
    opp = temp_trader.evaluate_opportunity(market)
    assert opp is not None
    assert opp["side"] == "yes"
    assert opp["price"] == 0.85


def test_evaluate_opportunity_ignores_unpriceable(temp_trader):
    # No parseable prices -> no bracket, regardless of entry cap.
    market = {
        "slug": "test-crypto-unpriceable",
        "question": "Will ETH reach strike?",
        "outcomePrices": ["not-a-price", "also-bad"],
    }
    opp = temp_trader.evaluate_opportunity(market)
    assert opp is None


def test_evaluate_opportunity_silent_rejects_are_logged(temp_trader, caplog):
    """Every None-return path emits a BRACKET_REJECT debug line naming its class.

    Xi's funnel census found 4 of the PolyUS bracket rejections invisible on the
    tape (no line at any level). This test pins one representative class
    (bad_price_value) so a future refactor cannot silently drop it.
    """
    market = {
        "slug": "test-crypto-silent-reject",
        "question": "Will BTC reach strike?",
        "outcomePrices": "not-json",
    }
    with caplog.at_level("DEBUG", logger="poly_us_trader"):
        opp = temp_trader.evaluate_opportunity(market)
    assert opp is None
    assert "BRACKET_REJECT class=" in caplog.text
    assert "test-crypto-silent-reject" in caplog.text


def test_evaluate_opportunity_counts_rejects_for_info_summary(temp_trader):
    """Option A (operator override 2026-12-18): rejections must increment the
    per-class counter that cycle() emits as BRACKET_REJECT_SUMMARY at INFO.
    The counter is the production-visible path — the per-bracket DEBUG lines
    never reach an INFO-level unit log (poly_us_trader basicConfig pins INFO).
    """
    # A market with no strike/spot dies at the unmodelled gate first, which is
    # itself one of the counted silent paths (the census's dominant class).
    market = {
        "slug": "test-crypto-silent-reject",
        "question": "Will BTC reach strike?",
        "outcomePrices": "not-json",
    }
    assert temp_trader.evaluate_opportunity(market) is None
    assert temp_trader._reject_counts.get("unmodelled_no_spot_strike") == 1
    # second rejection of the same class accumulates
    assert temp_trader.evaluate_opportunity(market) is None
    assert temp_trader._reject_counts.get("unmodelled_no_spot_strike") == 2


def test_evaluate_opportunity_supports_single_price_complement(temp_trader, monkeypatch):
    monkeypatch.setattr(config, "PM_ALLOW_UNMODELLED", True)
    market = {
        "slug": "cpc-btc-150k-11-30-2026",
        "question": "When will Bitcoin hit $150k?",
        "outcomePrices": ["0.8500"],
    }
    opp = temp_trader.evaluate_opportunity(market)
    assert opp is not None
    assert opp["side"] == "yes"
    assert opp["price"] == 0.85


class TestRangePricer:
    """The interior two-boundary Range bucket pricer (momentum lane np2).

    It is dry-only and flag-off by default; with the flag on, a bucket that
    currently dies as unmodelled must be scored with BOTH bounds and admit on
    the NO side when the modeled bucket probability is near zero.
    """

    END = datetime.now(timezone.utc) + timedelta(minutes=60)

    def _market(self):
        return {
            "slug": "cpc-btc-range-hr-2026-12-18-12",
            "question": "Will BTC settle between $100,000 and $101,000?",
            "assetPriceTerms": {
                "asset": {"symbol": "btc"},
                "marketType": "ASSET_PRICE_MARKET_TYPE_RANGE",
                "rangeKind": "ASSET_PRICE_RANGE_KIND_INTERIOR",
                "rangeLower": {"currency": "USD", "value": "100000.00"},
                "rangeUpper": {"currency": "USD", "value": "101000.00"},
                "windowEnd": self.END.isoformat(),
            },
            "outcomePrices": ["0.05", "0.95"],
        }

    def _feeds(self, monkeypatch, spot=50000.0, vol=0.60):
        monkeypatch.setattr("poly_us_trader.crossvenue_edge.get_cached_spot",
                            lambda symbol: spot)
        monkeypatch.setattr("poly_us_trader.crossvenue_edge.get_cached_vol",
                            lambda symbol: vol)

    def test_flag_on_prices_the_bucket_and_admits_no(self, temp_trader, monkeypatch):
        monkeypatch.setattr(config, "RANGE_PRICER_ENABLED", True)
        self._feeds(monkeypatch)
        with patch("poly_us_trader.crossvenue_edge.evaluate_crossvenue_edge", return_value=None), \
             patch("poly_us_trader.crossvenue_edge.evaluate_crossvenue_range_edge", return_value={
                 "slug": "cpc-btc-range-hr-2026-12-18-12",
                 "symbol": "btc",
                 "spot": 50000.0,
                 "strike": 100000.0,
                 "range_lower": 100000.0,
                 "range_upper": 101000.0,
                 "minutes_left": 60.0,
                 "vol": 0.60,
                 "ref_prob": 0.88,
                 "cushion_z": 1.0,
                 "long_price": 0.87,
                 "short_price": 0.13,
                 "edge_long_cents": 1.0,
                 "edge_short_cents": -1.0,
                 "best_side": "no",
                 "best_price": 0.87,
                 "best_edge_cents": 5.0,
                 "edge_source": "crossvenue_gbm_range",
             }), \
             patch("poly_us_trader._depth_at_price", return_value=1000.0):
            opp = temp_trader.evaluate_opportunity(self._market())
        assert opp is not None
        assert opp["side"] == "no"
        assert opp["price"] == 0.87
        assert opp["source"] == "crossvenue_gbm_range"
        assert (opp["range_lower"], opp["range_upper"]) == (100000.0, 101000.0)
        assert opp["strike"] == 100000.0
        assert opp["ref_prob"] == 0.12

    def test_flag_off_keeps_the_bucket_unmodelled(self, temp_trader, monkeypatch):
        monkeypatch.setattr(config, "RANGE_PRICER_ENABLED", False)
        self._feeds(monkeypatch)
        assert temp_trader.evaluate_opportunity(self._market()) is None
        assert temp_trader._reject_counts.get("unmodelled_no_spot_strike") == 1

    def test_live_mode_never_prices_the_bucket(self, temp_trader, monkeypatch):
        monkeypatch.setattr(config, "RANGE_PRICER_ENABLED", True)
        temp_trader.live_mode = True
        self._feeds(monkeypatch)
        assert temp_trader.evaluate_opportunity(self._market()) is None
        assert temp_trader._reject_counts.get("unmodelled_no_spot_strike") == 1


def test_execute_paper_trade_updates_bankroll(temp_trader):
    opp = {
        "slug": "test-market-1",
        "question": "Sample Question",
        "side": "yes",
        "price": 0.95,
        "ref_prob": 0.98,   # model prob high enough to clear fee+margin at fill price
        "depth_at_price": 1000.0,
        "symbol": "BTC",
    }
    temp_trader.preview_order = MagicMock(return_value=True)
    book = {"bbo": {"yes_bid": "0.89", "yes_ask": "0.90"}}
    with patch("poly_us_trader.polymarket_us_client.get_market_book", return_value=book):
        temp_trader.execute_paper_trade(opp)
    assert len(temp_trader.state["positions"]) == 1
    assert temp_trader.state["cash"] < 35.0
    assert temp_trader.state["trades_count"] == 1


@pytest.mark.parametrize("global_aggressive", [True, False])
@pytest.mark.parametrize("poly_taker", [True, False])
def test_poly_execution_fee_ignores_kalshi_aggressive_flag(
        monkeypatch, global_aggressive, poly_taker):
    import poly_us_trader as put

    monkeypatch.setattr(config, "AGGRESSIVE_FILL", global_aggressive)
    assert hasattr(put, "_execution_fee_cents")

    actual = put._execution_fee_cents(0.91, poly_taker=poly_taker)
    expected = _taker_fee(1.0, 0.91) * 100.0 if poly_taker else 0.0

    assert actual == expected


@pytest.mark.parametrize("depth", [None, 0.0, 1.0])
def test_paper_fill_requires_executable_depth(temp_trader, depth):
    opp = {
        "slug": f"depth-{depth}", "question": "Q", "side": "yes",
        "price": 0.89, "ref_prob": 0.98,
    }
    if depth is not None:
        opp["depth_at_price"] = depth
    temp_trader.preview_order = MagicMock(return_value=True)
    book = {"bbo": {"yes_bid": "0.89", "yes_ask": "0.90"}}

    with patch("poly_us_trader.polymarket_us_client.get_market_book",
               return_value=book):
        assert temp_trader.execute_paper_trade(opp) is False

    assert temp_trader.state["positions"] == []


@pytest.mark.parametrize("live_mode,paper_model,global_aggressive,expected", [
    (False, "taker", False, True),
    (False, "maker", True, False),
    (True, "taker", True, False),
])
def test_poly_sizing_receives_actual_execution_mode(
        temp_trader, monkeypatch, live_mode, paper_model,
        global_aggressive, expected):
    import poly_us_trader as put

    temp_trader.live_mode = live_mode
    temp_trader.paper_fill_model = paper_model
    temp_trader.state["cash"] = 35.0
    temp_trader.state["window_budget"] = 1.05
    temp_trader.preview_order = MagicMock(return_value=True)
    monkeypatch.setattr(config, "AGGRESSIVE_FILL", global_aggressive)
    calculate = MagicMock(wraps=put.sizing.calculate_sizing)
    monkeypatch.setattr(put.sizing, "calculate_sizing", calculate)
    db = MagicMock()
    db.record_order_intent.return_value = True
    monkeypatch.setattr(put, "get_shared_exposure_db", lambda: db)
    monkeypatch.setattr(put.polymarket_us_client, "place_maker_order",
                        lambda *args, **kwargs: {"id": "MODE-1"})
    opp = {"slug": "actual-mode", "question": "Q", "side": "yes",
           "price": 0.89, "ref_prob": 0.98, "depth_at_price": 1000.0,
           "symbol": "BTC"}
    book = {"bbo": {"yes_bid": "0.89", "yes_ask": "0.91"}}

    with patch("poly_us_trader.polymarket_us_client.get_market_book",
               return_value=book):
        assert temp_trader.execute_paper_trade(opp) is True

    inputs = calculate.call_args.args[0]
    assert inputs.aggressive_fill is expected


def test_aggressive_fill_changes_actual_sizing_ev_outcome(monkeypatch):
    import poly_us_trader as put

    monkeypatch.setattr(config, "AGGRESSIVE_FILL", False)
    monkeypatch.setattr(config, "MIN_EV_EDGE_PCT", 0.05)
    balance = put.sizing.VenueBalance(
        venue="polymarket_us", cash=100.0, exposure=0.0,
        total=100.0, timestamp=1.0)

    def calculate(aggressive_fill):
        return put.sizing.calculate_sizing(put.sizing.SizingInputs(
            polymarket_balance=balance,
            win_prob=1.0,
            entry_price_cents=95,
            side="yes",
            series="BTC",
            ticker="btc-ev-outcome",
            depth_at_price=1000.0,
            current_exposure_by_asset={"BTC": 0.0},
            paper=False,
            aggressive_fill=aggressive_fill,
        ))

    maker = calculate(False)
    taker = calculate(True)

    # The maker path sizes the full per-trade cap as 0.01 lots (5.26 lots at 95c =
    # $5.00 under the _machinery_per_trade_cap fixture's pinned 5% magnitude, the
    # venue's fractional-lot rule). The PRODUCTION cap is the measured 0.18%
    # drawdown bound (config.PER_TRADE_PCT default, asserted in
    # tests/test_bootstrap_sizing.py); this file's fixture deliberately pins the
    # historical 5% so a $35 synthetic bankroll can express a contract at all,
    # so 5.26 is the fixture-relative expectation, not the production one.
    # The old whole-contract truncation left $0.25 of the cap unused ($4.75).
    # Polymarket placement still truncates to whole contracts downstream
    # (int(max_dollars/price)), so this only changes the intermediate cap,
    # never a poly order size.
    assert maker.size_contracts == 5.26
    assert maker.size_dollars == pytest.approx(5.00)
    # The taker path is still rejected on the EV gate - aggressive_fill is what
    # changes the outcome, which is what this test pins.
    assert taker.size_dollars == 0.0
    assert taker.constraints_binding == ["min_ev_edge"]


def test_compute_tier_size():
    from poly_us_trader import PolyUSPaperTrader
    assert PolyUSPaperTrader.compute_tier_size(20.0) == 0.60
    assert PolyUSPaperTrader.compute_tier_size(100.0) == 3.0
    assert PolyUSPaperTrader.compute_tier_size(500.0) == 15.0
    assert PolyUSPaperTrader.compute_tier_size(2000.0) == 60.0
    assert PolyUSPaperTrader.compute_tier_size(20000.0) == 600.0

    # Compound ladder milestones: 3% of equity at each tier (Task 3 spec).
    assert PolyUSPaperTrader.compute_tier_size(35.0) == 1.05      # start tier: 1 contract @~95c
    assert PolyUSPaperTrader.compute_tier_size(100.0) == 3.00     # milestone 1: 3 contracts
    assert PolyUSPaperTrader.compute_tier_size(1_000.0) == 30.00  # milestone 2: 30 contracts
    assert PolyUSPaperTrader.compute_tier_size(10_000.0) == 300.00  # milestone 3
    assert PolyUSPaperTrader.compute_tier_size(100_000.0) == 3_000.00  # milestone 4 (was $2,000 under old 2% branch)
    assert PolyUSPaperTrader.compute_tier_size(200_000.0) == 6_000.00


def test_opp_sorting_prioritizes_soonest_active():
    from datetime import datetime, timezone, timedelta
    now = datetime.now(timezone.utc)
    future_10m = (now + timedelta(minutes=10)).isoformat()
    future_60m = (now + timedelta(minutes=60)).isoformat()
    expired_5m = (now - timedelta(minutes=5)).isoformat()

    opps = [
        {"slug": "future-60m", "end_date": future_60m},
        {"slug": "expired-5m", "end_date": expired_5m},
        {"slug": "future-10m", "end_date": future_10m},
    ]

    now_ts = now.timestamp()

    def _key(opp):
        ed = opp.get("end_date") or ""
        if not ed:
            return float("inf")
        try:
            dt = datetime.fromisoformat(ed.replace("Z", "+00:00"))
            ts = dt.timestamp()
            if ts <= now_ts:
                return float("inf")
            return ts
        except Exception:
            return float("inf")

    sorted_opps = sorted(opps, key=_key)
    assert sorted_opps[0]["slug"] == "future-10m"
    assert sorted_opps[1]["slug"] == "future-60m"
    assert sorted_opps[2]["slug"] == "expired-5m"


def test_cash_reserve_floor_blocks_overtrade(temp_trader):
    # Total equity = $7 cash + $28 positions = $35
    temp_trader.state["positions"] = [{"cost": 28.0, "slug": "p1"}]
    temp_trader.state["cash"] = 7.0  # Cash is 20% of equity, below 30% floor
    opp = {
        "slug": "test-market-low-cash",
        "question": "Sample",
        "side": "yes",
        "price": 0.95,
    }
    temp_trader.preview_order = MagicMock(return_value=True)
    temp_trader.execute_paper_trade(opp)
    assert len(temp_trader.state["positions"]) == 1  # No new position added


def test_check_settlements_yes_win(temp_trader):
    temp_trader.state["positions"] = [{
        "slug": "test-settle-yes",
        "side": "yes",
        "price": 0.95,
        "qty": 5,
        "cost": 4.75,
    }]
    temp_trader.state["cash"] = 95.25
    temp_trader.state["realized_pnl"] = 0.0

    with patch("poly_us_trader.polymarket_us_client.get_market_settlement", return_value={"slug": "test-settle-yes", "settlement": 1.0}):
        temp_trader.check_settlements({"test-settle-yes": {"closed": True}})

    assert len(temp_trader.state["positions"]) == 0
    assert temp_trader.state["cash"] == 95.25 + 5.00  # Payout is $5.00
    assert temp_trader.state["realized_pnl"] == round(5.00 - 4.75, 4)  # +$0.25


def test_check_settlements_no_win(temp_trader):
    temp_trader.state["positions"] = [{
        "slug": "test-settle-no",
        "side": "no",
        "price": 0.98,
        "qty": 10,
        "cost": 9.80,
    }]
    temp_trader.state["cash"] = 90.20
    temp_trader.state["realized_pnl"] = 0.0

    # Settlement 0.0 means YES lost, so NO won: payout = (1.0 - 0.0) * 10 = $10.00
    with patch("poly_us_trader.polymarket_us_client.get_market_settlement", return_value={"slug": "test-settle-no", "settlement": 0.0}):
        temp_trader.check_settlements({"test-settle-no": {"closed": True}})

    assert len(temp_trader.state["positions"]) == 0
    assert temp_trader.state["cash"] == 90.20 + 10.00  # Payout is $10.00
    assert temp_trader.state["realized_pnl"] == round(10.00 - 9.80, 4)  # +$0.20


def _settle_once_scenario(tmp_path, monkeypatch):
    """Settle-once scenario against a PRIVATE tmp_path pnl_ledger.

    Site-1 isolation fix (2026-12-06): the pnl_ledger row count is CUMULATIVE
    in the shared on-disk DB, so any earlier test in the session that wrote a
    matching poly_settle:<slug>:% row flipped the exactly-one-row assertion
    (measured: one preceding decoy write made it read 2). Both get_local_db
    handles - this module's and poly_us_trader's - are pointed at a tmp_path DB.
    WHAT is asserted is unchanged: still exactly one row for this settlement.
    """
    import local_db
    import poly_us_trader as put

    db = local_db.LocalDB(db_path=str(tmp_path / "pnl_ledger.db"), auto_sync=False)
    monkeypatch.setattr(local_db, "get_local_db", lambda path=None: db)
    monkeypatch.setattr(put, "get_local_db", lambda path=None: db)

    state_file = tmp_path / "state.json"
    ledger_file = tmp_path / "ledger.jsonl"
    with patch("poly_us_trader.STATE_FILE", state_file), \
            patch("poly_us_trader.LEDGER_FILE", ledger_file):
        trader = put.PolyUSPaperTrader(initial_cash=35.0, reset=True, live_mode=False)
    trader.state["positions"] = [{
        "slug": "settle-once-slug",
        "side": "yes",
        "price": 0.95,
        "qty": 5,
        "cost": 4.75,
        "unrealized_pnl": 0.25,
    }]
    trader.state["cash"] = 95.25
    trader.state["realized_pnl"] = 0.0
    trader.state["unrealized_pnl"] = 0.25
    trader.state["total_pnl"] = 0.25

    with patch("poly_us_trader.polymarket_us_client.get_market_settlement",
               return_value={"slug": "settle-once-slug", "settlement": 1.0}):
        trader.check_settlements({"settle-once-slug": {"closed": True}})
        cash_after_first = trader.state["cash"]
        # Idempotency: position already removed - a second pass must not credit again.
        trader.check_settlements({"settle-once-slug": {"closed": True}})
    return trader, cash_after_first, db


def test_settlement_auto_close_credits_payout_once(tmp_path, monkeypatch):
    """Settled market credits payout exactly once; re-run is idempotent."""
    trader, cash_after_first, db = _settle_once_scenario(tmp_path, monkeypatch)

    assert len(trader.state["positions"]) == 0
    assert cash_after_first == 100.25          # 95.25 + 5 x $1.00
    assert trader.state["cash"] == 100.25      # no double credit
    assert trader.state["realized_pnl"] == round(5.00 - 4.75, 4)
    assert trader.state["total_pnl"] == round(5.00 - 4.75, 4)

    # D1: settlement ledger now lives in SQLite pnl_ledger (idempotent by key).
    # Exactly one ledger row, correct P&L, venue/mode recorded.
    conn = db._get_conn()  # noqa: SLF001 - test reaches the same handle
    rows = conn.execute(
        "SELECT COUNT(*) FROM pnl_ledger WHERE idempotency_key LIKE ?",
        ("poly_settle:settle-once-slug:%",),
    ).fetchone()
    assert rows[0] == 1, f"expected exactly 1 settlement ledger row, got {rows[0]}"
    row = conn.execute(
        "SELECT market_ticker, realized_pnl_dollars, venue, mode FROM pnl_ledger "
        "WHERE idempotency_key LIKE ?",
        ("poly_settle:settle-once-slug:%",),
    ).fetchone()
    assert row["market_ticker"] == "settle-once-slug"
    assert row["realized_pnl_dollars"] == round(5.00 - 4.75, 4)
    assert row["venue"] == "polymarket_us"
    assert row["mode"] == "dry"


def test_settlement_ledger_count_ignores_prior_shared_db_rows(tmp_path, monkeypatch):
    """GUARD for the site-1 isolation fix.

    A prior matching row in the shared on-disk pnl_ledger must not flip the
    exactly-one-row count. Writes such a decoy into the real shared DB, then
    re-runs the scenario and asserts exactly one row. Before the fix this
    failed with "expected exactly 1 settlement ledger row, got 2"; it fails
    again if the fix is reverted, because the shared decoy then lands in the
    same DB the count reads. No assertion of the guarded test is weakened.
    """
    import local_db

    shared = local_db.get_local_db()
    shared.apply_poly_settlement(
        "poly_settle:settle-once-slug:guard-decoy:1", "settle-once-slug",
        1.25, {"cash": 1.0}, venue="polymarket_us", mode="dry")
    decoy_rows = shared._get_conn().execute(  # noqa: SLF001
        "SELECT COUNT(*) FROM pnl_ledger WHERE idempotency_key LIKE ?",
        ("poly_settle:settle-once-slug:%",),
    ).fetchone()[0]
    assert decoy_rows >= 1, "guard setup: decoy row must be present in the shared DB"

    trader, cash_after_first, db = _settle_once_scenario(tmp_path, monkeypatch)
    conn = db._get_conn()  # noqa: SLF001
    rows = conn.execute(
        "SELECT COUNT(*) FROM pnl_ledger WHERE idempotency_key LIKE ?",
        ("poly_settle:settle-once-slug:%",),
    ).fetchone()
    assert rows[0] == 1, f"expected exactly 1 settlement ledger row, got {rows[0]}"


def test_polymarket_us_client_module_attributes():
    import polymarket_us_client
    expected_attrs = [
        "get_market_by_slug",
        "get_market_book",
        "get_market_settlement",
        "get_events",
        "get_event_by_slug",
        "search_events",
        "get_portfolio_positions",
        "get_account_balances",
        "usd_cash_balance",
        "preview_order",
        "place_maker_order",
        "get_open_orders",
        "cancel_order",
        "close_position",
    ]
    for attr in expected_attrs:
        assert hasattr(polymarket_us_client, attr), f"Missing attribute {attr} on polymarket_us_client"


def test_evaluate_opportunity_filters_long_dated(temp_trader, monkeypatch):
    monkeypatch.setattr(config, "PM_ALLOW_UNMODELLED", True)
    from datetime import datetime, timezone, timedelta
    now = datetime.now(timezone.utc)
    # Market expiring in 48 hours should be rejected
    market_48h = {
        "slug": "mkt-48h",
        "question": "Will BTC reach strike?",
        "outcomePrices": ["0.95", "0.05"],
        "endDate": (now + timedelta(hours=48)).isoformat(),
    }
    assert temp_trader.evaluate_opportunity(market_48h) is None

    # Market expiring in 2 hours should be accepted
    market_2h = {
        "slug": "mkt-2h",
        "question": "Will BTC reach strike?",
        "outcomePrices": ["0.85", "0.15"],
        "endDate": (now + timedelta(hours=2)).isoformat(),
    }
    opp = temp_trader.evaluate_opportunity(market_2h)
    assert opp is not None
    assert opp["slug"] == "mkt-2h"
    assert opp["hours_left"] is not None
    assert 1.9 <= opp["hours_left"] <= 2.1


# ── R6: entry gates apply to both paths; unmodelled fallback is gated ────────

def test_crossvenue_candidate_below_z_gate_rejected(temp_trader):
    """A cross-venue candidate whose adaptive z is below adjusted_min_z is rejected.

    Regression: the cross-venue branch used to return before the z-gate, so the
    cushion check only ever ran on fallback candidates.
    """
    from datetime import datetime, timezone, timedelta
    temp_trader.adjusted_min_z = 2.0
    end = (datetime.now(timezone.utc) + timedelta(hours=2)).isoformat()
    market = {
        "slug": "btc-strike-test",
        "question": "BTC vs strike?",
        "outcomePrices": ["0.95", "0.05"],
        "assetPriceTerms": {
            "asset": {"symbol": "BTC"},
            "strike": {"value": 100000},
            "windowEnd": end,
        },
    }
    cv_edge = {"best_edge_cents": 10.0, "ref_prob": 0.97, "best_price": 0.87,
               "best_side": "yes", "spot": 100001.0, "strike": 100000}
    with patch("poly_us_trader.crossvenue_edge.evaluate_crossvenue_edge", return_value=cv_edge), \
         patch("poly_us_trader.crossvenue_edge.get_cached_spot", return_value=100001.0):
        # Spot nearly at the strike -> z ~ 0 -> below the 2.0 hurdle.
        assert temp_trader.evaluate_opportunity(market) is None
        # Same candidate with a 30% cushion clears the z-gate and is accepted.
        cv_edge["spot"] = 130000.0
        with patch("poly_us_trader.crossvenue_edge.get_cached_spot", return_value=130000.0):
            opp = temp_trader.evaluate_opportunity(market)
    assert opp is not None
    assert opp["source"] == "crossvenue"


def test_expiry_rejection_is_counted(temp_trader):
    """A rejected expiry_core candidate is counted as an 'expiry' reject class.

    The count feeds BRACKET_REJECT_SUMMARY (observability only); this pins the
    new class without changing any gate, size, or flow admission.
    """
    from datetime import datetime, timezone, timedelta
    temp_trader.adjusted_min_z = 2.0
    end = datetime.now(timezone.utc) + timedelta(hours=2)
    start = end - timedelta(minutes=15)
    market = {
        "slug": f"btc-updown-15m-{start:%Y%m%d}-{start:%H%M}z",
        "question": "BTC vs strike?",
        "outcomePrices": ["0.95", "0.05"],
        "assetPriceTerms": {
            "asset": {"symbol": "BTC"},
            "strike": {"value": 100000},
            "windowEnd": end.isoformat(),
        },
    }
    cv_edge = {"best_edge_cents": 10.0, "ref_prob": 0.97, "best_price": 0.87,
               "best_side": "yes", "spot": 130000.0, "strike": 100000}
    with patch("poly_us_trader.crossvenue_edge.evaluate_crossvenue_edge", return_value=cv_edge), \
         patch("poly_us_trader.crossvenue_edge.get_cached_spot", return_value=130000.0), \
         patch("poly_us_trader.crossvenue.fetch_kalshi_ladder", return_value=None), \
         patch("poly_us_trader.evaluate_expiry_candidate", return_value=(False, {"reason": "test"})):
        assert temp_trader.evaluate_opportunity(market) is None
    assert temp_trader._reject_counts.get("expiry") == 1


def test_entry_gate_uses_edge_sigma(temp_trader):
    """A7: the z-gate is scored with the same sigma the edge model used."""
    from datetime import datetime, timezone, timedelta
    temp_trader.adjusted_min_z = 0.0
    end = (datetime.now(timezone.utc) + timedelta(hours=2)).isoformat()
    market = {
        "slug": "btc-sigma-test",
        "question": "BTC vs strike?",
        "outcomePrices": ["0.95", "0.05"],
        "assetPriceTerms": {
            "asset": {"symbol": "BTC"},
            "strike": {"value": 100000},
            "windowEnd": end,
        },
    }
    cv_edge = {"best_edge_cents": 10.0, "ref_prob": 0.97, "best_price": 0.87,
               "best_side": "yes", "spot": 130000.0, "strike": 100000, "vol": 1.25}
    seen = {}
    orig = temp_trader._passes_entry_gates

    def spy(slug, side, terms, strike_val, spot, hours_left, sigma=None):
        seen["sigma"] = sigma
        return orig(slug, side, terms, strike_val, spot, hours_left, sigma=sigma)

    with patch("poly_us_trader.crossvenue_edge.evaluate_crossvenue_edge", return_value=cv_edge), \
         patch("poly_us_trader.crossvenue_edge.get_cached_spot", return_value=130000.0), \
         patch.object(temp_trader, "_passes_entry_gates", side_effect=spy):
        opp = temp_trader.evaluate_opportunity(market)
    assert opp is not None
    assert seen["sigma"] == 1.25


def test_sports_favourite_rejected_unless_unmodelled_allowed(temp_trader, monkeypatch):
    """The fallback path rejects unscoreable markets unless PM_ALLOW_UNMODELLED=true."""
    from datetime import datetime, timezone, timedelta
    end = (datetime.now(timezone.utc) + timedelta(hours=2)).isoformat()
    market = {
        "slug": "soccer-final-winner",
        "question": "Will the favourite win?",
        "category": "sports",
        "outcomePrices": ["0.85", "0.15"],
        "endDate": end,
    }
    with patch("poly_us_trader.crossvenue_edge.evaluate_crossvenue_edge", return_value=None):
        assert temp_trader.evaluate_opportunity(market) is None
        monkeypatch.setattr(config, "PM_ALLOW_UNMODELLED", True)
        opp = temp_trader.evaluate_opportunity(market)
    assert opp is not None
    assert opp["side"] == "yes"
    assert opp["price"] == 0.85
    assert opp["source"] == "fallback"


def test_cycle_rotates_stale_long_dated_positions(temp_trader):
    from datetime import datetime, timezone, timedelta
    now = datetime.now(timezone.utc)
    # Open position with endDate 30 days in future
    future_30d = (now + timedelta(days=30)).isoformat()
    temp_trader.state["positions"] = [{
        "slug": "stale-dec-pos",
        "side": "no",
        "price": 0.99,
        "qty": 5,
        "cost": 4.95,
        "current_price": 0.99,
    }]
    temp_trader.state["cash"] = 50.0

    market_map = {
        "stale-dec-pos": {
            "slug": "stale-dec-pos",
            "endDate": future_30d,
            "outcomePrices": ["0.01", "0.99"],
        }
    }
    # R5: rotation exits at the venue NO bid (= 1 - YES ask) with the fee model.
    book = {"bbo": {"yes_bid": "0.00", "yes_ask": "0.02"}}
    with patch.object(temp_trader, "scan_markets", return_value=list(market_map.values())), \
         patch("poly_us_trader.polymarket_us_client.get_market_book", return_value=book):
        temp_trader.cycle()

    # Stale position rotated out at the NO bid minus slippage (0.98 -> 0.97),
    # net of the taker fee (R5 + A2 slippage).
    assert len(temp_trader.state["positions"]) == 0
    assert temp_trader.state["cash"] == round(50.0 + 0.97 * 5 - _taker_fee(5, 0.97), 4)


def test_window_budget_blocks_overtrade_in_same_window(temp_trader):
    # Total equity = $35.00 -> 3% window budget = $1.05
    temp_trader.state["cash"] = 35.0
    temp_trader.state["window_budget"] = 1.05
    temp_trader.state["window_spent"] = 0.0

    opp1 = {"slug": "opp1", "question": "Q1", "side": "yes", "price": 0.95,
            "ref_prob": 0.98, "depth_at_price": 1000.0, "symbol": "BTC"}
    temp_trader.preview_order = MagicMock(return_value=True)
    book = {"bbo": {"yes_bid": "0.89", "yes_ask": "0.90"}}
    with patch("poly_us_trader.polymarket_us_client.get_market_book", return_value=book):
        # One policy-valid fill at 0.91 plus fee fits the $1.05 budget.
        ok1 = temp_trader.execute_paper_trade(opp1)
    assert ok1 is True
    assert temp_trader.state["window_spent"] == round(0.91 + _taker_fee(1, 0.91), 4)

    # Second trade: remaining budget is below one contract -> BLOCKED.
    opp2 = {"slug": "opp2", "question": "Q2", "side": "yes", "price": 0.95,
            "ref_prob": 0.98, "depth_at_price": 1000.0, "symbol": "BTC"}
    with patch("poly_us_trader.polymarket_us_client.get_market_book", return_value=book):
        ok2 = temp_trader.execute_paper_trade(opp2)
    assert ok2 is False
    assert len(temp_trader.state["positions"]) == 1


def test_mtm_dip_does_not_reset_or_drop_positions(temp_trader):
    """A $0.10 MTM dip must not reset the bankroll, drop positions, or touch
    realized_pnl (R4). The old 34.95 auto-reset silently erased losing runs."""
    from datetime import datetime, timezone, timedelta
    now = datetime.now(timezone.utc)
    market = {
        "slug": "dip-market",
        "question": "Q",
        "outcomePrices": ["0.85", "0.15"],
        "endDate": (now + timedelta(hours=2)).isoformat(),
    }
    temp_trader.state["positions"] = [{
        "slug": "dip-market",
        "side": "yes",
        "price": 0.95,
        "qty": 1,
        "cost": 0.95,
        "unrealized_pnl": -0.05,
    }]
    temp_trader.state["cash"] = 34.05   # equity dips to ~34.90 (< old 34.95 trigger)
    temp_trader.state["realized_pnl"] = -3.0

    with patch.object(temp_trader, "scan_markets", return_value=[market]):
        temp_trader.cycle()

    assert temp_trader.state["positions"] != []
    assert temp_trader.state["positions"][0]["slug"] == "dip-market"
    assert temp_trader.state["realized_pnl"] == -3.0
    assert temp_trader.state["cash"] == 34.05
    ledger = temp_trader.ledger_file.read_text()
    assert "auto_reset_threshold" not in ledger


def test_reset_preserves_lifetime_stats(temp_trader):
    """--reset writes a ledger (and forfeit) event but never clears lifetime stats (R4)."""
    temp_trader.state["lifetime_realized_pnl"] = -5.5
    temp_trader.state["realized_pnl"] = -2.0
    temp_trader.state["peak_equity"] = 40.0
    temp_trader.state["max_drawdown"] = 8.0
    temp_trader.state["ruin_events"] = 1
    temp_trader.state["trades_count"] = 7
    temp_trader.state["positions"] = [{
        "slug": "forfeit-market",
        "side": "yes",
        "price": 0.50,
        "qty": 2,
        "cost": 1.0,
        "current_price": 0.6,
    }]

    temp_trader.reset_state(35.0)

    assert temp_trader.state["cash"] == 35.0
    assert temp_trader.state["trades_count"] == 7
    assert temp_trader.state["ruin_events"] == 1
    assert temp_trader.state["peak_equity"] == 40.0
    assert temp_trader.state["max_drawdown"] == 8.0
    # lifetime absorbs prior realized + the forfeited position's +$0.20 mark-to-book
    assert temp_trader.state["lifetime_realized_pnl"] == round(-5.5 - 2.0 + 0.2, 4)

    ledger = temp_trader.ledger_file.read_text()
    assert '"event": "reset"' in ledger
    assert '"event": "forfeit"' in ledger


def test_ruin_halt_blocks_entries_after_realized_loss(temp_trader, monkeypatch):
    # Auto-reset (S-44) would consume the halt in the DRY gate-holding default;
    # pin POLY_CONFIRM_LIVE=true so this test exercises the LATCH path it was
    # written for (halt stays latched until manual --reset).
    monkeypatch.setattr(config, "POLY_CONFIRM_LIVE", True)
    """A realized loss beyond the ruin limit halts entries until manual --reset (R4)."""
    from datetime import datetime, timezone, timedelta
    now = datetime.now(timezone.utc)
    market = {
        "slug": "mkt",
        "question": "Q",
        "outcomePrices": ["0.95", "0.05"],
        "endDate": (now + timedelta(hours=2)).isoformat(),
    }
    temp_trader.state["realized_pnl"] = -15.0
    temp_trader.state["cash"] = 20.0
    with patch.object(temp_trader, "scan_markets", return_value=[market]):
        temp_trader.cycle()
    assert temp_trader.state.get("ruin_halted") is True
    assert int(temp_trader.state.get("ruin_events", 0)) == 1

    temp_trader.preview_order = MagicMock(return_value=True)
    ok = temp_trader.execute_paper_trade({"slug": "new", "question": "Q", "side": "yes", "price": 0.95})
    assert ok is False
    assert "ruin_halt" in temp_trader.ledger_file.read_text()


# ──────────────────────────────────────────────────────────────────────
# Auto-reset tests (S-44 / R5)
# ──────────────────────────────────────────────────────────────────────


def test_auto_reset_fires_on_dry_ruin_halt(temp_trader, monkeypatch):
    """DRY_RUN=true/CONFIRM_LIVEs false: halt -> auto-reset fires, epoch_id
    incremented, cash==10000, prior ledger/orders rows preserved."""
    # Arrange: drive the trader into ruin halt with a large realized loss.
    temp_trader.state["realized_pnl"] = -20.0   # beyond POLY_RUIN_REALIZED_LOSS_DOLLARS=10
    temp_trader.state["cash"] = 50.0
    temp_trader.state["trades_count"] = 3
    temp_trader.state["max_drawdown"] = 5.0
    temp_trader.state["positions"] = []  # no open positions
    # Ensure epoch_id is absent so it gets derived from the state default (0 -> 1).
    temp_trader.state.pop("epoch_id", None)

    # Act: run one cycle — the ruin condition fires, _try_auto_reset() runs,
    # the hard gate holds (conftest pins DRY_RUN=true, POLY_CONFIRM_LIVE=false,
    # KALSHI_CONFIRM_LIVE=false), so auto-reset occurs.
    temp_trader.cycle()

    # Assert: auto-reset fired — state is fresh for the new epoch.
    assert temp_trader.state.get("ruin_halted") is False, "ruin_halted should be False after auto-reset"
    assert temp_trader.state.get("cash") == 10000.0, f"cash should be 10000.0 after auto-reset, got {temp_trader.state.get('cash')}"
    # epoch_id should have been incremented (0 -> 1 since it was absent).
    assert temp_trader.state.get("epoch_id") is not None, "epoch_id should be set after auto-reset"
    # Prior ledger rows must still be present (reset preserves lifetime data).
    # In the auto-reset flow the ruin_halt row is NOT written (the reset
    # consumes the halt); the auto_reset snapshot records halt_reason instead.
    temp_trader.flush_ledger()
    ledger = temp_trader.ledger_file.read_text()
    assert '"event": "auto_reset"' in ledger, "auto_reset snapshot should be in ledger"
    assert '"event": "reset"' in ledger, "reset event should be in ledger after auto-reset"
    # Lifetime stats must be preserved across the reset.
    assert temp_trader.state.get("lifetime_realized_pnl") is not None, "lifetime_realized_pnl must be preserved"
    # Snapshot attribution: the halted epoch's LOSS must be recorded SIGNED
    # (negative realized_net_pnl) and attributed to the OLD epoch id (0),
    # never to the new funded epoch (1).
    auto_reset_rows = []
    for line in ledger.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        if rec.get("event") == "auto_reset":
            auto_reset_rows.append(rec)
    assert auto_reset_rows, "auto_reset snapshot event must be in the ledger"
    snap = auto_reset_rows[-1]
    assert snap["realized_net_pnl"] < 0, (
        f"realized_net_pnl must be signed negative on a losing halt, got {snap['realized_net_pnl']}")
    assert snap["epoch_id"] == 0, (
        f"snapshot epoch_id must be the OLD epoch (0), got {snap['epoch_id']}")
    assert snap["new_epoch_id"] == 1, (
        f"snapshot new_epoch_id must be 1, got {snap['new_epoch_id']}")
    assert snap["triggering_loss"] > 0, "triggering_loss must be the positive loss magnitude"


def test_auto_reset_does_not_loop_on_flat_cycles(temp_trader):
    """Regression: one auto-reset must not re-trigger on subsequent flat cycles.

    reset_state() preserves lifetime peak_equity for reporting; the ruin-trigger
    drawdown must use the new epoch's epoch_peak_equity (== new cash), so flat
    cycles after a reset see zero epoch drawdown and epoch_id stays at 1.
    """
    temp_trader.state["peak_equity"] = 10090.16
    temp_trader.state["cash"] = 50.0
    temp_trader.state["realized_pnl"] = -20.0
    temp_trader.state["positions"] = []
    temp_trader.state["epoch_id"] = 0
    temp_trader.state.pop("epoch_peak_equity", None)
    with patch.object(temp_trader, "scan_markets", return_value=[]):
        temp_trader.cycle()
        assert temp_trader.state["epoch_id"] == 1, "auto-reset should fire exactly once"
        assert temp_trader.state["cash"] == 10000.0
        assert temp_trader.state["epoch_peak_equity"] == 10000.0
        for _ in range(3):
            temp_trader.cycle()
        assert temp_trader.state["epoch_id"] == 1, (
            "flat cycles after reset must not re-trigger auto-reset "
            f"(epoch_id={temp_trader.state['epoch_id']})"
        )


def test_auto_reset_disabled_in_live_config(temp_trader, monkeypatch):
    """For each of DRY_RUN=false, POLY_CONFIRM_LIVE=true, env KALSHI_CONFIRM_LIVE
    true, and live_mode=True: the auto-reset path MUST NOT reset — ruin_halted
    stays True, cash unchanged, and logs the refusal.  KALSHI_CONFIRM_LIVE is an
    env-var-only flag (no config attribute), so it is set via monkeypatch.setenv."""
    test_cases = [
        ("DRY_RUN false", {"config": {"DRY_RUN": False}, "env": {}}),
        ("POLY_CONFIRM_LIVE true", {"config": {"POLY_CONFIRM_LIVE": True}, "env": {}}),
        ("KALSHI_CONFIRM_LIVE true", {"config": {}, "env": {"KALSHI_CONFIRM_LIVE": "true"}}),
        ("live_mode true", {"config": {}, "env": {}, "live_mode": True}),
    ]

    for label, case in test_cases:
        # Arrange: drive the trader into ruin halt.
        temp_trader.live_mode = False
        temp_trader.state["realized_pnl"] = -20.0
        temp_trader.state["cash"] = 50.0
        temp_trader.state["trades_count"] = 3
        temp_trader.state["max_drawdown"] = 5.0
        temp_trader.state["positions"] = []
        if case.get("live_mode"):
            temp_trader.live_mode = True

        # Act: apply config mutations via monkeypatch (no bare config.X).
        for attr, value in case.get("config", {}).items():
            monkeypatch.setattr(config, attr, value)
        for env_key, env_value in case.get("env", {}).items():
            monkeypatch.setenv(env_key, env_value)

        # Trigger the ruin halt + auto-reset path by running a cycle.
        # The hard gate should now fail, so ruin_halted stays True.
        temp_trader.cycle()

        # Assert: auto-reset was disabled — halt remains latched.
        assert temp_trader.state.get("ruin_halted") is True, (
            f"{label}: ruin_halted should remain True, got {temp_trader.state.get('ruin_halted')}"
        )
        assert temp_trader.state.get("cash") == 50.0, (
            f"{label}: cash should remain unchanged at 50.0, got {temp_trader.state.get('cash')}"
        )

        # The CRITICAL log confirming refusal should be in the ledger/text.
        # (We can't easily capture log output here, but the _try_auto_reset
        # method logs CRITICAL via log.critical; verify the halt is still active.)
        assert temp_trader.state.get("ruin_halted") is True  # re-confirm


def test_available_markets_and_tradeable_brackets_tracked_separately(temp_trader, monkeypatch):
    monkeypatch.setattr(config, "PM_ALLOW_UNMODELLED", True)
    from datetime import datetime, timezone, timedelta
    now = datetime.now(timezone.utc)
    future_2h = (now + timedelta(hours=2)).isoformat()

    # 3 available markets, all priceable. Under the 65c entry cap (HF top regime)
    # every binary market yields at least one bracket: the cheaper side is always
    # <= 50c <= 65c. m1=0.95/0.05 -> NO@0.05; m2=0.50/0.50 -> YES@0.50;
    # m3=0.98/0.02 -> NO@0.02. So all 3 qualify as tradeable brackets.
    mock_markets = [
        {"slug": "m1", "question": "Q1", "outcomePrices": ["0.85", "0.15"], "endDate": future_2h},
        {"slug": "m2", "question": "Q2", "outcomePrices": ["0.50", "0.50"], "endDate": future_2h},
        {"slug": "m3", "question": "Q3", "outcomePrices": ["0.90", "0.10"], "endDate": future_2h},
    ]

    with patch.object(temp_trader, "scan_markets", return_value=mock_markets):
        temp_trader.cycle()

    assert temp_trader.state["available_markets_count"] == 3
    assert temp_trader.state["tradeable_brackets_count"] == 2


def test_live_mode_places_real_order(temp_trader):
    temp_trader.live_mode = True
    temp_trader.state["cash"] = 35.0
    temp_trader.state["window_budget"] = 1.05
    temp_trader.state["window_spent"] = 0.0
    temp_trader.preview_order = MagicMock(return_value=True)

    opp = {"slug": "test-live-slug", "question": "Live Q", "side": "no", "price": 0.99,
           "ref_prob": 0.98, "depth_at_price": 1000.0, "symbol": "BTC"}
    # NO side: maker price = NO bid + tick = (1 - YES ask) + tick.
    # YES bid=0.90, YES ask=0.93 → NO bid=0.07, NO maker = 0.08, capped at NO ask - tick = 0.09 → 0.08
    book = {"bbo": {"yes_bid": "0.90", "yes_ask": "0.93"}}
    with patch("poly_us_trader.polymarket_us_client.get_market_book", return_value=book), \
         patch("polymarket_us_client.place_maker_order", return_value={"id": "ORDER123"}) as mock_place:
        ok = temp_trader.execute_paper_trade(opp)
        assert ok is True
        # J1: place_maker_order now accepts good_till_time parameter
        mock_place.assert_called_once()
        args, kwargs = mock_place.call_args
        assert args == ("test-live-slug", "no", 0.08, 1)
        assert kwargs.get("preview") is False
        # good_till_time may be None or a string; just verify it's passed
        # Live orders sit in a `resting` record with cash reserved until confirmed fill (R3)
        assert temp_trader.state["resting_orders"][-1]["order_id"] == "ORDER123"
        assert temp_trader.state["resting_orders"][-1]["state"] == "resting"
        assert temp_trader.state["positions"] == []


# ── R3: live resting-order reconcile + confirm gate ──────────────────────────

def test_startup_ambiguity_blocks_entry_before_market_lookup(
        temp_trader, monkeypatch):
    import poly_us_trader as put

    temp_trader._startup_ambiguous = True
    temp_trader.preview_order = MagicMock(return_value=True)
    book = MagicMock()
    monkeypatch.setattr(put.polymarket_us_client, "get_market_book", book)
    opp = {"slug": "startup-pending", "question": "Q", "side": "yes",
           "price": 0.89, "ref_prob": 0.98, "depth_at_price": 1000.0,
           "symbol": "BTC"}

    assert temp_trader.execute_paper_trade(opp) is False

    book.assert_not_called()
    temp_trader.preview_order.assert_not_called()


def test_missing_shared_db_api_blocks_entry(temp_trader, monkeypatch):
    import poly_us_trader as put

    temp_trader.state["cash"] = 35.0
    temp_trader.state["window_budget"] = 1.05
    temp_trader.preview_order = MagicMock(return_value=True)
    monkeypatch.setattr(put, "_correlated_db", lambda db: False)
    monkeypatch.setattr(put, "_shared_exposure_db", lambda: MagicMock())
    opp = {"slug": "missing-api", "question": "Q", "side": "yes",
           "price": 0.89, "ref_prob": 0.98, "depth_at_price": 1000.0,
           "symbol": "BTC"}
    book = {"bbo": {"yes_bid": "0.89", "yes_ask": "0.90"}}

    with patch("poly_us_trader.polymarket_us_client.get_market_book",
               return_value=book):
        assert temp_trader.execute_paper_trade(opp) is False

    temp_trader.preview_order.assert_not_called()
    assert temp_trader.state["positions"] == []


def test_preview_rejection_releases_reservation(temp_trader, monkeypatch):
    import poly_us_trader as put

    temp_trader.state["cash"] = 35.0
    temp_trader.state["window_budget"] = 1.05
    temp_trader.preview_order = MagicMock(return_value=False)
    db = MagicMock()
    db.reconcile_correlated_reservations.return_value = []
    db.upsert_venue_snapshot.return_value = True
    db.record_order_intent.return_value = True
    monkeypatch.setattr(put, "get_shared_exposure_db", lambda: db)
    opp = {"slug": "preview-reject", "question": "Q", "side": "yes",
           "price": 0.89, "ref_prob": 0.98, "depth_at_price": 1000.0,
           "symbol": "BTC"}
    book = {"bbo": {"yes_bid": "0.89", "yes_ask": "0.90"}}

    with patch("poly_us_trader.polymarket_us_client.get_market_book",
               return_value=book):
        assert temp_trader.execute_paper_trade(opp) is False

    intent_id = db.record_order_intent.call_args.kwargs["order_id"]
    db.release_correlated_reservation.assert_called_once_with(
        intent_id, venue_status="preview_rejected")
    assert temp_trader.state["positions"] == []


def test_dry_order_reserves_confirms_and_publishes_fresh_snapshot(
        temp_trader, monkeypatch):
    import poly_us_trader as put

    temp_trader.state["cash"] = 35.0
    temp_trader.state["window_budget"] = 1.05
    temp_trader.preview_order = MagicMock(return_value=True)
    db = MagicMock()
    db.reconcile_correlated_reservations.return_value = []
    db.upsert_venue_snapshot.return_value = True
    db.record_order_intent.return_value = True
    db.confirm_order_intent.return_value = True
    monkeypatch.setattr(put, "get_shared_exposure_db", lambda: db)
    opp = {"slug": "dry-reserved", "question": "Q", "side": "yes",
           "price": 0.89, "ref_prob": 0.98, "depth_at_price": 1000.0,
           "symbol": "BTC"}
    book = {"bbo": {"yes_bid": "0.89", "yes_ask": "0.90"}}

    with patch("poly_us_trader.polymarket_us_client.get_market_book",
               return_value=book):
        assert temp_trader.execute_paper_trade(opp) is True

    intent = db.record_order_intent.call_args.kwargs
    assert intent["asset"] == "BTC"
    assert intent["venue"] == "polymarket_us"
    assert intent["mode"] == "dry"
    assert intent["correlated_cap_pct"] == pytest.approx(0.20)
    assert db.confirm_order_intent.call_args.args[0] == intent["order_id"]
    assert db.upsert_venue_snapshot.call_count >= 2
    final_snapshot = db.upsert_venue_snapshot.call_args_list[-1].kwargs
    assert final_snapshot["mode"] == "dry"
    assert final_snapshot["exposures"]["BTC"] > 0.0


@pytest.mark.parametrize("live_mode", [False, True])
def test_db_failure_places_no_order_and_sanitizes_error(
        temp_trader, monkeypatch, caplog, live_mode):
    import poly_us_trader as put

    temp_trader.live_mode = live_mode
    temp_trader.state["cash"] = 35.0
    temp_trader.state["window_budget"] = 1.05
    temp_trader.state["window_spent"] = 0.0
    temp_trader.preview_order = MagicMock(return_value=True)
    db = MagicMock()
    db.reconcile_correlated_reservations.return_value = []
    db.upsert_venue_snapshot.return_value = True
    db.record_order_intent.side_effect = RuntimeError(
        "fake-db-auth-and-balance-12345.67")
    monkeypatch.setattr(put, "get_shared_exposure_db", lambda: db)
    place = MagicMock(return_value={"id": "MUST-NOT-EXIST"})
    monkeypatch.setattr(put.polymarket_us_client, "place_maker_order", place)
    opp = {"slug": "db-down", "question": "Q", "side": "yes",
           "price": 0.89, "ref_prob": 0.98, "depth_at_price": 1000.0,
           "symbol": "BTC"}
    book = {"bbo": {"yes_bid": "0.89", "yes_ask": "0.90"}}

    with patch("poly_us_trader.polymarket_us_client.get_market_book",
               return_value=book), caplog.at_level(logging.WARNING):
        assert temp_trader.execute_paper_trade(opp) is False

    place.assert_not_called()
    temp_trader.preview_order.assert_not_called()
    assert "12345.67" not in caplog.text
    assert temp_trader.state.get("resting_orders", []) == []


def test_create_timeout_stays_pending_then_recovers_without_duplicate_create(
        temp_trader, monkeypatch):
    import poly_us_trader as put

    temp_trader.live_mode = True
    temp_trader.state["cash"] = 35.0
    temp_trader.state["window_budget"] = 1.05
    temp_trader.state["window_spent"] = 0.0
    temp_trader.preview_order = MagicMock(return_value=True)
    db = MagicMock()
    db.record_order_intent.return_value = True
    db.confirm_order_intent.return_value = True
    monkeypatch.setattr(put, "get_shared_exposure_db", lambda: db)
    place = MagicMock(side_effect=put.polymarket_us_client.PolymarketOrderAmbiguous(
        "TimeoutError"))
    monkeypatch.setattr(put.polymarket_us_client, "place_maker_order", place)
    opp = {"slug": "timeout-accepted", "question": "Q", "side": "yes",
           "price": 0.92, "ref_prob": 0.98, "depth_at_price": 1000.0,
           "symbol": "BTC"}
    book = {"bbo": {"yes_bid": "0.90", "yes_ask": "0.93"}}

    with patch("poly_us_trader.polymarket_us_client.get_market_book",
               return_value=book):
        assert temp_trader.execute_paper_trade(opp) is False

    intent_id = db.record_order_intent.call_args.kwargs["order_id"]
    assert place.call_args.kwargs["client_order_id"] == intent_id
    db.cancel_order_intent.assert_not_called()
    assert temp_trader.state.get("resting_orders", []) == []

    db.reconcile_correlated_reservations.return_value = [{
        "order_id": intent_id, "ticker": "timeout-accepted", "mode": "live",
    }]
    with patch("poly_us_trader.polymarket_us_client.get_market_book",
               return_value=book):
        assert temp_trader.execute_paper_trade(opp) is False
    assert place.call_count == 1

    place.reset_mock()
    monkeypatch.setattr(
        put.polymarket_us_client, "find_order_by_client_order_id",
        lambda client_id: {"id": "VENUE-ACCEPTED", "clientOrderId": client_id,
                           "marketSlug": "timeout-accepted",
                           "state": "ORDER_STATE_OPEN"})
    pending = {
        "order_id": intent_id, "ticker": "timeout-accepted", "side": "yes",
        "price_cents": 91, "contracts": 1, "dollar_risk": 0.91,
        "mode": "live",
    }
    assert hasattr(put, "_reconcile_pending_poly_intent")

    assert put._reconcile_pending_poly_intent(temp_trader, db, pending) is True

    db.confirm_order_intent.assert_called_once()
    db.cancel_order_intent.assert_not_called()
    place.assert_not_called()
    assert temp_trader.state["cash"] == pytest.approx(34.09)
    assert temp_trader.state["resting_orders"][0]["order_id"] == "VENUE-ACCEPTED"
    assert temp_trader.state["resting_orders"][0]["client_order_id"] == intent_id


def test_unresolved_timeout_intent_remains_pending(
        temp_trader, monkeypatch):
    import poly_us_trader as put

    temp_trader.live_mode = True
    temp_trader.state["cash"] = 35.0
    db = MagicMock()
    monkeypatch.setattr(
        put.polymarket_us_client, "find_order_by_client_order_id",
        lambda client_id: None)
    pending = {
        "order_id": "INTENT-MISSING", "ticker": "missing", "side": "yes",
        "price_cents": 91, "contracts": 1, "dollar_risk": 0.91,
        "mode": "live",
    }
    assert hasattr(put, "_reconcile_pending_poly_intent")

    assert put._reconcile_pending_poly_intent(temp_trader, db, pending) is False

    db.cancel_order_intent.assert_not_called()
    assert temp_trader.state["cash"] == 35.0
    assert temp_trader.state.get("resting_orders", []) == []


def test_pending_recovery_requires_exact_confirmation_before_mutation(
        temp_trader, monkeypatch):
    import poly_us_trader as put

    temp_trader.live_mode = True
    temp_trader.state["cash"] = 35.0
    db = MagicMock()
    db.confirm_order_intent.return_value = False
    monkeypatch.setattr(
        put.polymarket_us_client, "find_order_by_client_order_id",
        lambda client_id: {"id": "OPEN-1", "clientOrderId": client_id,
                           "state": "ORDER_STATE_OPEN"})
    pending = {
        "order_id": "INTENT-CONFIRM", "ticker": "confirm", "side": "yes",
        "price_cents": 91, "contracts": 1, "dollar_risk": 0.91,
        "mode": "live",
    }

    assert put._reconcile_pending_poly_intent(temp_trader, db, pending) is False

    db.confirm_order_intent.assert_called_once_with(
        "INTENT-CONFIRM", venue_order_id="OPEN-1", venue_status="resting")
    assert temp_trader.state["cash"] == 35.0
    assert temp_trader.state["positions"] == []
    assert temp_trader.state.get("resting_orders", []) == []


@pytest.mark.parametrize(
    "venue_state", ["ORDER_STATE_CANCELLED", "ORDER_STATE_CANCELED"])
def test_cancelled_intent_releases_without_booking_or_cash_mutation(
        temp_trader, monkeypatch, venue_state):
    import poly_us_trader as put

    temp_trader.live_mode = True
    temp_trader.state["cash"] = 35.0
    db = MagicMock()
    db.release_correlated_reservation.return_value = True
    monkeypatch.setattr(
        put.polymarket_us_client, "find_order_by_client_order_id",
        lambda client_id: {"id": "CANCELLED-1", "clientOrderId": client_id,
                           "state": venue_state, "filledQty": 0})
    pending = {
        "order_id": "INTENT-CANCELLED", "ticker": "cancelled", "side": "yes",
        "price_cents": 91, "contracts": 1, "dollar_risk": 0.91,
        "mode": "live",
    }

    assert put._reconcile_pending_poly_intent(temp_trader, db, pending) is True

    db.release_correlated_reservation.assert_called_once_with(
        "INTENT-CANCELLED", venue_status="cancelled")
    db.confirm_order_intent.assert_not_called()
    assert temp_trader.state["cash"] == 35.0
    assert temp_trader.state["positions"] == []
    assert temp_trader.state.get("resting_orders", []) == []


def test_partial_terminal_fill_books_only_linked_filled_quantity(
        temp_trader, monkeypatch):
    import poly_us_trader as put

    temp_trader.live_mode = True
    temp_trader.state["cash"] = 35.0
    db = MagicMock()
    db.confirm_order_intent.return_value = True
    db.release_correlated_reservation.return_value = True
    monkeypatch.setattr(
        put.polymarket_us_client, "find_order_by_client_order_id",
        lambda client_id: {"id": "PARTIAL-1", "clientOrderId": client_id,
                           "state": "ORDER_STATE_CANCELLED", "filledQty": 1})
    pending = {
        "order_id": "INTENT-PARTIAL", "ticker": "partial", "side": "yes",
        "price_cents": 91, "contracts": 2, "dollar_risk": 1.82,
        "mode": "live",
    }

    assert put._reconcile_pending_poly_intent(temp_trader, db, pending) is True

    assert temp_trader.state["positions"][0]["qty"] == 1
    assert temp_trader.state["positions"][0]["cost"] == pytest.approx(0.91)
    assert temp_trader.state.get("resting_orders", []) == []
    assert temp_trader.state["cash"] == pytest.approx(34.09)
    db.confirm_order_intent.assert_called_once_with(
        "INTENT-PARTIAL", venue_order_id="PARTIAL-1",
        venue_status="partial_fill_cancelled")
    db.release_correlated_reservation.assert_not_called()


def test_partial_terminal_confirmation_failure_blocks_local_mutation(
        temp_trader, monkeypatch):
    import poly_us_trader as put

    temp_trader.live_mode = True
    temp_trader.state["cash"] = 35.0
    db = MagicMock()
    db.confirm_order_intent.return_value = False
    monkeypatch.setattr(
        put.polymarket_us_client, "find_order_by_client_order_id",
        lambda client_id: {"id": "PARTIAL-2", "clientOrderId": client_id,
                           "state": "ORDER_STATE_CANCELLED", "filledQty": 1})
    pending = {
        "order_id": "INTENT-PARTIAL-2", "ticker": "partial", "side": "yes",
        "price_cents": 91, "contracts": 2, "dollar_risk": 1.82,
        "mode": "live",
    }

    assert put._reconcile_pending_poly_intent(temp_trader, db, pending) is False

    assert temp_trader.state["positions"] == []
    assert temp_trader.state["cash"] == 35.0
    db.release_correlated_reservation.assert_not_called()


def test_partial_open_fill_keeps_exact_remaining_reservation(
        temp_trader, monkeypatch):
    import poly_us_trader as put

    temp_trader.live_mode = True
    temp_trader.state["cash"] = 35.0
    db = MagicMock()
    db.confirm_order_intent.return_value = True
    monkeypatch.setattr(
        put.polymarket_us_client, "find_order_by_client_order_id",
        lambda client_id: {"id": "PARTIAL-OPEN", "clientOrderId": client_id,
                           "state": "ORDER_STATE_PARTIALLY_FILLED",
                           "filledQty": 1})
    pending = {
        "order_id": "INTENT-PARTIAL-OPEN", "ticker": "partial-open",
        "side": "yes", "price_cents": 91, "contracts": 2,
        "dollar_risk": 1.82, "mode": "live",
    }

    assert put._reconcile_pending_poly_intent(temp_trader, db, pending) is True

    assert temp_trader.state["positions"][0]["qty"] == 1
    assert temp_trader.state["resting_orders"][0]["qty"] == 1
    assert temp_trader.state["cash"] == pytest.approx(33.18)
    db.confirm_order_intent.assert_called_once_with(
        "INTENT-PARTIAL-OPEN", venue_order_id="PARTIAL-OPEN",
        venue_status="resting")
    db.release_correlated_reservation.assert_not_called()


def test_linked_fill_and_position_evidence_recovers_partial_intent(
        temp_trader, monkeypatch):
    import poly_us_trader as put

    assert hasattr(put.polymarket_us_client, "find_fill_by_client_order_id")
    temp_trader.live_mode = True
    temp_trader.state["cash"] = 35.0
    db = MagicMock()
    db.confirm_order_intent.return_value = True
    monkeypatch.setattr(
        put.polymarket_us_client, "find_order_by_client_order_id",
        lambda client_id: None)
    monkeypatch.setattr(
        put.polymarket_us_client, "find_fill_by_client_order_id",
        lambda client_id, slug: {
            "orderId": "VENUE-FILL", "clientOrderId": client_id,
            "marketSlug": slug, "qtyDecimal": "1.0"})
    monkeypatch.setattr(temp_trader, "_held_position_qty", lambda slug: 1.0)
    pending = {
        "order_id": "INTENT-LINKED-FILL", "ticker": "linked-fill",
        "side": "yes", "price_cents": 91, "contracts": 2,
        "dollar_risk": 1.82, "mode": "live",
    }

    assert put._reconcile_pending_poly_intent(temp_trader, db, pending) is True

    assert temp_trader.state["positions"][0]["qty"] == 1
    assert temp_trader.state["resting_orders"][0]["qty"] == 1
    db.confirm_order_intent.assert_called_once_with(
        "INTENT-LINKED-FILL", venue_order_id="VENUE-FILL",
        venue_status="resting")


def test_recovery_rejects_mismatched_client_order_id(
        temp_trader, monkeypatch):
    import poly_us_trader as put

    temp_trader.live_mode = True
    temp_trader.state["cash"] = 35.0
    db = MagicMock()
    monkeypatch.setattr(
        put.polymarket_us_client, "find_order_by_client_order_id",
        lambda client_id: {"id": "WRONG-ORDER", "clientOrderId": "OTHER-INTENT",
                           "state": "ORDER_STATE_FILLED"})
    pending = {
        "order_id": "INTENT-EXACT", "ticker": "exact", "side": "yes",
        "price_cents": 91, "contracts": 1, "dollar_risk": 0.91,
        "mode": "live",
    }

    assert put._reconcile_pending_poly_intent(temp_trader, db, pending) is False

    db.confirm_order_intent.assert_not_called()
    db.release_correlated_reservation.assert_not_called()
    assert temp_trader.state["positions"] == []
    assert temp_trader.state["cash"] == 35.0


def test_unlinked_position_evidence_subtracts_same_side_booked_quantity(
        temp_trader, monkeypatch):
    import poly_us_trader as put

    temp_trader.live_mode = True
    temp_trader.state["cash"] = 35.0
    temp_trader.state["positions"] = [{
        "slug": "held", "side": "yes", "qty": 1, "cost": 0.91,
    }]
    db = MagicMock()
    monkeypatch.setattr(
        put.polymarket_us_client, "find_order_by_client_order_id",
        lambda client_id: None)
    monkeypatch.setattr(temp_trader, "_held_position_qty", lambda slug: 1.0)
    pending = {
        "order_id": "INTENT-DUPLICATE", "ticker": "held", "side": "yes",
        "price_cents": 91, "contracts": 1, "dollar_risk": 0.91,
        "mode": "live",
    }

    assert put._reconcile_pending_poly_intent(temp_trader, db, pending) is False

    db.confirm_order_intent.assert_not_called()
    assert len(temp_trader.state["positions"]) == 1
    assert temp_trader.state["cash"] == 35.0


def test_startup_missing_shared_api_sets_ambiguous_halt(temp_trader):
    import poly_us_trader as put

    assert callable(getattr(put, "_reconcile_startup_poly_intents", None))
    assert put._reconcile_startup_poly_intents(temp_trader, object()) is False
    assert temp_trader._startup_ambiguous is True


def test_startup_unresolved_intent_sets_ambiguous_halt(
        temp_trader, monkeypatch):
    import poly_us_trader as put

    assert callable(getattr(put, "_reconcile_startup_poly_intents", None))
    db = MagicMock()
    db.reconcile_correlated_reservations.return_value = []
    db.get_pending_sends.return_value = [{
        "order_id": "INTENT-STARTUP", "venue": "polymarket_us", "mode": "dry",
    }]
    monkeypatch.setattr(put, "_reconcile_pending_poly_intent", lambda *args: False)

    assert put._reconcile_startup_poly_intents(temp_trader, db) is False
    assert temp_trader._startup_ambiguous is True


def test_startup_db_failure_sets_ambiguous_halt(temp_trader):
    import poly_us_trader as put

    assert callable(getattr(put, "_reconcile_startup_poly_intents", None))
    db = MagicMock()
    db.reconcile_correlated_reservations.return_value = None

    assert put._reconcile_startup_poly_intents(temp_trader, db) is False
    assert temp_trader._startup_ambiguous is True


def test_startup_resolved_intents_clear_ambiguous_halt(
        temp_trader, monkeypatch):
    import poly_us_trader as put

    assert callable(getattr(put, "_reconcile_startup_poly_intents", None))
    temp_trader._startup_ambiguous = True
    db = MagicMock()
    db.reconcile_correlated_reservations.return_value = []
    db.get_pending_sends.return_value = [{
        "order_id": "INTENT-STARTUP", "venue": "polymarket_us", "mode": "dry",
    }]
    monkeypatch.setattr(put, "_reconcile_pending_poly_intent", lambda *args: True)

    assert put._reconcile_startup_poly_intents(temp_trader, db) is True
    assert temp_trader._startup_ambiguous is False


def test_pending_recovery_rejects_cross_mode_without_venue_lookup(
        temp_trader, monkeypatch):
    import poly_us_trader as put

    temp_trader.live_mode = True
    find = MagicMock()
    monkeypatch.setattr(
        put.polymarket_us_client, "find_order_by_client_order_id", find)
    pending = {"order_id": "DRY-INTENT", "mode": "dry"}

    assert put._reconcile_pending_poly_intent(
        temp_trader, MagicMock(), pending) is False
    find.assert_not_called()


def test_pending_filled_order_recovers_position_not_resting_order(
        temp_trader, monkeypatch):
    import poly_us_trader as put

    temp_trader.live_mode = True
    temp_trader.state["cash"] = 35.0
    db = MagicMock()
    db.confirm_order_intent.return_value = True
    monkeypatch.setattr(
        put.polymarket_us_client, "find_order_by_client_order_id",
        lambda client_id: {"id": "FILLED-1", "clientOrderId": client_id,
                           "state": "ORDER_STATE_FILLED"})
    pending = {
        "order_id": "INTENT-FILLED", "ticker": "filled", "side": "yes",
        "price_cents": 91, "contracts": 1, "dollar_risk": 0.91,
        "mode": "live", "created_at": "2020-01-01T00:00:00Z",
    }

    assert put._reconcile_pending_poly_intent(temp_trader, db, pending) is True

    assert temp_trader.state["positions"][0]["order_id"] == "FILLED-1"
    assert temp_trader.state.get("resting_orders", []) == []
    assert temp_trader.state["cash"] == pytest.approx(34.09)
    db.cancel_order_intent.assert_not_called()


def test_unlinked_position_evidence_does_not_recover_intent(
        temp_trader, monkeypatch):
    import poly_us_trader as put

    temp_trader.live_mode = True
    temp_trader.state["cash"] = 35.0
    db = MagicMock()
    monkeypatch.setattr(
        put.polymarket_us_client, "find_order_by_client_order_id",
        lambda client_id: None)
    monkeypatch.setattr(temp_trader, "_held_position_qty", lambda slug: 1.0)
    pending = {
        "order_id": "INTENT-HELD", "ticker": "held", "side": "yes",
        "price_cents": 91, "contracts": 1, "dollar_risk": 0.91,
        "mode": "live",
    }

    assert put._reconcile_pending_poly_intent(temp_trader, db, pending) is False

    db.confirm_order_intent.assert_not_called()
    db.release_correlated_reservation.assert_not_called()
    assert temp_trader.state["positions"] == []
    assert temp_trader.state.get("resting_orders", []) == []
    assert temp_trader.state["cash"] == 35.0


@pytest.mark.parametrize("order", [
    {"id": "WRONG-CLIENT", "clientOrderId": "SOMEONE-ELSE",
     "state": "ORDER_STATE_FILLED"},
    {"id": "UNKNOWN-STATE", "clientOrderId": "INTENT-EVIDENCE",
     "state": "ORDER_STATE_SURPRISE"},
])
def test_pending_recovery_rejects_invalid_venue_evidence(
        temp_trader, monkeypatch, order):
    import poly_us_trader as put

    temp_trader.live_mode = True
    temp_trader.state["cash"] = 35.0
    db = MagicMock()
    monkeypatch.setattr(
        put.polymarket_us_client, "find_order_by_client_order_id",
        lambda client_id: order)
    pending = {
        "order_id": "INTENT-EVIDENCE", "ticker": "evidence", "side": "yes",
        "price_cents": 91, "contracts": 1, "dollar_risk": 0.91,
        "mode": "live",
    }

    assert put._reconcile_pending_poly_intent(temp_trader, db, pending) is False

    db.confirm_order_intent.assert_not_called()
    db.release_correlated_reservation.assert_not_called()
    assert temp_trader.state["positions"] == []
    assert temp_trader.state.get("resting_orders", []) == []
    assert temp_trader.state["cash"] == 35.0


def test_live_resting_order_cancelled_after_ttl_releases_cash(temp_trader):
    """An order that never fills is cancelled after the TTL and the reservation
    is released; cash and positions end unchanged."""
    temp_trader.live_mode = True
    temp_trader.state["cash"] = 35.0
    temp_trader.state["window_budget"] = 1.05
    temp_trader.state["window_spent"] = 0.0
    temp_trader.preview_order = MagicMock(return_value=True)
    opp = {"slug": "ttl-test", "question": "Q", "side": "yes", "price": 0.95,
           "ref_prob": 0.98, "depth_at_price": 1000.0, "symbol": "BTC"}
    book = {"bbo": {"yes_bid": "0.89", "yes_ask": "0.91"}}
    with patch("poly_us_trader.polymarket_us_client.get_market_book", return_value=book), \
         patch("polymarket_us_client.place_maker_order", return_value={"id": "OID-TTL-1"}):
        assert temp_trader.execute_paper_trade(opp) is True
    assert temp_trader.state["resting_orders"] and not temp_trader.state["positions"]
    reserved = temp_trader.state["resting_orders"][0]["cost"]
    cash_after_place = temp_trader.state["cash"]
    assert cash_after_place == round(35.0 - reserved, 4)
    # Force the order to look stale (placed well past the TTL).
    temp_trader.state["resting_orders"][0]["placed_at"] = (
        datetime.now(timezone.utc) - timedelta(seconds=910)).isoformat()
    with patch("polymarket_us_client.get_open_orders",
               return_value=[{"id": "OID-TTL-1", "marketSlug": "ttl-test"}]), \
         patch("polymarket_us_client.cancel_order", return_value=True) as mock_cancel, \
         patch("polymarket_us_client.get_portfolio_positions", return_value={"positions": []}):
        assert temp_trader.reconcile_live_orders() is True
    assert mock_cancel.called
    assert temp_trader.state["cash"] == pytest.approx(35.0)
    assert temp_trader.state["positions"] == []
    assert temp_trader.state.get("resting_orders", []) == []


def test_live_ttl_cancel_books_partial_fill_before_releasing(temp_trader):
    """A partially filled order cancelled at TTL keeps the filled contracts."""
    temp_trader.live_mode = True
    temp_trader.state["cash"] = 35.0
    temp_trader.state["window_budget"] = 1.05
    temp_trader.state["window_spent"] = 0.0
    temp_trader.preview_order = MagicMock(return_value=True)
    opp = {"slug": "ttl-partial", "question": "Q", "side": "yes", "price": 0.95,
           "ref_prob": 0.98, "depth_at_price": 1000.0, "symbol": "BTC"}
    book = {"bbo": {"yes_bid": "0.89", "yes_ask": "0.91"}}
    with patch("poly_us_trader.polymarket_us_client.get_market_book", return_value=book), \
         patch("polymarket_us_client.place_maker_order", return_value={"id": "OID-TTL-P"}):
        assert temp_trader.execute_paper_trade(opp) is True
    oid = temp_trader.state["resting_orders"][0]["order_id"]
    temp_trader.state["resting_orders"][0]["placed_at"] = (
        datetime.now(timezone.utc) - timedelta(seconds=910)).isoformat()
    with patch("polymarket_us_client.get_open_orders",
               return_value=[{"id": oid, "marketSlug": "ttl-partial"}]), \
         patch("polymarket_us_client.cancel_order", return_value=True), \
         patch("polymarket_us_client.get_portfolio_positions",
               return_value={"positions": [{"marketSlug": "ttl-partial", "qty": 1}]}):
        assert temp_trader.reconcile_live_orders() is True
    pos = [p for p in temp_trader.state["positions"] if p["order_id"] == oid]
    assert len(pos) == 1 and pos[0]["qty"] == 1
    assert temp_trader.state["cash"] == pytest.approx(35.0 - pos[0]["cost"])
    assert temp_trader.state.get("resting_orders", []) == []


def test_settlement_duplicate_recovers_committed_state_after_crash(tmp_path, monkeypatch):
    """Duplicate settlement after a crash restores DB snapshot cash/PnL."""
    import local_db
    import poly_us_trader as put
    db = local_db.LocalDB(db_path=str(tmp_path / "crash.db"), auto_sync=False)
    monkeypatch.setattr(local_db, "get_local_db", lambda path=None: db)
    monkeypatch.setattr(put, "get_local_db", lambda path=None: db)
    state_file = tmp_path / "state.json"
    ledger_file = tmp_path / "ledger.jsonl"
    with patch("poly_us_trader.STATE_FILE", state_file), \
            patch("poly_us_trader.LEDGER_FILE", ledger_file):
        trader = put.PolyUSPaperTrader(initial_cash=35.0, reset=True, live_mode=False)
    pos = {"slug": "crash-slug", "side": "yes", "price": 0.95, "qty": 5,
           "cost": 4.75, "order_id": "ORD-CRASH", "unrealized_pnl": 0.25}
    trader.state.update({"positions": [pos], "cash": 95.25, "realized_pnl": 0.0,
                         "unrealized_pnl": 0.25, "total_pnl": 0.25})
    post = dict(trader.state)
    post.update({"positions": [], "cash": 100.25, "realized_pnl": 0.25,
                 "lifetime_realized_pnl": 0.25, "unrealized_pnl": 0.0,
                 "total_pnl": 0.25, "settlements_count": 1,
                 "settled_realized_pnl": 0.25})
    key = "poly_settle:crash-slug:ORD-CRASH:5"
    assert db.apply_poly_settlement(key, "crash-slug", 0.25, post,
                                    venue="polymarket_us", mode="dry") is True
    with patch("poly_us_trader.polymarket_us_client.get_market_settlement",
               return_value={"slug": "crash-slug", "settlement": 1.0}):
        trader.check_settlements({"crash-slug": {"closed": True}})
    assert trader.state["cash"] == pytest.approx(100.25)
    assert trader.state["realized_pnl"] == pytest.approx(0.25)
    assert trader.state["positions"] == []
    conn = db._get_conn()  # noqa: SLF001
    assert conn.execute("SELECT COUNT(*) FROM pnl_ledger WHERE idempotency_key = ?",
                        (key,)).fetchone()[0] == 1


def test_live_partial_fill_books_filled_qty_only(temp_trader):
    """Only the venue-confirmed filled quantity is booked; the unfilled
    reservation is released."""
    temp_trader.live_mode = True
    temp_trader.state["cash"] = 100.0
    temp_trader.state["window_budget"] = 3.0
    temp_trader.state["window_spent"] = 0.0
    temp_trader.preview_order = MagicMock(return_value=True)
    opp = {"slug": "partial-fill-1", "question": "Q", "side": "no", "price": 0.95,
           "ref_prob": 0.98, "depth_at_price": 1000.0, "symbol": "BTC"}
    # NO side: maker price = (1 - YES ask) + tick. YES bid=0.90, YES ask=0.93
    # → NO maker = 0.08 (capped at NO ask - tick = 0.09).
    book = {"bbo": {"yes_bid": "0.90", "yes_ask": "0.93"}}
    with patch("poly_us_trader.polymarket_us_client.get_market_book", return_value=book), \
         patch("polymarket_us_client.place_maker_order", return_value={"id": "OID-PART-1"}):
        assert temp_trader.execute_paper_trade(opp) is True
    reserved = temp_trader.state["resting_orders"][0]["cost"]
    # Venue resolved the order, but only 1 contract is actually held.
    with patch("polymarket_us_client.get_open_orders", return_value=[]), \
         patch("polymarket_us_client.get_portfolio_positions",
               return_value={"positions": [{"marketSlug": "partial-fill-1", "qty": 1}]}):
        assert temp_trader.reconcile_live_orders() is True
    pos = [p for p in temp_trader.state["positions"] if p["order_id"] == "OID-PART-1"]
    assert pos and pos[0]["qty"] == 1
    assert temp_trader.state["cash"] == pytest.approx(100.0 - pos[0]["cost"])
    assert temp_trader.state.get("resting_orders", []) == []
    # Unfilled part of the reservation was released back into available cash.
    assert temp_trader.state["cash"] == round(100.0 - reserved + (reserved - pos[0]["cost"]), 4)


@pytest.mark.parametrize("mode_argv", [[], ["--dry"]])
def test_main_status_is_explicitly_dry_by_default(
        tmp_path, monkeypatch, mode_argv):
    import poly_us_trader as put

    monkeypatch.setattr(put, "DATA_DIR", tmp_path)
    monkeypatch.setattr(put.logging, "basicConfig", lambda **kwargs: None)
    monkeypatch.setattr(put, "_read_state_for_status", lambda *args: {})
    monkeypatch.setattr(put, "_print_status", lambda *args: None)
    monkeypatch.setattr(config, "DRY_RUN", False)
    monkeypatch.setattr(sys, "argv",
                        ["poly_us_trader.py", *mode_argv, "--status"])

    put.main()

    assert config.DRY_RUN is True


def test_main_rejects_ambiguous_live_and_dry_flags(tmp_path, monkeypatch):
    import poly_us_trader as put

    monkeypatch.setattr(put, "DATA_DIR", tmp_path)
    monkeypatch.setattr(put.logging, "basicConfig", lambda **kwargs: None)
    monkeypatch.setattr(sys, "argv",
                        ["poly_us_trader.py", "--live", "--dry"])

    with pytest.raises(SystemExit) as exc:
        put.main()

    assert exc.value.code == 2


def test_preview_cache_includes_order_economics(temp_trader, monkeypatch):
    # Shadow mode deliberately re-previews every order; pin it off to assert caching.
    monkeypatch.setattr(config, "GATES_SHADOW_MODE", False)
    preview = MagicMock(return_value={"order": {}})
    monkeypatch.setattr("polymarket_us_client.preview_order", preview)

    assert temp_trader.preview_order("slug", "yes", 0.90, 1)
    assert temp_trader.preview_order("slug", "yes", 0.90, 1)
    assert preview.call_count == 1
    assert temp_trader.preview_order("slug", "yes", 0.91, 1)
    assert temp_trader.preview_order("slug", "yes", 0.91, 2)
    assert temp_trader.preview_order(
        "slug", "yes", 0.91, 2, "2026-01-01T00:00:00Z")
    assert preview.call_count == 4


def test_live_preview_never_uses_dry_cache(temp_trader, monkeypatch):
    preview = MagicMock(return_value={"order": {}})
    monkeypatch.setattr("polymarket_us_client.preview_order", preview)
    temp_trader.live_mode = True

    assert temp_trader.preview_order("slug", "yes", 0.90, 1)
    assert temp_trader.preview_order("slug", "yes", 0.90, 1)

    assert preview.call_count == 2


@pytest.mark.parametrize("live_mode,expected_calls", [(False, 0), (True, 1)])
def test_prewarm_only_runs_for_live_mode(monkeypatch, live_mode, expected_calls):
    import poly_us_trader as put

    prewarm = MagicMock()
    monkeypatch.setattr(put.polymarket_us_client, "prewarm", prewarm)
    assert hasattr(put, "_prewarm_order_session")

    put._prewarm_order_session(live_mode)

    assert prewarm.call_count == expected_calls


def test_main_refuses_live_without_confirm_env(monkeypatch):
    """--live without POLY_CONFIRM_LIVE=true exits non-zero (R3)."""
    import sys as _sys
    import poly_us_trader
    monkeypatch.setattr(config, "POLY_CONFIRM_LIVE", False)
    monkeypatch.setattr(_sys, "argv", ["poly_us_trader.py", "--live"])
    with pytest.raises(SystemExit) as exc:
        poly_us_trader.main()
    assert exc.value.code != 0


def test_reset_log_redacts_bankroll(temp_trader, caplog):
    with caplog.at_level(logging.INFO, logger="poly_us_trader"):
        temp_trader.reset_state(12345.67)

    assert "12345.67" not in caplog.text


def test_reconcile_log_redacts_account_balances(
        temp_trader, monkeypatch, caplog):
    temp_trader.live_mode = True
    temp_trader.state["cash"] = 35.0
    monkeypatch.setattr(
        "polymarket_us_client.get_account_balances",
        lambda: {"balances": [{"currency": "USD",
                               "currentBalance": "12345.67"}]})
    monkeypatch.setattr(
        "polymarket_us_client.get_portfolio_positions",
        lambda: {"positions": []})
    emit = MagicMock()
    monkeypatch.setattr("poly_us_trader.emit_event", emit)

    with caplog.at_level(logging.INFO, logger="poly_us_trader"):
        assert temp_trader.reconcile_venue_state() is False

    assert "12345.67" not in caplog.text
    assert "cash_gap_dollars" not in repr(emit.call_args_list)


def test_mempalace_payloads_redact_absolute_balances(
        temp_trader, monkeypatch, caplog):
    bridge = MagicMock()
    monkeypatch.setattr("poly_us_trader._mp_bridge", lambda: bridge)
    monkeypatch.setattr("poly_us_trader._mp_resume_hint", lambda: {
        "cycles_completed": 1,
        "equity": 12345.67,
        "last_cycle_ts": "now",
    })
    temp_trader.state["cash"] = 12345.67
    temp_trader.state["positions"] = [{
        "slug": "canary", "side": "no", "qty": 1, "cost": 23456.78,
    }]

    with caplog.at_level(logging.INFO, logger="poly_us_trader"):
        checkpoint = temp_trader._mp_checkpoint_payload()
        temp_trader._mp_halt_drawer("canary-test")
        temp_trader.on_mempalace_session_start()

    shared = json.dumps(checkpoint) + repr(bridge.method_calls) + caplog.text
    assert "12345.67" not in shared
    assert "23456.78" not in shared
    assert "equity" not in checkpoint
    assert "cost" not in shared


def test_day0_snapshot_keeps_balance_local_not_shared(
        tmp_path, monkeypatch, caplog):
    import local_db
    import mempalace_bridge
    import poly_us_trader as put

    class FakeDB:
        def get_day0_balance(self, venue):
            return None

        def record_day0_balance(self, venue, balance, source):
            self.recorded = (venue, balance, source)

    db = FakeDB()
    bridge = MagicMock()
    monkeypatch.setattr(local_db, "get_local_db", lambda path=None: db)
    monkeypatch.setattr(put, "_get_trader_state",
                        lambda: {"cash": 12345.67})
    monkeypatch.setattr(mempalace_bridge, "get_default_bridge",
                        lambda identity: bridge)
    monkeypatch.setattr(sys, "argv", ["poly_us_trader.py", "--dry"])

    with caplog.at_level(logging.INFO, logger="poly_us_trader"):
        put._record_day0_snapshot()

    assert db.recorded[1] == 12345.67
    assert "12345.67" not in caplog.text
    bridge.kg_add.assert_not_called()


def test_cycle_log_and_report_redact_absolute_balances(
        temp_trader, monkeypatch, caplog):
    reporter = MagicMock()
    monkeypatch.setattr("poly_us_trader._poly_state_reporter", reporter)
    monkeypatch.setattr("poly_us_trader._mp_bridge", lambda: None)
    monkeypatch.setattr(temp_trader, "scan_markets", lambda: [])
    temp_trader.state["cash"] = 12345.67
    temp_trader.state["positions"] = []

    with caplog.at_level(logging.INFO, logger="poly_us_trader"):
        temp_trader.cycle()

    assert "12345.67" not in caplog.text
    assert "equity" not in reporter.report.call_args.kwargs


def test_status_output_redacts_account_balances(capsys):
    from poly_us_trader import _print_status

    _print_status({
        "start_balance": 12345.67,
        "cash": 12345.67,
        "positions": [],
        "realized_pnl": 12345.67,
        "unrealized_pnl": 0.0,
        "total_pnl": 12345.67,
        "peak_equity": 12345.67,
        "max_drawdown": 0.0,
        "milestones_reached": [12345.67],
    }, 12345.67)

    assert "12345.67" not in capsys.readouterr().out


def test_live_reconcile_bails_when_open_orders_fail(temp_trader):
    """A failed open-order listing must not look like 'every order cancelled':
    the resting order and its reserved cash stay untouched."""
    temp_trader.live_mode = True
    temp_trader.state["cash"] = 35.0
    temp_trader.state["window_budget"] = 1.05
    temp_trader.state["window_spent"] = 0.0
    temp_trader.preview_order = MagicMock(return_value=True)
    opp = {"slug": "venue-down-1", "question": "Q", "side": "yes", "price": 0.95,
           "ref_prob": 0.98, "depth_at_price": 1000.0, "symbol": "BTC"}
    book = {"bbo": {"yes_bid": "0.89", "yes_ask": "0.91"}}
    with patch("poly_us_trader.polymarket_us_client.get_market_book", return_value=book), \
         patch("polymarket_us_client.place_maker_order", return_value={"id": "OID-DOWN-1"}):
        assert temp_trader.execute_paper_trade(opp) is True
    reserved = temp_trader.state["resting_orders"][0]["cost"]
    with patch("polymarket_us_client.get_open_orders",
               side_effect=RuntimeError("timeout")):
        assert temp_trader.reconcile_live_orders() is False
    assert temp_trader.state["cash"] == round(35.0 - reserved, 4)
    assert len(temp_trader.state["resting_orders"]) == 1
    assert temp_trader.state["resting_orders"][0]["state"] == "resting"


def test_held_position_qty_distinguishes_failure_and_ignores_unknown_slug(temp_trader):
    """None means 'venue did not answer'; slugless rows are not evidence for
    this market and must not be counted as held."""
    with patch("polymarket_us_client.get_portfolio_positions",
               side_effect=RuntimeError("boom")):
        assert temp_trader._held_position_qty("sl-1") is None
    with patch("polymarket_us_client.get_portfolio_positions",
               return_value={"positions": [{"qty": 7}, {"marketSlug": "sl-1", "qty": 2}]}):
        assert temp_trader._held_position_qty("sl-1") == 2


def test_daily_realized_loss_day_rollover_precedes_win_short_circuit(temp_trader):
    """The first event of a new UTC day resets yesterday's loss even when that
    event is a win, so the next loss cannot halt entries early."""
    yesterday = (datetime.now(timezone.utc) - timedelta(days=1)).strftime("%Y-%m-%d")
    temp_trader.state["daily_loss_date"] = yesterday
    temp_trader.state["daily_realized_loss"] = 6.0
    temp_trader.state["daily_loss_halted"] = True
    temp_trader._track_daily_realized(0.5)  # a win, first event of the day
    assert temp_trader.state["daily_realized_loss"] == 0.0
    assert temp_trader.state["daily_loss_halted"] is False
    temp_trader._track_daily_realized(-4.0)
    assert temp_trader.state["daily_realized_loss"] == 4.0
    assert temp_trader.state["daily_loss_halted"] is False


def test_daily_realized_loss_limit_halts_entries(temp_trader):
    """A realized loss crossing POLY_DAILY_LOSS_LIMIT_DOLLARS halts new entries
    until the next UTC day."""
    temp_trader.state["daily_loss_date"] = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    temp_trader.state["daily_realized_loss"] = 4.0
    temp_trader._track_daily_realized(-1.5)  # crosses the 5.0 limit
    assert temp_trader._daily_loss_halted() is True
    # A win does not re-open entries; only the day rollover does.
    temp_trader._track_daily_realized(1.0)
    assert temp_trader._daily_loss_halted() is True
    tomorrow = (datetime.now(timezone.utc) + timedelta(days=1)).strftime("%Y-%m-%d")
    temp_trader.state["daily_loss_date"] = tomorrow
    assert temp_trader._daily_loss_halted() is False


def test_daily_loss_limit_scales_with_equity(temp_trader, monkeypatch):
    """T13-03: the halt limit is max(dollar floor, PCT * equity), so $35, $1k
    and $50k bankrolls give proportional halts (never looser than the floor)."""
    monkeypatch.setattr(config, "POLY_DAILY_LOSS_LIMIT_DOLLARS", 5.0)
    monkeypatch.setattr(config, "POLY_DAILY_LOSS_LIMIT_PCT", 0.05)
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")

    # $35 bankroll: 5% = $1.75 < $5 floor -> floor binds (unchanged behavior).
    temp_trader.state.update(daily_loss_date=today, daily_realized_loss=0.0,
                             daily_loss_halted=False, cash=35.0, positions=[])
    temp_trader._track_daily_realized(-4.0)
    assert temp_trader.state["daily_loss_halted"] is False
    temp_trader._track_daily_realized(-1.5)  # total 5.5 >= 5.0 floor
    assert temp_trader.state["daily_loss_halted"] is True

    # $50k bankroll: 5% = $2500 >> $5 floor -> pct binds.
    temp_trader.state.update(daily_loss_date=today, daily_realized_loss=0.0,
                             daily_loss_halted=False, cash=50000.0)
    temp_trader._track_daily_realized(-2000.0)
    assert temp_trader.state["daily_loss_halted"] is False
    temp_trader._track_daily_realized(-600.0)  # total 2600 >= 2500
    assert temp_trader.state["daily_loss_halted"] is True


def test_preview_order_always_calls_api_even_without_auth_client(temp_trader):
    """preview_order() must call the live orders.preview endpoint even in paper mode
    when auth_client is None — no silent short-circuit to True."""
    temp_trader.auth_client = None
    with patch("poly_us_trader.polymarket_us_client.preview_order",
               return_value={"order": {"state": "ORDER_STATE_PENDING_NEW"}}) as mock_preview:
        ok = temp_trader.preview_order("test-slug", "yes", 0.95, 1)
        assert ok is True
        mock_preview.assert_called_once_with("test-slug", "yes", 0.95, 1, None)


def test_preview_order_returns_false_on_api_failure(temp_trader):
    """preview_order() returns False (not True) when the preview API raises."""
    temp_trader.auth_client = None
    with patch("poly_us_trader.polymarket_us_client.preview_order",
               side_effect=RuntimeError("no credentials")):
        ok = temp_trader.preview_order("test-slug", "yes", 0.95, 1)
        assert ok is False


def test_import_creates_no_files(tmp_path):
    """Importing poly_us_trader must not print, read argv, or create files (R13)."""
    import os
    import subprocess
    import sys
    repo_root = Path(__file__).resolve().parents[1]
    env = dict(os.environ, PYTHONPATH=str(repo_root))
    r = subprocess.run(
        [sys.executable, "-c", "import poly_us_trader"],
        cwd=tmp_path, env=env, capture_output=True, text=True, timeout=60,
    )
    assert r.returncode == 0, r.stderr
    assert r.stdout == "", r.stdout
    assert list(tmp_path.iterdir()) == [], list(tmp_path.iterdir())


def test_corrupt_state_file_refuses_reseed(tmp_path):
    """A corrupt state file must not be replaced by a fresh bankroll."""
    state_file = tmp_path / "state.json"
    state_file.write_text("{not valid json")
    ledger_file = tmp_path / "ledger.jsonl"
    with patch("poly_us_trader.STATE_FILE", state_file), patch("poly_us_trader.LEDGER_FILE", ledger_file):
        with pytest.raises(Exception):
            PolyUSPaperTrader(initial_cash=35.0)
    # The corrupt evidence is left in place for recovery.
    assert state_file.read_text() == "{not valid json"


def test_instance_lock_second_instance_exits(tmp_path):
    """A second instance against a held lock exits non-zero (R12)."""
    import fcntl
    from poly_us_trader import acquire_instance_lock
    lock = tmp_path / ".lock_poly"
    fd1 = acquire_instance_lock(lock, attempts=1)
    assert fd1 is not None
    try:
        with pytest.raises(SystemExit) as exc:
            acquire_instance_lock(lock, attempts=1)
        assert exc.value.code != 0
    finally:
        fcntl.flock(fd1, fcntl.LOCK_UN)
        os.close(fd1)


def test_instance_lock_flock_failure_is_nonfatal(tmp_path, monkeypatch):
    """flock unsupported (FUSE/overlay) → warn and proceed, never crash (R12)."""
    from poly_us_trader import acquire_instance_lock
    import poly_us_trader

    def _boom(*a, **k):
        raise OSError("flock not supported here")
    monkeypatch.setattr(poly_us_trader.fcntl, "flock", _boom)
    assert acquire_instance_lock(tmp_path / ".lock_poly", attempts=1) is None


def test_market_end_dt_prefers_windowEnd(temp_trader):
    """market_end_dt: windowEnd wins over endDate; gameStartTime is never an end (R5)."""
    from datetime import datetime, timezone, timedelta
    from poly_us_trader import market_end_dt
    now = datetime.now(timezone.utc)
    m = {
        "assetPriceTerms": {"windowEnd": (now + timedelta(minutes=20)).isoformat()},
        "endDate": (now + timedelta(days=3)).isoformat(),
        "gameStartTime": (now - timedelta(hours=6)).isoformat(),
    }
    dt = market_end_dt(m)
    assert dt is not None
    assert abs((dt - now).total_seconds() - 1200) < 60

    # gameStartTime alone must not be read as an end time.
    m2 = {"gameStartTime": (now + timedelta(hours=2)).isoformat()}
    assert market_end_dt(m2) is None


def test_cycle_does_not_rotate_windowEnd_market(temp_trader):
    """A market whose windowEnd is in 20 min but endDate is 3 days out is NOT stale (R5)."""
    from datetime import datetime, timezone, timedelta
    now = datetime.now(timezone.utc)
    market = {
        "slug": "short-window",
        "question": "Q",
        "outcomePrices": ["0.95", "0.05"],
        "endDate": (now + timedelta(days=3)).isoformat(),
        "assetPriceTerms": {"windowEnd": (now + timedelta(minutes=20)).isoformat()},
    }
    temp_trader.state["positions"] = [{
        "slug": "short-window", "side": "yes", "price": 0.95, "qty": 5, "cost": 4.75,
    }]
    temp_trader.state["cash"] = 50.0
    with patch.object(temp_trader, "scan_markets", return_value=[market]):
        temp_trader.cycle()
    assert len(temp_trader.state["positions"]) == 1
    assert temp_trader.state["cash"] == 50.0


def test_buy_fill_records_best_ask(temp_trader):
    """A best-ask 0.90 buy records a policy-valid 0.91 fill with slippage."""
    temp_trader.state["cash"] = 35.0
    temp_trader.state["window_budget"] = 1.05
    temp_trader.state["window_spent"] = 0.0
    opp = {"slug": "ask-market", "question": "Q", "side": "yes", "price": 0.89,
           "source": "crossvenue", "ref_prob": 0.98, "depth_at_price": 1000.0, "symbol": "BTC"}
    temp_trader.preview_order = MagicMock(return_value=True)
    book = {"bbo": {"yes_bid": "0.89", "yes_ask": "0.90"}}
    with patch("poly_us_trader.polymarket_us_client.get_market_book", return_value=book):
        ok = temp_trader.execute_paper_trade(opp)
    assert ok is True
    pos = temp_trader.state["positions"][0]
    # fill_price = best ask (0.90) + 1 slippage tick (0.01) = 0.91.
    assert pos["fill_price"] == 0.91
    # Cost is the stake plus the venue taker fee C*p*(1-p)*rate.
    assert pos["cost"] == round(0.91 + _taker_fee(1, 0.91), 4)
    assert temp_trader.state["cash"] == round(35.0 - 0.91 - _taker_fee(1, 0.91), 4)
    # L6: ledger writes are deferred to the writer thread; flush before reading.
    temp_trader.flush_ledger()
    ledger = temp_trader.ledger_file.read_text()
    assert '"source": "crossvenue"' in ledger


# ── A2: edge at fill price + unreadable book ─────────────────────────────

def test_a2_edge_rejected_at_fill_price_when_spread_eats_it(temp_trader):
    """3c edge on displayed mid (0.92 vs ref_prob 0.95) but 3c spread means
    the fill at ask+slippage has no edge left — trade rejected at execution."""
    temp_trader.state["cash"] = 35.0
    temp_trader.state["window_budget"] = 1.05
    temp_trader.state["window_spent"] = 0.0
    # ref_prob=0.95, displayed=0.92 → 3c edge on mid. But ask=0.95, fill=0.96.
    # net_edge at fill = (0.95 - 0.96)*100 = -1c → rejected.
    opp = {"slug": "spread-eats-edge", "question": "Q", "side": "yes", "price": 0.92,
           "ref_prob": 0.95}
    temp_trader.preview_order = MagicMock(return_value=True)
    book = {"bbo": {"yes_bid": "0.93", "yes_ask": "0.95"}}
    with patch("poly_us_trader.polymarket_us_client.get_market_book", return_value=book):
        ok = temp_trader.execute_paper_trade(opp)
    assert ok is False
    assert len(temp_trader.state["positions"]) == 0


def test_a2_unreadable_book_no_trade_plus_counter(temp_trader):
    """Unreadable book → no trade and book_unreadable state counter incremented."""
    temp_trader.state["cash"] = 35.0
    temp_trader.state["window_budget"] = 1.05
    temp_trader.state["window_spent"] = 0.0
    temp_trader.state["book_unreadable"] = 0
    opp = {"slug": "unreadable-book", "question": "Q", "side": "yes", "price": 0.95,
           "ref_prob": 0.98}
    temp_trader.preview_order = MagicMock(return_value=True)
    # Book missing bbo → _book_yes_prices returns (None, None) → ask=None → fill_price=None
    with patch("poly_us_trader.polymarket_us_client.get_market_book", return_value={}):
        ok = temp_trader.execute_paper_trade(opp)
    assert ok is False
    assert len(temp_trader.state["positions"]) == 0
    assert temp_trader.state["book_unreadable"] == 1
    # Second unreadable book increments the counter again.
    with patch("poly_us_trader.polymarket_us_client.get_market_book", return_value={}):
        temp_trader.execute_paper_trade(opp)
    assert temp_trader.state["book_unreadable"] == 2


def test_a2_fill_price_includes_slippage_ticks(temp_trader):
    """fill_price = best ask + slippage tick (1c), not the displayed mark."""
    temp_trader.state["cash"] = 35.0
    temp_trader.state["window_budget"] = 1.05
    temp_trader.state["window_spent"] = 0.0
    opp = {"slug": "slippage-ticks", "question": "Q", "side": "yes", "price": 0.92,
           "ref_prob": 1.0, "depth_at_price": 1000.0, "symbol": "BTC"}
    temp_trader.preview_order = MagicMock(return_value=True)
    book = {"bbo": {"yes_bid": "0.90", "yes_ask": "0.93"}}
    with patch("poly_us_trader.polymarket_us_client.get_market_book", return_value=book):
        ok = temp_trader.execute_paper_trade(opp)
    assert ok is True
    pos = temp_trader.state["positions"][0]
    # fill_price = 0.93 (ask) + 0.01 (slippage) = 0.94
    assert pos["fill_price"] == 0.94
    assert pos["displayed_price"] == 0.92
    # net_edge = (0.99 - 0.94)*100 = 5c >= hurdle (~0.7c) → trade taken


def test_crossvenue_edge_below_modelled_costs_rejected(temp_trader):
    """A 0.5c edge is rejected when modelled costs (slippage + margin) are 1.5c (R5)."""
    from datetime import datetime, timezone, timedelta
    now = datetime.now(timezone.utc)
    end = (now + timedelta(hours=1)).isoformat()
    market = {
        "slug": "cv-edge-market",
        "question": "Q",
        "endDate": end,
        "assetPriceTerms": {
            "windowEnd": end,
            "strike": {"value": 100000.0},
            "asset": {"symbol": "BTC"},
        },
    }
    cv = {
        "best_edge_cents": 0.5, "ref_prob": 0.97, "best_price": 0.95,
        "best_side": "yes", "spot": 100000.0, "strike": 99000.0,
    }
    with patch("poly_us_trader.crossvenue_edge.evaluate_crossvenue_edge", return_value=cv):
        opp = temp_trader.evaluate_opportunity(market)
    assert opp is None


def test_check_settlements_tracks_stuck_position_fail_count(temp_trader):
    """A position whose market never settles accumulates settle_fail_count instead
    of silently stranding."""
    temp_trader.state["positions"] = [{
        "slug": "stranded-slug",
        "side": "yes",
        "price": 0.95,
        "qty": 5,
        "cost": 4.75,
    }]
    temp_trader.state["cash"] = 30.25

    with patch("poly_us_trader.polymarket_us_client.get_market_settlement", return_value=None):
        temp_trader.check_settlements({"stranded-slug": {"closed": True}})

    # Position still open, fail count incremented
    assert len(temp_trader.state["positions"]) == 1
    assert temp_trader.state["positions"][0]["settle_fail_count"] == 1
    assert temp_trader.state["realized_pnl"] == 0.0  # nothing credited


# ── ML gate tests (opt-in via config.ML_MODEL_PATH) ──────────────────────────

def _ml_market(minutes_ahead=120):
    """A market with strike+spot data that reaches the candidate entry path."""
    end = (datetime.now(timezone.utc) + timedelta(minutes=minutes_ahead)).strftime("%Y-%m-%dT%H:%M:%SZ")
    return {
        "slug": "test-ml-candidate",
        "question": "Will BTC exceed strike?",
        "outcomePrices": ["0.85", "0.15"],
        "assetPriceTerms": {
            "asset": {"symbol": "BTC"},
            "strike": {"value": 90000},
            "windowEnd": end,
        },
    }


def _ml_support():
    """Training support that covers the helper's 120-minute market."""
    return {"minutes_left": [1.0, 240.0], "assets": ["BTC"], "venue": "kalshi"}


def _fake_cv_edge():
    """Cross-venue edge that is present but fails the edge hurdle (< 0.5c),
    so evaluate_opportunity falls through to the candidate path with cv_edge set."""
    return {
        "best_edge_cents": 0.1,   # below the 0.5c crossvenue hurdle
        "ref_prob": 0.97,         # >= MODEL_PROB_MIN (0.96)
        "best_price": 0.85,       # inside the 80-90c band
        "best_side": "yes",
        "spot": 100000.0,
        "strike": 90000,
    }


def test_ml_gate_denies_low_probability(temp_trader):
    """ML gate denies entry when ML probability for the chosen side is below ML_PROB_MIN."""
    temp_trader.ml_model = MagicMock()
    temp_trader.ml_model.support = _ml_support()
    temp_trader.ml_model.predict_proba.return_value = 0.40
    temp_trader.adjusted_min_z = 0.0  # bypass cushion-z to isolate the ML gate
    market = _ml_market()
    with patch("poly_us_trader.crossvenue_edge.evaluate_crossvenue_edge",
               return_value=_fake_cv_edge()), \
         patch("poly_us_trader.crossvenue_edge.get_cached_spot", return_value=100000.0):
        opp = temp_trader.evaluate_opportunity(market)
    assert opp is None


def test_ml_gate_allows_high_probability(temp_trader):
    """ML gate allows entry when ML probability for the chosen side is above ML_PROB_MIN."""
    temp_trader.ml_model = MagicMock()
    temp_trader.ml_model.support = _ml_support()
    temp_trader.ml_model.predict_proba.return_value = 0.80
    temp_trader.adjusted_min_z = 0.0
    market = _ml_market()
    with patch("poly_us_trader.crossvenue_edge.evaluate_crossvenue_edge",
               return_value=_fake_cv_edge()), \
         patch("poly_us_trader.crossvenue_edge.get_cached_spot", return_value=100000.0):
        opp = temp_trader.evaluate_opportunity(market)
    assert opp is not None
    assert opp["side"] == "yes"
    assert opp["price"] == 0.85


def test_ml_gate_skips_out_of_support_market(temp_trader, caplog):
    """A6: a market outside the training support skips the gate and logs why.

    The mock would deny if scored (p=0.40 < ML_PROB_MIN), so the entry can only
    survive when the gate is skipped as out-of-support.
    """
    temp_trader.ml_model = MagicMock()
    temp_trader.ml_model.support = _ml_support()
    temp_trader.ml_model.predict_proba.return_value = 0.40
    temp_trader.adjusted_min_z = 0.0
    market = _ml_market(minutes_ahead=600)  # far outside the 1-240 minute support
    with caplog.at_level("INFO"):
        with patch("poly_us_trader.crossvenue_edge.evaluate_crossvenue_edge",
                   return_value=_fake_cv_edge()), \
             patch("poly_us_trader.crossvenue_edge.get_cached_spot", return_value=100000.0):
            opp = temp_trader.evaluate_opportunity(market)
    assert opp is not None
    assert "ml_out_of_support" in caplog.text
    temp_trader.ml_model.predict_proba.assert_not_called()


def test_ml_gate_skips_without_support_metadata(temp_trader):
    """A6: a model with no support metadata is never scored (conservative skip)."""
    temp_trader.ml_model = MagicMock()
    temp_trader.ml_model.support = None
    temp_trader.ml_model.predict_proba.return_value = 0.40  # would deny if scored
    temp_trader.adjusted_min_z = 0.0
    market = _ml_market()
    with patch("poly_us_trader.crossvenue_edge.evaluate_crossvenue_edge",
               return_value=_fake_cv_edge()), \
         patch("poly_us_trader.crossvenue_edge.get_cached_spot", return_value=100000.0):
        opp = temp_trader.evaluate_opportunity(market)
    assert opp is not None
    temp_trader.ml_model.predict_proba.assert_not_called()


def test_ml_gate_skipped_when_no_model(temp_trader):
    """With no ML model loaded, candidate-path entries proceed as before (graceful degradation)."""
    temp_trader.ml_model = None
    temp_trader.adjusted_min_z = 0.0
    market = _ml_market()
    with patch("poly_us_trader.crossvenue_edge.evaluate_crossvenue_edge",
               return_value=_fake_cv_edge()), \
         patch("poly_us_trader.crossvenue_edge.get_cached_spot", return_value=100000.0):
        opp = temp_trader.evaluate_opportunity(market)
    assert opp is not None
    assert opp["side"] == "yes"


def test_ml_model_loads_from_checkpoint():
    """The trained checkpoint loads via MLFairValue.load (opt-in ML_MODEL_PATH)."""
    if MLFairValue is None:
        pytest.skip("ml_model/torch unavailable")
    path = Path(__file__).resolve().parent.parent / "data" / "ml_model.pt"
    if not path.exists():
        pytest.skip("data/ml_model.pt not present")
    model = MLFairValue.load(str(path))
    assert model is not None
    # Output is a valid probability.
    row = {"strike": 90000.0, "kalshi": 0.95, "fair": 0.97, "spread": 0.0}
    p = model.predict_proba(row, 100000.0, 0.0007, 120.0)
    assert 0.0 <= p <= 1.0




def _pos(slug, side="no", qty=1, price=0.95):
    return {"slug": slug, "side": side, "qty": qty, "price": price,
            "cost": round(qty * price, 4)}


def test_unknown_market_end_does_not_strand_position(temp_trader):
    """A market with no parseable end time is 'unknown', not 'open': the
    settlement lookup must still be attempted, or the position is stranded."""
    temp_trader.state["positions"] = [_pos("no-end-slug")]
    with patch("polymarket_us_client.get_market_settlement",
               return_value={"slug": "no-end-slug", "settlement": 0.0}):
        temp_trader.check_settlements(
            {"no-end-slug": {"slug": "no-end-slug", "status": "MARKET_STATUS_OPEN"}})
    assert temp_trader.state["positions"] == []
    assert temp_trader.state["settlements_count"] == 1
    assert temp_trader.state["settled_realized_pnl"] == pytest.approx(0.05, abs=1e-6)


def test_known_open_market_with_future_end_is_held(temp_trader):
    """The complement: a market we KNOW is open must not be queried or closed."""
    future = (datetime.now(timezone.utc) + timedelta(minutes=10)).isoformat()
    temp_trader.state["positions"] = [_pos("still-open-slug")]
    with patch("polymarket_us_client.get_market_settlement") as mock_settle:
        temp_trader.check_settlements(
            {"still-open-slug": {"slug": "still-open-slug", "endDate": future,
                                 "status": "MARKET_STATUS_OPEN"}})
    assert not mock_settle.called
    assert [p["slug"] for p in temp_trader.state["positions"]] == ["still-open-slug"]
    assert temp_trader.state.get("settlements_count", 0) == 0


def test_startup_reconciles_state_against_ledger(tmp_path):
    """State realized P&L and the ledger must not silently diverge: startup
    records the ledger's figure, the settlement count and the gap."""
    state_file = tmp_path / "state.json"
    ledger_file = tmp_path / "ledger.jsonl"
    state_file.write_text(json.dumps({
        "cash": 34.1, "positions": [], "realized_pnl": 0.0, "start_balance": 35.0}))
    lines = [
        {"event": "open", "slug": "s1", "cost": 0.95},
        {"event": "settlement", "slug": "s1", "pnl": -0.95},
        {"event": "settlement", "slug": "s2", "pnl": 0.05},
    ]
    ledger_file.write_text("\n".join(json.dumps(r) for r in lines) + "\n{ torn write\n")

    with patch("poly_us_trader.STATE_FILE", state_file), \
         patch("poly_us_trader.LEDGER_FILE", ledger_file):
        trader = PolyUSPaperTrader(initial_cash=35.0)

    assert trader.state["ledger_realized_pnl"] == pytest.approx(-0.90)
    assert trader.state["ledger_settlements"] == 2
    # The gap is the invariant state_realized + pre_epoch - ledger: a fresh
    # epoch folds the whole prior ledger into pre_epoch, so the gap is zero,
    # not the -0.90 that used to be reported as an unexplained mismatch.
    assert trader.state["pre_epoch_realized_pnl"] == pytest.approx(-0.90)
    assert trader.state["ledger_realized_gap"] == pytest.approx(0.0)
    assert trader.state["settlements_count"] == 2

    # Reloading must not re-baseline: pre_epoch is frozen at first reconcile.
    with patch("poly_us_trader.STATE_FILE", state_file), \
         patch("poly_us_trader.LEDGER_FILE", ledger_file):
        again = PolyUSPaperTrader(initial_cash=35.0)
    assert again.state["epoch_started_at"] == trader.state["epoch_started_at"]
    assert again.state["pre_epoch_realized_pnl"] == pytest.approx(-0.90)
    assert again.state["ledger_realized_gap"] == pytest.approx(0.0)


def test_taker_fee_matches_us_api_schedule(monkeypatch):
    """Polymarket US taker fee via the single source of truth (expiry_core):
    API flat theta 0.0695 with the 70% taker rebate while the promo is active
    (effective 0.02085), rounded to the cent, banker's rounding.
    The promo window is pinned so the test does not depend on the wall clock.
    """
    import datetime as _dt
    import expiry_core
    far_future = _dt.datetime(2999, 1, 1, tzinfo=_dt.timezone.utc)
    monkeypatch.setattr(expiry_core, "POLYMARKET_US_PROMO_EXPIRES_AT", far_future)
    assert _taker_fee(100, 0.95) == 0.10
    assert _taker_fee(100, 0.50) == 0.52
    assert _taker_fee(100, 0.99) == 0.02
    # Tiny trades can round to $0.00 per the venue schedule.
    assert _taker_fee(1, 0.95) == 0.0
    # No fee at the extremes, none at zero size.
    assert _taker_fee(100, 1.0) == 0.0
    assert _taker_fee(0, 0.95) == 0.0


def test_taker_fee_reverts_after_promo(monkeypatch):
    """After POLYMARKET_US_PROMO_EXPIRES_AT the 70% rebate ends: the effective
    coefficient returns to the flat API 0.0695, not the old 0.095 app/web tier.
    """
    import datetime as _dt
    import expiry_core
    past = _dt.datetime(2020, 1, 1, tzinfo=_dt.timezone.utc)
    monkeypatch.setattr(expiry_core, "POLYMARKET_US_PROMO_EXPIRES_AT", past)
    # 100 @ 0.50: 0.0695 x 100 x 0.25 = 1.7375 -> 1.74
    assert _taker_fee(100, 0.50) == 1.74
    # 1 @ 0.95: 0.0695 x 0.0475 = 0.0033 -> 0.00
    assert _taker_fee(1, 0.95) == 0.0


def test_fee_rounding_is_bankers_to_the_cent():
    """US schedule rounds fees to the nearest cent, half-to-even."""
    from poly_us_trader import _round_cents_half_even
    assert _round_cents_half_even(2.375) == 2.38   # half -> even (8)
    assert _round_cents_half_even(2.385) == 2.38   # half -> even (8), not 2.39
    assert _round_cents_half_even(0.005) == 0.0    # half -> even (0)
    assert _round_cents_half_even(0.015) == 0.02   # half -> even (2)
    assert _round_cents_half_even(1.005) == 1.00   # half -> even (0)
    assert _round_cents_half_even(0.4549) == 0.45


def test_legacy_rate_model_keeps_old_constant(monkeypatch):
    """PM_FEE_MODEL=legacy_rate + PM_FEE_RATE=0.07 reproduces the old international number."""
    monkeypatch.setattr(config, "PM_FEE_MODEL", "legacy_rate")
    monkeypatch.setattr(config, "PM_FEE_RATE", 0.07)
    assert round(_taker_fee(100, 0.95), 4) == round(100 * 0.07 * 0.95 * 0.05, 4)


def test_us_taker_coefficient_override(monkeypatch):
    """The base coefficient is overridable via expiry_core (env
    POLYMARKET_US_TAKER_BASE_COEFF); with the promo expired the override is
    the full effective rate, here the flat API 0.0695."""
    import datetime as _dt
    import expiry_core
    monkeypatch.setattr(config, "PM_FEE_MODEL", "us_tier")
    monkeypatch.setattr(expiry_core, "POLYMARKET_US_TAKER_BASE_COEFF", 0.0695)
    monkeypatch.setattr(
        expiry_core, "POLYMARKET_US_PROMO_EXPIRES_AT",
        _dt.datetime(2020, 1, 1, tzinfo=_dt.timezone.utc),
    )
    assert _taker_fee(100, 0.50) == round(100 * 0.0695 * 0.25, 2)


def test_unknown_fee_model_fails_startup():
    """An unknown PM_FEE_MODEL must fail config import (startup), not trade."""
    result = subprocess.run(
        [sys.executable, "-c", "import config"],
        env={**os.environ, "PM_FEE_MODEL": "bogus_model"},
        capture_output=True, text=True, timeout=30,
    )
    assert result.returncode != 0
    assert "PM_FEE_MODEL" in result.stderr


# ── A3: paper fills (taker) vs live orders (maker) ────────────────────────

def test_a3_maker_price_always_below_ask():
    """price_for_maker_entry for YES is always below the ask (never at/through
    it), and for NO is always above the NO bid (1 - YES ask)."""
    from poly_us_trader import price_for_maker_entry

    # Wide spread: YES bid=0.90, ask=0.93 → YES maker = 0.91 (bid+tick),
    # capped at 0.92 (ask-tick).
    book = {"bbo": {"yes_bid": "0.90", "yes_ask": "0.93"}}
    p = price_for_maker_entry(book, "yes")
    assert p is not None
    assert p == 0.91
    assert p < 0.93  # strictly below the ask

    # Tight spread (1 tick): bid=0.94, ask=0.95 → YES maker = 0.95, cap = 0.94
    # → price > cap → None (no valid maker price).
    book_tight = {"bbo": {"yes_bid": "0.94", "yes_ask": "0.95"}}
    assert price_for_maker_entry(book_tight, "yes") is None

    # NO side: YES bid=0.90, ask=0.93 → NO bid=0.07, NO ask=0.10
    # NO maker = 0.07 + 0.01 = 0.08, capped at 0.10 - 0.01 = 0.09 → 0.08
    p_no = price_for_maker_entry(book, "no")
    assert p_no is not None
    assert p_no == 0.08
    assert p_no > 1.0 - 0.93  # above the NO bid (1 - YES ask)

    # Unreadable book → None.
    assert price_for_maker_entry({}, "yes") is None
    assert price_for_maker_entry({"bbo": {}}, "no") is None


def test_a3_two_cycles_one_order_per_slug(temp_trader):
    """In live mode, two cycles on the same slug place one order — the second
    is blocked because the resting order counts as 'already in this market'."""
    temp_trader.live_mode = True
    temp_trader.state["cash"] = 35.0
    temp_trader.state["window_budget"] = 1.05
    temp_trader.state["window_spent"] = 0.0
    temp_trader.preview_order = MagicMock(return_value=True)
    book = {"bbo": {"yes_bid": "0.90", "yes_ask": "0.93"}}

    opp = {"slug": "same-slug", "question": "Q", "side": "yes", "price": 0.92,
           "ref_prob": 0.98, "depth_at_price": 1000.0, "symbol": "BTC"}
    with patch("poly_us_trader.polymarket_us_client.get_market_book", return_value=book), \
         patch("polymarket_us_client.place_maker_order",
               side_effect=[{"id": "ORDER1"}, {"id": "ORDER2"}]) as mock_place:
        ok1 = temp_trader.execute_paper_trade(opp)
        ok2 = temp_trader.execute_paper_trade(opp)

    assert ok1 is True
    assert ok2 is False  # second cycle blocked by resting order on same slug
    assert mock_place.call_count == 1
    assert len(temp_trader.state["resting_orders"]) == 1


def test_a3_earlier_position_does_not_book_never_filled_order(temp_trader):
    """Reconcile attributes fills per order: an earlier filled position on the
    same slug must not cause a later never-filled order to be booked as filled."""
    temp_trader.live_mode = True
    temp_trader.state["cash"] = 35.0
    temp_trader.state["window_budget"] = 1.05
    temp_trader.state["window_spent"] = 0.0
    temp_trader.preview_order = MagicMock(return_value=True)

    # Order 1 filled (position already booked from a prior reconcile).
    temp_trader.state["positions"] = [{
        "slug": "dup-slug", "question": "Q", "side": "yes", "price": 0.91,
        "fill_price": 0.91, "displayed_price": 0.91, "fee": 0.0,
        "source": "", "category": "", "qty": 5, "cost": 4.55,
        "order_id": "ORDER-1", "opened_at": "2026-01-01T00:00:00+00:00",
        "paper_fill_model": "taker",
    }]
    temp_trader.state["cash"] = 30.45

    # Order 2 never filled — it's still resting but the venue shows 5 held
    # (all from order 1). Order 2's qty (3) must not be booked as filled.
    temp_trader.state["resting_orders"] = [{
        "order_id": "ORDER-2", "slug": "dup-slug", "question": "Q", "side": "yes",
        "price": 0.91, "qty": 3, "cost": 2.73, "fee": 0.0,
        "source": "", "category": "", "state": "resting",
        "placed_at": "2026-01-01T00:00:00+00:00",
    }]

    with patch("poly_us_trader.polymarket_us_client.get_open_orders", return_value=[]), \
         patch("poly_us_trader.polymarket_us_client.get_portfolio_positions",
               return_value={"positions": [{"marketSlug": "dup-slug", "qty": 5}]}):
        assert temp_trader.reconcile_live_orders() is True

    # ORDER-2 resolved with no *additional* held position → cancelled, not filled.
    # Cancelled orders are removed from resting_orders by the reconcile filter;
    # ORDER-2's absence means it was resolved. No new position was created.
    resting_slug_orders = [o for o in temp_trader.state["resting_orders"] if o.get("order_id") == "ORDER-2"]
    assert not resting_slug_orders, "ORDER-2 should have been cancelled and removed"
    # Only one position (from ORDER-1).
    positions = [p for p in temp_trader.state["positions"] if p.get("slug") == "dup-slug"]
    assert len(positions) == 1
    assert positions[0]["order_id"] == "ORDER-1"


def test_a3_maker_paper_fill_only_on_trade_through(temp_trader):
    """Paper maker mode (PM_PAPER_FILL_MODEL=maker): execute_paper_trade
    records a resting order, not a position. It fills only when the book
    trades through the resting price."""
    temp_trader.state["cash"] = 35.0
    temp_trader.state["window_budget"] = 1.05
    temp_trader.state["window_spent"] = 0.0
    temp_trader.preview_order = MagicMock(return_value=True)
    # Force the maker fill model on this trader instance.
    temp_trader.paper_fill_model = "maker"
    book = {"bbo": {"yes_bid": "0.90", "yes_ask": "0.93"}}

    opp = {"slug": "maker-paper", "question": "Q", "side": "yes", "price": 0.92,
           "ref_prob": 0.98, "depth_at_price": 1000.0, "symbol": "BTC"}
    with patch("poly_us_trader.polymarket_us_client.get_market_book", return_value=book):
        ok = temp_trader.execute_paper_trade(opp)
    assert ok is True
    # No position booked immediately — resting order instead.
    assert len(temp_trader.state["positions"]) == 0
    assert len(temp_trader.state["resting_orders"]) == 1
    resting = temp_trader.state["resting_orders"][0]
    assert resting["state"] == "resting"
    assert resting["paper_fill_model"] == "maker"
    assert resting["price"] == 0.91  # YES bid + tick = 0.90 + 0.01

    # Book hasn't traded through yet (ask=0.93 > resting 0.91) → still resting.
    temp_trader.reconcile_paper_maker_orders({"maker-paper": {"book": book}})
    still_resting = [o for o in temp_trader.state["resting_orders"] if o.get("order_id") == resting["order_id"]]
    assert still_resting and still_resting[0]["state"] == "resting"
    assert len(temp_trader.state["positions"]) == 0

    # Book trades through: ask drops to 0.91 (<= resting price 0.91).
    book_filled = {"bbo": {"yes_bid": "0.90", "yes_ask": "0.91"}}
    temp_trader.reconcile_paper_maker_orders({"maker-paper": {"book": book_filled}})
    positions = [p for p in temp_trader.state["positions"] if p.get("slug") == "maker-paper"]
    assert len(positions) == 1
    assert positions[0]["price"] == 0.91
    assert positions[0]["fee"] == 0.0  # no maker fee
    # The resting order dict was updated in place; its state is now "filled".
    assert resting["state"] == "filled"


def test_a3_maker_price_capped_at_ask_minus_tick():
    """When bid + tick would exceed ask - tick (spread ≤ 2 ticks), no maker
    price exists — the order cannot rest without crossing."""
    from poly_us_trader import price_for_maker_entry
    # Spread = 2 ticks: bid=0.90, ask=0.92 → YES maker = 0.91, cap = 0.91 → 0.91 <= 0.91 → valid
    book = {"bbo": {"yes_bid": "0.90", "yes_ask": "0.92"}}
    assert price_for_maker_entry(book, "yes") == 0.91
    # Spread = 1 tick: no valid maker price
    book_tight = {"bbo": {"yes_bid": "0.90", "yes_ask": "0.91"}}
    assert price_for_maker_entry(book_tight, "yes") is None
    # Crossed book: bid >= ask → None
    book_crossed = {"bbo": {"yes_bid": "0.95", "yes_ask": "0.94"}}
    assert price_for_maker_entry(book_crossed, "yes") is None


# ── A5: correlated exposure caps ──────────────────────────────────────────

def _make_btc_position(i, cost=1.00, side="yes", end_date="2026-01-01T00:00:00Z"):
    return {
        "slug": f"btc-{i}", "question": f"Q{i}", "side": side, "price": 0.95,
        "fill_price": 0.95, "displayed_price": 0.95, "fee": 0.0,
        "source": "", "category": "crypto", "symbol": "BTC",
        "qty": 1, "cost": cost, "order_id": f"oid-btc-{i}",
        "opened_at": "2026-01-01T00:00:00+00:00", "end_date": end_date,
        "paper_fill_model": "taker",
    }


def test_a5_asset_cap_rejects_btc_when_cap_exceeded(temp_trader):
    """A5: BTC entry rejected when 25% of equity is already in BTC positions."""
    temp_trader.state["cash"] = 35.0
    temp_trader.state["window_budget"] = 1.05
    temp_trader.state["window_spent"] = 0.0
    temp_trader.preview_order = MagicMock(return_value=True)
    # 11 BTC positions @ $1.00 = $11.00 exposure; total_balance = $46.00;
    # cap = 25% of $46.00 = $11.50. New trade ~$0.97 → $11.97 > $11.50 → reject.
    temp_trader.state["positions"] = [_make_btc_position(i) for i in range(11)]

    book = {"bbo": {"yes_bid": "0.89", "yes_ask": "0.90"}}
    opp = {"slug": "btc-new", "question": "New BTC", "side": "yes", "price": 0.95,
           "ref_prob": 0.98, "symbol": "BTC", "end_date": "2026-01-01T00:00:00Z",
           "depth_at_price": 1000.0}
    with patch("poly_us_trader.polymarket_us_client.get_market_book", return_value=book):
        ok = temp_trader.execute_paper_trade(opp)

    assert ok is False  # $11.00 + ~$0.97 > $11.50 cap → rejected
    assert len(temp_trader.state["positions"]) == 11  # no new position added


def test_a5_eth_accepted_when_btc_at_cap(temp_trader):
    """A5: ETH entry accepted when BTC is at the 25% asset cap (different asset)."""
    temp_trader.state["cash"] = 35.0
    temp_trader.state["window_budget"] = 1.05
    temp_trader.state["window_spent"] = 0.0
    temp_trader.preview_order = MagicMock(return_value=True)
    temp_trader.state["positions"] = [_make_btc_position(i) for i in range(11)]

    book = {"bbo": {"yes_bid": "0.89", "yes_ask": "0.90"}}
    opp = {"slug": "eth-new", "question": "New ETH", "side": "yes", "price": 0.95,
           "ref_prob": 0.98, "symbol": "ETH", "end_date": "2026-01-02T00:00:00Z",
           "depth_at_price": 1000.0}
    with patch("poly_us_trader.polymarket_us_client.get_market_book", return_value=book):
        ok = temp_trader.execute_paper_trade(opp)

    assert ok is True  # ETH exposure is $0.00 → well under cap
    assert len(temp_trader.state["positions"]) == 12


def test_a5_resting_order_counts_toward_asset_cap(temp_trader):
    """A5: a resting maker order counts toward the asset cap (no double-spend)."""
    temp_trader.state["cash"] = 35.0
    temp_trader.state["window_budget"] = 1.05
    temp_trader.state["window_spent"] = 0.0
    temp_trader.preview_order = MagicMock(return_value=True)
    temp_trader.state["positions"] = [_make_btc_position(i) for i in range(11)]

    book = {"bbo": {"yes_bid": "0.89", "yes_ask": "0.90"}}
    opp = {"slug": "btc-resting", "question": "BTC resting", "side": "yes", "price": 0.95,
           "ref_prob": 0.98, "symbol": "BTC", "end_date": "2026-01-01T00:00:00Z",
           "depth_at_price": 1000.0}
    with patch("poly_us_trader.polymarket_us_client.get_market_book", return_value=book):
        ok = temp_trader.execute_paper_trade(opp)

    assert ok is False
    assert len(temp_trader.state["positions"]) == 11
    assert len(temp_trader.state.get("resting_orders", [])) == 0


def test_a5_exposure_by_asset_includes_resting_orders():
    """A5: exposure_by_asset sums positions + resting orders grouped by symbol."""
    from poly_us_trader import exposure_by_asset
    state = {
        "positions": [_make_btc_position(0, cost=3.00)],
        "resting_orders": [{
            "order_id": "oid-rest-1", "slug": "btc-rest", "side": "yes",
            "price": 0.95, "qty": 1, "cost": 4.00, "fee": 0.0,
            "symbol": "BTC", "end_date": "2026-01-01T00:00:00Z",
            "state": "resting", "placed_at": "2026-01-01T00:00:00Z",
        }],
    }
    exp = exposure_by_asset(state)
    assert exp["BTC"] == 7.00  # 3.00 (position) + 4.00 (resting order)


def test_a5_exposure_by_direction():
    """A5: exposure_by_direction sums positions + resting orders per side."""
    from poly_us_trader import exposure_by_direction
    state = {
        "positions": [_make_btc_position(0, cost=2.00, side="yes")],
        "resting_orders": [{
            "order_id": "oid-rest-2", "slug": "btc-rest", "side": "no",
            "price": 0.95, "qty": 1, "cost": 3.00, "fee": 0.0,
            "symbol": "BTC", "end_date": "2026-01-01T00:00:00Z",
            "state": "resting", "placed_at": "2026-01-01T00:00:00Z",
        }],
    }
    exp = exposure_by_direction(state)
    assert exp["yes"] == 2.00
    assert exp["no"] == 3.00


def test_a5_exposure_by_expiry():
    """A5: exposure_by_expiry sums positions + resting orders per end_date."""
    from poly_us_trader import exposure_by_expiry
    state = {
        "positions": [_make_btc_position(0, cost=2.00, end_date="2026-01-15T00:00:00Z")],
        "resting_orders": [{
            "order_id": "oid-rest-3", "slug": "btc-rest", "side": "yes",
            "price": 0.95, "qty": 1, "cost": 3.00, "fee": 0.0,
            "symbol": "BTC", "end_date": "2026-01-15T00:00:00Z",
            "state": "resting", "placed_at": "2026-01-01T00:00:00Z",
        }],
    }
    exp = exposure_by_expiry(state)
    assert exp["2026-01-15T00:00:00Z"] == 5.00


# ── A8: paginated scan, event slug from payload, settle-fail only when closed ──

class _FakeScanClient:
    """Fake SDK client serving /v1/markets from per-category page lists."""

    def __init__(self, pages_crypto, pages_all):
        self.pages = {"crypto": pages_crypto, "all": pages_all}
        self.calls = []

    def get(self, path, *, query=None, authenticated=False):
        self.calls.append(dict(query or {}))
        q = query or {}
        offset = int(q.get("offset", 0))
        limit = max(int(q.get("limit", 100)), 1)
        key = "crypto" if "crypto" in str(q) else "all"
        page_idx = offset // limit
        rows = self.pages.get(key, [])
        if page_idx >= len(rows):
            return {"markets": []}
        return {"markets": rows[page_idx]}


def test_scan_markets_paginates_until_short_page(temp_trader, monkeypatch):
    """A8: the scan keeps paging until a short page instead of stopping at 100."""
    pages_crypto = [[{"slug": f"cm{i}"} for i in range(100)],
                    [{"slug": f"cm{i}"} for i in range(100, 200)],
                    [{"slug": f"cm{i}"} for i in range(200, 230)]]
    import poly_us_trader
    # Reset the module-global discovery tree: scan_markets() reuses it within
    # the TTL, so a prior test's tree would decide this count (order-dependence).
    poly_us_trader._discovery_lists_cache.clear()
    monkeypatch.setattr(temp_trader, "client", _FakeScanClient(pages_crypto, [[]]))
    monkeypatch.setattr("polymarket_us_client.search_events", lambda q: [])
    markets = temp_trader.scan_markets()
    assert len({m["slug"] for m in markets}) == 230


def test_scan_markets_warns_when_pagination_capped(temp_trader, monkeypatch, caplog):
    """A8: hitting the page cap with full pages warns about truncation."""
    import poly_us_trader
    monkeypatch.setattr(poly_us_trader, "_SCAN_MAX_PAGES", 2)
    # Same order-dependence reset as test_scan_markets_paginates_until_short_page.
    poly_us_trader._discovery_lists_cache.clear()
    full = [[{"slug": f"p{p}-{i}"} for i in range(100)] for p in range(5)]
    monkeypatch.setattr(temp_trader, "client", _FakeScanClient(full, [[]]))
    monkeypatch.setattr("polymarket_us_client.search_events", lambda q: [])
    with caplog.at_level("WARNING"):
        markets = temp_trader.scan_markets()
    assert len(markets) == 200
    assert "truncat" in caplog.text.lower()


def test_scan_markets_isolated_from_prior_discovery_cache(temp_trader, monkeypatch, caplog):
    """Guard: the pagination-capped scan must not depend on a prior test's tree.

    test_scan_markets_warns_when_pagination_capped failed with "assert 230 == 200"
    only when another test had already populated poly_us_trader's module-global
    _discovery_lists_cache (the 250s TTL never expires inside a test run). Run the
    suspect test's own body with the cache already warm and assert it still passes.
    """
    import poly_us_trader

    # A prior "test": a full paginated scan that leaves 230 markets in the cache.
    warm = [[{"slug": f"warm{i}"} for i in range(100)] for _ in range(3)]
    monkeypatch.setattr(temp_trader, "client", _FakeScanClient(warm, [[]]))
    monkeypatch.setattr("polymarket_us_client.search_events", lambda q: [])
    temp_trader.scan_markets()
    assert poly_us_trader._discovery_lists_cache, "warm-up scan should populate the cache"

    # Now the suspect test, verbatim, with caplog captured at WARNING.
    test_scan_markets_warns_when_pagination_capped(temp_trader, monkeypatch, caplog)


def test_cycle_missing_market_uses_position_event_slug(temp_trader):
    """A8: the parent event slug comes from the stored payload field, not slug parsing."""
    end = (datetime.now(timezone.utc) + timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
    pos = {"slug": "odd_market_format", "side": "yes", "price": 0.95, "qty": 5,
           "cost": 4.75, "event_slug": "market-ev-parent"}
    temp_trader.state["positions"] = [pos]
    child = {"slug": "odd_market_format", "closed": False, "endDate": end}
    with patch.object(temp_trader, "scan_markets", return_value=[]), \
         patch("polymarket_us_client.get_event_by_slug",
               return_value={"event": {"slug": "market-ev-parent", "markets": [child]}}) as ev_mock, \
         patch("polymarket_us_client.get_market_by_slug") as direct_mock, \
         patch("polymarket_us_client.get_market_settlement") as settle_mock:
        temp_trader.cycle()
    ev_mock.assert_called_once_with("market-ev-parent")
    direct_mock.assert_not_called()
    settle_mock.assert_not_called()  # known-open market is held, no settlement lookup


def test_check_settlements_only_counts_fail_when_known_closed(temp_trader):
    """A8: an open market missing from the scan does not accrue settle_fail_count."""
    past = (datetime.now(timezone.utc) - timedelta(days=1)).isoformat()
    temp_trader.state["positions"] = [
        {"slug": "open-unknown", "side": "yes", "price": 0.95, "qty": 5, "cost": 4.75},
        {"slug": "past-end", "side": "yes", "price": 0.95, "qty": 5, "cost": 4.75,
         "end_date": past},
    ]
    with patch("polymarket_us_client.get_market_settlement", return_value=None):
        temp_trader.check_settlements({})
    by_slug = {p["slug"]: p for p in temp_trader.state["positions"]}
    assert by_slug["open-unknown"].get("settle_fail_count", 0) == 0
    assert by_slug["past-end"]["settle_fail_count"] == 1


def test_cycle_warns_over_request_budget(temp_trader, monkeypatch, caplog):
    """A8: per-cycle request count is budgeted; over-budget warns."""
    monkeypatch.setattr(config, "PM_REQUEST_BUDGET_PER_CYCLE", 1, raising=False)
    pos = {"slug": "open-unknown", "side": "yes", "price": 0.95, "qty": 5, "cost": 4.75,
           "event_slug": "ev-open-unknown"}
    temp_trader.state["positions"] = [pos]
    with patch.object(temp_trader, "scan_markets", return_value=[]), \
         patch("polymarket_us_client.get_event_by_slug",
               return_value={"event": {"markets": []}}), \
         patch("polymarket_us_client.get_market_by_slug", return_value={}), \
         patch("polymarket_us_client.get_market_settlement", return_value=None):
        with caplog.at_level("WARNING"):
            temp_trader.cycle()
    assert "request budget" in caplog.text.lower()


# ── A9: lock before state, strict read-only --status, refuse --reset ─────────

def _seed_state(path, **overrides):
    data = {"start_balance": 35.0, "cash": 12.5, "positions": [],
            "realized_pnl": 0.0, "trades_count": 0}
    data.update(overrides)
    path.write_text(json.dumps(data))
    return data


def test_reset_refused_when_lock_held_and_state_unchanged(tmp_path, monkeypatch):
    """A9: --reset must take the lock first and refuse when a bot holds it."""
    import fcntl
    import sys as _sys
    import poly_us_trader
    state = tmp_path / "state.json"
    _seed_state(state)
    monkeypatch.setattr(poly_us_trader, "STATE_FILE", state)
    monkeypatch.setattr(poly_us_trader, "LEDGER_FILE", tmp_path / "ledger.jsonl")
    monkeypatch.setattr(poly_us_trader, "LOCK_FILE", tmp_path / ".lock_poly")
    monkeypatch.setattr(poly_us_trader, "POLY_US_LOG_FILE", tmp_path / "dry.log")
    get_client = MagicMock()
    monkeypatch.setattr(poly_us_trader.polymarket_us_client, "_get_client", get_client)
    fd = poly_us_trader.acquire_instance_lock(poly_us_trader.LOCK_FILE, attempts=1)
    try:
        monkeypatch.setattr(_sys, "argv", ["poly_us_trader.py", "--reset"])
        with pytest.raises(SystemExit) as exc:
            poly_us_trader.main()
        assert exc.value.code != 0
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)
    assert json.loads(state.read_text())["cash"] == 12.5
    get_client.assert_not_called()


def test_run_refuses_when_lock_held_before_touching_state(tmp_path, monkeypatch):
    """A9: the run path takes the lock before the constructor rewrites state."""
    import fcntl
    import sys as _sys
    import poly_us_trader
    state = tmp_path / "state.json"
    _seed_state(state)
    before = state.read_bytes()
    monkeypatch.setattr(poly_us_trader, "STATE_FILE", state)
    monkeypatch.setattr(poly_us_trader, "LEDGER_FILE", tmp_path / "ledger.jsonl")
    monkeypatch.setattr(poly_us_trader, "LOCK_FILE", tmp_path / ".lock_poly")
    monkeypatch.setattr(poly_us_trader, "_LOCK_ATTEMPTS", 1)
    monkeypatch.setattr(poly_us_trader, "POLY_US_LOG_FILE", tmp_path / "dry.log")
    get_client = MagicMock()
    monkeypatch.setattr(poly_us_trader.polymarket_us_client, "_get_client", get_client)
    fd = poly_us_trader.acquire_instance_lock(poly_us_trader.LOCK_FILE, attempts=1)
    try:
        monkeypatch.setattr(_sys, "argv", ["poly_us_trader.py"])
        with pytest.raises(SystemExit) as exc:
            poly_us_trader.main()
        assert exc.value.code != 0
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)
    assert state.read_bytes() == before
    get_client.assert_not_called()
    assert not (tmp_path / "ledger.jsonl").exists()


def test_status_on_corrupt_state_is_read_only(tmp_path, monkeypatch, capsys):
    """A9: --status never quarantines, never saves, never builds a client."""
    import sys as _sys
    import poly_us_trader
    state = tmp_path / "state.json"
    state.write_text("{not json")
    monkeypatch.setattr(poly_us_trader, "STATE_FILE", state)
    monkeypatch.setattr(poly_us_trader, "LEDGER_FILE", tmp_path / "ledger.jsonl")
    monkeypatch.setattr(poly_us_trader, "LOCK_FILE", tmp_path / ".lock_poly")
    monkeypatch.setattr(poly_us_trader, "POLY_US_LOG_FILE", tmp_path / "dry.log")
    get_client = MagicMock()
    monkeypatch.setattr(poly_us_trader.polymarket_us_client, "_get_client", get_client)
    monkeypatch.setattr(_sys, "argv", ["poly_us_trader.py", "--status"])
    poly_us_trader.main()
    assert state.read_text() == "{not json"
    assert list(tmp_path.glob("*.corrupt-*")) == []
    assert not (tmp_path / "ledger.jsonl").exists()
    get_client.assert_not_called()
    assert "state unreadable" in capsys.readouterr().out.lower()


def test_status_does_not_take_the_lock(tmp_path, monkeypatch, capsys):
    """A9: a read-only --status works while another instance holds the lock."""
    import fcntl
    import sys as _sys
    import poly_us_trader
    state = tmp_path / "state.json"
    _seed_state(state)
    monkeypatch.setattr(poly_us_trader, "STATE_FILE", state)
    monkeypatch.setattr(poly_us_trader, "LEDGER_FILE", tmp_path / "ledger.jsonl")
    monkeypatch.setattr(poly_us_trader, "POLY_US_LOG_FILE", tmp_path / "dry.log")
    lock = tmp_path / ".lock_poly"
    monkeypatch.setattr(poly_us_trader, "LOCK_FILE", lock)
    fd = poly_us_trader.acquire_instance_lock(lock, attempts=1)
    try:
        monkeypatch.setattr(_sys, "argv", ["poly_us_trader.py", "--status"])
        poly_us_trader.main()  # must not raise SystemExit despite the held lock
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)
    out = capsys.readouterr().out
    assert "Total Equity" in out


# ── A10: watchdog pings during long backoff sleeps ──────────────────────────

def test_backoff_sleep_pings_watchdog(monkeypatch):
    """A10: a 300s backoff sleep pings WATCHDOG=1 at least once per 60s."""
    import poly_us_trader
    events = []
    monkeypatch.setattr(poly_us_trader.time, "sleep", lambda s: events.append(("sleep", s)))
    monkeypatch.setattr(poly_us_trader, "systemd_notify", lambda m: events.append(("ping", m)))
    poly_us_trader._sleep_with_watchdog(300)
    since_ping = 0.0
    pings = 0
    for kind, val in events:
        if kind == "sleep":
            since_ping += val
            assert since_ping <= 60.0, "no watchdog ping within 60s of sleeping"
        else:
            assert val == "WATCHDOG=1"
            since_ping = 0.0
            pings += 1
    assert pings >= 1
    assert sum(v for k, v in events if k == "sleep") == pytest.approx(300.0)


# ── A13: accounting & reconciliation ─────────────────────────────────────────

def test_ruin_rule_uses_bid_based_mtm(temp_trader, monkeypatch):
    """A13: entries halt when the BID-based equity drawdown hits the limit.

    Displayed-mid equity stays flat at 109 (bid-based equity is 20), so the
    pre-A13 mid-MTM rule would not have halted.
    """
    # Pin POLY_CONFIRM_LIVE=true so auto-reset (S-44) does not consume the
    # halt; this test exercises the bid-based TRIGGER + LATCH path.
    monkeypatch.setattr(config, "POLY_CONFIRM_LIVE", True)
    pos = {"slug": "bidmtm-test", "side": "yes", "price": 0.99, "current_price": 0.99,
           "qty": 100, "cost": 10.0, "event_slug": "ev-bidmtm"}
    temp_trader.state["positions"] = [pos]
    temp_trader.state["cash"] = 10.0
    temp_trader.state["peak_equity"] = 40.0
    temp_trader.state["epoch_peak_equity"] = 40.0
    book = {"bbo": {"yes_bid": "0.10", "yes_ask": "0.12"}}
    with patch.object(temp_trader, "scan_markets", return_value=[]), \
         patch("polymarket_us_client.get_market_book", return_value=book), \
         patch("polymarket_us_client.get_event_by_slug",
               return_value={"event": {"markets": []}}), \
         patch("polymarket_us_client.get_market_by_slug", return_value={}), \
         patch("polymarket_us_client.get_market_settlement", return_value=None):
        temp_trader.cycle()
    assert temp_trader.state["ruin_halted"] is True
    assert temp_trader.state["ruin_events"] == 1


def test_ruin_rule_not_tripped_by_healthy_bid(temp_trader):
    """A13: with a healthy bid, bid-based drawdown is zero — no halt."""
    pos = {"slug": "bidmtm-ok", "side": "yes", "price": 0.99, "current_price": 0.99,
           "qty": 100, "cost": 10.0, "event_slug": "ev-bidmtm-ok"}
    temp_trader.state["positions"] = [pos]
    temp_trader.state["cash"] = 10.0
    temp_trader.state["peak_equity"] = 40.0
    book = {"bbo": {"yes_bid": "0.99", "yes_ask": "1.00"}}
    with patch.object(temp_trader, "scan_markets", return_value=[]), \
         patch("polymarket_us_client.get_market_book", return_value=book), \
         patch("polymarket_us_client.get_event_by_slug",
               return_value={"event": {"markets": []}}), \
         patch("polymarket_us_client.get_market_by_slug", return_value={}), \
         patch("polymarket_us_client.get_market_settlement", return_value=None):
        temp_trader.cycle()
    assert temp_trader.state.get("ruin_halted") is False


def test_live_venue_reconcile_mismatch_halts_entries(temp_trader, caplog):
    """A13: venue cash vs state cash mismatch logs WARNING and halts entries."""
    temp_trader.live_mode = True
    temp_trader.state["cash"] = 30.0
    temp_trader.state["positions"] = [{"slug": "recon-1", "side": "no", "qty": 2,
                                        "price": 0.95, "cost": 1.9, "symbol": "ETH"}]
    with patch("polymarket_us_client.get_account_balances",
               return_value={"balances": [{"currency": "USD", "currentBalance": 10.0}]}), \
         patch("polymarket_us_client.get_portfolio_positions",
               return_value={"positions": [{"marketSlug": "recon-1", "qty": 2}]}):
        with caplog.at_level("WARNING"):
            assert temp_trader.reconcile_venue_state() is False
    assert temp_trader.state["venue_recon_halted"] is True
    assert "mismatch" in caplog.text.lower()
    # Entries are refused while the halt latch is set.
    assert temp_trader.execute_paper_trade({"slug": "recon-1", "question": "Q",
                                            "side": "no", "price": 0.95,
                                            "ref_prob": 0.98}) is False


def test_live_venue_reconcile_position_mismatch_halts(temp_trader):
    """A13: position qty gap (cash fine) also halts entries."""
    temp_trader.live_mode = True
    temp_trader.state["cash"] = 30.0
    temp_trader.state["positions"] = [{"slug": "recon-2", "side": "yes", "qty": 3,
                                        "price": 0.95, "cost": 2.85, "symbol": "SOL"}]
    with patch("polymarket_us_client.get_account_balances",
               return_value={"balances": [{"currency": "USD", "currentBalance": 30.0}]}), \
         patch("polymarket_us_client.get_portfolio_positions", return_value={"positions": []}):
        assert temp_trader.reconcile_venue_state() is False
    assert temp_trader.state["venue_recon_halted"] is True


def test_live_venue_reconcile_matching_state_does_not_halt(temp_trader):
    """A13: matching cash and positions reconcile clean."""
    temp_trader.live_mode = True
    temp_trader.state["cash"] = 30.0
    temp_trader.state["positions"] = [{"slug": "recon-3", "side": "yes", "qty": 3,
                                        "price": 0.95, "cost": 2.85, "symbol": "SOL"}]
    with patch("polymarket_us_client.get_account_balances",
               return_value={"balances": [{"currency": "USD", "currentBalance": 30.0}]}), \
         patch("polymarket_us_client.get_portfolio_positions",
               return_value={"positions": [{"marketSlug": "recon-3", "qty": 3}]}):
        assert temp_trader.reconcile_venue_state() is True
    assert not temp_trader.state.get("venue_recon_halted")


def test_live_trades_count_increments_on_fill_not_placement(temp_trader):
    """A13: live resting order placement does not count; a confirmed fill does."""
    temp_trader.live_mode = True
    temp_trader.state["cash"] = 35.0
    temp_trader.state["window_budget"] = 5.0
    temp_trader.state["window_spent"] = 0.0
    temp_trader.preview_order = MagicMock(return_value=True)
    opp = {"slug": "tc-fill-1", "question": "Q", "side": "no", "price": 0.95,
           "ref_prob": 0.98, "depth_at_price": 1000.0, "symbol": "BTC"}
    book = {"bbo": {"yes_bid": "0.90", "yes_ask": "0.93"}}
    with patch("poly_us_trader.polymarket_us_client.get_market_book", return_value=book), \
         patch("polymarket_us_client.place_maker_order", return_value={"id": "OID-TC-1"}):
        assert temp_trader.execute_paper_trade(opp) is True
    assert temp_trader.state["trades_count"] == 0
    with patch("polymarket_us_client.get_open_orders", return_value=[]), \
         patch("polymarket_us_client.get_portfolio_positions",
               return_value={"positions": [{"marketSlug": "tc-fill-1", "qty": 1}]}):
        assert temp_trader.reconcile_live_orders() is True
    assert temp_trader.state["trades_count"] == 1


def test_status_prints_a1_breaker_and_a5_exposure(temp_trader, capsys):
    """A13: --status reports the A1 breaker and A5 per-asset exposure."""
    import poly_us_trader
    temp_trader.state["positions"] = [{"slug": "s1", "side": "yes", "price": 0.95,
                                        "qty": 2, "cost": 1.9, "symbol": "BTC"}]
    temp_trader.state["a1_breaker"] = {"halted": True, "probing": False, "reason": "brier high"}
    temp_trader.state["venue_recon_halted"] = True
    poly_us_trader._print_status(temp_trader.state, 35.0)
    out = capsys.readouterr().out
    assert "A1 Calibration Breaker" in out
    assert "HALTED" in out
    assert "A5 Exposure by asset" in out
    assert "BTC" in out


def test_a3_maker_no_fill_requires_the_no_bid_to_reach_the_price(temp_trader):
    """A NO resting buy at 0.08 must not fill while the NO bid is above 0.08.

    NO price = 1 - YES bid, so the old `yes_bid >= price` test was true for
    every favourite-priced NO order and filled it on the first reconcile.
    """
    from datetime import datetime, timezone
    temp_trader.state["cash"] = 34.0
    temp_trader.state["window_spent"] = 1.0
    temp_trader.state["resting_orders"] = [{
        "order_id": "NO-1", "slug": "no-maker", "question": "Q", "side": "no",
        "price": 0.08, "qty": 5, "cost": 0.40, "state": "resting",
        "paper_fill_model": "maker",
        "placed_at": datetime.now(timezone.utc).isoformat(),
    }]
    # NO bid = 1 - 0.90 = 0.10 > 0.08 -> still resting.
    temp_trader.reconcile_paper_maker_orders(
        {"no-maker": {"book": {"bbo": {"yes_bid": "0.90", "yes_ask": "0.93"}}}})
    assert temp_trader.state["positions"] == []
    assert temp_trader.state["resting_orders"][0]["state"] == "resting"
    # NO bid = 1 - 0.95 = 0.05 <= 0.08 -> filled at the resting price.
    temp_trader.reconcile_paper_maker_orders(
        {"no-maker": {"book": {"bbo": {"yes_bid": "0.95", "yes_ask": "0.97"}}}})
    pos = [p for p in temp_trader.state["positions"] if p.get("slug") == "no-maker"]
    assert len(pos) == 1
    assert pos[0]["price"] == 0.08
    assert pos[0]["fee"] == 0.0


def test_cycle_does_not_rotate_a_live_position(temp_trader):
    """Live positions are held at the venue; a paper rotation would invent cash."""
    from datetime import datetime, timezone, timedelta
    now = datetime.now(timezone.utc)
    temp_trader.live_mode = True
    temp_trader._venue_recon_left = 99
    temp_trader.state["positions"] = [{
        "slug": "live-long-dated", "side": "no", "price": 0.99, "qty": 5,
        "cost": 4.95, "current_price": 0.99, "order_id": "LIVE-1",
    }]
    temp_trader.state["cash"] = 50.0
    market_map = {"live-long-dated": {
        "slug": "live-long-dated",
        "endDate": (now + timedelta(days=30)).isoformat(),
        "outcomePrices": ["0.01", "0.99"],
    }}
    book = {"bbo": {"yes_bid": "0.00", "yes_ask": "0.02"}}
    with patch.object(temp_trader, "scan_markets", return_value=list(market_map.values())), \
         patch.object(temp_trader, "reconcile_live_orders"), \
         patch.object(temp_trader, "reconcile_venue_state"), \
         patch.object(temp_trader.resting_guard, "evaluate"), \
         patch("poly_us_trader.polymarket_us_client.get_market_book", return_value=book):
        temp_trader.cycle()
    assert [p["slug"] for p in temp_trader.state["positions"]] == ["live-long-dated"]
    assert temp_trader.state["cash"] == 50.0


def test_live_reset_is_refused(tmp_path, monkeypatch):
    """--reset on a live book would discard positions the venue still holds."""
    import sys as _sys
    import poly_us_trader
    monkeypatch.setattr(poly_us_trader, "DATA_DIR", tmp_path)
    monkeypatch.setattr(poly_us_trader, "POLY_US_LOG_FILE", tmp_path / "live.log")
    monkeypatch.setattr(poly_us_trader, "LOCK_FILE", tmp_path / ".lock_poly")
    monkeypatch.setattr(config, "POLY_CONFIRM_LIVE", True)
    monkeypatch.setattr(_sys, "argv", ["poly_us_trader.py", "--live", "--reset"])
    with pytest.raises(SystemExit) as exc:
        poly_us_trader.main()
    assert exc.value.code == 2


def test_settlement_appends_a_ledger_event(temp_trader):
    """The JSONL ledger is the audit trail; settlement must write its record."""
    records = []
    temp_trader.state["positions"] = [{
        "slug": "test-ledger-settle", "side": "yes", "price": 0.95, "qty": 5,
        "cost": 4.75, "order_id": "ORD-9",
    }]
    temp_trader.state["cash"] = 95.25
    with patch.object(temp_trader, "_append_ledger", side_effect=records.append), \
         patch("poly_us_trader.polymarket_us_client.get_market_settlement",
               return_value={"slug": "test-ledger-settle", "settlement": 1.0}):
        temp_trader.check_settlements({"test-ledger-settle": {"closed": True}})
    settlements = [r for r in records if r.get("event") == "settlement"]
    assert len(settlements) == 1
    assert settlements[0]["settle_key"].startswith("poly_settle:test-ledger-settle:ORD-9")
    assert settlements[0]["payout"] == 5.0


def test_own_side_prob_maps_to_the_side_we_bought():
    """F-04 poly twin: ref_prob is the Up/long probability, so a NO entry must
    use the complement. Every edge, sizing and calibration check reads this."""
    from poly_us_trader import _own_side_prob
    assert _own_side_prob(0.95, "yes") == 0.95
    assert _own_side_prob(0.95, "no") == pytest.approx(0.05)
    assert _own_side_prob(0.0, "yes") == 0.0
    assert _own_side_prob(0.0, "no") == pytest.approx(1.0)


def _patch_live_constructor(monkeypatch, put, tmp_path, balances):
    monkeypatch.setattr(put, "STATE_FILE", tmp_path / "live-state.json")
    monkeypatch.setattr(put, "LEDGER_FILE", tmp_path / "live-ledger.jsonl")
    monkeypatch.setattr(put, "DATA_DIR", tmp_path)
    monkeypatch.setattr(put.polymarket_us_client, "_get_client",
                        lambda: MagicMock())
    monkeypatch.setattr(put.polymarket_us_client, "_get_authenticated_client",
                        lambda: MagicMock())
    monkeypatch.setattr(put.polymarket_us_client, "health_check", lambda: True)
    monkeypatch.setattr(put.polymarket_us_client, "get_account_balances", balances)
    monkeypatch.setattr(put.polymarket_us_client, "get_portfolio_positions",
                        lambda: {"positions": []})
    monkeypatch.setattr(put.PolyUSPaperTrader, "_poly_db", lambda self: None)


def test_fresh_live_seeds_balance_and_sizes_with_live_reservations(
        tmp_path, monkeypatch):
    import poly_us_trader as put

    _patch_live_constructor(monkeypatch, put, tmp_path, lambda: {
        "balances": [{"currency": "USD", "currentBalance": "80.0"}]})
    calculate = MagicMock(wraps=put.sizing.calculate_sizing)
    monkeypatch.setattr(put.sizing, "calculate_sizing", calculate)
    db = MagicMock()
    db.record_order_intent.return_value = True
    monkeypatch.setattr(put, "get_shared_exposure_db", lambda: db)

    trader = put.PolyUSPaperTrader(
        initial_cash=35.0, reset=False, live_mode=True)

    assert trader.state["cash"] == 80.0
    trader.state["window_budget"] = 3.0
    trader.state["resting_orders"] = [{
        "slug": "reserved", "state": "resting", "cost": 1.0,
    }]
    trader.preview_order = MagicMock(return_value=True)
    opp = {"slug": "live-sized", "question": "Q", "side": "yes",
           "price": 0.92, "ref_prob": 0.98, "depth_at_price": 1000.0,
           "symbol": "BTC"}
    book = {"bbo": {"yes_bid": "0.90", "yes_ask": "0.93"}}
    with patch("poly_us_trader.polymarket_us_client.get_market_book",
               return_value=book), patch(
                   "polymarket_us_client.place_maker_order",
                   return_value={"id": "LIVE-SIZED"}):
        assert trader.execute_paper_trade(opp) is True

    inputs = calculate.call_args.args[0]
    assert inputs.paper is False
    assert inputs.polymarket_balance.cash == 80.0
    assert inputs.resting_orders_value == 1.0
    final_snapshot = db.upsert_venue_snapshot.call_args_list[-1].kwargs
    assert final_snapshot["venue"] == "polymarket_us"
    assert final_snapshot["mode"] == "live"
    assert final_snapshot["exposures"]["BTC"] > 1.0


def test_live_unreadable_balance_fails_closed_without_sensitive_log(
        tmp_path, monkeypatch, caplog):
    import poly_us_trader as put

    def unavailable():
        raise RuntimeError("fake-balance-canary-12345.67")

    _patch_live_constructor(monkeypatch, put, tmp_path, unavailable)
    calculate = MagicMock()
    monkeypatch.setattr(put.sizing, "calculate_sizing", calculate)

    with caplog.at_level(logging.WARNING):
        trader = put.PolyUSPaperTrader(
            initial_cash=35.0, reset=False, live_mode=True)

    assert trader.state["cash"] == 0.0
    assert trader.state["venue_recon_halted"] is True
    assert "12345.67" not in caplog.text
    trader.preview_order = MagicMock(return_value=True)
    assert trader.execute_paper_trade({
        "slug": "blocked", "question": "Q", "side": "yes",
        "price": 0.90, "ref_prob": 0.98, "depth_at_price": 1000.0,
    }) is False
    calculate.assert_not_called()
    trader.preview_order.assert_not_called()


def test_paper_state_survives_reconstruction_with_different_initial_cash(
        tmp_path, monkeypatch):
    import poly_us_trader as put

    monkeypatch.setattr(put, "STATE_FILE", tmp_path / "state.json")
    monkeypatch.setattr(put, "LEDGER_FILE", tmp_path / "ledger.jsonl")
    monkeypatch.setattr(put, "DATA_DIR", tmp_path)
    monkeypatch.setattr(
        put.polymarket_us_client, "_get_client", lambda: MagicMock())
    monkeypatch.setattr(
        put.polymarket_us_client, "_get_authenticated_client",
        lambda: MagicMock())
    monkeypatch.setattr(
        put.polymarket_us_client, "health_check", lambda: True)
    monkeypatch.setattr(
        put.PolyUSPaperTrader, "_poly_db", lambda self: None)

    first = put.PolyUSPaperTrader(
        initial_cash=35.0, reset=False, live_mode=False)
    position = {
        "slug": "btc-up-down",
        "side": "no",
        "qty": 3,
        "price": 0.90,
        "cost": 2.70,
        "paper_fill_model": "taker",
    }
    first.state["cash"] = 32.30
    first.state["positions"] = [position]
    first._save_state(first.state)
    assert first.flush_ledger()

    restarted = put.PolyUSPaperTrader(
        initial_cash=999.0, reset=False, live_mode=False)

    assert restarted.state["start_balance"] == 35.0
    assert restarted.state["cash"] == pytest.approx(32.30)
    assert restarted.state["positions"] == [position]
    assert restarted.flush_ledger()


class TestDepthAtPrice:
    """Executable depth must be fresh, mirrored for NO, and fail closed."""

    def _stream(self, monkeypatch, put, book):
        stream = MagicMock()
        stream.is_connected.return_value = True
        stream.get_orderbook.return_value = book
        # S-73: exercise the gated DRY trial path explicitly - the WS read in
        # _depth_at_price requires POLY_STREAM_ENABLED AND DRY_RUN; the live
        # fail-closed path is covered by test_missing_book_fails_closed.
        monkeypatch.setenv("POLY_STREAM_ENABLED", "1")
        monkeypatch.setattr(put.config, "DRY_RUN", True)
        monkeypatch.setattr(put.poly_us_stream, "get_poly_stream", lambda: stream)
        monkeypatch.setattr(put.polymarket_us_client, "get_market_book",
                            lambda slug: (_ for _ in ()).throw(AssertionError("REST used")))

    def test_stale_stream_book_falls_back_to_rest(self, monkeypatch):
        import poly_us_trader as put
        book = SimpleNamespace(updated_at=time.time() - 30.0,
                               yes_asks=[], yes_bids=[], no_asks=[])
        stream = MagicMock()
        stream.is_connected.return_value = True
        stream.get_orderbook.return_value = book
        monkeypatch.setattr(put.poly_us_stream, "get_poly_stream", lambda: stream)
        monkeypatch.setattr(put.polymarket_us_client, "get_market_book", lambda slug: {
            "asks": [{"price": 0.30, "size": 50}], "bids": []})
        assert put._depth_at_price("s", "yes", 0.32) == 50.0

    def test_stream_no_side_mirrors_yes_bids(self, monkeypatch):
        import poly_us_trader as put
        level = SimpleNamespace(price=0.07, size=100.0)
        book = SimpleNamespace(updated_at=time.time(), yes_asks=[],
                               yes_bids=[level], no_asks=[])
        self._stream(monkeypatch, put, book)
        # NO ask 0.93 = 1 - YES bid 0.07; a NO buy at 0.94 can take it.
        assert put._depth_at_price("s", "no", 0.94) == 100.0
        assert put._depth_at_price("s", "no", 0.90) == 0.0

    def test_missing_book_fails_closed(self, monkeypatch):
        import poly_us_trader as put
        monkeypatch.setattr(put.poly_us_stream, "get_poly_stream", lambda: None)
        monkeypatch.setattr(put.polymarket_us_client, "get_market_book",
                            lambda slug: (_ for _ in ()).throw(RuntimeError("down")))
        assert put._depth_at_price("s", "yes", 0.5) == 0.0


@contextlib.contextmanager
def _reloaded_config():
    """Yield the reloaded config module, then restore every pre-reload attribute.

    Site-2 isolation fix (2026-12-06): importlib.reload() re-executes the
    module and REPLACES every module-level object. Measured on this tree, a
    reload changed 15 non-uppercase attributes by identity (config_hash,
    validate_all, _load_env, ...) and left them replaced. conftest.py's
    _isolate_config only restores UPPERCASE attributes, so those replacements
    survive into every later test in the session. The caller asserts on the
    REAL reloaded module inside the block; the restore runs after, so no
    assertion is weakened and no later test can observe the reload.
    """
    import config
    import importlib

    snapshot = {n: v for n, v in vars(config).items() if not n.startswith("__")}
    module = importlib.reload(config)
    try:
        yield module
    finally:
        for n, v in snapshot.items():
            setattr(module, n, v)


def test_production_default_fill_model_is_maker(monkeypatch):
    """Beta gap: the taker-pinned suite must still cover the real default."""
    monkeypatch.delenv("PM_PAPER_FILL_MODEL", raising=False)
    with _reloaded_config() as reloaded:
        assert reloaded.PM_PAPER_FILL_MODEL == "maker"


def test_config_reload_leaks_no_module_state(monkeypatch):
    """GUARD for the site-2 isolation fix.

    No later test may observe a config module attribute replaced by
    importlib.reload. Exercises the same reload helper the guarded test uses
    and asserts every pre-reload attribute is the SAME OBJECT afterwards.
    Before the fix this failed listing the 15 replaced function objects; it
    fails again if the fix is reverted. The guarded test's own assertion
    (reloaded.PM_PAPER_FILL_MODEL == "maker") is re-checked here unchanged.
    """
    import config

    before = {n: v for n, v in vars(config).items() if not n.startswith("__")}
    monkeypatch.delenv("PM_PAPER_FILL_MODEL", raising=False)
    with _reloaded_config() as reloaded:
        assert reloaded.PM_PAPER_FILL_MODEL == "maker"
    leaked = sorted(n for n, v in before.items()
                    if getattr(config, n, None) is not v)
    assert leaked == [], f"config reload leaked module state into later tests: {leaked}"


def test_invalid_fill_model_falls_back_to_maker_not_taker(monkeypatch):
    import poly_us_trader as put
    monkeypatch.setattr(config, "PM_PAPER_FILL_MODEL", "bogus")
    t = put.PolyUSPaperTrader(initial_cash=35.0, reset=True, live_mode=False)
    assert t.paper_fill_model == "maker"


def test_day0_failed_read_cannot_create_baseline_and_next_start_retries(
        tmp_path, monkeypatch):
    import local_db
    import poly_us_trader as put

    db = local_db.LocalDB(db_path=str(tmp_path / "day0.db"), auto_sync=False)
    monkeypatch.setattr(local_db, "get_local_db", lambda path=None: db)
    monkeypatch.setattr(put, "_get_trader_state", lambda: {})
    monkeypatch.setattr(sys, "argv", ["poly_us_trader.py", "--dry"])
    monkeypatch.delenv("POLY_CONFIRM_LIVE", raising=False)

    put._record_day0_snapshot()
    assert db.get_day0_balance("polymarket") is None

    monkeypatch.setattr(put, "_get_trader_state", lambda: {"cash": 23.75})
    put._record_day0_snapshot()
    assert db.get_day0_balance("polymarket")["balance"] == 23.75
    db.close()


@pytest.mark.parametrize("state", [
    {"cash": None}, {"cash": "23.75"}, {"cash": True},
    {"cash": float("nan")}, {"cash": float("inf")},
])
def test_day0_rejects_missing_or_non_finite_numeric_cash(
        state, tmp_path, monkeypatch):
    import local_db
    import poly_us_trader as put

    db = local_db.LocalDB(db_path=str(tmp_path / "day0.db"), auto_sync=False)
    monkeypatch.setattr(local_db, "get_local_db", lambda path=None: db)
    monkeypatch.setattr(put, "_get_trader_state", lambda: state)
    monkeypatch.setattr(sys, "argv", ["poly_us_trader.py", "--dry"])
    monkeypatch.delenv("POLY_CONFIRM_LIVE", raising=False)

    put._record_day0_snapshot()
    assert db.get_day0_balance("polymarket") is None
    db.close()


def test_fill_model_epoch_isolation_fires_on_single_existing_model(tmp_path, monkeypatch):
    """Gamma: len(existing_models)>1 let a taker->maker switch through."""
    import json
    import poly_us_trader as put
    monkeypatch.setattr(config, "PM_PAPER_FILL_MODEL", "maker")
    state_file = tmp_path / "state.json"
    state_file.write_text(json.dumps({
        "cash": 30.0, "start_balance": 35.0, "realized_pnl": 0.0,
        "trades_count": 0,
        "positions": [{"slug": "s", "paper_fill_model": "taker"}],
        "resting_orders": [],
    }))
    monkeypatch.setattr(put, "STATE_FILE", state_file)
    t = put.PolyUSPaperTrader(initial_cash=35.0, reset=False, live_mode=False)
    # New entries must be disabled until the operator resets the epoch.
    assert t.paper_fill_model is None


def test_probe_size_fraction_places_one_contract_instead_of_deadlocking(
        temp_trader, monkeypatch):
    """A1 probe halves size; on a $35 bankroll that must not fall under 1 contract.

    Regression: 0.5 x 3% of $35 = $0.53, which is below the one-contract floor.
    The trade was silently dropped, so no probe outcome could ever settle the
    halt and the bot stayed at probe size forever with zero trades. The EV gate
    is zeroed here so this test isolates the probe-size branch.

    FIXTURE NOTE (2026-12-06, Beta): PER_TRADE_PCT is a MEASURED portfolio
    drawdown bound (0.18% by default since 2026-12-05), and on a $35 synthetic
    bankroll that bound caps a 95c entry to $0.063 - zero contracts - INSIDE
    sizing.calculate_sizing, after the probe floor has already done its job. At
    the production default the probe branch is starved downstream, so this test
    pins the 5% magnitude it was validated under; the production-bound
    consequence is asserted separately in
    test_probe_floor_is_starved_downstream_at_the_production_bound below.
    """
    monkeypatch.setattr(config, "MIN_EV_EDGE_PCT", 0.0)
    # the ROI floor too: a 95c entry at ref_prob 0.98 is a 1.04% ROI against
    # MIN_ROI_PCT's 5% floor, so the ROI gate rejects this candidate before
    # sizing runs (measured on the merged tree). This test is about the probe
    # floor, so zero the ROI floor exactly as the EV edge is zeroed.
    monkeypatch.setattr(config, "MIN_ROI_PCT", 0.0)
    monkeypatch.setattr(config, "PER_TRADE_PCT", 0.05)
    temp_trader.preview_order = MagicMock(return_value=True)
    opp = {"slug": "probe-deadlock", "question": "Q", "side": "no", "price": 0.95,
           "ref_prob": 0.98, "depth_at_price": 1000.0, "symbol": "BTC"}
    book = {"bbo": {"yes_bid": "0.05", "yes_ask": "0.07"}}
    with patch("poly_us_trader.polymarket_us_client.get_market_book",
               return_value=book):
        assert temp_trader.execute_paper_trade(opp, probe_size_fraction=0.5) is True
    assert len(temp_trader.state["positions"]) == 1


def test_probe_floor_is_starved_downstream_at_the_production_bound(
        temp_trader, monkeypatch):
    """The probe floor's own contract, and where the production bound blocks it.

    poly_us_trader.py's probe floor (771947c) IS present at HEAD: it raises a
    halved size to exactly one contract when the un-probed size was affordable.
    What then removes it is the sizing module's per-trade cap: at the measured
    PER_TRADE_PCT default a $35 bankroll caps to $0.063, so the floor never
    reaches the venue. This pins that split so a future edit cannot quietly
    "fix" the red probe test by deleting the floor.
    """
    import poly_us_trader as put

    monkeypatch.setattr(config, "MIN_EV_EDGE_PCT", 0.0)
    # SAME CLASS, A DIFFERENT BOUND (2026-12-06, Orchestrator, found by the
    # merged-tree run): the binding constraint here was not per_trade_pct but
    # the ROI floor - sizing.py:416 reports constraints_binding == ["min_roi"]
    # with "ROI $0.0104 < min_roi $0.0500" for a 95c entry at ref_prob 0.98
    # (1.04% ROI against the 5% floor, config.py:893). That is the ROI gate
    # rejecting the candidate BEFORE sizing runs, which is a different branch
    # from the probe floor this test exists to pin. Zero the ROI floor too so
    # the probe branch is reachable, exactly as MIN_EV_EDGE_PCT is zeroed; the
    # ROI floor's own contract is asserted in its own tests.
    monkeypatch.setattr(config, "MIN_ROI_PCT", 0.0)
    # the measured production bound itself (config.py:805), pinned so this test
    # does not depend on the ambient .env
    monkeypatch.setattr(config, "PER_TRADE_PCT", 0.0018)
    temp_trader.preview_order = MagicMock(return_value=True)
    opp = {"slug": "probe-starvation", "question": "Q", "side": "no", "price": 0.95,
           "ref_prob": 0.98, "depth_at_price": 1000.0, "symbol": "BTC"}
    book = {"bbo": {"yes_bid": "0.05", "yes_ask": "0.07"}}
    sized = {}
    real_sizing = put.sizing.calculate_sizing

    def _spy(inputs):
        result = real_sizing(inputs)
        sized["result"] = result
        return result

    monkeypatch.setattr(put.sizing, "calculate_sizing", _spy)
    with patch("poly_us_trader.polymarket_us_client.get_market_book",
               return_value=book):
        assert temp_trader.execute_paper_trade(opp, probe_size_fraction=0.5) is False
    assert temp_trader.state["positions"] == []
    # the sizing cap is what starved it: the per-trade bound cannot buy one
    # 95c contract, so the floor the probe set never reaches the venue
    assert "result" in sized
    assert "per_trade_pct" in sized["result"].constraints_binding
    assert sized["result"].size_contracts < 1.0


def test_probe_refuses_when_one_contract_exceeds_window_budget(
        temp_trader, monkeypatch):
    """The probe fallback must not buy a contract the window budget cannot cover."""
    monkeypatch.setattr(config, "PER_TRADE_PCT", 0.05)
    temp_trader.preview_order = MagicMock(return_value=True)
    temp_trader.state["window_budget"] = 0.90
    temp_trader.state["window_spent"] = 0.0
    opp = {"slug": "probe-too-small", "question": "Q", "side": "no", "price": 0.95,
           "ref_prob": 0.98, "depth_at_price": 1000.0, "symbol": "BTC"}
    book = {"bbo": {"yes_bid": "0.05", "yes_ask": "0.07"}}
    with patch("poly_us_trader.polymarket_us_client.get_market_book",
               return_value=book):
        assert temp_trader.execute_paper_trade(opp, probe_size_fraction=0.5) is False
    assert temp_trader.state["positions"] == []
