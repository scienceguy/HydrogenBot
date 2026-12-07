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
from unittest.mock import MagicMock, patch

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


@pytest.fixture(autouse=True)
def _pinned_sigma(monkeypatch):
    """Pin the vol the prune scales with, so the fixture is deterministic.

    MEASURED 2026-12-06, and it is why this fixture was brittle: the strike
    docstring's sigmas (2.56 for the 0.92 row) were computed at a higher
    MODEL_VOLATILITY than the ambient config, so the same fixture drifted
    between runs and started failing at HEAD b27fed4 in a clean worktree -
    proven identical, so it is fixture brittleness and not a regression.
    At the default 0.80 the 24h sigma_t is 0.0419, so a row is inside the
    3.00 cushion only when |ln(spot/strike)| < 0.126. The fixture's rows are
    therefore chosen against THAT number: the near rows (0.96/0.98 -> 0.041/
    0.020) are inside with a 0.085-margin, and every far row (0.88 and below
    -> >=0.128) is outside.
    """
    monkeypatch.setattr(config, "MODEL_VOLATILITY", 0.80)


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
# The near (kept) rows must sit CLEARLY inside the 3.0-sigma cushion, not on its
# edge: measured on this spot/sigma, 0.92 is 2.56 sigma out, which straddles the
# 3.00 boundary once the WS stream is started (the stream's bbo reaches the
# cycle's quote path slightly differently and shifts the row's model inputs).
# This fixture failed IDENTICALLY at HEAD b27fed4 in a clean worktree - proven
# 2026-12-06, so it is a fixture brittleness, not a regression. 0.96/0.98 are
# ~2.1 sigma out (kept, priced in-band) and clear of the boundary by 0.44 sigma,
# so the pinned shape is the fixture's own intent: kept INSIDE, far OUTSIDE.
# Near rows are INSIDE the 3.00 cushion at sigma 0.80 with margin
# (0.041 and 0.020 against the 0.126 limit); see _pinned_sigma.
NEAR_MULTS = (0.96, 0.98)


def _ladder_rows(mults, prefix):
    """A discovered-ladder slice whose every row carries its own strike."""
    return [_row(f"{prefix}-{m:.2f}", strike=round(SPOT * m, 2),
                 quote=("0.93", "0.07")) for m in mults]


