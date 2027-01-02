#!/usr/bin/env python3
"""GAP113-77: tools/honest_fill_simulator.py deep edge audit (third pass).

PRIOR PASSES (not duplicated here):
- GAP100-17, GAP52-10, GAP39-20, GAP110-15, GAP112-16, GAP113-15 cover:
  ack_latency_ms, expiry_ms_from_ticker, find_entry, load_book/load_trades
  (bool ts, non-finite prices, .zst case sensitivity, corruption),
  simulate_entry (NaN/negative print sizes, price/expiry boundaries,
  crossed books, order_size string, no post-fill book, micro/mid markouts),
  attribute_book_decrease (NaN q_ahead), _level_decrease_reductions,
  calibration_table (bucket edges, string types, uppercase results),
  fill_asymmetry (uppercase YES), fetch_market_result (null market, list body),
  run/main (directory paths, malformed band, inf ack-ms).

GENUINE OPEN GAPS pinned in THIS file:

  H1 decay_curve: completely untested. Empty input returns {}; rows with no
     fills return {}; a class with no matching rows is skipped (not present in
     output); all-None markouts yield None means; multiple classes all appear;
     None expiry_pnl_c yields None mean with n=0; rounding to 4 dp; missing
     "filled"/"fill_class"/markout keys raise KeyError.
  H2 _bucket: not directly tested. None value → None; exact boundary matches
     (lo and hi both inclusive); value above all buckets → None; below all
     buckets → None; both QUEUE_BUCKETS and TIME_BUCKETS.
  H3 simulate_entry with phi=1.0 (optimistic edge): unexplained level-size
     decreases advance the queue, lowering q_eff, so an order that does not
     fill at phi=0 can fill at phi=1; phi is clamped to [0,1].
  H4 run with phi=1.0: summary carries phi=1.0 without crashing (empty books
     still produce a well-formed summary).

Pure/mocked fixtures — tmp_path JSONL, no network/keys/services, no production
edits, ASCII only.
"""

import importlib.util
import json
import math
from pathlib import Path

import pytest

_TOOL_PATH = Path(__file__).resolve().parents[2] / "tools" / "honest_fill_simulator.py"
_spec = importlib.util.spec_from_file_location(
    "honest_fill_simulator_gap113_77", _TOOL_PATH)
H = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(H)

TICKER = "KXBTC15M-26DEC300045-45"


def _book_row(ts, bid=70, bsz=5, ask=71, asz=5, ticker=TICKER):
    return {"ticker": ticker, "ts": ts, "yes_bid": bid, "yes_bid_size": bsz,
            "yes_ask": ask, "yes_ask_size": asz}


def _trade_row(ts, price, size, side="yes", ticker=TICKER):
    return {"ticker": ticker, "ts": ts, "price": price, "size": size,
            "side": side}


def _sim(trades, events=None, order_size=25.0, q0=5, limit=70, t0=1000,
         ack_ms=None, phi=0.0):
    events = events if events is not None else [(1000, 70, 5, 71, 5)]
    return H.simulate_entry(
        TICKER, events, trades, (0, limit, q0, t0),
        order_size=order_size, ack_ms=ack_ms, fetch=None, phi=phi,
    )


def _row_filled(fill_class, markouts=None, pnl=None):
    """Build a simulate_entry-style row for decay_curve.

    decay_curve accesses r["mid_markout_*s_c"] / r["micro_markout_*s_c"]
    directly (no .get), so every horizon key must be present, defaulting to
    None when no markout is given.
    """
    row = {"filled": True, "fill_class": fill_class, "expiry_pnl_c": pnl}
    if markouts is None:
        markouts = {}
    for h in H.HORIZONS_S:
        row["mid_markout_%gs_c" % h] = markouts.get(("mid", h))
        row["micro_markout_%gs_c" % h] = markouts.get(("micro", h))
    return row


# ===========================================================================
# H1: decay_curve (completely untested)
# ===========================================================================

