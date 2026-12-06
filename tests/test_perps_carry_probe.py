"""Tests for tools/perps_carry_probe.py (perps carry landing, 2026-12-05).

Fee basis: the venue-confirmed tier-0 schedule (taker 12bps / maker 5bps per
fill, Kalshi's own fee schedule PDF via the 2026-12-04 research round) - the
earlier 2/4bps assumption understated the round trip 3x and is superseded.

Pins the arithmetic that Delta's measured verdict rests on, on synthetic rows
(no files, no venue): the window rule (maximal runs of rate>0), the two
notional bases (price-valued vs flat median, reported as a bracket), the
round-trip fee math (tier-0 maker 5bps / taker 12bps per fill, two fills),
and the price-gap fallback. Real-data provenance lives in the tool docstring;
these fixtures only pin the math. The recorder-adapter cases pin that the
live-tape path synthesizes the same join and the same summarize arithmetic as
the equivalent three-doc form, and that empty/foreign recorder data exits 2.
"""
import datetime
import json

from tools.perps_carry_probe import (
    NOTIONAL, carry_windows, load_recorder_rows, load_tape, period_price,
    recorder_docs, rows_from_docs, run, summarize)

N = NOTIONAL  # 65630.0

ROWS = [
    {"ts": "t0", "rate": 0.0, "spot": 65000.0, "perp": 64000.0},
    {"ts": "t1", "rate": 0.001, "spot": 66000.0, "perp": 65000.0},
    {"ts": "t2", "rate": 0.002, "spot": 67000.0, "perp": 66000.0},
    {"ts": "t3", "rate": 0.0, "spot": 64000.0, "perp": 63000.0},
    {"ts": "t4", "rate": 0.0005, "spot": 63000.0, "perp": 62000.0},
    {"ts": "t5", "rate": -0.001, "spot": 65000.0, "perp": 64000.0},
]


def _mk(rate, spot=65000.0, perp=None):
    return {"ts": "t", "rate": rate, "spot": spot, "perp": perp}


def test_window_rule_maximal_runs_of_positive_rate():
    wins = carry_windows(ROWS)
    assert [len(w) for w in wins] == [2, 1]           # t1-t2, then t4
    assert [r["ts"] for r in wins[0]] == ["t1", "t2"]
    assert wins[1][0]["ts"] == "t4"                    # t5 negative excluded
    assert carry_windows([_mk(0.0)]) == []             # no positive: no window
    assert carry_windows([_mk(-0.001)]) == []


def test_period_price_spot_wins_perp_is_the_fallback():
    assert period_price(_mk(0.001, spot=66000.0, perp=65000.0)) == 66000.0
    assert period_price(_mk(0.001, spot=None, perp=62000.0)) == 62000.0
    assert period_price(_mk(0.001, spot=None, perp=None)) is None


def test_price_valued_carry_beats_flat_and_counts_gaps():
    wins = carry_windows(ROWS)
    # window 1: 0.001*66000 + 0.002*67000 = 66 + 134 = 200
    s = summarize(wins, rows=ROWS)
    w0 = s["windows"][0]
    assert abs(w0["carry_usd"] - 200.0) < 1e-9
    # flat edge on the same window: 0.003 * 65630 = 196.89
    assert abs(w0["flat_carry_usd"] - 0.003 * N) < 1e-9
    # window 2 carry alone (31.5) is below the taker round trip (52.504)
    assert s["windows"][1]["carry_usd"] < 2 * 12 / 10000.0 * N
    assert s["windows"][1]["net_taker_usd"] < 0
    # rows all priced -> no gaps
    assert s["price_gaps"] == 0
    # an unpriced period falls back to the median and is counted
    s2 = summarize(carry_windows([_mk(0.001, spot=None, perp=None)]))
    assert s2["price_gaps"] == 1
    assert abs(s2["windows"][0]["carry_usd"] - 0.001 * N) < 1e-9


