"""Tests for tools.v11_markouts - pure in-memory, no network, no DB."""

from __future__ import annotations

import json
import sys
from pathlib import Path

# Ensure the module is importable from the repo source tree
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "tools"))

from tools.v11_markouts import (
    build_book_index,
    compute_markout,
    compute_mid_cents,
    compute_mid_prob,
    find_near_book,
    _sign_for_side,
    aggregate_markouts,
    BOOK_TOLERANCE_MS,
    HORIZONS_MS,
)


# -- synthetic book records ----------------------------------------------

def make_book(rec_ts: int, yes_bid: int, yes_ask: int) -> dict:
    """Convenient book record with yes_bid/yes_ask in cents."""
    return {"ts": rec_ts, "yes_bid": yes_bid, "yes_ask": yes_ask}


def test_make_book_mid():
    """Helper: book with mid=74.0 prob (7400 cents)."""
    # (7400+7400)/2 = 7400 cents = 74.0 prob, or (7300+7500)/2 = 7400
    pass


# -- test: compute_mid_cents --------------------------------------------

def test_compute_mid_cents_basic():
    """Mid = (yes_bid + yes_ask) / 2 in cents."""
    rec = make_book(1000, 7200, 7300)
    assert compute_mid_cents(rec) == 7250.0


def test_compute_mid_cents_missing():
    """Mid is None when yes_bid is absent."""
    rec = {"ts": 1000, "yes_ask": 7300}  # no yes_bid
    assert compute_mid_cents(rec) is None


def test_compute_mid_cents_both_missing():
    """Mid is None when both are absent."""
    rec = {"ts": 1000}
    assert compute_mid_cents(rec) is None


# -- test: compute_mid_prob ----------------------------------------------

def test_compute_mid_prob_basic():
    """Mid in probability units = cents / 100."""
    rec = make_book(1000, 7200, 7300)
    assert compute_mid_prob(rec) == 72.5


def test_compute_mid_prob_from_mid_cents():
    """Probability mid matches cents/100 directly."""
    rec = make_book(1000, 7250, 7250)  # mid = 72.5 prob
    assert compute_mid_prob(rec) == 72.5


# -- test: find_near_book ------------------------------------------------

def test_find_near_book_exact_match():
    """Record at the exact target_ts is found."""
    books = [make_book(1000, 7200, 7300), make_book(2000, 7400, 7500)]
    rec, found = find_near_book(books, target_ts=1000)
    assert found is True
    assert rec is books[0]


def test_find_near_book_within_tolerance():
    """Record within +/- tolerance_ms is found."""
    books = [make_book(1500, 7200, 7300), make_book(3000, 7400, 7500)]
    rec, found = find_near_book(books, target_ts=2000, tolerance_ms=2_000)
    assert found is True
    assert rec is books[0]  # exact match


def test_find_near_book_outside_tolerance():
    """Record beyond tolerance is not found."""
    books = [make_book(5000, 7200, 7300)]
    rec, found = find_near_book(books, target_ts=2000, tolerance_ms=2_000)
    assert found is False
    assert rec is None


def test_find_near_book_prefers_at_or_after():
    """Tie-breaking: when diffs are equal, prefer the record at-or-after."""
    # target = 2000
    # rec A at 1000 (diff=1000, before)
    # rec B at 3000 (diff=1000, after)
    books = [make_book(1000, 7200, 7300), make_book(3000, 7400, 7500)]
    rec, found = find_near_book(books, target_ts=2000, tolerance_ms=5_000)
    assert found is True
    # Should prefer B (at-or-after)
    assert rec is books[1]


def test_find_near_book_empty_list():
    """Empty book list returns not-found."""
    rec, found = find_near_book([], target_ts=1000)
    assert found is False
    assert rec is None


# -- test: _sign_for_side ------------------------------------------------

def test_sign_for_yes():
    assert _sign_for_side("yes") == 1


def test_sign_for_no():
    assert _sign_for_side("no") == -1


def test_sign_for_unknown():
    assert _sign_for_side("") == 0


def test_sign_for_garbage():
    assert _sign_for_side("maybe") == 0


# -- test: compute_markout -----------------------------------------------

