"""Tests for S-5: the strike-cushion prune of the Polymarket US ladder.

WHY THESE TESTS EXIST (measured, 2026-12-06, from the live poly unit's own
journal over 3h): 4,287 HTTP 200 against 2,002 HTTP 429 - 31.8% of
polymarket_us_client.get_market_book's requests were rate-limited across 469
distinct ladder slugs, and the polled population was far-tail daily strikes
(e.g. cpc-btc-above-day-2026-12-06-30500 while spot was ~43.8k) that produced
116,568 unreadable books and 0 fills in 3,010 cycles. No existing gate bounds
the FAR side of the ladder: _passes_entry_gates enforces a 2% MINIMUM distance
and a z floor, so a strike 30% away passes every gate and still gets its BBO
polled.

S-5 prunes that ladder BEFORE any BBO is polled, using only the row's own
terms, the cached spot and the row's own end date - zero extra requests.
The boundaries pinned here: a strike inside the window survives, a strike
outside it is pruned, and every row the model cannot score (no terms, a
non-numeric strike, no spot, no end date, already expired) is KEPT so that
admission for unmodelled rows is unchanged.
"""

import sys
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import pytest

import config

pytest.importorskip("polymarket_us")

from poly_us_trader import PolyUSPaperTrader  # noqa: E402

SPOT = 43839.0


@pytest.fixture(autouse=True)
def _no_only_off(monkeypatch):
    """Both sides are admissible in the live dry unit (NO_ONLY unset there),
    so the prune must not depend on the side."""
    monkeypatch.setattr(config, "NO_ONLY", False)


@pytest.fixture
def spot(monkeypatch):
    """Pin the cached spot the prune reads, for every asset the rows use."""
    monkeypatch.setattr("poly_us_trader.crossvenue_edge.get_cached_spot",
                        lambda symbol: SPOT if symbol else None)


@pytest.fixture
def temp_trader(tmp_path, monkeypatch, spot):
    """A trader wired to tmp state, exactly like tests/test_poly_us_trader.py."""
    from unittest.mock import MagicMock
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


def _row(slug, strike=None, hours_left=24.0, quote=("0.95", "0.05"),
         symbol="btc", terms=True):
    """A discovered /v1/markets row carrying its own strike in assetPriceTerms."""
    end = None
    if hours_left is not None:
        from datetime import datetime, timedelta, timezone
        end = (datetime.now(timezone.utc) + timedelta(hours=hours_left)).isoformat()
    row = {
        "slug": slug,
        "question": "Will BTC be above the strike?",
        "outcomePrices": list(quote),
        "endDate": end,
    }
    if terms:
        terms_dict = {
            "marketType": "ASSET_PRICE_MARKET_TYPE_ABOVE_BELOW",
            "asset": {"assetClass": "ASSET_CLASS_CRYPTO", "symbol": symbol},
            "windowEnd": end,
        }
        if strike is not None:
            terms_dict["strike"] = {"value": strike, "unit": "USD"}
        row["assetPriceTerms"] = terms_dict
    return row


def _inside_strike(hours_left=24.0):
    """A strike inside the 3-sigma window that still clears the entry gates.

    24h out, MODEL_VOLATILITY 0.80 -> sigma_t = 0.0419, so the cushion window
    is +/-12.5%; 8% below spot is inside the window AND above the gates' 2%
    floor and 1.8-sigma z floor (z = 1.84).
    """
    return round(SPOT * 0.92, 2)


def _outside_strike(hours_left=24.0):
    """A far-tail strike: passes every entry gate (distance >> 2%, z >> 1.8)
    yet is ~7 sigma away, so its in-band quote is a stale far-tail artifact."""
    return round(SPOT * 0.70, 2)


# --- the call-site regression: the prune has to survive inside cycle() ------
#
# The filter's own unit tests above cannot see the point of S-5: a pruned row
# must never reach the venue sinks, and the live unit's 98-/bbo-calls path must
# not be restorable by a later edit. These drive scan_markets -> the prune ->
# evaluate_opportunity -> execute_paper_trade inside a real cycle() with every
# venue sink stubbed to a counter.

# Strike multipliers, MEASURED 2026-12-06 against the trader's own model on
# this spot/sigma: 0.70-0.88 are 3.05-8.52 sigma out (pruned, and still
# gate-admissible), 0.90-0.92 are 2.0-2.5 sigma out (kept, and priced in-band).
FAR_MULTS = (0.70, 0.75, 0.80, 0.85, 0.88)
NEAR_MULTS = (0.90, 0.92)


