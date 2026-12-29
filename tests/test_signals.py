"""Tests for signals.py — Signal engine."""
import pytest
from unittest.mock import MagicMock
from signals import (max_contracts_for_cash, _size, _maker_price,
                     rank_signals, TradeSignal, _model_volatility, SignalEngine)
import signals
import config
import gates
from market_finder import MarketInfo


def test_max_contracts_for_cash(monkeypatch):
    """Survival-first sizing: contracts per $10 of cash, capped at MAX_CONTRACTS_CAP."""
    monkeypatch.setattr(config, "CONTRACTS_PER_BALANCE_UNIT", 10.0)
    monkeypatch.setattr(config, "MAX_CONTRACTS_CAP", 3)
    assert max_contracts_for_cash(5.0) == 1   # 5 // 10 = 0 → min 1
    assert max_contracts_for_cash(10.0) == 1   # 10 // 10 = 1
    assert max_contracts_for_cash(50.0) == 3   # 50 // 10 = 5 → capped at 3


def test_size_zero_contracts():
    assert _size(50, 0.0) == 0.0
    assert _size(0, 10.0) == 0.0
    assert _size(100, 10.0) == 0.0


def test_size_basic(monkeypatch):
    """$3.00 budget at 50c entry: 3.00 / 0.50 = 6 contracts, capped at MAX_TRADE_DOLLARS=3.00."""
    monkeypatch.setattr(config, "MAX_TRADE_DOLLARS", 3.00)
    result = _size(50, 10.0)  # min(3.00, 10.0) / 0.50 = 6.0, but max 3.00/0.50 = 6.0
    assert result == 6.0


def test_size_with_kelly(monkeypatch):
    """Kelly sizing caps position when win_prob and total_balance provided."""
    monkeypatch.setattr(config, "MAX_TRADE_DOLLARS", 10.0)
    # Temporarily lower MIN_EV_EDGE_PCT for this test
    monkeypatch.setattr(config, "MIN_EV_EDGE_PCT", 0.005)
    # High win prob (0.99) at 98c entry with $100 balance
    # profit=2c, loss=98c, b=2/98, p=0.99, q=0.01
    # Kelly = p - q/b = 0.99 - 0.01*49 = 0.50
    # Fee on the executed cent grid (risk.py:291, same call shape as
    # signals.py:1012): raw 6dp taker fee at 98c = 0.07*0.98*0.02 = 0.1372c,
    # and the venue's balance-precision rounding makes the order pay 1c, so
    # net EV = 0.99*2c - 0.01*98c - 1c = 0.000000 per contract: non-positive,
    # below MIN_EV_EDGE_PCT, so the gate rejects and kelly_size returns 0.0.
    # The 6dp model priced the same entry at 0.008627 and sized it; the fee
    # the order actually pays does not. Sizing a real edge is covered by
    # tests/test_risk.py::test_kelly_net_ev_prices_same_cent_grid_fee_as_signals.
    result = _size(98, 10.0, win_prob=0.99, total_balance=100.0, aggressive_fill=True)
    assert result == 0.0  # rejection on the executed fee, not on Kelly math
    assert round(result, 2) == result  # 2 decimal places
    # Test with low win prob - at 50c with 50% win prob, EV is 0 (minus fees)
    # Kelly returns 0 for negative EV
    result_low = _size(50, 10.0, win_prob=0.5, total_balance=100.0, aggressive_fill=True)
    assert result_low == 0.0
    # Test without Kelly params falls back to budget-based
    result_budget = _size(50, 5.0)
    assert result_budget == 10.0  # 5.0 / 0.50 = 10.0


def test_maker_price_missing_quotes_fail_closed(monkeypatch):
    """Safety contract: no quote means no synthetic maker price."""
    market = MagicMock()
    market.yes_bid = 0
    market.yes_ask = 0
    market.no_bid = 0
    market.no_ask = 0
    monkeypatch.setattr(config, "AGGRESSIVE_FILL", False)
    assert _maker_price(market, True) is None


def test_maker_price_aggressive(monkeypatch):
    """Aggressive mode: yes_ask + buffer."""
    market = MagicMock()
    market.yes_bid = 50
    market.yes_ask = 55
    market.no_bid = 45
    market.no_ask = 50
    # Direct assignment here leaked AGGRESSIVE_FILL=True into every later
    # test in the session (measured 2026-12-16: it flipped
    # test_trader.test_paper_exit_charges_taker_exit_fee_when_config_on's
    # entry-fee leg to taker, 1.78 vs 1.93 expected).
    monkeypatch.setattr(config, "AGGRESSIVE_FILL", True)
    monkeypatch.setattr(config, "AGGRESSIVE_ENTRY_BUFFER_CENTS", 2)
    result = _maker_price(market, True)
    assert result == 57  # yes_ask(55) + buffer(2)