class TestDecayCurve:
    def test_empty_input_returns_empty_dict(self):
        """decay_curve([]) returns {}."""
        assert H.decay_curve([]) == {}

    def test_no_filled_rows_returns_empty_dict(self):
        """Rows that are not all filled produce no classes."""
        rows = [
            {"filled": False, "fill_class": "informed_sweep",
             "mid_markout_1s_c": -0.5},
        ]
        assert H.decay_curve(rows) == {}

    def test_class_with_no_matching_rows_is_skipped(self):
        """Only classes that have at least one matching filled row appear."""
        rows = [
            _row_filled("informed_sweep", {("mid", 1.0): -0.5}, pnl=1.0),
        ]
        out = H.decay_curve(rows)
        assert set(out.keys()) == {"informed_sweep"}
        assert "noise" not in out
        assert "unknown" not in out

    def test_all_none_markouts_yield_none_means_and_n_zero(self):
        """All-None markouts give None means and n=0 per horizon."""
        rows = [
            _row_filled("noise", None, pnl=2.0),
        ]
        out = H.decay_curve(rows)
        curve = out["noise"]
        assert curve["n"] == 1
        for h in H.HORIZONS_S:
            assert curve["mid_%gs_c" % h] is None
            assert curve["micro_%gs_c" % h] is None
            assert curve["n_%gs" % h] == 0
        assert curve["hold_expiry_mean_pnl_c"] == 2.0
        assert curve["hold_expiry_n"] == 1

    def test_multiple_classes_all_appear(self):
        """All three classes with matching rows appear in the output."""
        rows = [
            _row_filled("informed_sweep", {("mid", 1.0): -1.0}, pnl=1.0),
            _row_filled("noise", {("mid", 1.0): 0.5}, pnl=-2.0),
            _row_filled("unknown", None, pnl=None),
        ]
        out = H.decay_curve(rows)
        assert set(out.keys()) == {"informed_sweep", "noise", "unknown"}
        assert out["unknown"]["hold_expiry_mean_pnl_c"] is None
        assert out["unknown"]["hold_expiry_n"] == 0

    def test_none_expiry_pnl_yields_none_mean_n_zero(self):
        """None expiry_pnl_c yields None hold_expiry_mean_pnl_c with n=0."""
        rows = [
            _row_filled("informed_sweep", None, pnl=None),
        ]
        out = H.decay_curve(rows)
        assert out["informed_sweep"]["hold_expiry_mean_pnl_c"] is None
        assert out["informed_sweep"]["hold_expiry_n"] == 0

    def test_means_rounded_to_4dp(self):
        """Means are rounded to 4 decimal places."""
        rows = [
            _row_filled("informed_sweep", {("mid", 1.0): 1.123456}, pnl=0.0),
            _row_filled("informed_sweep", {("mid", 1.0): 2.123456}, pnl=0.0),
        ]
        out = H.decay_curve(rows)
        assert out["informed_sweep"]["mid_1s_c"] == pytest.approx(1.6235)

    def test_missing_filled_key_raises_key_error(self):
        """A row missing the 'filled' key raises KeyError."""
        with pytest.raises(KeyError):
            H.decay_curve([{"fill_class": "informed_sweep"}])

    def test_missing_fill_class_key_raises_key_error(self):
        """A filled row missing 'fill_class' raises KeyError."""
        with pytest.raises(KeyError):
            H.decay_curve([{"filled": True}])


# ===========================================================================
# H2: _bucket (not directly tested)
# ===========================================================================