def _ladder_rows(mults, prefix):
    """A discovered-ladder slice whose every row carries its own strike."""
    return [_row(f"{prefix}-{m:.2f}", strike=round(SPOT * m, 2),
                 quote=("0.93", "0.07")) for m in mults]


def _cycle_call_counts(trader, rows):
    """Run one cycle() with every venue sink a counter; report what was polled."""
    book = {"bbo": {"yes_bid": "0.90", "yes_ask": "0.95"}}
    bbo_calls = []
    with patch.object(trader, "scan_markets", return_value=rows), \
         patch("poly_us_trader.polymarket_us_client.get_market_book",
               return_value=book) as book_call, \
         patch("poly_us_trader._bbo_for_slug",
               lambda slug: (bbo_calls.append(slug), (0.90, 0.95))[1]):
        trader.cycle()
    return {
        "bbo": list(bbo_calls),
        "book": [c.args[0] for c in book_call.call_args_list],
        "funnel": dict(trader.state.get("ladder_funnel") or {}),
    }


def test_prune_cuts_the_live_call_count_over_a_full_cycle(temp_trader, monkeypatch):
    """S-5's measured cost, pinned: with the prune ENABLED the cycle polls only
    the in-cushion rows; DISABLED, every gate-admissible row gets its BBO.

    Alpha's offline replay measured -80.6% (98 -> 19 /bbo calls on 1,500 real
    rows). This fixture is smaller and fully deterministic, so the pinned shape
    is the boundary, not the replay's number: 7 polled -> 2 polled is the
    -71.4% this ladder produces, and the POLLED SET is the assertion that
    matters - a far-tail slug must be absent, an in-window slug present.
    """
    rows = (_ladder_rows(FAR_MULTS, "cpc-btc-above-day-far")
            + _ladder_rows(NEAR_MULTS, "cpc-btc-above-day-near"))
    far_slugs = {r["slug"] for r in _ladder_rows(FAR_MULTS, "cpc-btc-above-day-far")}
    near_slugs = {r["slug"] for r in _ladder_rows(NEAR_MULTS, "cpc-btc-above-day-near")}

    monkeypatch.setattr(config, "POLY_MAX_STRIKE_CUSHION_SIGMA", 3.0)
    on = _cycle_call_counts(temp_trader, rows)
    monkeypatch.setattr(config, "POLY_MAX_STRIKE_CUSHION_SIGMA", 0.0)
    off = _cycle_call_counts(temp_trader, rows)
    monkeypatch.setattr(config, "POLY_MAX_STRIKE_CUSHION_SIGMA", 3.0)

    # the funnel the named check reads, from the enabled run
    assert on["funnel"]["rows_in"] == 7
    assert on["funnel"]["modelable"] == 7
    assert on["funnel"]["inside_cushion"] == 2
    assert on["funnel"]["pruned"] == 5

    # the polls: the pruned half of the ladder is never requested at all
    assert set(on["bbo"]) == near_slugs
    assert set(on["book"]) == near_slugs
    assert not (far_slugs & set(on["bbo"])), far_slugs & set(on["bbo"])
    assert not (far_slugs & set(on["book"])), far_slugs & set(on["book"])

    # the call count falls, and by a pinned amount: 7 -> 2 = -71.4%
    assert len(off["bbo"]) == 7, off["bbo"]
    assert len(off["book"]) == 7, off["book"]
    assert len(on["bbo"]) == 2, on["bbo"]
    assert len(on["book"]) == 2, on["book"]
    assert len(on["bbo"]) < len(off["bbo"])
    assert off["funnel"]["pruned"] == 0
    assert off["funnel"]["rows_in"] == 7