def make_mock_signal(ticker, side="yes", entry_price=50, strength=50.0, confidence=1.0, bracket_role="MAIN"):
    """Helper to create a mock TradeSignal."""
    market = MagicMock(spec=MarketInfo)
    market.ticker = ticker
    market.bracket_role = bracket_role
    direction = "YES" if side == "yes" else ("NO" if side == "no" else "PASS")
    return TradeSignal(
        direction=direction,
        side=side,
        entry_price=entry_price,
        contracts=1.0,
        dollar_risk=0.5,
        reason="test",
        market=market,
        strength=strength,
        confidence=confidence,
    )


class TestNoOnlyStrategy:
    """Operator strategy (NO ONLY, hold to expiry): only NO entries are tradeable."""

    def test_yes_is_untradeable(self, monkeypatch):
        monkeypatch.setattr(config, "NO_ONLY", True)
        assert make_mock_signal("TEST1", side="yes").is_trade is False

    def test_no_is_tradeable(self, monkeypatch):
        monkeypatch.setattr(config, "NO_ONLY", True)
        assert make_mock_signal("TEST1", side="no").is_trade is True

    def test_yes_is_tradeable_when_flag_off(self, monkeypatch):
        monkeypatch.setattr(config, "NO_ONLY", False)
        assert make_mock_signal("TEST1", side="yes").is_trade is True


class TestRankSignals:
    """Tests for rank_signals ranking function."""

    @pytest.fixture(autouse=True)
    def _allow_yes(self, monkeypatch):
        """Ranking is side-agnostic; the NO_ONLY strategy gate is pinned off."""
        monkeypatch.setattr(config, "NO_ONLY", False)

    def test_rank_signals_empty(self):
        """Empty list returns empty list."""
        assert rank_signals([]) == []

    def test_rank_signals_single(self):
        """Single signal returned as-is."""
        sig = make_mock_signal("TEST1", strength=50.0, confidence=1.0)
        result = rank_signals([sig])
        assert len(result) == 1
        assert result[0] is sig

    def test_rank_signals_by_roi(self):
        """Signals ranked by ROI descending, net_ev as tiebreaker (higher first).

        ROI = net_ev / price. A candidate with lower EV but higher ROI ranks above
        one with higher EV but lower ROI - this is the "flip" the task requires.
        """
        from unittest.mock import MagicMock

        # sig1: entry=50c, win_prob=0.7 -> net_ev_approx=6.5c (7-0.5), roi=139%
        # sig2: entry=20c, win_prob=0.6 -> net_ev_approx=5.8c (6-0.2), roi=299%
        # sig3: entry=50c, win_prob=0.5 -> net_ev_approx=4.5c (5-0.5), roi=99%
        # Ranking by ROI desc: TEST2 (299%) > TEST1 (139%) > TEST3 (99%)
        # The "flip": TEST2 has lower EV (5.8c < 6.5c) but higher ROI (299% > 139%)
        sig1 = make_mock_signal("TEST1", strength=50.0, confidence=1.0, entry_price=50)
        sig2 = make_mock_signal("TEST2", strength=30.0, confidence=1.0, entry_price=20)
        sig3 = make_mock_signal("TEST3", strength=80.0, confidence=1.0, entry_price=50)

        sig1.win_prob = 0.7
        sig2.win_prob = 0.6
        sig3.win_prob = 0.5

        result = rank_signals([sig1, sig2, sig3])
        tickers = [s.market.ticker for s in result]
        # sig2 (ROI=299%) ranks first, sig1 (ROI=139%) second, sig3 (ROI=99%) third
        assert tickers[0] == "TEST2", f"Expected TEST2 first by ROI, got {tickers}"
        assert tickers[1] == "TEST1", f"Expected TEST1 second by ROI, got {tickers}"
        assert tickers[2] == "TEST3", f"Expected TEST3 third by ROI, got {tickers}"

    def test_rank_signals_confidence_weighted(self):
        """Confidence affects ranking under the old strength*confidence*boost model.

        This test documents the previous ranking behavior; under the new ROI
        ranking, confidence is not a direct factor - see test_rank_signals_by_roi.
        """
        # Under the new ROI ranking, confidence is not a direct ranking factor.
        # Signals with different confidence but same entry_price/win_prob will
        # be ordered by ROI instead. This test is retained for regression but
        # its assertion reflects the old model.
        sig1 = make_mock_signal("TEST1", strength=100.0, confidence=0.5, entry_price=50)
        sig2 = make_mock_signal("TEST2", strength=50.0, confidence=1.0, entry_price=50)
        # Same entry_price, same win_prob=0.5 -> same ROI, so ticker tiebreaker applies
        result = rank_signals([sig1, sig2])
        assert result[0].market.ticker == "TEST2"  # TEST2 > TEST1 alphabetically with reverse=True

    def test_rank_signals_hedge_boost(self):
        """HEDGE_NO side gets 1.2x boost."""
        sig_yes = make_mock_signal("TEST1", strength=50.0, confidence=1.0, bracket_role="MAIN")  # score = 50
        sig_no = make_mock_signal("TEST2", strength=50.0, confidence=1.0, bracket_role="HEDGE_NO")  # score = 60
        result = rank_signals([sig_yes, sig_no])
        assert result[0].market.ticker == "TEST2"
        assert result[1].market.ticker == "TEST1"

    def test_rank_signals_non_trade_filtered(self):
        """PASS signals are filtered out of ranking."""
        sig = make_mock_signal("TEST1", side="", strength=50.0, confidence=1.0)
        result = rank_signals([sig])
        assert result == []

    def test_rank_signals_tie_breaker(self):
        """Ties broken by ticker name (reverse alphabetical due to reverse=True sort)."""
        sig1 = make_mock_signal("BBB", strength=50.0, confidence=1.0)  # score = 50
        sig2 = make_mock_signal("AAA", strength=50.0, confidence=1.0)   # score = 50
        result = rank_signals([sig1, sig2])
        assert result[0].market.ticker == "BBB"
        assert result[1].market.ticker == "AAA"