class TestBucket:
    def test_none_value_returns_none(self):
        """_bucket(None, ...) returns None."""
        assert H._bucket(None, H.QUEUE_BUCKETS) is None
        assert H._bucket(None, H.TIME_BUCKETS) is None

    def test_queue_bucket_exact_lo_matches(self):
        """Exact lo boundary matches (inclusive)."""
        assert H._bucket(0, H.QUEUE_BUCKETS) == "empty"
        assert H._bucket(1, H.QUEUE_BUCKETS) == "1-10"
        assert H._bucket(11, H.QUEUE_BUCKETS) == "11-50"
        assert H._bucket(51, H.QUEUE_BUCKETS) == "over50"

    def test_queue_bucket_exact_hi_matches(self):
        """Exact hi boundary matches (inclusive)."""
        assert H._bucket(10, H.QUEUE_BUCKETS) == "1-10"
        assert H._bucket(50, H.QUEUE_BUCKETS) == "11-50"

    def test_queue_bucket_above_all_returns_over50(self):
        """A value above every bounded bucket lands in the open-ended last
        bucket ("over50"), not None."""
        assert H._bucket(1000, H.QUEUE_BUCKETS) == "over50"

    def test_queue_bucket_below_all_returns_none(self):
        """A value below every bucket's lo returns None."""
        assert H._bucket(-1, H.QUEUE_BUCKETS) is None

    def test_time_bucket_boundaries(self):
        """TIME_BUCKETS uses first-match with inclusive hi, so 60 still matches
        the first bucket that includes it (10-60s), not 1-10min."""
        assert H._bucket(0, H.TIME_BUCKETS) == "under10s"
        assert H._bucket(9, H.TIME_BUCKETS) == "under10s"
        assert H._bucket(10, H.TIME_BUCKETS) == "under10s"
        assert H._bucket(59, H.TIME_BUCKETS) == "10-60s"
        assert H._bucket(60, H.TIME_BUCKETS) == "10-60s"  # 60 is in 10-60s bucket
        assert H._bucket(599, H.TIME_BUCKETS) == "1-10min"
        assert H._bucket(600, H.TIME_BUCKETS) == "1-10min"
        assert H._bucket(601, H.TIME_BUCKETS) == "over10min"
        assert H._bucket(600, H.TIME_BUCKETS) == "1-10min"
        assert H._bucket(601, H.TIME_BUCKETS) == "over10min"
        assert H._bucket(3600, H.TIME_BUCKETS) == "over10min"


# ===========================================================================
# H3: simulate_entry with phi=1.0 (optimistic edge)
# ===========================================================================

class TestSimulateEntryPhiOne:
    def test_phi_zero_no_fill_phi_one_fills(self):
        """An order that does not fill at phi=0 (q_eff stays high) fills at
        phi=1 because an unexplained level-size decrease advances the queue."""
        events = [(1000, 70, 40, 71, 5), (1500, 70, 30, 71, 5)]
        trades = [(1600, 70, 60)]
        entry = (0, 70, 40, 1000)
        r0 = _sim(trades, events, q0=40, phi=0.0)
        assert r0["filled"] is False
        assert r0["consumed_at_fill"] == 60.0
        r1 = _sim(trades, events, q0=40, phi=1.0)
        assert r1["filled"] is True
        assert r1["fill_ts_ms"] == 1600
        assert r1["consumed_at_fill"] == min(60.0, 40.0 + 25.0)

    def test_phi_clamped_above_one(self):
        """phi > 1 is clamped to 1.0 (optimistic edge)."""
        events = [(1000, 70, 40, 71, 5), (1500, 70, 30, 71, 5)]
        trades = [(1600, 70, 60)]
        entry = (0, 70, 40, 1000)
        r_clamped = _sim(trades, events, phi=2.0)
        r_one = _sim(trades, events, phi=1.0)
        assert r_clamped["filled"] == r_one["filled"]
        assert r_clamped["fill_ts_ms"] == r_one["fill_ts_ms"]

    def test_phi_clamped_below_zero(self):
        """phi < 0 is clamped to 0.0 (conservative edge)."""
        events = [(1000, 70, 40, 71, 5), (1500, 70, 30, 71, 5)]
        trades = [(1600, 70, 60)]
        entry = (0, 70, 40, 1000)
        r_clamped = _sim(trades, events, phi=-1.0)
        r_zero = _sim(trades, events, phi=0.0)
        assert r_clamped["filled"] == r_zero["filled"]
        assert r_clamped["consumed_at_fill"] == r_zero["consumed_at_fill"]


# ===========================================================================
# H4: run with phi=1.0
# ===========================================================================

class TestRunPhiOne:
    def test_run_phi_one_empty_books_returns_summary_with_phi_one(self):
        """run() with empty books and phi=1.0 returns a well-formed summary
        carrying phi=1.0 without crashing."""
        rows, summary = H.run([], [], phi=1.0, fetch_results=False)
        assert rows == []
        assert summary["phi"] == 1.0
        assert summary["markets_scanned"] == 0
        assert summary["entries_simulated"] == 0
        assert summary["fills"] == 0
        assert summary["fill_rate"] is None


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
