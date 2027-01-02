"""GAP105-05 second-pass edge audit for risk.py.

Existing suites already pin the primary surfaces; this file adds only edges
they leave open. NOT duplicated here (already covered):
- tests/test_risk.py: initialize, basic max_trade_dollars caps, blocking
  reasons, reset_daily peak/halt, cooldown, drawdown auto-resume, state_dict
  round trip, daily-loss breaker (exact limit / zero base / midnight), kelly
  cent-grid fee, liquidity wide/thin/missing book, is_halted pure read, check
  stale + window roll.
- tests/test_gap39_07_gap39_risk_drawdown_halt.py: market_asset explicit and
  unknown formats, compounding bands and probe reset, halt threshold and
  recovery boundaries (including exact -4% recovery), mtm required, zero total,
  auto-resume, daily resets/limits, zero portfolio, micro bootstrap for
  cash >= 0.02, exposure ceiling with/without mtm, cash floor, kelly min-EV
  and fractional multiplier, MAX_TRADE_RISK cap, cooldown expiry/win, summary
  format, state_dict/load_state_dict invalid values.
- tests/test_risk_market_loss.py: asset bucketing, window expiry (25h) and
  bucket pruning, unrealized peak replacement, realized+unrealized sums by
  asset, market_loss_exceeded 9.99/10.01 boundaries, size bounded.
- tests/test_risk_stale_quote.py: quote_timestamp bool/None/NaN/future, legacy
  dict, MarketInfo with now=None.
- tests/test_sizing_max_trade_risk.py: zero/negative/invalid caps, large bankroll.
- tests/test_gap40_06_gap40_risk_kill_switch_daily.py: stale/fresh market via
  check, cash floor under/above $10, summary/blocking reasons.
- tests/test_gap44_12_gap44_risk_kill_switch_daily_lockout.py: halt lockout,
  daily-loss halt, exposure ceiling via max_trade, cooldown, None market stale.

Gaps this file fills (new behaviour only):
1. check_liquidity malformed matrix: invalid side, bool/non-numeric/non-finite
   book, crossed/out-of-range prices, spread exactly at MAX allowed, depth
   exactly at MIN allowed, None/negative depth, and NO side validated
   independently of YES.
2. _is_stale: string/negative quote timestamps, exact age boundary (allowed),
   open_time (not just close_time), naive datetime ignored, dict close_time
   parsed by _parse_api_time, custom max_age_seconds, dict without timestamps
   when now is given.
3. max_trade_dollars: sub-0.02 cash branch (uses raw cash, not 50%), zero or
   negative cash, portfolio exactly 10.0 takes the normal ceiling path (not
   the 50% bootstrap), aggressive_fill=None falls back to AGGRESSIVE_FILL,
   MAX_TRADE_DOLLARS vs MAX_TRADE_RISK_DOLLARS precedence.
4. check: trade_cost exactly equal to max_trade is allowed (strictly greater
   blocks), invalid side rejected with a market present, per-market daily
   limit computed from the portfolio including exposure at its exact boundary.
5. _maybe_reset_daily: zero-P&L roll updates the window without emitting and
   does NOT clear a drawdown halt (only a daily-loss halt clears).
6. reset_daily: leaves daily_pnl/reset_date untouched (only the roll clears
   them), raises session_high to start_balance when start > high, preserves
   consecutive losses and prunes only expired buckets.
7. _prune_losses: keeps an entry exactly at the cutoff (>=) and pops a bucket
   left empty.
8. load_state_dict: non-dict input ignored, bool accepted for the loss count
   but rejected for timestamps (pinned as characterization), partial
   valid/invalid mix, empty date string ignored.
9. summary: total=0 division guard (cash shown 100%), total=None defaults to
   cash+exposure.
10. kelly_size: entry 0/100/negative rejected, win_prob 0 clamped, capped by
    MAX_TRADE_DOLLARS, series forwarded to the fee call (taker and maker).
11. record_market_loss: non-positive losses ignored; record_unrealized_loss
    <=0 pops the key; market_loss_exceeded combined realized+unrealized exact
    boundary; update_daily_pnl never halts on zero/negative start_balance;
    update_daily_pnl after a halt returns (False,"ok") while state.halted
    stays True (pinned characterization, reported as a finding).
"""
import math
import time
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