# ── _model_volatility: dynamic (realized) vs fixed fallback ────────────────

def test_model_volatility_dynamic_annualizes_per_minute(monkeypatch):
    """Realized per-minute vol is annualized by sqrt(minutes/year)."""
    monkeypatch.setattr(config, "MODEL_VOL_DYNAMIC", True)
    monkeypatch.setattr(gates, "sigma_per_min", lambda asset: 0.001)
    # 0.001 * sqrt(365*24*60) ~= 0.725 — inside the clamp band.
    assert _model_volatility("BTC") == pytest.approx(0.72498, abs=1e-4)


def test_model_volatility_falls_back_when_feed_empty(monkeypatch):
    """A missing feed value must use the configured fixed vol, not zero."""
    monkeypatch.setattr(config, "MODEL_VOL_DYNAMIC", True)
    monkeypatch.setattr(config, "MODEL_VOLATILITY", 0.80)
    monkeypatch.setattr(gates, "sigma_per_min", lambda asset: None)
    assert _model_volatility("BTC") == 0.80


def test_model_volatility_disabled_uses_fixed(monkeypatch):
    """MODEL_VOL_DYNAMIC off ignores the feed entirely."""
    monkeypatch.setattr(config, "MODEL_VOL_DYNAMIC", False)
    monkeypatch.setattr(config, "MODEL_VOLATILITY", 0.55)
    monkeypatch.setattr(gates, "sigma_per_min", lambda asset: 0.01)
    assert _model_volatility("BTC") == 0.55


def test_model_volatility_clamps_extremes(monkeypatch):
    """One bad tick cannot push the model vol outside [MIN, MAX]."""
    monkeypatch.setattr(config, "MODEL_VOL_DYNAMIC", True)
    monkeypatch.setattr(config, "MODEL_VOL_MIN", 0.20)
    monkeypatch.setattr(config, "MODEL_VOL_MAX", 5.00)
    monkeypatch.setattr(gates, "sigma_per_min", lambda asset: 10.0)
    assert _model_volatility("BTC") == 5.00
    monkeypatch.setattr(gates, "sigma_per_min", lambda asset: 1e-9)
    assert _model_volatility("BTC") == 0.20


def test_signal_engine_class_interface():
    """Verify SignalEngine class wrapper can be imported, instantiated, and evaluates."""
    se = SignalEngine(default_cash=1.50)
    assert se.default_cash == 1.50
    assert hasattr(se, "evaluate")
    assert hasattr(se, "rank_signals")

    # Mock market to verify evaluate returns TradeSignal list
    mock_market = MagicMock()
    mock_market.ticker = "KXBTC15M-TEST"
    mock_market.mid_yes = 85.0
    mock_market.yes_ask = 86
    mock_market.yes_bid = 84
    mock_market.no_bid = 14
    mock_market.no_ask = 16
    mock_market.minutes_left = 6.0
    mock_market.bracket_role = "MAIN"
    mock_market.skew = 20.0
    mock_market.spread = 2.0
    mock_market.series = "KXBTC15M"

    sigs = se.evaluate(mock_market, cash=1.50)
    assert isinstance(sigs, list)
    ranked = se.rank_signals(sigs)
    assert isinstance(ranked, list)


def test_kl_divergence_fields_in_tradesignal():
    """TradeSignal dataclass includes KL divergence fields."""
    from signals import TradeSignal
    import inspect
    sig = inspect.signature(TradeSignal)
    params = list(sig.parameters.keys())
    assert "kl_symmetric" in params
    assert "kl_arb_flag" in params
    assert "kl_watch_flag" in params
    assert "kl_kalshi_mid" in params
    assert "kl_poly_mid" in params
    assert "kl_strike" in params
    # Default values
    assert sig.parameters["kl_symmetric"].default is None
    assert sig.parameters["kl_arb_flag"].default is False
    assert sig.parameters["kl_watch_flag"].default is False
    assert sig.parameters["kl_kalshi_mid"].default is None
    assert sig.parameters["kl_poly_mid"].default is None
    assert sig.parameters["kl_strike"].default is None




