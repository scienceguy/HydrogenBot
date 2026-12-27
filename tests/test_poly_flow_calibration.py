"""Poly US dry-run flow calibration tests.

Pins the Beta lane's single-knob dry-run calibration: expanding slug-based
symbol resolution so previously-unmodelled Poly markets (XRP, BNB, DOGE,
GOLD, SILVER, WTI, NATGAS) resolve their asset and flow through ALL existing
gates unchanged. No safety gate is relaxed; no dry-run-only branches.

Does NOT edit config.py (Omicron owns it). Uses existing config attrs and
module constants only. 100% dry/live parity - every code path is shared.

Covers:
  1. Slug-based symbol resolution now covers XRP/BNB/DOGE/GOLD/SILVER/WTI/
     NATGAS (previously only BTC/ETH/SOL), so previously-unmodelled markets
     score through the normal spot/vol/edge/cushion path.
  2. Unknown/unresolvable asset stays unmodelled (no spot -> unmodelled).
  3. Safety gates remain fail-closed: unreadable book, ruin halt,
     daily-loss halt, zero depth all still refuse entries.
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
    """Proven poly-suite fixture (tests/test_poly_fallback_ref_prob.py)."""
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


def _market(slug, end_hours=2, long_p="0.87", short_p="0.13", symbol=None):
    end = (datetime.now(timezone.utc) + timedelta(hours=end_hours)).isoformat()
    terms_asset = {"symbol": symbol} if symbol else {}
    return {
        "slug": slug,
        "question": f"Will {slug} exceed strike?",
        "outcomePrices": [long_p, short_p],
        "assetPriceTerms": {
            "asset": terms_asset,
            "strike": {"value": 100000},
            "windowEnd": end,
        },
    }


# Task 1: symbol resolution expansion (single isolated knob)

@pytest.mark.parametrize("slug,expected_symbol", [
    ("cpcxrp-xrp-updown-1h-2026-12-27-1100z", "XRP"),
    ("cpcbnb-bnb-updown-1h-2026-12-27-1100z", "BNB"),
    ("cpcdoge-doge-updown-1h-2026-12-27-1100z", "DOGE"),
    ("cpcgold-gold-updown-1h-2026-12-27-1100z", "GOLD"),
    ("cpcsilver-silver-updown-1h-2026-12-27-1100z", "SILVER"),
    ("cpcwti-wti-updown-1h-2026-12-27-1100z", "WTI"),
    ("cpcnatgas-natgas-updown-1h-2026-12-27-1100z", "NATGAS"),
])
def test_slug_symbol_resolution_covers_new_assets(temp_trader, monkeypatch,
                                                  slug, expected_symbol):
    """Previously only BTC/ETH/SOL resolved via slug; XRP/BNB/DOGE/etc. were
    unmodelled (no spot). Now each slug resolves its asset symbol."""
    static = temp_trader._slug_static(slug, _market(slug, symbol=None))
    assert static["symbol"] == expected_symbol


def test_unknown_asset_stays_unmodelled(temp_trader, monkeypatch):
    """An unresolvable asset (no terms.symbol, no known slug token) yields
    empty symbol -> no spot -> unmodelled -> evaluate_opportunity returns None."""
    monkeypatch.setattr(config, "PM_ALLOW_UNMODELLED", False)
    temp_trader.adjusted_min_z = 0.0
    market = _market("cpcxyz-xyz-updown-1h-2026-12-27-1100z", symbol=None)
    with patch("poly_us_trader.crossvenue_edge.evaluate_crossvenue_edge",
               return_value=None), \
         patch("poly_us_trader.crossvenue_edge.get_cached_spot",
               return_value=None):
        opp = temp_trader.evaluate_opportunity(market)
    assert opp is None


# Task 3: safety gates stay fail-closed

def test_unreadable_book_refuses_entry(temp_trader, monkeypatch):
    """A2: unreadable book -> execute_paper_trade returns False (no fallback
    to displayed mark). Book unreadable is a safety gate, never bypassed."""
    monkeypatch.setattr(config, "PM_PAPER_FILL_MODEL", "taker")
    temp_trader.live_mode = False
    opp = {
        "slug": "cpcxrp-xrp-updown-1h-2026-12-27-1100z",
        "side": "yes",
        "price": 0.87,
        "ref_prob": 0.90,
        "symbol": "XRP",
        "depth_at_price": 10.0,
    }
    with patch("poly_us_trader._bbo_for_slug", return_value=(None, None)):
        result = temp_trader.execute_paper_trade(opp)
    assert result is False


def test_ruin_halt_refuses_entry(temp_trader, monkeypatch):
    """Ruin halt (R4) is fail-closed: no new entries until manual --reset."""
    temp_trader.state["ruin_halted"] = True
    opp = {"slug": "cpcxrp-xrp-updown-1h-2026-12-27-1100z", "side": "yes", "price": 0.87}
    assert temp_trader.execute_paper_trade(opp) is False


def test_daily_loss_halt_refuses_entry(temp_trader, monkeypatch):
    """Daily realized loss halt (R3) is fail-closed."""
    monkeypatch.setattr(temp_trader, "_daily_loss_halted", lambda: True)
    opp = {"slug": "cpcxrp-xrp-updown-1h-2026-12-27-1100z", "side": "yes", "price": 0.87}
    assert temp_trader.execute_paper_trade(opp) is False


def test_no_depth_refuses_entry(temp_trader, monkeypatch):
    """No executable depth (depth_at_price <= 0) refuses entry - never force
    trades on zero depth."""
    temp_trader.live_mode = False
    opp = {
        "slug": "cpcxrp-xrp-updown-1h-2026-12-27-1100z",
        "side": "yes",
        "price": 0.87,
        "ref_prob": 0.90,
        "symbol": "XRP",
        "depth_at_price": 0.0,
    }
    result = temp_trader.execute_paper_trade(opp)
    assert result is False