import config
import emit
import fees
import risk
from market_finder import MarketInfo
from risk import RiskManager


def _book(**kw):
    """A minimal orderbook object; check_liquidity only reads these fields."""
    base = dict(yes_bid=60, yes_ask=70, yes_liquidity=100,
                no_bid=30, no_ask=40, no_liquidity=100)
    base.update(kw)
    return SimpleNamespace(**base)


def _market(ticker="KXBTC15M-26NOV15-45", **kw):
    close = kw.pop("close_time", datetime.now(timezone.utc))
    return MarketInfo(
        ticker=ticker,
        series=kw.pop("series", "KXBTC15M"),
        close_time=close,
        strike=50.0,
        strike_type="binary",
        yes_bid=kw.pop("yes_bid", 60),
        yes_ask=kw.pop("yes_ask", 70),
        no_bid=kw.pop("no_bid", 30),
        no_ask=kw.pop("no_ask", 40),
        yes_liquidity=kw.pop("yes_liquidity", 100),
        no_liquidity=kw.pop("no_liquidity", 100),
        minutes_left=10.0,
        **kw,
    )


def _fm(**kw):
    """Fixed config for check-level sizing tests (defaults otherwise)."""
    config.EXPOSURE_CEILING_PCT = 1.0
    config.CASH_FLOOR_PCT = 0.0
    config.MIN_CASH_ABSOLUTE = 0.0
    config.PER_TRADE_PCT = 0.30
    config.MAX_TRADE_DOLLARS = 200.0
    config.MAX_TRADE_RISK_DOLLARS = 50.0
    for key, val in kw.items():
        setattr(config, key, val)


# ---------------------------------------------------------------------------
# 1. check_liquidity malformed matrix and exact boundaries
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("side", ["YES", "buy", "", None])
def test_check_liquidity_invalid_side_rejected(side):
    r = RiskManager()
    ok, reason = r.check_liquidity(_book(), side)
    assert ok is False
    assert "invalid side" in reason


@pytest.mark.parametrize("bid,ask", [
    (True, 70),        # bool is an int subclass; must be rejected explicitly
    (60, "70"),        # non-numeric ask
    (60, None),        # missing ask
])
def test_check_liquidity_bool_or_non_numeric_book_rejected(bid, ask):
    r = RiskManager()
    ok, reason = r.check_liquidity(_book(yes_bid=bid, yes_ask=ask), "yes")
    assert ok is False
    assert "no yes book" in reason


@pytest.mark.parametrize("bid,ask", [
    (math.nan, 70),
    (60, math.inf),
    (-math.inf, 70),
])
def test_check_liquidity_non_finite_book_rejected(bid, ask):
    r = RiskManager()
    ok, reason = r.check_liquidity(_book(yes_bid=bid, yes_ask=ask), "yes")
    assert ok is False
    assert "invalid yes book" in reason


@pytest.mark.parametrize("bid,ask", [
    (70, 70),      # no cross / zero spread
    (100, 50),     # bid above 99
    (0, 50),       # bid below 1
    (50, 100),     # ask above 99
    (-5, 50),      # negative bid
])
def test_check_liquidity_crossed_or_out_of_range_rejected(bid, ask):
    r = RiskManager()
    ok, reason = r.check_liquidity(_book(yes_bid=bid, yes_ask=ask), "yes")
    assert ok is False
    assert "invalid yes book" in reason


def test_check_liquidity_exact_spread_and_depth_boundaries_allowed():
    config.MAX_SPREAD_CENTS = 10
    config.MIN_DEPTH_CONTRACTS = 10.0
    r = RiskManager()
    # spread == MAX and depth == MIN are both allowed (strict > / <)
    ok, reason = r.check_liquidity(_book(yes_bid=50, yes_ask=60, yes_liquidity=10), "yes")
    assert ok is True and reason == "ok"
    # one cent wider / one contract thinner is rejected
    assert r.check_liquidity(_book(yes_bid=50, yes_ask=61, yes_liquidity=10), "yes")[0] is False
    assert r.check_liquidity(_book(yes_bid=50, yes_ask=60, yes_liquidity=9), "yes")[0] is False