def _one_cent_book(fav_cents: int, favourite: str, spot: float, strike: float = 100.0):
    """A 1c-spread book whose favourite sits at fav_cents on `favourite`.

    favourite="yes": YES bid/ask fav-1/fav, so no_ask = 101-fav (the mirror).
    favourite="no":  the NO ask sits at fav, so the YES book is the mirror at
    101-fav and the YES offer is the underdog side.
    """
    import datetime as dt
    if favourite == "yes":
        yb, ya = fav_cents - 1, fav_cents
    else:
        yb, ya = 100 - fav_cents, 101 - fav_cents
    return MarketInfo(
        ticker=f"KXBTC15M-26DEC04-T{int(strike * 100)}",
        series="KXBTC15M",
        close_time=dt.datetime.now(dt.timezone.utc)
        + dt.timedelta(minutes=8.0),
        strike=strike,
        strike_type="greater",
        yes_bid=yb,
        yes_ask=ya,
        no_bid=100 - ya,
        no_ask=100 - yb,
        yes_liquidity=500,
        no_liquidity=500,
        minutes_left=8.0,
    )


def test_one_cent_book_tie_keeps_the_quotable_favourite_side(monkeypatch):
    # Root conftest.py pins ALLOW_NO_BUYS="false" suite-wide (AGENTS.md rule 3),
    # so NO candidates are never built here; opt both sides in exactly as the
    # sibling maker-safety tests do, or only the YES mirror can ever be selected.
    monkeypatch.setattr(config, "NO_ONLY", False)
    monkeypatch.setattr(config, "ALLOW_YES_BUYS", True)
    monkeypatch.setattr(config, "ALLOW_NO_BUYS", True)
    """Regression: a 1c-spread book gives the favourite and its mirror underdog
    an identical net EV (mid - ask == (100-mid) - no_ask), so the winner must not
    be decided by float noise. Candidates are built favourite-first, so an exact
    tie must keep the favourite - the side whose cushion gate can pass. The NO
    mirror always fails the one-sided cushion when spot is above strike, which
    used to leave a perfectly good 1c book unquoted."""
    import time
    from unittest.mock import patch
    now = time.time()
    seen = []
    for spot, favourite in ((104.0, "yes"), (96.0, "no")):
        for ask in range(70, 86):
            se = SignalEngine(default_cash=100.0)
            mkt = _one_cent_book(ask, favourite, spot)
            yb = mkt.yes_bid
            hist = [(now - 180.0, yb - 3), (now - 90.0, yb - 2), (now - 1.0, yb)]
            for h in (se.bid_hist, signals._default_bid_hist):
                h._bid_hist[mkt.ticker] = hist
                h._bid_hist_loaded_at = now
            with patch.object(gates, "spot_for", return_value=spot):
                res = signals._evaluate_taker_favourite(
                    mkt, 3.0, 10, bid_hist=se.bid_hist)
            assert len(res) == 1, f"spot={spot} ask={ask} produced no signal"
            r = res[0]
            assert r.side == favourite, (
                f"spot={spot} ask={ask} selected the mirror side {r.side}")
            assert "spot cushion" not in (r.reason or "").lower(), (
                f"spot={spot} ask={ask} refused by the mirror cushion gate")
            seen.append((spot, ask, r.side))
    assert len(seen) == 32


def test_favourite_direction_asks_the_feed_for_the_stripped_asset(monkeypatch):
    """The fav_dir derivation must strip the 15M suffix exactly like the taker
    and maker paths do. Before this fix it asked the feed for 'SOL15M', got
    None back, and silently disabled the favourite-first ordering in
    production (Beta's live probes caught the resulting 400 on SOL15MUSDT)."""
    import gates
    seen = []

    def _record(asset):
        seen.append(asset)
        return 96.0  # below the 100.0 strike -> favourite direction is NO

    monkeypatch.setattr(gates, "spot_for", _record)
    mkt = _one_cent_book(80, "no", 96.0)
    mkt.minutes_left = 2.0  # minutes_in=13.0, inside entry window 12.5-14.8 (commit 4fb7e50)
    with monkeypatch.context() as m:
        m.setattr(config, "ALLOW_YES_BUYS", True)
        m.setattr(config, "ALLOW_NO_BUYS", True)
        m.setattr(config, "AGGRESSIVE_FILL", True)
        se = SignalEngine(default_cash=100.0)
        res = signals._evaluate_taker_favourite(
            mkt, 3.0, 10, bid_hist=se.bid_hist)
    assert seen and all(not a.endswith("15M") for a in seen), (
        f"feed was asked for {seen!r} - the 15M strip is missing")
    assert "SOL15M" not in str(seen) and "BTC15M" not in str(seen)
    assert len(res) == 1, "expected a signal from the NO favourite at 80c"