def test_entry_gate_admission_is_identical_except_for_pruned_rows(temp_trader):
    """The prune is a strategy narrowing: on a fixed ladder the opportunities
    cycle() would act on are IDENTICAL with the prune on and off, minus the
    pruned slugs. Nothing else changes - no survivor is added, dropped, or
    re-priced - so a pruned row can never be one the model still priced in-band
    within the cushion.
    """
    rows = (_ladder_rows(FAR_MULTS, "gate-far")
            + _ladder_rows(NEAR_MULTS, "gate-near"))
    by_slug = {r["slug"]: r for r in rows}

    kept, funnel = temp_trader._prune_ladder_outside_cushion(rows)
    kept_slugs = [m["slug"] for m in kept]
    pruned_slugs = sorted(set(by_slug) - set(kept_slugs))
    assert funnel["pruned"] == len(pruned_slugs) == 5
    assert len(kept_slugs) == 2

    def _admitted(row_list):
        """Project each row's opportunity: two calls must agree bit for bit,
        so compare fields rather than the hours_left clock inside the dict."""
        out = {}
        for row in row_list:
            opp = temp_trader.evaluate_opportunity(row)
            out[row["slug"]] = None if opp is None else (
                opp["slug"], opp["side"], opp["price"], opp["ref_prob"])
        return out

    with_prune = _admitted(kept)
    without_prune = _admitted(rows)

    # exactly the pruned slugs disappear; every survivor is unchanged
    assert set(with_prune) == set(kept_slugs)
    assert set(without_prune) - set(with_prune) == set(pruned_slugs)
    for slug in kept_slugs:
        assert with_prune[slug] == without_prune[slug], slug
    # and the removed rows are only the pruned ones - nothing else moved
    for slug in pruned_slugs:
        assert slug not in with_prune


def test_pruned_rows_are_gate_admissible_far_tail_rows(temp_trader):
    """MEASURED, and the reason S-5 exists: _passes_entry_gates bounds only the
    NEAR side of the ladder (a 2% minimum distance plus a 1.8-sigma z FLOOR),
    so a strike 3-8 sigma out passes every gate and still gets priced in-band.
    The prune is the only thing that bounds the far side, so this test pins the
    gap it covers: if the gates ever bound the far side too, this fails and the
    prune has become a redundancy worth deleting.
    """
    import crossvenue_edge

    rows = _ladder_rows(FAR_MULTS, "far-side")
    kept, _ = temp_trader._prune_ladder_outside_cushion(rows)
    assert kept == [], "no far-tail row survives the cushion"
    for row in rows:
        strike = row["assetPriceTerms"]["strike"]["value"]
        edge = crossvenue_edge.evaluate_crossvenue_edge(
            row, sigma_floor=temp_trader.adjusted_sigma)
        assert edge is not None, row["slug"]
        admitted = temp_trader._passes_entry_gates(
            row["slug"], edge["best_side"], {}, strike, SPOT, 24.0,
            sigma=edge.get("vol"))
        assert admitted is True, row["slug"]
        opp = temp_trader.evaluate_opportunity(row)
        assert opp is not None, row["slug"]
        assert 0.92 <= opp["price"] <= 0.98, opp


# --- the filter's boundaries -------------------------------------------------

def test_strike_inside_window_is_kept(temp_trader):
    rows = [_row("inside-salary", strike=_inside_strike())]
    kept, funnel = temp_trader._prune_ladder_outside_cushion(rows)
    assert [m["slug"] for m in kept] == ["inside-salary"]
    assert funnel["pruned"] == 0
    assert funnel["with_strike"] == 1
    assert funnel["modelable"] == 1
    assert funnel["inside_cushion"] == 1


def test_strike_outside_window_is_pruned(temp_trader):
    rows = [_row("outside-salary", strike=_outside_strike())]
    kept, funnel = temp_trader._prune_ladder_outside_cushion(rows)
    assert kept == []
    assert funnel["pruned"] == 1
    assert funnel["modelable"] == 1
    assert funnel["inside_cushion"] == 0


def test_row_without_terms_is_kept(temp_trader):
    """Unmodelled rows keep exactly their current admission (PM_ALLOW_UNMODELLED)."""
    rows = [_row("no-terms", terms=False)]
    kept, funnel = temp_trader._prune_ladder_outside_cushion(rows)
    assert [m["slug"] for m in kept] == ["no-terms"]
    assert funnel["pruned"] == 0
    assert funnel["with_strike"] == 0


def test_row_with_non_numeric_strike_is_kept(temp_trader):
    row = _row("bad-strike", terms=False)
    row["assetPriceTerms"] = {"strike": {"value": "n/a", "unit": "USD"}}
    kept, funnel = temp_trader._prune_ladder_outside_cushion([row])
    assert [m["slug"] for m in kept] == ["bad-strike"]
    assert funnel["pruned"] == 0


def test_row_without_cached_spot_is_kept(temp_trader, monkeypatch):
    monkeypatch.setattr("poly_us_trader.crossvenue_edge.get_cached_spot",
                        lambda symbol: None)
    rows = [_row("no-spot", strike=_outside_strike())]
    kept, funnel = temp_trader._prune_ladder_outside_cushion(rows)
    assert [m["slug"] for m in kept] == ["no-spot"]
    assert funnel["pruned"] == 0