def test_check_liquidity_no_side_validated_independently():
    config.MAX_SPREAD_CENTS = 10
    config.MIN_DEPTH_CONTRACTS = 10.0
    r = RiskManager()
    # YES crossed, NO healthy: NO must still pass
    assert r.check_liquidity(_book(yes_bid=95, yes_ask=95, no_bid=20, no_ask=30), "no")[0] is True
    # NO depth None/negative while YES healthy: YES passes, NO fails
    assert r.check_liquidity(_book(no_bid=20, no_ask=30, no_liquidity=None), "no")[0] is False
    assert r.check_liquidity(_book(no_bid=20, no_ask=30, no_liquidity=-1), "no")[0] is False
    assert r.check_liquidity(_book(no_bid=20, no_ask=30, no_liquidity=100), "yes")[0] is True


# ---------------------------------------------------------------------------
# 2. _is_stale malformed quotes, boundaries and time fields
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("quote", ["1700000000", -1])
def test_is_stale_string_or_negative_quote_timestamp_rejected(quote):
    m = SimpleNamespace(close_time=datetime.now(timezone.utc))
    assert RiskManager()._is_stale(m, now=time.time(), quote_timestamp=quote) is True


def test_is_stale_exact_age_boundary_allowed_just_over_rejected():
    m = SimpleNamespace(close_time=datetime.now(timezone.utc))
    now = 1000.0
    # exactly max_age old: code uses a strict >, so it is fresh
    assert RiskManager()._is_stale(m, max_age_seconds=1.0, now=now,
                                  quote_timestamp=now - 1.0) is False
    assert RiskManager()._is_stale(m, max_age_seconds=1.0, now=now,
                                  quote_timestamp=now - 1.001) is True


def test_is_stale_open_time_and_naive_datetime_rules():
    now = time.time()
    # open_time is checked too: a fresh close but ancient open is stale
    m = SimpleNamespace(close_time=datetime.now(timezone.utc),
                        open_time=datetime.now(timezone.utc) - timedelta(seconds=10))
    assert RiskManager()._is_stale(m, now=now) is True
    # naive datetimes are ignored (only tz-aware timestamps are treated as times)
    naive = SimpleNamespace(close_time=datetime.now() - timedelta(seconds=10))
    assert RiskManager()._is_stale(naive, now=now) is False