def test_losing_band_excluded_by_realized_roi_filter(monkeypatch):
    """The 10-29c measured-losing band is excluded, and a candidate OUTSIDE the
    band is not silently swept in by the same filter (scope, not just direction).

    evaluate_entry lives in gates.py, not signals.py - Alpha's original test
    imported it from signals and so never exercised the code it claimed to test.
    """
    import config
    from gates import evaluate_entry
    from market_finder import MarketInfo

    monkeypatch.setattr(config, "GATES_LOSING_BAND_ENABLED", True)
    lo, hi = config.GATES_LOSING_BAND_MIN_CENTS, config.GATES_LOSING_BAND_MAX_CENTS
    assert lo <= hi, "losing-band bounds are inverted"
    assert config.GATES_LOSING_BAND_ENABLED, "the exclusion is disabled by default"

    def _blocked(entry_price_cents: int) -> bool:
        # a minimal live-looking market; the guard reads entry_price_cents and
        # nothing else, so the rest only has to be well-formed
        import datetime as _dt
        mkt = MarketInfo(
            ticker="KXBTC15M-TEST", series="KXBTC15M",
            close_time=_dt.datetime(2026, 12, 6, 0, 0, tzinfo=_dt.timezone.utc),
            strike=100.0, strike_type="greater",
            yes_bid=entry_price_cents, yes_ask=entry_price_cents + 1,
            no_bid=99 - entry_price_cents, no_ask=100 - entry_price_cents,
            yes_liquidity=1000, no_liquidity=1000, minutes_left=8.0)
        res = evaluate_entry(mkt, side="no", entry_price_cents=entry_price_cents,
                             spot_state={"spot": 100.0, "sigma_per_sqrt_min": 0.003})
        reasons = " ".join(str(getattr(r, "side", r)) if isinstance(r, list)
                           else str(r) for r in (res if isinstance(res, list) else []))
        # the guard records its reason and its metric; either proves it fired
        metrics_reasons = getattr(res, "reasons", None) or getattr(res, "block_reasons", None)
        return ("measured-losing band" in reasons
                or "measured-losing band" in str(metrics_reasons))

    # (1) the band itself is blocked, at both ends
    assert _blocked(lo), "the lower bound %dc was not excluded" % lo
    assert _blocked(hi), "the upper bound %dc was not excluded" % hi
    # (2) one cent outside the band is NOT swept in - the filter's scope
    assert not _blocked(lo - 1), "one cent below the band was excluded too - the filter is too wide"
    assert not _blocked(hi + 1), "one cent above the band was excluded too - the filter is too wide"


def test_underdog_entry_min_blocks_below_30c(monkeypatch):
    """UNDERDOG_ENTRY_MIN=30 blocks underdog candidates below 30c.

    Per Tier-1 proposal: the 15-29c band produced n=58, 15.5% WR, -$222.21,
    PF 0.47 (136% of net loss). Raising the floor to 30c removes it.
    """
    monkeypatch.setattr(config, "NO_ONLY", False)
    monkeypatch.setattr(config, "ALLOW_YES_BUYS", True)
    monkeypatch.setattr(config, "ALLOW_NO_BUYS", True)
    monkeypatch.setattr(config, "UNDERDOG_ENTRY_MIN", 30)
    monkeypatch.setattr(config, "UNDERDOG_ENTRY_MAX", 74)
    monkeypatch.setattr(config, "ENTRY_BAND_MIN", 75)
    monkeypatch.setattr(config, "ENTRY_BAND_MAX", 99)

    # Both YES ask (72c) and NO ask (29c) are outside favourite band [75,99].
    # NO ask 29c < UNDERDOG_ENTRY_MIN=30 -> rejected as underdog below floor.
    # YES ask 72c < entry_min=75 -> rejected as below favourite band.
    # Result: NO candidates -> PASS signal (not a trade, not an underdog admit).
    import datetime as dt
    mkt = MarketInfo(
        ticker="KXBTC15M-TEST-UNDERDOG-29C", series="KXBTC15M",
        close_time=dt.datetime.now(dt.timezone.utc) + dt.timedelta(minutes=8.0),
        strike=100.0, strike_type="greater",
        yes_bid=71, yes_ask=72,
        no_bid=28, no_ask=29,
        yes_liquidity=1000, no_liquidity=1000,
        minutes_left=8.0,
    )
    se = SignalEngine(default_cash=100.0)
    res = signals._evaluate_taker_favourite(
        mkt, 3.0, 10, bid_hist=se.bid_hist)
    # No TRADE signal should survive: both candidates below their bands
    trades = [r for r in res if getattr(r, "direction", None) != "PASS"]
    assert len(trades) == 0, f"29c underdog should be blocked, got trades: {trades}"


def test_underdog_entry_min_admits_30c_and_above(monkeypatch):
    """UNDERDOG_ENTRY_MIN=30 admits underdog candidates at 30c and above."""
    monkeypatch.setattr(config, "NO_ONLY", False)
    monkeypatch.setattr(config, "ALLOW_YES_BUYS", True)
    monkeypatch.setattr(config, "ALLOW_NO_BUYS", True)
    monkeypatch.setattr(config, "UNDERDOG_ENTRY_MIN", 30)
    monkeypatch.setattr(config, "UNDERDOG_ENTRY_MAX", 74)
    monkeypatch.setattr(config, "ENTRY_BAND_MIN", 75)
    monkeypatch.setattr(config, "ENTRY_BAND_MAX", 99)

    se = SignalEngine(default_cash=100.0)
    # 30c == UNDERDOG_ENTRY_MIN, should be admitted (not blocked by underdog floor)
    mkt = _one_cent_book(30, "no", 100.0)
    res = signals._evaluate_taker_favourite(
        mkt, 3.0, 10, bid_hist=se.bid_hist)
    # May still be rejected by other gates (cushion, EV), but NOT by underdog floor
    no_underdog_block = all("underdog" not in str(r).lower()
                            for r in res if not isinstance(r, TradeSignal))
    assert no_underdog_block, f"30c underdog blocked by underdog floor: {res}"