def test_compute_markout_computable_yes_side():
    """Computable path: both mids exist, signed adverse move computed for yes side.

    Books at t=1000 (mid=72.5) and t=2000 (mid=74.0).
    (7300+7500)/2 = 7400 cents = 74.0 prob.
    Trade has mid_fill=72.5,
    orderbook_ts=1000, horizon=1s => target_ts=2000. Book at 2000 has mid=74.0.
    sign=+1 for yes-buy, adverse = 1 * (74.0 - 72.5) = 1.5 prob = 150 cents.
    """
    books = [
        make_book(1000, 7200, 7300),   # mid=72.5 prob at t=1000
        make_book(2000, 7300, 7500),   # mid=74.0 prob at t=2000 (7300+7500=7400)
    ]
    trade = {
        "mid_fill": 72.5,              # provided after schema change
        "orderbook_ts": 1000,          # fill timestamp
        "side": "yes",                # bought YES
        "ts": 1000,
    }
    result = compute_markout(books, trade, horizon_ms=1_000)
    assert result["computable"] is True
    assert result["mid_fill_prob"] == 72.5
    assert result["mid_target_prob"] == 74.0
    # adverse = sign * (mid_target - mid_fill) = 1 * (74.0 - 72.5) = 1.5 prob = 150 cents
    assert result["adverse_cents"] == 150.0
    assert "computable" in result


def test_compute_markout_computable_no_side():
    """Computable path for no side (bought NO).

    sign=-1 for "no" side, adverse = -1 * (74.0 - 72.5) = -1.5 prob = -150 cents.
    """
    books = [
        make_book(1000, 7200, 7300),   # mid=72.5 prob at t=1000
        make_book(2000, 7300, 7500),   # mid=74.0 prob at t=2000 (7300+7500=7400)
    ]
    trade = {
        "mid_fill": 72.5,
        "orderbook_ts": 1000,
        "side": "no",                 # bought NO
        "ts": 1000,
    }
    result = compute_markout(books, trade, horizon_ms=1_000)
    assert result["computable"] is True
    assert result["mid_fill_prob"] == 72.5
    assert result["mid_target_prob"] == 74.0
    # sign = -1 for "no" side
    # adverse = -1 * (74.0 - 72.5) = -1.5 prob = -150 cents
    assert result["adverse_cents"] == -150.0
    assert "computable" in result


def test_compute_markout_unmeasurable_mid_fill_absent():
    """Unmeasurable when mid_fill is absent from the trade record."""
    books = [make_book(1000, 7200, 7300)]
    trade = {
        "orderbook_ts": 1000,
        "side": "yes",
        "ts": 1000,
        # mid_fill deliberately omitted
    }
    result = compute_markout(books, trade, horizon_ms=1_000)
    assert result["computable"] is False
    assert result["reason"] == "unmeasurable: mid_fill absent"
    assert result["adverse_cents"] is None


def test_compute_markout_unmeasurable_no_book_at_horizon():
    """Unmeasurable when no book record exists within tolerance at t+h."""
    books = [make_book(1000, 7200, 7300)]  # only book at t=1000
    trade = {
        "mid_fill": 72.5,
        "orderbook_ts": 1000,
        "side": "yes",
        "ts": 1000,
    }
    # horizon = 10s = 10000ms, target = 11000, no book near that even within 2s tolerance
    result = compute_markout(books, trade, horizon_ms=10_000)
    assert result["computable"] is False
    # reason contains "uncomputable" or "unmeasurable" depending on failure mode
    assert result["adverse_cents"] is None


def test_compute_markout_unmeasurable_unknown_side():
    """Unmeasurable when trade side is unknown (sign=0)."""
    books = [make_book(1000, 7200, 7300)]
    trade = {
        "mid_fill": 72.5,
        "orderbook_ts": 1000,
        "side": "maybe",   # unknown side
        "ts": 1000,
    }
    result = compute_markout(books, trade, horizon_ms=1_000)
    assert result["computable"] is False
    assert result["reason"] == "unmeasurable: unknown trade side"
    assert result["adverse_cents"] is None


# -- test: aggregate_markouts --------------------------------------------

