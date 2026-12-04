"""Recorded-fixture tests for tools/crossvenue_pmp_measure.py.

The fixture is 12 rows shaped exactly like the keyless feed
(https://predictionmarketspicks.com/api/public/btc15m-venue-pairs?format=csv):
a Kalshi mid and a Polymarket price read five minutes before close, each venue
graded on its own settlement. The rows are constructed so each bucket's
expected sign is known by construction:

- k_cheap_by_8plus: Kalshi 8c+ below Polymarket -> buy Kalshi UP at mid. The
  fixture makes UP win 50% against a 40 mid, so EV is exactly +10c.
- k_rich_by_8plus: Kalshi 8c+ above Polymarket -> buy Kalshi DOWN at mid. The
  fixture makes UP win 2 of 4 (50%) against a 60 mid: the DOWN edge is
  mean_mid - rate = 60 - 50 = +10c at mid, the mirror image of the cheap
  bucket, so a sign error in either branch fails this test.
- agree_within_4: calibrated by construction (UP wins exactly at the mid's
  implied rate) -> EV exactly 0.0, the null control every real run must
  reproduce in its agreement bucket.
- one disagreement row in the within-5bps set, to pin the settlement-risk line.

First measurement on the real feed (2026-12-04, 14 keyless days, n=1,916):
polymarket-us k_rich_by_8plus n=85 up_rate=0.506 mean_mid=57.64 -> +7.05c at
mid, +5.30c net of the worst-case fee; polymarket-intl k_rich_by_8plus the
OPPOSITE sign (-5.84c) and 1.22% settle disagreement (5.93% within 5bps) -
the two venues' gaps are not the same information because their settlement
sources differ.
"""
import csv
import os
import tempfile

from tools.crossvenue_pmp_measure import TAKER_FEE_WORST_CENTS, load, report

FIXTURE = """window_close_at,kalshi_ticker,kalshi_mid_t5_c,kalshi_up,venue,poly_price_t5_c,poly_t5_offset_s,poly_up,poly_volume,directions_agree,realized_move_bps
2026-12-01T00:00:00+00:00,KXBTC15M-30NOV301900-00,40.0,true,polymarket-us,50.0,0,true,,true,4.0
2026-12-01T00:15:00+00:00,KXBTC15M-30NOV301915-15,40.0,true,polymarket-us,49.0,3,true,,true,4.5
2026-12-01T00:30:00+00:00,KXBTC15M-30NOV301930-30,40.0,false,polymarket-us,51.0,1,false,,true,-4.2
2026-12-01T00:45:00+00:00,KXBTC15M-30NOV301945-45,40.0,false,polymarket-us,48.0,2,true,,true,-3.8
2026-12-01T01:00:00+00:00,KXBTC15M-30NOV302000-00,60.0,true,polymarket-us,50.0,0,false,,true,4.0
2026-12-01T01:15:00+00:00,KXBTC15M-30NOV302015-15,60.0,true,polymarket-us,51.0,4,true,,true,4.5
2026-12-01T01:30:00+00:00,KXBTC15M-30NOV302030-30,60.0,false,polymarket-us,49.0,1,false,,true,-4.2
2026-12-01T01:45:00+00:00,KXBTC15M-30NOV302045-45,60.0,false,polymarket-us,52.0,2,true,,true,-3.8
2026-12-01T02:00:00+00:00,KXBTC15M-30NOV302100-00,50.0,true,polymarket-us,50.0,0,true,,true,1.0
2026-12-01T02:15:00+00:00,KXBTC15M-30NOV302115-15,50.0,false,polymarket-us,49.0,3,false,,true,-1.0
2026-12-01T02:30:00+00:00,KXBTC15M-30NOV302130-30,44.0,true,polymarket-us,44.0,0,false,,false,0.4
2026-12-01T02:45:00+00:00,KXBTC15M-30NOV302145-45,broken,true,polymarket-us,44.0,0,false,,false,0.4
"""


def _write_fixture():
    fd, path = tempfile.mkstemp(suffix=".csv")
    with os.fdopen(fd, "w") as f:
        f.write(FIXTURE)
    return path


def test_load_skips_only_malformed_price_rows():
    path = _write_fixture()
    try:
        rows = load(path)
    finally:
        os.unlink(path)
    assert len(rows) == 11  # 12 written, 1 unparseable price
    assert rows[0]["k_mid"] == 40.0 and rows[0]["k_up"] is True
    assert rows[-1]["agree"] is False  # the settlement-disagreement row


def test_bucket_arithmetic_is_pinned(tmp_path, capsys):
    path = _write_fixture()
    try:
        report(load(path), "fixture")
    finally:
        os.unlink(path)
    out = capsys.readouterr().out
    # agreement bucket is the null control: EV exactly 0.0 (1 of 2 UP vs 50 mid)
    assert "agree_within_4" in out and "ev_cents_at_mid= +0.00" in out
    # k cheap by 8+: UP wins 50% against a 40 mid -> +10c at mid
    assert "k_cheap_by_8plus" in out and "ev_cents_at_mid=+10.00" in out
    # k rich by 8+: UP wins 50% against a 60 mid -> DOWN edge +10c at mid
    assert "k_rich_by_8plus" in out and "ev_cents_at_mid=+10.00" in out
    # net of the worst-case 1.75c taker fee
    assert "net_of_fee= +8.25" in out
    # settlement disagreement line: 1 of 11, and 1 of the 11 within 5bps
    assert "settle disagreement: 1/11" in out


def test_fee_constant_is_the_p_half_worst_case():
    # 0.07 * 0.5 * 0.5 rounded up to the cent
    assert TAKER_FEE_WORST_CENTS == 1.75