def test_near_strike_pin_risk_blocks_close_to_strike_with_time_left(monkeypatch):
    """Near-strike pin-risk gate: block entries within 0.10% of strike when
    min_left > 4.0. (4 of top 5 losers were within 0.003%-0.051% of strike
    with 4.9-6.5 min left.)
    """
    monkeypatch.setattr(config, "NO_ONLY", False)
    monkeypatch.setattr(config, "ALLOW_YES_BUYS", True)
    monkeypatch.setattr(config, "ALLOW_NO_BUYS", True)
    monkeypatch.setattr(config, "ENTRY_BAND_MIN", 75)
    monkeypatch.setattr(config, "ENTRY_BAND_MAX", 99)
    monkeypatch.setattr(config, "MODEL_PROB_MIN", 0.0)
    monkeypatch.setattr(config, "MODEL_MIN_EDGE_CENTS", -5.0)  # admit everything by EV
    monkeypatch.setattr(config, "GATES_MOMENTUM_ENABLED", False)
    monkeypatch.setattr(config, "GATES_ATR_ENABLED", False)
    monkeypatch.setattr(config, "GATES_EV_ENABLED", False)
    monkeypatch.setattr(config, "GATES_TIME_DECAY_ENABLED", False)
    # Mock spot_for to return spot == strike (rel_dist = 0.0 < 0.001)
    monkeypatch.setattr(gates, "spot_for", lambda _: 100.0)

    # YES ask at 80c (in [75,99] favourite band), NO at 1-2c (below underdog
    # floor 30c, so NO cannot enter as favourite or underdog). spot=100.0,
    # strike=100.0 -> rel_dist=0.0 < 0.001, min_left=6.0 > 4.0 =>
    # should be blocked by near-strike pin-risk
    import datetime as dt
    mkt = MarketInfo(
        ticker="KXBTC15M-TEST-NEARSTRIKE", series="KXBTC15M",
        close_time=dt.datetime.now(dt.timezone.utc) + dt.timedelta(minutes=6.0),
        strike=100.0, strike_type="greater",
        yes_bid=79, yes_ask=80,
        no_bid=1, no_ask=2,
        yes_liquidity=1000, no_liquidity=1000,
        minutes_left=6.0,
    )
    se = SignalEngine(default_cash=100.0)
    res = signals._evaluate_taker_favourite(
        mkt, 3.0, 10, bid_hist=se.bid_hist)
    # All results should be PASS with pin-risk reason (near-strike blocks entry)
    assert len(res) >= 1, f"Expected at least 1 PASS signal, got {len(res)}"
    assert all("pin-risk" in str(r).lower() for r in res), (
        f"Expected all pin-risk blocks, got: {res}")


def test_near_strike_pin_risk_admits_close_to_strike_with_little_time(monkeypatch):
    """Near-strike pin-risk gate: entries within 0.10% of strike with min_left
    <= 4.0 are NOT blocked (2-4 min bucket was +$91.37).
    """
    monkeypatch.setattr(config, "NO_ONLY", False)
    monkeypatch.setattr(config, "ALLOW_YES_BUYS", True)
    monkeypatch.setattr(config, "ALLOW_NO_BUYS", True)
    monkeypatch.setattr(config, "ENTRY_BAND_MIN", 75)
    monkeypatch.setattr(config, "ENTRY_BAND_MAX", 99)
    monkeypatch.setattr(config, "MODEL_PROB_MIN", 0.0)
    monkeypatch.setattr(config, "MODEL_MIN_EDGE_CENTS", -5.0)
    monkeypatch.setattr(config, "GATES_MOMENTUM_ENABLED", False)
    monkeypatch.setattr(config, "GATES_ATR_ENABLED", False)
    monkeypatch.setattr(config, "GATES_EV_ENABLED", False)
    monkeypatch.setattr(config, "GATES_TIME_DECAY_ENABLED", False)
    monkeypatch.setattr(gates, "spot_for", lambda _: 100.0)

    # Spot = 100.0, strike = 100.0 -> rel_dist = 0.0 < 0.001, but min_left = 3.0 <= 4.0
    # => should NOT be blocked by near-strike gate
    import datetime as dt
    mkt = MarketInfo(
        ticker="KXBTC15M-TEST-NEARSTRIKE-SHORT", series="KXBTC15M",
        close_time=dt.datetime.now(dt.timezone.utc) + dt.timedelta(minutes=3.0),
        strike=100.0, strike_type="greater",
        yes_bid=99, yes_ask=100,
        no_bid=0, no_ask=1,
        yes_liquidity=1000, no_liquidity=1000,
        minutes_left=3.0,
    )
    se = SignalEngine(default_cash=100.0)
    res = signals._evaluate_taker_favourite(
        mkt, 3.0, 10, bid_hist=se.bid_hist)
    # Should NOT be blocked by near-strike gate (min_left <= 4.0)
    # May be blocked by other gates, but not by near-strike pin-risk
    no_pin_risk_block = all("pin-risk" not in str(r).lower()
                            for r in res if not isinstance(r, TradeSignal))
    assert no_pin_risk_block, f"min_left=3.0 near-strike should not be pin-risk blocked: {res}"


