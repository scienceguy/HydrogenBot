"""F-01: the displayed-quote fallback path gets an honest ref_prob.

MEASURED on the live unit (2026-12-06, 24h window): the poly unit emitted 1,546
candidates whose ref_prob was absent, so the A2 fill-price re-check read 0.0000
and refused every one of them by construction (net_edge = (0 - fill) * 100).
The primary, BBO-backed path already carried ref_prob; only the fallback did not.

Two directions are pinned here:

1. fails-before/passes-after: a fallback candidate (cv_edge present, edge below
   the crossvenue hurdle, so control falls through) now carries the MODEL's
   probability for its own side, and a market no model can score is refused at
   the source instead of emitting a candidate priced at probability zero.
2. the regression pin: the PRIMARY (BBO-backed) path keeps every value it had -
   source, price, ref_prob, edge, dict shape. That test is what stops a future
   reader from mistaking this fix for a loosening.
"""

from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, patch

import pytest

pytest.importorskip("polymarket_us")

import config  # noqa: E402
import poly_us_trader  # noqa: E402
from poly_us_trader import PolyUSPaperTrader  # noqa: E402


@pytest.fixture
def temp_trader(tmp_path, monkeypatch):
    """The poly suite's proven fixture (tests/test_poly_us_trader.py:temp_trader)."""
    state_file = tmp_path / "state.json"
    ledger_file = tmp_path / "ledger.jsonl"
    db = MagicMock()
    db.reconcile_correlated_reservations.return_value = []
    db.upsert_venue_snapshot.return_value = True
    db.record_order_intent.return_value = True
    db.confirm_order_intent.return_value = True
    monkeypatch.setattr("poly_us_trader.get_shared_exposure_db", lambda: db)
    with patch("poly_us_trader.STATE_FILE", state_file), \
         patch("poly_us_trader.LEDGER_FILE", ledger_file):
        trader = PolyUSPaperTrader(initial_cash=35.0, reset=True)
        yield trader


@pytest.fixture(autouse=True)
def _fixture_defaults(monkeypatch):
    monkeypatch.setattr(config, "PM_PAPER_FILL_MODEL", "taker")
    monkeypatch.setattr(config, "NO_ONLY", False)


def _market(end_hours=2, long_p="0.85", short_p="0.15"):
    end = (datetime.now(timezone.utc) + timedelta(hours=end_hours)).isoformat()
    return {
        "slug": "btc-fallback-prob",
        "question": "Will BTC exceed strike?",
        "outcomePrices": [long_p, short_p],
        "assetPriceTerms": {
            "asset": {"symbol": "BTC"},
            "strike": {"value": 100000},
            "windowEnd": end,
        },
    }


def _below_hurdle_cv_edge():
    """cv_edge present, but its 0.1c edge is below the crossvenue hurdle, so
    evaluate_opportunity falls through to the displayed-quote fallback branch."""
    return {
        "best_edge_cents": 0.1,
        "ref_prob": 0.97,
        "best_price": 0.85,
        "best_side": "yes",
        "spot": 100000.0,
        "strike": 100000,
        "vol": 1.25,
    }


def test_fallback_carries_the_models_own_ref_prob(temp_trader, monkeypatch):
    """F-01 part 1: the fallback's ref_prob is the model's number, not zero."""
    monkeypatch.setattr(config, "PM_ALLOW_UNMODELLED", False)
    temp_trader.adjusted_min_z = 0.0
    with patch("poly_us_trader.crossvenue_edge.evaluate_crossvenue_edge",
               return_value=_below_hurdle_cv_edge()), \
         patch("poly_us_trader.crossvenue_edge.get_cached_spot",
               return_value=100000.0), \
         patch("poly_us_trader._depth_at_price", return_value=10.0):
        opp = temp_trader.evaluate_opportunity(_market())

    assert opp is not None
    assert opp["source"] == "fallback"
    assert opp["side"] == "yes"
    assert opp["price"] == 0.85
    assert opp["depth_at_price"] == 10.0
    assert opp["ref_prob"] == pytest.approx(0.97)
    # The A2 arithmetic that used to be (0 - fill) * 100 now sees a real margin.
    assert (opp["ref_prob"] - 0.85) * 100.0 == pytest.approx(12.0)


def test_fallback_ref_prob_maps_to_the_chosen_side(temp_trader, monkeypatch):
    """F-01 part 1b: a displayed NO favourite gets the model's NO probability."""
    monkeypatch.setattr(config, "PM_ALLOW_UNMODELLED", False)
    temp_trader.adjusted_min_z = 0.0
    with patch("poly_us_trader.crossvenue_edge.evaluate_crossvenue_edge",
               return_value=_below_hurdle_cv_edge()), \
         patch("poly_us_trader.crossvenue_edge.get_cached_spot",
               return_value=100000.0), \
         patch("poly_us_trader._depth_at_price", return_value=10.0):
        opp = temp_trader.evaluate_opportunity(_market(long_p="0.15",
                                                      short_p="0.85"))

    assert opp is not None
    assert opp["side"] == "no"
    assert opp["price"] == 0.85
    assert opp["depth_at_price"] == 10.0
    assert opp["ref_prob"] == pytest.approx(0.03)  # 1 - 0.97, our side only


def test_primary_bbo_backed_path_is_unchanged(temp_trader, monkeypatch):
    """F-01 part 3: the regression pin on the BBO-backed branch."""
    monkeypatch.setattr(config, "PM_ALLOW_UNMODELLED", False)
    temp_trader.adjusted_min_z = 0.0
    cv_edge = {
        "best_edge_cents": 10.0,
        "ref_prob": 0.99,
        "best_price": 0.85,
        "best_side": "yes",
        "spot": 130000.0,
        "strike": 100000,
        "vol": 1.25,
    }
    with patch("poly_us_trader.crossvenue_edge.evaluate_crossvenue_edge",
               return_value=cv_edge), \
         patch("poly_us_trader.crossvenue_edge.get_cached_spot",
               return_value=130000.0):
        opp = temp_trader.evaluate_opportunity(_market())

    assert opp is not None
    assert opp["source"] == "crossvenue"
    assert opp["price"] == 0.85
    assert opp["ref_prob"] == pytest.approx(0.99)  # side_prob, not the raw Up/long
    assert opp["cross_edge_cents"] == 10.0

def test_unmodelled_flag_on_lets_the_market_proceed_with_no_model_number(
        temp_trader, monkeypatch):
    """The policy this fix must NOT override: PM_ALLOW_UNMODELLED=true lets an
    unscoreable market through, carrying no model probability rather than a
    zero dressed as one. A2 then refuses it on that basis downstream."""
    monkeypatch.setattr(config, "PM_ALLOW_UNMODELLED", True)
    market = {
        "slug": "soccer-final-winner",
        "question": "Will the favourite win?",
        "category": "sports",
        "outcomePrices": ["0.85", "0.15"],
        "endDate": (datetime.now(timezone.utc) + timedelta(hours=2)).isoformat(),
    }
    with patch("poly_us_trader.crossvenue_edge.evaluate_crossvenue_edge",
               return_value=None), \
         patch("poly_us_trader._depth_at_price", return_value=10.0):
        opp = temp_trader.evaluate_opportunity(market)

    assert opp is not None, "the PM_ALLOW_UNMODELLED policy was overridden"
    assert opp["source"] == "fallback"
    assert opp["depth_at_price"] == 10.0
    assert opp["ref_prob"] is None, "no model number must never be imputed as zero"