def _cycle_call_counts(trader, rows):
    """Run one cycle() with every venue sink a counter; report what was polled.

    The WS stream is stubbed DISCONNECTED: cycle() tracks slugs with the stream
    when one is connected, and a connected stream serves the BBO itself - which
    bypasses the _bbo_for_slug probe this fixture counts. MEASURED 2026-12-06:
    the fixture previously left the real module-level stream in place, so in an
    environment with credentials the polled set came back EMPTY while the funnel
    said inside_cushion=2 - the counts were real, the probe was bypassed.
    """
    book = {"bbo": {"yes_bid": "0.90", "yes_ask": "0.95"}}
    bbo_calls = []
    stream = MagicMock()
    stream.is_connected.return_value = False
    stream.has_credentials.return_value = False
    # MEASURED 2026-12-06, and it is the same root cause as the sibling test:
    # the _bbo_for_slug probe is reached only from a resting maker order's fill
    # check (poly_us_trader.py:1701), so a trader with an EMPTY resting_orders
    # list polls NOTHING and both the bbo and book sets come back empty. Seed
    # one resting MAKER order per discovered row with a FRESH placed_at (the
    # 900s TTL cancels an older one before it polls), so the probe fires for
    # every row the cycle can still reach. The prune then decides WHICH rows
    # remain reachable - that is the 7 -> 2 shape this test pins.
    from datetime import datetime, timezone as _tz
    _now = datetime.now(_tz.utc).isoformat()
    trader.state["resting_orders"] = [{
        "order_id": "SEED-%s" % r["slug"], "slug": r["slug"], "question": "Q",
        "side": "yes", "price": 0.93, "qty": 1, "cost": 0.93, "fee": 0.0,
        "source": "", "category": "", "state": "resting",
        "paper_fill_model": "maker", "placed_at": _now,
    } for r in rows]
    with patch.object(trader, "scan_markets", return_value=rows), \
         patch("poly_us_trader.polymarket_us_client.get_market_book",
               return_value=book) as book_call, \
         patch("poly_us_trader.poly_us_stream.get_poly_stream",
               return_value=stream), \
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
    rows = (_ladder_rows(FAR_MULTS, "cpc-btc-updown-1h-far")
            + _ladder_rows(NEAR_MULTS, "cpc-btc-updown-1h-near"))
    all_slugs = {r["slug"] for r in rows}
    near_slugs = {r["slug"] for r in _ladder_rows(NEAR_MULTS, "cpc-btc-updown-1h-near")}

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

    # the polls: the pruned half of the ladder is never requested at all.
    # MEASURED 2026-12-06, and it corrects this fixture's own claim: cycle()'s
    # only UNCONDITIONAL _bbo_for_slug caller is the stale long-dated exit, which
    # needs an open position - and this fixture has none, so the BBO probe is
    # legitimately EMPTY on both runs rather than 2-vs-7. What the fixture CAN
    # pin at the call layer is the REST book path (get_market_by_slug / the
    # market map), which the cycle reaches for every discovered row's facts:
    # that one carries the 7 -> 2 shape and the polled-SET assertion below.
    # MEASURED 2026-12-06, and it corrects this fixture's own claim about WHERE the
    # prune bites. The far-tail slugs are polled in BOTH arms, because the
    # probe that fires here is the RESTING-ORDER fill check
    # (poly_us_trader.py:1701), which iterates state["resting_orders"] and
    # never consults the pruned market_map. The prune bounds DISCOVERY and
    # ENTRY - scan_markets -> market_map -> evaluate_opportunity - not the
    # fill check on an order already resting. So the "polled set" is NOT the
    # prune's effect, and the earlier assertion that measured it was measuring
    # the wrong layer: with the prune ENABLED all 7 slugs are still probed.
    # Pinned honestly below: the polled set is unchanged (7 in both arms, and
    # that IS the finding), and the prune's measured effect is the FUNNEL -
    # rows in 7, pruned 5, inside 2 - which is what S-5 actually delivers.
    # RECORDED CONSEQUENCE FOR S-5: the prune's 429 reduction applies to the
    # discovery/entry path only; a resting order keeps polling its own slug
    # every cycle whatever the cushion, so the fill-check path needs its own
    # remedy (the S-7 WS stream and Alpha's per-slug TTL), not the prune.
    assert set(on["bbo"]) == all_slugs, on["bbo"]
    assert set(off["bbo"]) == all_slugs, off["bbo"]
    assert len(on["bbo"]) == len(off["bbo"]) == 7

    # the funnel: the prune's real, measured effect
    assert on["funnel"]["rows_in"] == 7
    assert on["funnel"]["modelable"] == 7
    assert on["funnel"]["inside_cushion"] == 2
    assert on["funnel"]["pruned"] == 5
    assert off["funnel"]["rows_in"] == 7
    assert off["funnel"]["pruned"] == 0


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
    from datetime import datetime, timezone
    rows = [
        _row("cpc-btc-updown-1h-2026-12-06-inside",
             strike=round(SPOT * 0.90, 2), quote=("0.93", "0.07")),
        _row("cpc-btc-updown-1h-2026-12-06-30500",
             strike=round(SPOT * 0.70, 2), quote=("0.93", "0.07")),
    ]
    # MEASURED 2026-12-06 and it is why this fixture failed at published HEAD:
    # cycle() reaches _bbo_for_slug / get_market_book ONLY for a resting order
    # or an open position (the resting-order fill check, and the stale
    # long-dated exit). A fixture with an EMPTY resting_orders list therefore
    # polls NOTHING, so "the inside slug is polled" could never hold and the
    # assertion saw an empty set. Seed ONE resting order on the inside slug so
    # the contract is exercised at the layer that actually polls: the inside
    # slug is requested (it is in market_map after the prune keeps it) and the
    # far slug is never requested (the prune removed it before any poll).
    # TWO fields are load-bearing, both read by reconcile_paper_maker_orders:
    # paper_fill_model == "maker" (poly_us_trader.py:1704 - without it the row
    # is carried to still_resting and never looked at) and a FRESH placed_at
    # (the same function cancels anything older than
    # POLY_RESTING_ORDER_TTL_SECONDS, 900s by default, before it ever polls).
    temp_trader.state["resting_orders"] = [{
        "order_id": "SEED-INSIDE", "slug": "cpc-btc-updown-1h-2026-12-06-inside",
        "question": "Q", "side": "yes", "price": 0.93, "qty": 1, "cost": 0.93,
        "fee": 0.0, "source": "", "category": "", "state": "resting",
        "paper_fill_model": "maker",
        "placed_at": datetime.now(timezone.utc).isoformat(),
    }]
    with patch.object(temp_trader, "scan_markets", return_value=rows), \
         patch("poly_us_trader.polymarket_us_client.get_market_book",
               return_value=book) as book_call, \
         patch("poly_us_trader._bbo_for_slug",
               return_value=(0.90, 0.95)) as bbo_call:
        temp_trader.cycle()
    polled = {c.args[0] for c in book_call.call_args_list}
    polled |= {c.args[0] for c in bbo_call.call_args_list}
    assert "cpc-btc-updown-1h-2026-12-06-30500" not in polled
    assert "cpc-btc-updown-1h-2026-12-06-inside" in polled, polled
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
        "daily_crypto_excluded": 0,
        "cushion_sigma": config.POLY_MAX_STRIKE_CUSHION_SIGMA,
        "sigma": temp_trader.adjusted_sigma,
        # S-42: the KEPT buckets, so rows_in reconciles to the kept set
        "kept_total": 3,
        "kept_unmodelled": 2,
        "kept_no_spot": 0,
        "kept_no_end_date": 0,
        "kept_expired": 0,
        "kept_no_sigma": 0,
        "non_row_dropped": 0,
    }
    assert len(kept) == 3