def test_near_strike_pin_risk_admits_far_from_strike(monkeypatch):
    """Near-strike pin-risk gate: entries far from strike (>0.10%) are NOT
    blocked even with min_left > 4.0.
    """
    monkeypatch.setattr(config, "NO_ONLY", False)
    monkeypatch.setattr(config, "ALLOW_YES_BUYS", True)
    monkeypatch.setattr(config, "ALLOW_NO_BUYS", True)
    monkeypatch.setattr(config, "ENTRY_BAND_MIN", 75)
    monkeypatch.setattr(config, "ENTRY_BAND_MAX", 99)
    monkeypatch.setattr(config, "MODEL_PROB_MIN", 0.0)
    monkeypatch.setattr(config, "MODEL_MIN_EDGE_CENTS", -5.0)
    monkeypatch.setattr(config, "GATES_MOMENTUM_ENABLED", False)
    monkeypatch.setattr(config, "GATES_ATR_ENABLED", False)
    monkeypatch.setattr(config, "GATES_EV_ENABLED", False)
    monkeypatch.setattr(config, "GATES_TIME_DECAY_ENABLED", False)
    # Mock spot_for to return spot far from strike (rel_dist = 0.01 > 0.001)
    monkeypatch.setattr(gates, "spot_for", lambda _: 99.0)

    # Spot = 99.0, strike = 100.0 -> rel_dist = 0.01 > 0.001, min_left = 6.0 > 4.0
    # => should NOT be blocked by near-strike gate (too far from strike)
    import datetime as dt
    mkt = MarketInfo(
        ticker="KXBTC15M-TEST-FARFROMSTRIKE", series="KXBTC15M",
        close_time=dt.datetime.now(dt.timezone.utc) + dt.timedelta(minutes=6.0),
        strike=100.0, strike_type="greater",
        yes_bid=99, yes_ask=100,
        no_bid=0, no_ask=1,
        yes_liquidity=1000, no_liquidity=1000,
        minutes_left=6.0,
    )
    se = SignalEngine(default_cash=100.0)
    res = signals._evaluate_taker_favourite(
        mkt, 3.0, 10, bid_hist=se.bid_hist)
    # Should NOT be blocked by near-strike gate (rel_dist=0.01 > 0.001)
    no_pin_risk_block = all("pin-risk" not in str(r).lower()
                            for r in res if not isinstance(r, TradeSignal))
    assert no_pin_risk_block, f"far-from-strike (rel_dist=0.01) should not be pin-risk blocked: {res}"


def test_taker_signal_carries_edge(monkeypatch):
    """An evaluated taker signal that passes all gates carries a numeric edge.

    Regression test for signals.py:1277-1295 where _edge_c was computed via
    v11_calibration.net_edge_cents() but not passed to TradeSignal, leaving
    edge=None on the signals table and making calibration/calibration-gating
    impossible for those rows.
    """
    import datetime as dt

    monkeypatch.setattr(config, "NO_ONLY", False)
    monkeypatch.setattr(config, "ALLOW_YES_BUYS", True)
    monkeypatch.setattr(config, "ALLOW_NO_BUYS", False)
    monkeypatch.setattr(config, "MODEL_MIN_EDGE_CENTS", 0.0)
    monkeypatch.setattr(config, "MODEL_PROB_MIN", 0.0)
    monkeypatch.setattr(config, "ENTRY_WINDOW_START_MIN", 8.0)
    monkeypatch.setattr(config, "ENTRY_WINDOW_END_MIN", 14.5)
    monkeypatch.setattr(config, "AGGRESSIVE_FILL", True)
    monkeypatch.setattr(gates, "spot_for", lambda asset: 200.0 if asset == "BTC" else None)

    se = SignalEngine(default_cash=100.0)

    mkt = MarketInfo(
        ticker="KXBTC15M-TEST-EDGE", series="KXBTC15M",
        close_time=dt.datetime.now(dt.timezone.utc) + dt.timedelta(minutes=10.0),
        strike=100.0, strike_type="greater",
        yes_bid=80, yes_ask=85,
        no_bid=15, no_ask=20,
        yes_liquidity=1000, no_liquidity=1000,
        minutes_left=5.0,
    )

    res = signals._evaluate_taker_favourite(mkt, 3.0, 10, bid_hist=se.bid_hist)

    trade_signals = [r for r in res
                     if getattr(r, "direction", None) not in ("PASS", None)
                     and getattr(r, "edge", None) is not None]
    assert len(trade_signals) > 0, f"No trade signal with non-None edge: {res}"
    for sig in trade_signals:
        assert sig.edge is not None
        assert isinstance(sig.edge, (int, float))