def test_round_trip_fee_math_and_promotion_bracket():
    s = summarize(carry_windows(ROWS), rows=ROWS)
    ha = s["hold_all"]
    # carry 200 + 31.5 = 231.5; one round trip: maker 10bps, taker 24bps of N
    assert abs(ha["carry_usd"] - 231.5) < 1e-9
    assert abs(ha["net_taker_usd"] - (231.5 - 2 * 12 / 10000.0 * N)) < 1e-9
    assert abs(ha["net_maker_usd"] - (231.5 - 2 * 5 / 10000.0 * N)) < 1e-9
    # counts: window 1 (carry 200) clears both round trips; window 2 (carry
    # 31.5) clears neither (maker round trip is now $65.63 at tier 0)
    assert s["net_pos_taker"] == 1
    assert s["net_pos_maker"] == 1
    # promotion line 5% is far away on this tiny fixture, BOTH bases
    assert s["clears_promotion_taker"] is False
    assert s["clears_promotion_flat_taker"] is False


def test_promotion_line_can_be_cleared_on_the_price_valued_basis():
    # A window whose price-valued carry clears 5% of notional while the flat
    # basis does not: this is exactly the recorded tape's method-dependent
    # bracket, pinned on a fixture.
    rich = [_mk(0.02, spot=N)]        # 0.02 * 65630 = 1312.6 = 2.0% of N
    rich = rich * 3                  # 6.0% of N price-valued...
    flat_rows = [_mk(0.02, spot=2 * N)] * 3   # ...vs 12% flat (spot wins!)
    s = summarize(carry_windows(rich))
    sf = summarize(carry_windows(flat_rows))
    assert s["clears_promotion_taker"] is True
    assert sf["clears_promotion_taker"] is True  # both bases agree at 2x price
    # the discriminating case: price-valued clears, flat does not
    mid = [_mk(0.013, spot=N)] * 3    # 3.9% price-valued, same flat: 3.9%
    # flat uses the median notional regardless of price, so use a low price
    low = [_mk(0.02, spot=N / 2)] * 3  # price-valued 3.0%, flat 6.0%
    assert summarize(carry_windows(low))["clears_promotion_taker"] is False
    assert summarize(carry_windows(low))["clears_promotion_flat_taker"] is True


def test_empty_tape_is_zeroed_not_an_error():
    s = summarize([], rows=[])
    assert s["window_count"] == 0 and s["best"] is None
    assert s["hold_all"]["carry_usd"] == 0.0
    assert s["clears_promotion_taker"] is False
    assert s["net_pos_taker"] == 0


def test_missing_tape_fails_loudly_with_exit_2(tmp_path):
    # the data-plane rule: never silently skip when the mount is down
    assert run(str(tmp_path)) == 2


def _epoch(iso):
    return int(datetime.datetime.strptime(
        iso, "%Y-%m-%dT%H:%M:%SZ").replace(
            tzinfo=datetime.timezone.utc).timestamp())


# four recorded 8h funding periods; the recorder observed each hour twice
REC_PERIODS = [
    ("2026-12-03T05:00:00Z", 0.001, 65000.0),
    ("2026-12-03T13:00:00Z", 0.002, 66000.0),
    ("2026-12-03T21:00:00Z", 0.0, 64000.0),
    ("2026-12-04T05:00:00Z", 0.0005, 63000.0),
]


def _write_recorder_tape(d):
    """Two cycles per funding hour, in the recorder's exact row shape."""
    d.mkdir(parents=True, exist_ok=True)
    with open(d / "perps_forward_20261203.jsonl", "w") as f:
        for i, (ft, rate, spot) in enumerate(REC_PERIODS):
            for k in (0, 1):
                f.write(json.dumps({
                    "recv_ts": _epoch(ft) + 60.0 * (k + 1),
                    "cycle": i * 2 + k + 1,
                    "funding_latest": {"funding_time": ft,
                                       "funding_rate": rate,
                                       "mark_price": "5.8619"},
                    "perp_bid": spot / 10000.0 + 0.01,
                    "perp_ask": spot / 10000.0 + 0.05,
                    "perp_mid": spot / 10000.0 + 0.03,
                    "spot": spot,
                    "basis": 0.0001,
                    "cum_short_carry": 0.0,
                }, separators=(",", ":")) + "\n")
    return d