def test_row_without_end_date_is_kept(temp_trader):
    row = _row("no-end", strike=_outside_strike())
    row["endDate"] = None
    row["assetPriceTerms"]["windowEnd"] = None
    kept, funnel = temp_trader._prune_ladder_outside_cushion([row])
    assert [m["slug"] for m in kept] == ["no-end"]
    assert funnel["pruned"] == 0


def test_expired_row_is_kept(temp_trader):
    row = _row("expired", strike=_outside_strike(), hours_left=-1.0)
    kept, funnel = temp_trader._prune_ladder_outside_cushion([row])
    assert [m["slug"] for m in kept] == ["expired"]
    assert funnel["pruned"] == 0


def test_window_boundary_is_measured_in_sigmas(temp_trader, monkeypatch):
    """A strike exactly on the cushion boundary is kept (> is the prune)."""
    import math
    from datetime import datetime, timedelta, timezone
    hours = 24.0
    sigma_t = float(temp_trader.adjusted_sigma) * math.sqrt(
        (hours * 60.0) / 525600.0)
    on_boundary = SPOT * math.exp(config.POLY_MAX_STRIKE_CUSHION_SIGMA * sigma_t)
    rows = [_row("on-boundary", strike=round(on_boundary, 2), hours_left=hours)]
    kept, funnel = temp_trader._prune_ladder_outside_cushion(rows)
    assert [m["slug"] for m in kept] == ["on-boundary"]
    assert funnel["pruned"] == 0


def test_disabled_prune_keeps_everything(temp_trader, monkeypatch):
    monkeypatch.setattr(config, "POLY_MAX_STRIKE_CUSHION_SIGMA", 0.0)
    rows = [_row("outside-off", strike=_outside_strike())]
    kept, funnel = temp_trader._prune_ladder_outside_cushion(rows)
    assert [m["slug"] for m in kept] == ["outside-off"]
    assert funnel["pruned"] == 0


# --- the accountability contract: no pruned slug is ever polled ------------

def test_pruned_slug_never_reaches_bbo_or_market_book(temp_trader):
    """The end-to-end contract: over a full cycle, the far-tail slug is never
    requested from /bbo or get_market_book, while the in-window slug is.

    FIXTURE NOTE (2026-12-06, Beta): the inside row used to sit 8% below spot,
    which is inside the cushion but leaves too little edge for
    evaluate_opportunity to price (2.56c against the fee+slippage+margin
    hurdle), so it was never polled and the "inside is polled" half of this
    assertion failed at published HEAD. A row 10% below spot carries 6.1c of
    edge and is polled, which is what this contract actually asserts.
    """
    book = {"bbo": {"yes_bid": "0.90", "yes_ask": "0.95"}}
    rows = [
        _row("cpc-btc-above-day-2026-12-06-inside",
             strike=round(SPOT * 0.90, 2), quote=("0.93", "0.07")),
        _row("cpc-btc-above-day-2026-12-06-30500",
             strike=round(SPOT * 0.70, 2), quote=("0.93", "0.07")),
    ]
    with patch.object(temp_trader, "scan_markets", return_value=rows), \
         patch("poly_us_trader.polymarket_us_client.get_market_book",
               return_value=book) as book_call, \
         patch("poly_us_trader._bbo_for_slug",
               return_value=(0.90, 0.95)) as bbo_call:
        temp_trader.cycle()
    polled = {c.args[0] for c in book_call.call_args_list}
    polled |= {c.args[0] for c in bbo_call.call_args_list}
    assert "cpc-btc-above-day-2026-12-06-30500" not in polled
    assert "cpc-btc-above-day-2026-12-06-inside" in polled
    funnel = temp_trader.state.get("ladder_funnel") or {}
    assert funnel.get("pruned") == 1
    assert funnel.get("rows_in") == 2


def test_prune_reports_its_funnel_for_the_429_check(temp_trader):
    """The named check reads state["ladder_funnel"]; the counts must be complete."""
    rows = [
        _row("a-inside", strike=_inside_strike()),
        _row("b-outside", strike=_outside_strike()),
        _row("c-no-terms", terms=False),
        _row("d-bad-strike"),
    ]
    kept, funnel = temp_trader._prune_ladder_outside_cushion(rows)
    assert funnel == {
        "rows_in": 4,
        "with_strike": 2,
        "modelable": 2,
        "inside_cushion": 1,
        "pruned": 1,
        "cushion_sigma": config.POLY_MAX_STRIKE_CUSHION_SIGMA,
        "sigma": temp_trader.adjusted_sigma,
    }
    assert len(kept) == 3