def test_is_stale_dict_close_time_parsed_and_custom_max_age():
    now = time.time()
    recent = (datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat()
    old = (datetime.now(timezone.utc) - timedelta(seconds=10)).isoformat()
    # a dict is parsed through _parse_api_time, not the MarketInfo-only rule
    assert RiskManager()._is_stale({"close_time": recent}, now=now) is False
    assert RiskManager()._is_stale({"close_time": old}, now=now) is True
    # custom max_age_seconds is honoured
    m = SimpleNamespace(close_time=datetime.now(timezone.utc) - timedelta(seconds=5))
    assert RiskManager()._is_stale(m, max_age_seconds=100, now=now) is False
    assert RiskManager()._is_stale(m, max_age_seconds=1, now=now) is True


def test_is_stale_dict_without_timestamps_and_now_not_stale():
    # The now=None/MarketInfo staleness rule does not apply to a dict with now given
    assert RiskManager()._is_stale({}, now=time.time()) is False
    assert RiskManager()._is_stale({"close_time": None}, now=time.time()) is False


# ---------------------------------------------------------------------------
# 3. max_trade_dollars sub-cent / boundary / config-default edges
# ---------------------------------------------------------------------------

def test_max_trade_sub_cent_cash_uses_raw_cash_not_half_cap():
    r = RiskManager()
    r.initialize(100.0)
    # available_cash < 0.02 -> cap is the cash itself, not 50% of it
    assert r.max_trade_dollars(0.01, 0.0) == 0.01
    assert r.max_trade_dollars(0.019, 0.0) == 0.019
    # zero/negative cash fails closed
    assert r.max_trade_dollars(0.0, 0.0) == 0.0
    assert r.max_trade_dollars(-5.0, 0.0) == 0.0


def test_max_trade_portfolio_exactly_10_uses_normal_ceiling():
    config.EXPOSURE_CEILING_PCT = 0.30
    config.CASH_FLOOR_PCT = 0.0
    config.MIN_CASH_ABSOLUTE = 0.0
    config.PER_TRADE_PCT = 0.5
    config.MAX_TRADE_DOLLARS = 1000.0
    config.MAX_TRADE_RISK_DOLLARS = 1000.0
    r = RiskManager()
    r.initialize(100.0)
    # portfolio == 10.0 is NOT bootstrap: 30% ceiling (3.0) binds, not 50% (5.0)
    assert r.max_trade_dollars(10.0, 0.0) == 3.0


def test_max_trade_aggressive_fill_none_falls_back_to_config():
    fees.FEE_RATE = 0.07
    config.AGGRESSIVE_FILL = False
    config.KELLY_FRACTION = 0.25
    config.MIN_EV_EDGE_PCT = 0.05
    config.PER_TRADE_PCT = 0.5
    config.MAX_TRADE_DOLLARS = 1000.0
    config.MAX_TRADE_RISK_DOLLARS = 1000.0
    config.CASH_FLOOR_PCT = 0.0
    config.MIN_CASH_ABSOLUTE = 0.0
    config.EXPOSURE_CEILING_PCT = 1.0
    r = RiskManager()
    r.initialize(100.0)
    # p=0.95 @ 90c: maker EV == 0.05 (passes), taker EV == 0.0437 (rejects)
    assert r.max_trade_dollars(
        100.0, 0.0, ticker="BTC-USD", win_prob=0.95,
        entry_price_cents=90, aggressive_fill=None) == 12.5
    assert r.max_trade_dollars(
        100.0, 0.0, ticker="BTC-USD", win_prob=0.95,
        entry_price_cents=90, aggressive_fill=True) == 0.0


def test_max_trade_max_trade_dollars_vs_max_trade_risk_precedence():
    r = RiskManager()
    r.initialize(100.0)
    config.PER_TRADE_PCT = 0.5
    config.CASH_FLOOR_PCT = 0.0
    config.MIN_CASH_ABSOLUTE = 0.0
    config.EXPOSURE_CEILING_PCT = 1.0
    config.MAX_TRADE_DOLLARS = 5.0
    config.MAX_TRADE_RISK_DOLLARS = 50.0
    assert r.max_trade_dollars(100.0, 0.0) == 5.0
    config.MAX_TRADE_DOLLARS = 100.0
    config.MAX_TRADE_RISK_DOLLARS = 5.0
    assert r.max_trade_dollars(100.0, 0.0) == 5.0


def test_max_trade_negative_exposure_cannot_create_capacity():
    r = RiskManager()
    r.initialize(100.0)
    assert r.max_trade_dollars(0.0, -1.0) == 0.0


# ---------------------------------------------------------------------------
# 4. check boundaries: exact max, invalid side, per-market limit
# ---------------------------------------------------------------------------

def test_check_trade_cost_equal_max_allowed_above_blocked():
    _fm(PER_TRADE_PCT=0.30, MAX_TRADE_DOLLARS=30.0,
        MAX_TRADE_RISK_DOLLARS=50.0)
    r = RiskManager()
    r.initialize(100.0)
    assert r.check(100.0, 0.0, 30.0, "TEST", side="yes") == (True, "ok")
    ok, reason = r.check(100.0, 0.0, 30.01, "TEST", side="yes")
    assert ok is False and "risk cap" in reason


def test_check_invalid_side_with_fresh_market_rejected():
    _fm()
    r = RiskManager()
    r.initialize(100.0)
    ok, reason = r.check(100.0, 0.0, 1.0, "TEST", market=_market(), side="YES", quote_timestamp=time.time())
    assert ok is False and "invalid side" in reason


def test_check_per_market_daily_limit_uses_portfolio_with_exposure():
    config.MARKET_DAILY_LOSS_PCT = 0.02
    _fm(EXPOSURE_CEILING_PCT=1.0, PER_TRADE_PCT=0.0018)
    r = RiskManager()
    r.initialize(1000.0)
    r.record_market_loss("KXBTC15M-X", 20.0)
    # exactly at the limit (2% of the 1000 portfolio) blocks
    ok, reason = r.check(1000.0, 0.0, 1.0, "KXBTC15M-X", side="yes")
    assert ok is False and "market daily loss limit reached" in reason
    # just below allows (per-trade cap is 1.8, cost 1.0 fits)
    r.state.market_daily_losses["BTC"] = [{"ts": time.time(), "loss": 19.99}]
    assert r.check(1000.0, 0.0, 1.0, "KXBTC15M-X", side="yes") == (True, "ok")
    # exposure counts toward the portfolio used for the limit
    r2 = RiskManager()
    r2.initialize(1000.0)
    r2.record_market_loss("KXBTC15M-X", 20.0)
    ok2, _ = r2.check(600.0, 400.0, 1.0, "KXBTC15M-X", side="yes")
    assert ok2 is False


# ---------------------------------------------------------------------------
# 5/6. daily roll and reset_daily boundaries
# ---------------------------------------------------------------------------

def test_maybe_reset_daily_zero_pnl_updates_window_skips_emit_and_keeps_drawdown_halt(monkeypatch):
    clock = {"t": 1000.0}
    monkeypatch.setattr(risk.time, "time", lambda: clock["t"])
    r = RiskManager()
    r.initialize(100.0)
    r.state.daily_pnl = 0.0
    r.state.daily_pnl_reset_date = "2026-01-01"
    r.state.halted = True
    r.state.halt_reason = "drawdown 50.0% > -8%"
    emitted = []
    monkeypatch.setattr(emit, "emit_event", lambda *a, **k: emitted.append((a, k)))
    clock["t"] += 86401
    r._maybe_reset_daily()
    assert r.state.daily_pnl == 0.0
    assert r.state.daily_pnl_reset_date != "2026-01-01"
    assert r.state.daily_pnl_reset_ts == clock["t"]
    # a drawdown halt survives the midnight roll (only a daily-loss halt clears)
    assert r.state.halted is True
    assert "drawdown" in r.state.halt_reason
    assert emitted == []


def test_reset_daily_keeps_daily_pnl_and_date_and_raises_peak_to_start():
    r = RiskManager()
    r.initialize(100.0)
    r.state.session_high = 50.0          # below start_balance
    r.state.daily_pnl = -10.0
    r.state.daily_pnl_reset_date = "2026-01-01"
    r.state.consecutive_losses = 2
    r.reset_daily()
    assert r.state.session_high == 100.0  # max(high, start)
    # reset_daily does not roll the daily window; only _maybe_reset_daily does
    assert r.state.daily_pnl == -10.0
    assert r.state.daily_pnl_reset_date == "2026-01-01"
    assert r.state.consecutive_losses == 2


def test_reset_daily_prunes_expired_but_keeps_recent_and_streak(monkeypatch):
    clock = {"t": 100000.0}
    monkeypatch.setattr(risk.time, "time", lambda: clock["t"])
    config.MARKET_LOSS_WINDOW_HOURS = 24.0
    r = RiskManager()
    r.initialize(100.0)
    r.state.consecutive_losses = 2
    r.state.market_daily_losses["BTC"] = [
        {"ts": clock["t"] - 25 * 3600, "loss": 5.0},
        {"ts": clock["t"] - 100, "loss": 1.0},
    ]
    r.state.market_daily_losses["ETH"] = [{"ts": clock["t"], "loss": 2.0}]
    r.reset_daily()
    assert [e["loss"] for e in r.state.market_daily_losses["BTC"]] == [1.0]
    assert "ETH" in r.state.market_daily_losses
    assert r.state.consecutive_losses == 2


def test_prune_losses_exact_cutoff_kept_and_empty_bucket_popped(monkeypatch):
    clock = {"t": 100000.0}
    monkeypatch.setattr(risk.time, "time", lambda: clock["t"])
    config.MARKET_LOSS_WINDOW_HOURS = 24.0
    r = RiskManager()
    r.initialize(100.0)
    cutoff = clock["t"] - 24 * 3600  # 13600.0
    r.state.market_daily_losses["BTC"] = [
        {"ts": cutoff, "loss": 1.0},        # exactly at cutoff: kept (>=)
        {"ts": cutoff - 1, "loss": 2.0},    # one second older: dropped
        {"ts": 5000.0, "loss": 3.0},        # old: dropped
    ]
    r.state.market_daily_losses["ETH"] = [{"ts": cutoff - 100, "loss": 9.0}]
    r._prune_losses()
    assert [e["loss"] for e in r.state.market_daily_losses["BTC"]] == [1.0]
    assert "ETH" not in r.state.market_daily_losses  # empty bucket popped


def test_record_market_loss_non_positive_ignored():
    r = RiskManager()
    r.initialize(100.0)
    r.record_market_loss("KXBTC15M-A", 0.0)
    r.record_market_loss("KXBTC15M-A", -5.0)
    assert r.state.market_daily_losses == {}
    assert r.market_loss_total("KXBTC15M-A") == 0.0


def test_record_unrealized_loss_non_positive_pops_key():
    r = RiskManager()
    r.initialize(100.0)
    r.record_unrealized_loss("KXBTC15M-B", 5.0)
    assert "KXBTC15M-B:unrealized" in r.state.market_daily_losses
    r.record_unrealized_loss("KXBTC15M-B", 0.0)
    assert "KXBTC15M-B:unrealized" not in r.state.market_daily_losses
    r.record_unrealized_loss("KXBTC15M-B", -1.0)
    assert "KXBTC15M-B:unrealized" not in r.state.market_daily_losses


def test_market_loss_exceeded_combined_realized_unrealized_exact_boundary():
    r = RiskManager()
    r.initialize(100.0)
    r.record_market_loss("KXBTC15M-R", 6.0)
    r.record_unrealized_loss("KXBTC15M-U", 4.0)
    # 6 realized + 4 unrealized in the BTC bucket = 10.0, which meets the limit
    assert r.market_loss_exceeded("KXBTC15M-Z", 10.0) is True
    assert r.market_loss_exceeded("KXBTC15M-Z", 10.01) is False


# ---------------------------------------------------------------------------
# 7/8. load_state_dict edges
# ---------------------------------------------------------------------------

def test_load_state_dict_non_dict_ignored():
    for value in (None, [], "x", 5):
        r = RiskManager()
        r.state.consecutive_losses = 2
        r.state.halted = True
        r.load_state_dict(value)
        assert r.state.consecutive_losses == 2
        assert r.state.halted is True


def test_load_state_dict_bool_and_type_quirks():
    r = RiskManager()
    r.load_state_dict({
        "consecutive_losses": True,       # bool is an int subclass and is stored
        "cooldown_started_at": True,      # timestamps reject bool
        "halted_at": True,                # timestamps reject bool
        "halted": "true",                 # must be a real JSON bool
        "halt_reason": 7,                 # must be a string
        "daily_pnl_reset_date": "",       # empty date ignored
    })
    assert r.state.consecutive_losses is True
    assert r.state.cooldown_started_at == 0.0
    assert r.state.halted_at == 0.0
    assert r.state.halted is False
    assert r.state.halt_reason == ""
    assert r.state.daily_pnl_reset_date == ""


def test_load_state_dict_partial_valid_invalid_mix():
    r = RiskManager()
    r.load_state_dict({
        "consecutive_losses": 2,
        "cooldown_started_at": 5000.0,
        "halted": True,
        "halted_at": "not a timestamp",   # invalid: stays 0
        "halt_reason": 7,                 # invalid: stays ""
        "daily_pnl_reset_date": "2027-01-02",
    })
    assert r.state.consecutive_losses == 2
    assert r.state.cooldown_started_at == 5000.0
    assert r.state.halted is True
    assert r.state.halted_at == 0.0
    assert r.state.halt_reason == ""
    assert r.state.daily_pnl_reset_date == "2027-01-02"


# ---------------------------------------------------------------------------
# 9. summary edges
# ---------------------------------------------------------------------------

def test_summary_zero_total_division_guard():
    r = RiskManager()
    r.initialize(100.0)
    summary = r.summary(5.0, 0.0, total_balance=0.0)
    assert "cash=$5.00(100%)" in summary
    assert "exp=$0.00(0%)" in summary
    assert "total=$0.00" in summary


def test_summary_total_none_defaults_to_cash_plus_exposure():
    r = RiskManager()
    r.initialize(100.0)
    summary = r.summary(50.0, 30.0)
    assert "cash=$50.00" in summary
    assert "exp=$30.00" in summary
    assert "total=$80.00" in summary


# ---------------------------------------------------------------------------
# 10. kelly_size malformed inputs and caps
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("entry", [0, 100, -1, 101])
def test_kelly_entry_price_zero_or_hundred_rejected(entry):
    r = RiskManager()
    r.initialize(100.0)
    assert r.kelly_size(0.99, entry, 100.0) == 0.0


def test_kelly_win_prob_zero_returns_zero():
    r = RiskManager()
    r.initialize(100.0)
    assert r.kelly_size(0.0, 50, 100.0) == 0.0


def test_kelly_max_trade_dollars_cap():
    fees.FEE_RATE = 0.07
    config.KELLY_FRACTION = 1.0
    config.MIN_EV_EDGE_PCT = 0.05
    config.MAX_TRADE_DOLLARS = 5.0
    config.MAX_TRADE_RISK_DOLLARS = 50.0
    r = RiskManager()
    r.initialize(100.0)
    # raw Kelly at p=0.99/1c is ~$99 on $100, capped by MAX_TRADE_DOLLARS
    assert r.kelly_size(0.99, 1, 100.0) == 5.0


def test_kelly_series_forwarded_to_fee_call(monkeypatch):
    fees.FEE_RATE = 0.07
    real_taker = fees.taker_fee_cents
    real_maker = fees.maker_fee_dollars
    seen = []

    def spy_taker(c, pr, *a, **kw):
        seen.append(("taker", kw.get("series")))
        return real_taker(c, pr, *a, **kw)

    def spy_maker(c, pr, *a, **kw):
        seen.append(("maker", kw.get("series")))
        return real_maker(c, pr, *a, **kw)

    monkeypatch.setattr(fees, "taker_fee_cents", spy_taker)
    monkeypatch.setattr(fees, "maker_fee_dollars", spy_maker)
    r = RiskManager()
    r.initialize(100.0)
    r.kelly_size(0.99, 50, 100.0, series="KXBTC15M")
    r.kelly_size(0.99, 50, 100.0, aggressive_fill=False, series="KXBTC15M")
    assert seen == [("taker", "KXBTC15M"), ("maker", "KXBTC15M")]


# ---------------------------------------------------------------------------
# 11. daily P&L edges (including a pinned return-value quirk)
# ---------------------------------------------------------------------------

def test_update_daily_pnl_zero_or_negative_start_balance_never_halts():
    r = RiskManager()
    r.state.daily_pnl_reset_date = time.strftime("%Y-%m-%d", time.gmtime())
    # never-initialized zero base: the breaker must not fire on a probe/loss
    assert r.update_daily_pnl(-1000.0) == (False, "ok")
    assert r.state.daily_pnl == -1000.0
    assert r.state.halted is False
    # negative start balance also yields a non-positive limit
    r.state.start_balance = -5.0
    assert r.update_daily_pnl(-1000.0) == (False, "ok")
    assert r.state.daily_pnl == -2000.0


def test_update_daily_pnl_after_halt_returns_ok_but_state_halted_characterization():
    """PINNED QUIRK (reported, not fixed): after the daily breaker halts, a
    further update_daily_pnl returns (False,"ok") because the halt block is
    skipped when already halted, while state.halted stays True and check()
    still blocks. Callers must read state.halted/check(), not the boolean."""
    config.DAILY_LOSS_LIMIT_PCT = 0.05
    r = RiskManager()
    r.initialize(100.0)
    assert r.update_daily_pnl(-5.0) == (True, r.state.halt_reason)
    assert r.state.halted is True
    assert r.update_daily_pnl(-1.0) == (False, "ok")
    assert r.state.halted is True
    assert "daily loss" in r.state.halt_reason
    ok, reason = r.check(100.0, 0.0, 1.0, "X", side="yes")
    assert ok is False and "daily loss circuit breaker" in reason