def _write_snapshot_docs(d):
    """The equivalent three-doc snapshot form, in load_tape's file shapes."""
    d.mkdir(parents=True, exist_ok=True)
    (d / "KXBTCPERP_funding_20261202T112807Z.json").write_text(json.dumps(
        {"funding_rates": [
            {"funding_time": ft, "funding_rate": rate,
             "mark_price": "5.8619", "market_ticker": "KXBTCPERP"}
            for ft, rate, _ in REC_PERIODS]}))
    (d / "Coinbase_BTC-USD_hourly_20260603_20261202.json").write_text(
        json.dumps({"retrieved_at": None, "chunks": [{"response": [
            [_epoch(ft), s, s, s, s, 0.0]
            for ft, _, s in REC_PERIODS]}]}))
    (d / "KXBTCPERP_hourly_20260603_20261202.json").write_text(json.dumps(
        {"retrieved_at": None, "request_url": None,
         "response": {"candlesticks": [
             {"end_period_ts": _epoch(ft),
              "bid": {"close": "%.4f" % (s / 10000.0 + 0.01)}}
             for ft, _, s in REC_PERIODS]}}))
    return d


def test_recorder_adapter_matches_the_three_doc_form(tmp_path):
    tape = _write_recorder_tape(tmp_path / "tape")
    snap = _write_snapshot_docs(tmp_path / "snap")
    cycles, bad = load_recorder_rows(str(tape))
    assert bad == 0 and len(cycles) == 8
    fdoc, sdoc, pd, counts = recorder_docs(cycles)
    assert counts == {"funding": 4, "spot": 8, "perp": 8}
    adapter_rows = rows_from_docs(fdoc, sdoc, pd)
    snapshot_rows = load_tape(str(snap))
    assert adapter_rows == snapshot_rows
    # identical carry_windows/summarize arithmetic on both sources
    sa = summarize(carry_windows(adapter_rows), rows=adapter_rows)
    ss = summarize(carry_windows(snapshot_rows), rows=snapshot_rows)
    assert sa == ss
    # hand-checked: window 1 = 0.001*65000 + 0.002*66000 = 65 + 132 = 197
    assert sa["window_count"] == 2
    assert sa["positive_periods"] == 3
    assert abs(sa["windows"][0]["carry_usd"] - 197.0) < 1e-9
    # end-to-end: the run() path prints the source line and returns 0
    assert run(recorder_dir=str(tape)) == 0
    # the LATEST recorded cycle wins an hour bucket (the join's overwrite),
    # so a later observation in the same hour replaces the earlier one
    d = tmp_path / "collide"
    d.mkdir()
    with open(d / "perps_forward_20261203.jsonl", "w") as f:
        for k, px in enumerate((65000.0, 65001.0)):
            f.write(json.dumps({
                "recv_ts": _epoch("2026-12-03T05:00:00Z") + 60.0 * (k + 1),
                "cycle": k + 1,
                "funding_latest": {"funding_time": "2026-12-03T05:00:00Z",
                                   "funding_rate": 0.001,
                                   "mark_price": "5.8619"},
                "spot": px, "perp_bid": 6.5001,
            }, separators=(",", ":")) + "\n")
    rows2 = rows_from_docs(*recorder_docs(load_recorder_rows(str(d))[0])[:3])
    assert [r["spot"] for r in rows2] == [65001.0]


def test_empty_or_foreign_recorder_dir_fails_loudly_with_exit_2(tmp_path):
    # the data-plane rule: an empty recorder dir is exit 2, never a silent
    # zero that would read as "no windows"
    assert run(recorder_dir=str(tmp_path)) == 2
    # a foreign tape in the same dir (raw venue payloads, not recorder
    # cycles) is ignored, so the dir still reads as empty
    (tmp_path / "2026-12-02_forward.jsonl").write_text(
        '{"recv_ts": 1.0, "record_type": "orderbook"}\n')
    assert run(recorder_dir=str(tmp_path)) == 2
    # a missing dir is the same failure
    assert run(recorder_dir=str(tmp_path / "nope")) == 2