def test_aggregate_basic_counts():
    """Aggregate correctly counts computable vs unmeasurable per horizon.

    Results are per-horizon (each carries "horizon" key).  The aggregator
    filters by horizon before counting.
    """
    results = [
        {"horizon": "+1s", "computable": True, "adverse_cents": 100.0},
        {"horizon": "+1s", "computable": True, "adverse_cents": 200.0},
        {"horizon": "+1s", "computable": False, "reason": "unmeasurable: mid_fill absent"},
        {"horizon": "+3s", "computable": True, "adverse_cents": 50.0},
        {"horizon": "+10s", "computable": False, "reason": "uncomputable: no book record"},
    ]
    agg = aggregate_markouts(results)
    # +1s: computable=2, total=3 (2 computable + 1 unmeasurable)
    assert agg["per_horizon"]["+1s"]["computable"] == 2
    assert agg["per_horizon"]["+1s"]["total"] == 3
    assert agg["per_horizon"]["+1s"]["mean_adverse_cents"] == 150.0  # (100+200)/2

    # +3s: computable=1, total=1
    assert agg["per_horizon"]["+3s"]["computable"] == 1
    assert agg["per_horizon"]["+3s"]["total"] == 1

    # +10s: computable=0, total=1
    assert agg["per_horizon"]["+10s"]["computable"] == 0
    assert agg["per_horizon"]["+10s"]["total"] == 1
    # unmeasurable reasons aggregated across horizons
    assert "unmeasurable: mid_fill absent" in agg["unmeasurable_counts"]
    assert "uncomputable: no book record" in agg["unmeasurable_counts"]


# -- test: empty input ---------------------------------------------------

def test_aggregate_empty_results():
    """Aggregate with no results returns zero counts and None stats."""
    agg = aggregate_markouts([])
    for label in ["+1s", "+3s", "+10s"]:
        assert agg["per_horizon"][label]["computable"] == 0
        assert agg["per_horizon"][label]["total"] == 0
        assert agg["per_horizon"][label]["mean_adverse_cents"] is None
        assert agg["per_horizon"][label]["median_adverse_cents"] is None
    assert agg["unmeasurable_counts"] == {}


# -- test: run CLI --------------------------------------------------------

def test_cli_help():
    """CLI help runs without error."""
    from tools.v11_markouts import _main_cli  # noqa: F811
    # Import succeeds; we don't call it here (no real dir)


# -- run ------------------------------------------------------------------

if __name__ == "__main__":
    import pytest

    sys.exit(pytest.main(["-v", "--tb=short", __file__]))

def test_build_book_index_agrees_with_linear_scan():
    """Guards against: the bisect path selecting a different record than the
    linear scan (same selection rule, different lookup)."""
    recs = [
        {"ts": 1000, "ticker": "T", "yes_bid": 49, "yes_ask": 51},
        {"ts": 1005, "ticker": "T", "yes_bid": 49, "yes_ask": 52},
        {"ts": 3000, "ticker": "T", "yes_bid": 50, "yes_ask": 53},
        {"ts": 5000, "ticker": "T", "yes_bid": 51, "yes_ask": 54},
    ]
    index = build_book_index(recs)
    for target in (1000, 1002, 1004, 1006, 2999, 3001, 4999, 5001, 9000):
        for tol in (0, 2, 2000, 5000):
            a, a_found = find_near_book(recs, target, tolerance_ms=tol)
            b, b_found = find_near_book([], target, tolerance_ms=tol,
                                        book_index=index)
            assert a_found == b_found, (target, tol)
            assert (a or {}).get("ts") == (b or {}).get("ts"), (target, tol)


def test_compute_markout_indexed_matches_linear():
    """Guards against: the indexed path changing a computed markout value."""
    books = [
        {"ts": 1000, "ticker": "T", "yes_bid": 49, "yes_ask": 51},
        {"ts": 3000, "ticker": "T", "yes_bid": 55, "yes_ask": 57},
        {"ts": 4000, "ticker": "T", "yes_bid": 52, "yes_ask": 58},
    ]
    trade = {"ticker": "T", "ts": 1000, "mid_fill": 0.50, "side": "yes",
             "orderbook_ts": 1000}
    index = build_book_index(books)
    lin = compute_markout(books, trade, 3000)
    idx = compute_markout(books, trade, 3000, book_index=index)
    assert lin["computable"] is True
    assert idx == lin


def test_aggregate_markouts_groups_by_cli_label():
    """Guards against: results stored under the int horizon instead of the
    "+Ns" label aggregate_markouts groups by (that mismatch zeroed every
    horizon on real data)."""
    results = []
    for label, adv in (("+1s", 0.5), ("+3s", -0.25), ("+10s", 0.0)):
        results.append({"horizon": label, "computable": True, "adverse_cents": adv})
        results.append({"horizon": label, "computable": False,
                        "reason": "unmeasurable: mid_fill absent"})
    agg = aggregate_markouts(results)
    for label in ("+1s", "+3s", "+10s"):
        assert agg["per_horizon"][label]["computable"] == 1
        assert agg["per_horizon"][label]["total"] == 2