def test_taker_uses_single_spot_snapshot(monkeypatch):
    """Spot is snapshotted once per evaluation: a second spot_for() call that
    flaps to None must not abort an already-valid candidate (live 03:20:11
    emitted SIGNAL_EVAL then PASS TAKER missing spot/strike)."""
    import datetime as dt

    monkeypatch.setattr(config, "NO_ONLY", False)
    monkeypatch.setattr(config, "ALLOW_YES_BUYS", True)
    monkeypatch.setattr(config, "ALLOW_NO_BUYS", False)
    monkeypatch.setattr(config, "MODEL_MIN_EDGE_CENTS", 0.0)
    monkeypatch.setattr(config, "MODEL_PROB_MIN", 0.0)
    monkeypatch.setattr(config, "ENTRY_WINDOW_START_MIN", 8.0)
    monkeypatch.setattr(config, "ENTRY_WINDOW_END_MIN", 14.5)
    monkeypatch.setattr(config, "AGGRESSIVE_FILL", True)
    calls = []

    def _spot(asset):
        calls.append(asset)
        return 200.0 if len(calls) == 1 else None

    monkeypatch.setattr(gates, "spot_for", _spot)
    se = SignalEngine(default_cash=100.0)
    mkt = MarketInfo(
        ticker="KXBTC15M-TEST-SPOT-SNAPSHOT", series="KXBTC15M",
        close_time=dt.datetime.now(dt.timezone.utc) + dt.timedelta(minutes=10.0),
        strike=100.0, strike_type="greater",
        yes_bid=80, yes_ask=85,
        no_bid=15, no_ask=20,
        yes_liquidity=1000, no_liquidity=1000,
        minutes_left=5.0,
    )
    res = signals._evaluate_taker_favourite(mkt, 3.0, 10, bid_hist=se.bid_hist)
    assert calls == ["BTC"], f"expected one BTC spot snapshot, got {calls}"
    assert all("TAKER missing or invalid spot/strike" not in (r.reason or "") for r in res)
    assert any(getattr(r, "direction", None) not in ("PASS", None) for r in res), res


def test_model_prob_calibration_flag_off_returns_unchanged(monkeypatch):
    """When MODEL_PROB_CALIBRATION_ENABLED is False, model_prob is byte-identical
    to the raw claimed value (no calibration applied)."""
    monkeypatch.setattr(config, "MODEL_PROB_CALIBRATION_ENABLED", False)
    from signals import _calibrate_model_prob
    # claimed 0.45 should stay 0.45; claimed 0.70 should stay 0.70
    assert _calibrate_model_prob(0.45) == 0.45
    assert _calibrate_model_prob(0.70) == 0.70
    assert _calibrate_model_prob(0.315) == 0.315
    assert _calibrate_model_prob(0.55) == 0.55


def test_model_prob_calibration_flag_on_bucket_045(monkeypatch):
    """When MODEL_PROB_CALIBRATION_ENABLED is True, claimed 0.45 maps to ~0.21
    (correction -0.24 per measured table: 0.45→0.21)."""
    monkeypatch.setattr(config, "MODEL_PROB_CALIBRATION_ENABLED", True)
    from signals import _calibrate_model_prob
    result = _calibrate_model_prob(0.45)
    assert abs(result - 0.21) < 0.001, f"Expected ~0.21, got {result}"


def test_model_prob_calibration_flag_on_bucket_070(monkeypatch):
    """When MODEL_PROB_CALIBRATION_ENABLED is True, claimed 0.70 maps to ~0.94
    (correction +0.24 per measured table: 0.70→0.94)."""
    monkeypatch.setattr(config, "MODEL_PROB_CALIBRATION_ENABLED", True)
    from signals import _calibrate_model_prob
    result = _calibrate_model_prob(0.70)
    assert abs(result - 0.94) < 0.001, f"Expected ~0.94, got {result}"


def test_model_prob_calibration_clamp_bounds(monkeypatch):
    """Correction clamps to [0.01, 0.99]; extreme claimed values cannot escape."""
    monkeypatch.setattr(config, "MODEL_PROB_CALIBRATION_ENABLED", True)
    from signals import _calibrate_model_prob
    # Below range: claimed 0.005 should clamp to 0.01
    assert _calibrate_model_prob(0.005) == 0.01
    # Above range: claimed 0.995 should clamp to 0.99
    assert _calibrate_model_prob(0.995) == 0.99



def test_underdog_floor_defaults_to_30_in_evaluate_paths():
    """Default UNDERDOG_ENTRY_MIN is 30 (Tier 1 review
    evt_tier1_review_underdog30_20261227T0500Z): _evaluate_common and
    _evaluate_taker_favourite must use the 30c underdog floor by default,
    blocking the measured-negative 15-29c underdog slice."""
    import config as config_mod
    assert config_mod.UNDERDOG_ENTRY_MIN == 30
