"""End-to-end tests for the momentum-maker hold-to-expiry strategy."""

import contextlib
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

# Isolate runtime data dir before importing config/trader
_TMP_DIR = tempfile.mkdtemp(prefix="superbot_e2e_")
os.environ.setdefault("SUPERBOT_DATA_DIR", _TMP_DIR)

import config
import binance_feed
import fees
import gates
import signals
import trader
from market_finder import MarketInfo



@contextlib.contextmanager
def _agreeing_feeds(spot):
    """Both venue WS feeds tick the same price, so the divergence guard passes.

    The entry path runs the Coinbase anti-spoof guard (Beta audit item 3,
    2026-12-05): a test that patches gates.spot_for must also hand the guard a
    reference, or every evaluation PASSes with "reference_missing" instead of
    reaching the gate under test. Two agreeing venues are the no-spoof case.
    """
    binance_feed._ws_prices.clear()
    binance_feed._ws_set("BTC", spot, venue="binance")
    binance_feed._ws_set("BTC", spot, venue="coinbase")
    try:
        yield
    finally:
        binance_feed._ws_prices.clear()


def _make_market(
    ticker="KXBTC15M-26NOV27-T90000",
    series="KXBTC15M",
    yes_bid=94,
    yes_ask=96,
    no_bid=4,
    no_ask=6,
    minutes_left=0.8,
    strike=90000.0,
    yes_liq=200,
    no_liq=200,
):
    from datetime import datetime, timedelta, timezone
    return MarketInfo(
        ticker=ticker,
        series=series,
        close_time=datetime.now(timezone.utc) + timedelta(minutes=minutes_left),
        strike=strike,
        strike_type="greater",
        yes_bid=yes_bid,
        yes_ask=yes_ask,
        no_bid=no_bid,
        no_ask=no_ask,
        yes_liquidity=yes_liq,
        no_liquidity=no_liq,
        minutes_left=minutes_left,
    )


class TestMomentumMakerE2E(unittest.TestCase):
    def setUp(self):
        self._saved = {
            "AGGRESSIVE_FILL": config.AGGRESSIVE_FILL,
            "NO_ONLY": config.NO_ONLY,
            "ALLOW_YES_BUYS": config.ALLOW_YES_BUYS,
            "ALLOW_NO_BUYS": config.ALLOW_NO_BUYS,
            "ENTRY_WINDOW_START_MIN": config.ENTRY_WINDOW_START_MIN,
            "ENTRY_WINDOW_END_MIN": config.ENTRY_WINDOW_END_MIN,
            "ENTRY_BAND_MIN": config.ENTRY_BAND_MIN,
            "ENTRY_BAND_MAX": config.ENTRY_BAND_MAX,
            "EXIT_ENABLED": config.EXIT_ENABLED,
            "MODEL_TYPE": config.MODEL_TYPE,
            "MODEL_PROB_MIN": config.MODEL_PROB_MIN,
            "MODEL_MIN_EDGE_CENTS": config.MODEL_MIN_EDGE_CENTS,
            "MAKER_MOMENTUM_ENABLED": config.MAKER_MOMENTUM_ENABLED,
            "MAKER_MOMENTUM_MIN_SLOPE": config.MAKER_MOMENTUM_MIN_SLOPE,
            "MAKER_GATES_ENABLED": config.MAKER_GATES_ENABLED,
            "KALSHI_RESTING_GUARD_ENABLED": config.KALSHI_RESTING_GUARD_ENABLED,
            "STABILITY_ENABLED": config.STABILITY_ENABLED,
        }
        config.AGGRESSIVE_FILL = False
        config.NO_ONLY = False
        config.ALLOW_YES_BUYS = True
        config.ALLOW_NO_BUYS = True
        config.ENTRY_WINDOW_START_MIN = 13.5
        config.ENTRY_WINDOW_END_MIN = 14.8
        config.ENTRY_BAND_MIN = 90
        config.ENTRY_BAND_MAX = 99
        config.EXIT_ENABLED = False
        config.MODEL_TYPE = "gbm"
        config.MODEL_PROB_MIN = 0.90
        config.MODEL_MIN_EDGE_CENTS = 0.5
        config.MAKER_MOMENTUM_ENABLED = True
        config.MAKER_MOMENTUM_MIN_SLOPE = 0.5
        config.MAKER_GATES_ENABLED = True
        config.KALSHI_RESTING_GUARD_ENABLED = True
        config.STABILITY_ENABLED = False
        fees.clear_series_fees()

    def tearDown(self):
        for k, v in self._saved.items():
            setattr(config, k, v)
        fees.clear_series_fees()

    def test_preset_env_file_exists_and_has_required_keys(self):
        preset = ROOT / "examples" / "momentum_maker.env"
        self.assertTrue(preset.exists())
        text = preset.read_text()
        for key in (
            "AGGRESSIVE_FILL=false",
            "NO_ONLY=false",
            "ALLOW_NO_BUYS=true",
            "ENTRY_WINDOW_START_MIN=2.0",
            "ENTRY_WINDOW_END_MIN=14.8",
            "EXIT_ENABLED=true",
            "EXIT_TAKE_PROFIT_CENTS=4",
            "EXIT_MAKER_TAKE_PROFIT=true",
            "STALE_ORDER_MINS=0.5",
            "MAKER_MOMENTUM_ENABLED=true",
            "KALSHI_RESTING_GUARD_ENABLED=true",
        ):
            self.assertIn(key, text)

    def test_maker_signal_blocks_adverse_momentum_and_allows_aligned_momentum(self):
        se = signals.SignalEngine(default_cash=100.0)
        mkt = _make_market(yes_bid=94, yes_ask=96, minutes_left=0.8, strike=90000.0)
        now = time.time()

        # Seed adverse momentum (-2.0 c/min) -> must PASS
        se.bid_hist._bid_hist[mkt.ticker] = [(now - 60.0, 96), (now - 0.2, 94)]
        se.bid_hist._bid_hist_loaded_at = now
        with patch.object(gates, "spot_for", return_value=95000.0), _agreeing_feeds(95000.0):
            res_bad = signals._evaluate_taker_favourite(mkt, 100.0 * config.BALANCE_PCT_PER_TRADE, signals.max_contracts_for_cash(100.0), bid_hist=se.bid_hist)
        self.assertEqual(len(res_bad), 1)
        self.assertFalse(res_bad[0].is_trade)
        self.assertIn("momentum", res_bad[0].reason.lower())

        # Seed positive momentum (+2.0 c/min) -> must TRADE YES
        se.bid_hist._bid_hist[mkt.ticker] = [(now - 60.0, 92), (now - 0.2, 94)]
        # Also seed module-level _default_bid_hist because _compute_momentum reads it
        signals._default_bid_hist._bid_hist[mkt.ticker] = [(now - 60.0, 92), (now - 0.2, 94)]
        se.bid_hist._bid_hist_loaded_at = now
        with patch.object(gates, "spot_for", return_value=95000.0), _agreeing_feeds(95000.0):
            res_good = se.evaluate(mkt, cash=100.0)
        self.assertEqual(len(res_good), 1)
        self.assertTrue(res_good[0].is_trade, f"Expected trade, got PASS: {res_good[0].reason}")
        self.assertEqual(res_good[0].side, "yes")
        # Maker price rests below ask (95c <= ask 96c)
        self.assertLess(res_good[0].entry_price, mkt.yes_ask)

    def test_maker_bidirectional_no_side_momentum(self):
        se = signals.SignalEngine(default_cash=100.0)
        mkt = _make_market(
            ticker="KXBTC15M-26NOV27-T91000",
            yes_bid=4,
            yes_ask=6,
            no_bid=94,
            no_ask=96,
            minutes_left=0.8,
            strike=91000.0,
        )
        now = time.time()
        # YES bid falling (-2.0 c/min) => NO-side momentum is +2.0 c/min
        se.bid_hist._bid_hist[mkt.ticker] = [(now - 60.0, 6), (now - 0.2, 4)]
        signals._default_bid_hist._bid_hist[mkt.ticker] = [(now - 60.0, 6), (now - 0.2, 4)]
        se.bid_hist._bid_hist_loaded_at = now
        with patch.object(gates, "spot_for", return_value=86000.0), _agreeing_feeds(86000.0):
            res = se.evaluate(mkt, cash=100.0)
        self.assertEqual(len(res), 1)
        self.assertTrue(res[0].is_trade, f"Expected NO trade, got PASS: {res[0].reason}")
        self.assertEqual(res[0].side, "no")

    def test_maker_fee_deducted_on_maker_fee_series(self):
        fees.set_series_fees({
            "KXBTC15M": {"fee_type": "quadratic_with_maker_fees", "fee_multiplier": 1.0}
        })
        fee_c = fees.maker_fee_dollars(1.0, 0.95, series="KXBTC15M") * 100.0
        self.assertGreater(fee_c, 0.0)

    def test_resting_guard_cancels_on_adverse_spot_move(self):
        mock_client = MagicMock()
        mock_client.cancel_order.return_value = {"status": "canceled"}

        state = trader.BotState()
        oid = "ord-maker-1"
        ticker = "KXBTC15M-26NOV27-T90000"
        state.live_resting_orders = [{
            "order_id": oid,
            "ticker": ticker,
            "side": "bid",
            "outcome_side": "yes",
            "yes_price_dollars": "0.9400",
            "remaining_count": 5,
            "initial_count": 5,
        }]
        state.resting_value[oid] = {
            "dollars": 4.70,
            "ticker": ticker,
            "side": "yes",
            "price": 0.94,
            "symbol": "BTC",
            "spot": 90150.0,
            "strike": 90000.0,
            "above_market": True,
        }
        state.resting_tickers.add(ticker)

        mkt = _make_market(ticker=ticker, yes_bid=94, yes_ask=96, minutes_left=0.8, strike=90000.0)

        # Spot drops from 90150 -> 90050 (eats 100/150 = 66.7% > 50% cushion)
        with patch("crossvenue_edge.get_spot_with_age", return_value=(90050.0, 0.1)):
            res = trader._run_kalshi_resting_guard(mock_client, state, [mkt])

        self.assertEqual(res["checked"], 1)
        self.assertEqual(len(res["cancelled"]), 1)
        self.assertEqual(res["cancelled"][0]["trigger"], "spot_move")
        mock_client.cancel_order.assert_called_once_with(oid, market_ticker=ticker)
        self.assertNotIn(oid, state.resting_value)
        self.assertNotIn(ticker, state.resting_tickers)

    def test_hold_to_expiry_never_exits_early(self):
        mock_client = MagicMock()
        with patch.object(trader, "_save_paper_positions"):
            trader.state.positions = {
                "KXBTC15M-26NOV27-T90000": {
                    "side": "yes",
                    "entry_price": 94,
                    "contracts": 5,
                }
            }
            trader._manage_exits(mock_client)
        mock_client.sell_position.assert_not_called()



    def test_cross_venue_box_requires_complementary_sides_and_scans_poly(self):
        import box_arbitrage
        # Same-side cheap contracts must NOT be treated as a box
        snap_k = box_arbitrage.MarketSnapshot(
            venue="kalshi", market_id="KXBTC15M-26NOV27-T90000", strike=90000.0,
            yes_bid=0.09, yes_ask=0.10, no_bid=0.89, no_ask=0.90,
        )
        snap_p = box_arbitrage.MarketSnapshot(
            venue="polymarket_us", market_id="btc-15m-90000", strike=90000.0,
            yes_bid=0.09, yes_ask=0.10, no_bid=0.89, no_ask=0.90,
        )
        self.assertIsNone(box_arbitrage.check_cross_venue_box(snap_k, snap_p))

        # Complementary YES@0.45 + NO@0.49 = 0.94 -> 6.0c box arb
        mock_k = MagicMock()
        mock_k.get_markets.side_effect = [
            [{
                "ticker": "KXBTC15M-26NOV27-T90000",
                "strike_type": "greater",
                "floor_strike": 90000.0,
                "yes_bid_dollars": "0.44",
                "yes_ask_dollars": "0.45",
                "no_bid_dollars": "0.54",
                "no_ask_dollars": "0.56",
            }],
            [],
        ]
        mock_p = MagicMock()
        mock_p.get_events.return_value = [{
            "markets": [{
                "slug": "btc-15m-90000",
                "assetPriceTerms": {"strike": 90000.0},
                "bestBidQuote": {"value": "0.50"},
                "bestAskQuote": {"value": "0.51"},
            }]
        }]
        opps = box_arbitrage.scan_all_venues_for_boxes(kalshi_client=mock_k, poly_client=mock_p)
        cv = [o for o in opps if o.box_type == "cross_venue"]
        self.assertEqual(len(cv), 1)
        self.assertNotEqual(cv[0].side_a, cv[0].side_b)
        self.assertAlmostEqual(cv[0].edge_cents, 5.0, places=2)
        net_edge = box_arbitrage.net_cross_venue_edge_cents(cv[0], contracts=1.0, maker_a=True, maker_b=True)
        self.assertGreater(net_edge, 4.0)

    def test_cross_venue_box_execution_path_is_unavailable(self):
        import box_arbitrage
        self.assertFalse(hasattr(box_arbitrage, "execute_cross_venue_box"))



    def test_ws_bbo_seeding_and_cold_start_spot_fallback(self):
        se = signals.SignalEngine(default_cash=100.0)
        mkt = _make_market(ticker="KXBTC15M-26NOV27-T90000", yes_bid=94, yes_ask=96, minutes_left=0.6, strike=90000.0)
        se.bid_hist._bid_hist_loaded_at = time.time()

        # No prior BidHistory points -> cold-start spot fallback (+0.44% -> +4.4c/min) allows aligned YES maker
        with patch.object(gates, "spot_for", return_value=95000.0), _agreeing_feeds(95000.0):
            res_cold = se.evaluate(mkt, cash=100.0)
        self.assertTrue(res_cold[0].is_trade, f"Expected cold-start trade, got PASS: {res_cold[0].reason}")

        # record_ws_bbo pushes live WS ticks into BidHistory
        signals.record_ws_bbo("KXBTC15M-26NOV27-T90001", 91, bid_hist=se.bid_hist)
        signals.record_ws_bbo("KXBTC15M-26NOV27-T90001", 94, bid_hist=se.bid_hist)
        self.assertGreaterEqual(len(se.bid_hist.get_history("KXBTC15M-26NOV27-T90001")), 2)

    def test_kalshi_guard_background_thread_starts_and_stops(self):
        mock_client = MagicMock()
        state = trader.BotState()
        config.KALSHI_GUARD_INTERVAL_S = 0.25
        th = trader.start_kalshi_resting_guard_thread(mock_client, state, lambda: [])
        self.assertIsNotNone(th)
        self.assertTrue(th.is_alive())
        trader.stop_kalshi_resting_guard_thread(timeout=1.0)
        self.assertFalse(th.is_alive())

    def test_cross_venue_rejects_mismatches_and_has_no_position_booking_path(self):
        import box_arbitrage
        # Different assets with same strike must NOT match
        k_btc = [{
            "ticker": "KXBTC15M-26NOV27-T3000",
            "strike_type": "greater",
            "floor_strike": 3000.0,
            "close_time": "2026-11-27T20:15:00Z",
            "yes_bid_dollars": "0.44", "yes_ask_dollars": "0.45",
            "no_bid_dollars": "0.54", "no_ask_dollars": "0.56",
        }]
        p_eth = [{
            "slug": "eth-15m-3000",
            "assetPriceTerms": {"strike": 3000.0, "asset": {"symbol": "ETH"}, "windowEnd": "2026-11-27T20:15:00Z"},
            "bestBidQuote": {"value": "0.50"}, "bestAskQuote": {"value": "0.51"},
        }]
        self.assertEqual(box_arbitrage.find_cross_venue_boxes(k_btc, p_eth), [])

        # Different expiry (>120s apart) must NOT match
        p_btc_late = [{
            "slug": "btc-15m-3000",
            "assetPriceTerms": {"strike": 3000.0, "asset": {"symbol": "BTC"}, "windowEnd": "2026-11-27T20:30:00Z"},
            "bestBidQuote": {"value": "0.50"}, "bestAskQuote": {"value": "0.51"},
        }]
        self.assertEqual(box_arbitrage.find_cross_venue_boxes(k_btc, p_btc_late), [])

        # A valid deviation remains log-only: no executor can book local state.
        self.assertFalse(hasattr(box_arbitrage, "execute_cross_venue_box"))
        st = trader.BotState()
        self.assertEqual(st.positions, {})



    def test_back_to_back_reentry_coid_and_same_cycle_slots(self):
        # 1. Verify fresh client_order_id after cancel in same window
        coid_0 = trader._coid("KXBTC15M-26NOV27-T90000", "yes", window_id=12345, attempt=0)
        coid_1 = trader._coid("KXBTC15M-26NOV27-T90000", "yes", window_id=12345, attempt=1)
        self.assertNotEqual(coid_0, coid_1)

        # 2. Verify RestingGuard cancel increments reentry_attempts for that ticker/side
        mock_client = MagicMock()
        mock_client.cancel_order.return_value = {"status": "canceled"}
        st = trader.BotState()
        oid = "ord-b2b-1"
        ticker = "KXBTC15M-26NOV27-T90000"
        st.live_resting_orders = [{
            "order_id": oid, "ticker": ticker, "side": "bid", "outcome_side": "yes",
            "yes_price_dollars": "0.9400", "remaining_count": 2, "initial_count": 2,
        }]
        st.resting_value[oid] = {
            "dollars": 1.88, "ticker": ticker, "side": "yes", "price": 0.94,
            "symbol": "BTC", "spot": 90150.0, "strike": 90000.0, "above_market": True,
        }
        st.resting_tickers.add(ticker)
        mkt = _make_market(ticker=ticker, yes_bid=94, yes_ask=96, minutes_left=0.8, strike=90000.0)
        with patch("crossvenue_edge.get_spot_with_age", return_value=(90050.0, 0.1)):
            res = trader._run_kalshi_resting_guard(mock_client, st, [mkt])
        self.assertEqual(len(res["cancelled"]), 1)
        wid = trader._window_id(trader.datetime.now(trader.timezone.utc))
        self.assertEqual(st.reentry_attempts.get((ticker, "yes", wid), 0), 1)



    def test_100_window_compounding_simulation_net_profitable_with_bounded_drawdown(self):
        import risk
        rm = risk.RiskManager()
        balance = 100.0
        rm.initialize(balance)
        peak = balance
        max_dd = 0.0
        se = signals.SignalEngine(default_cash=balance)
        now = time.time()
        se.bid_hist._bid_hist_loaded_at = now

        trades_taken = 0
        cancelled_adverse = 0
        # 100 consecutive 15m windows:
        # - Every 10th window has adverse momentum (skipped by momentum filter)
        # - Every 15th window has an adverse spot reversal while resting (cancelled by RestingGuard)
        # - Windows 33 and 77 are tail losses (3% loss rate on 94-95c fills -> 97.5% WR)
        for i in range(100):
            ticker = f"KXBTC15M-SIM-{i:03d}"
            mkt = _make_market(ticker=ticker, yes_bid=92, yes_ask=95, minutes_left=0.6, strike=90000.0)
            if i % 10 == 0:
                se.bid_hist._bid_hist[ticker] = [(now - 60.0, 95), (now - 1.0, 92)]
            else:
                se.bid_hist._bid_hist[ticker] = [(now - 60.0, 89), (now - 1.0, 92)]

            scale = rm.compounding_scale_factor(balance)
            max_trade = min(balance * 0.08, balance * 0.30) * scale
            with patch.object(gates, "spot_for", return_value=95000.0), _agreeing_feeds(95000.0):
                sigs = se.evaluate(mkt, cash=balance, max_trade_override=max_trade)
            if not sigs:
                continue
            sig = sigs[0]
            if not sig.is_trade:
                continue

            if i % 15 == 0:
                # Simulate RestingGuard cancelling before fill on spot drop
                from resting_guard import adverse_move_fraction
                frac = adverse_move_fraction("yes", True, 90450.0, 90100.0, 90000.0)
                if frac is not None and frac > 0.5:
                    cancelled_adverse += 1
                    continue

            trades_taken += 1
            cost = sig.contracts * (sig.entry_price / 100.0)
            won = i not in (33, 77)
            pnl = (sig.contracts * 1.0 - cost) if won else (-cost)
            balance += pnl
            peak = max(peak, balance)
            dd = (peak - balance) / peak
            max_dd = max(max_dd, dd)
            rm.update_balance(balance, 0.0, mark_to_market_exposure=0.0)

        self.assertGreater(trades_taken, 70)
        self.assertGreater(cancelled_adverse, 0)
        self.assertGreater(balance, 100.0, f"Expected net profit, ended at ${balance:.2f}")
        self.assertLess(max_dd, 0.15, f"Max drawdown {max_dd*100:.1f}% exceeded 15%")
        self.assertFalse(rm.state.halted)



    def test_knife_edge_spot_cushion_rejected(self):
        se = signals.SignalEngine(default_cash=100.0)
        mkt = _make_market(ticker="KXBTC15M-26NOV27-T90000", yes_bid=94, yes_ask=96, minutes_left=0.6, strike=90000.0)
        now = time.time()
        se.bid_hist._bid_hist_loaded_at = now
        se.bid_hist._bid_hist[mkt.ticker] = [(now - 20.0, 91), (now - 0.2, 94)]
        # Spot only 5 bps above strike (< 12 bps min) -> must PASS
        with patch.object(gates, "spot_for", return_value=90045.0), _agreeing_feeds(90045.0), patch.object(config, "MAKER_MIN_SPOT_CUSHION_PCT", 0.0012):
            res = signals._evaluate_taker_favourite(mkt, 100.0 * config.BALANCE_PCT_PER_TRADE, signals.max_contracts_for_cash(100.0), bid_hist=se.bid_hist)
        self.assertFalse(res[0].is_trade)
        self.assertIn("cushion", res[0].reason.lower())

    def test_hybrid_final_second_taker_fallback_on_tight_book(self):
        se = signals.SignalEngine(default_cash=100.0)
        # Tight 1c spread (94/95) in final 30s where passive maker sits behind queue
        mkt = _make_market(ticker="KXBTC15M-26NOV27-T90000", yes_bid=94, yes_ask=95, minutes_left=0.45, strike=90000.0)
        now = time.time()
        se.bid_hist._bid_hist_loaded_at = now
        se.bid_hist._bid_hist[mkt.ticker] = [(now - 60.0, 91), (now - 1.0, 94)]
        with patch.object(gates, "spot_for", return_value=95000.0), _agreeing_feeds(95000.0):
            res = se.evaluate(mkt, cash=100.0)
        self.assertTrue(res[0].is_trade, f"Expected hybrid taker fallback, got PASS: {res[0].reason}")
        self.assertTrue(res[0].force_taker)
        self.assertEqual(res[0].entry_price, 95)



    def test_place_poly_order_resolves_slug_and_places_maker(self):
        saved_pm = config.POLYMARKET_ENABLED
        saved_dry = config.DRY_RUN
        saved_kid = config.POLYMARKET_KEY_ID
        saved_sec = config.POLYMARKET_SECRET_KEY
        saved_cli = trader._poly_client
        try:
            config.POLYMARKET_ENABLED = True
            config.DRY_RUN = False
            config.POLYMARKET_KEY_ID = "pk_test"
            config.POLYMARKET_SECRET_KEY = "sk_test"

            mkt = _make_market(ticker="KXETH15M-26NOV27-T3000", series="KXETH15M", strike=3000.0, minutes_left=0.6)
            sig = signals.TradeSignal("YES", "yes", 94, 3, 2.82, "test", mkt)

            mock_pm = MagicMock()
            mock_pm.get_events.return_value = [{
                "markets": [{
                    "slug": "cpceth-updown-15m-2026-11-27",
                    "active": True,
                    "closed": False,
                    "assetPriceTerms": {
                        "asset": {"symbol": "ETH"},
                        "strike": {"value": 3000.0},
                        "windowEnd": mkt.close_time.isoformat(),
                    },
                }]
            }]
            mock_pm.get_market_book.return_value = {"marketData": {
                "bestBid": {"value": "0.93", "quantity": "10"},
                "bestAsk": {"value": "0.95", "quantity": "10"},
            }}
            mock_pm.place_maker_order.return_value = {"order_id": "poly-1"}
            trader._poly_client = mock_pm

            trader._place_poly_order(sig)
            mock_pm.place_maker_order.assert_called_once_with(
                slug="cpceth-updown-15m-2026-11-27",
                side="yes",
                price_dollars=0.94,
                contracts=3,
            )
        finally:
            config.POLYMARKET_ENABLED = saved_pm
            config.DRY_RUN = saved_dry
            config.POLYMARKET_KEY_ID = saved_kid
            config.POLYMARKET_SECRET_KEY = saved_sec
            trader._poly_client = saved_cli



    def test_subsecond_config_and_arb_cached_markets(self):
        import box_arbitrage
        self.assertLessEqual(config.FINAL_WINDOW_LOOP_INTERVAL_S, 0.5)
        self.assertLessEqual(config.KALSHI_GUARD_INTERVAL_S, 0.5)

        # Passing pre-fetched kalshi_markets skips kalshi_client.get_markets() REST calls
        mock_k = MagicMock()
        pre_k = [{
            "ticker": "KXBTC15M-26NOV27-T90000", "strike_type": "greater", "floor_strike": 90000.0,
            "yes_bid_dollars": "0.44", "yes_ask_dollars": "0.45",
            "no_bid_dollars": "0.54", "no_ask_dollars": "0.56",
        }]
        opps = box_arbitrage.scan_all_venues_for_boxes(kalshi_client=mock_k, kalshi_markets=pre_k)
        mock_k.get_markets.assert_not_called()
        self.assertEqual(opps, [])



    def test_rest_read_cache_prevents_429_battering(self):
        self.assertGreaterEqual(config.REST_READ_CACHE_TTL_S, 2.0)
        self.assertGreaterEqual(config.ARB_SCAN_INTERVAL_S, 3.0)
        # Verify rate_limit.RateLimiter cools down after a 429
        import rate_limit
        lim = rate_limit.configure_defaults()
        lim.record_rejection("kalshi", cooldown_seconds=0.05)
        self.assertGreater(lim._buckets["kalshi"]._penalty_until, time.monotonic())



    def test_ols_momentum_resists_single_tick_spike(self):
        bh = signals.BidHistory()
        now = time.time()
        bh._bid_hist_loaded_at = now
        # Flat/falling trend with one noisy spike at the end: endpoint slope would be positive,
        # but OLS over all points stays negative/near-zero.
        bh._bid_hist["KXBTC15M-OLS"] = [
            (now - 90.0, 94),
            (now - 60.0, 93),
            (now - 30.0, 92),
            (now - 10.0, 92),
            (now - 1.0, 95),
        ]
        slope = bh.compute_momentum("KXBTC15M-OLS", now, lookback_min=2.0)
        self.assertLess(slope, 0.5)

    def test_backtest_engine_momentum_maker_mode(self):
        import backtest_engine as be
        params = be.StratParams(
            STRATEGY_MODE="momentum_maker",
            ENTRY_WINDOW_START_MIN=13.5,
            ENTRY_WINDOW_END_MIN=14.8,
            ENTRY_BAND_MIN=90,
            ENTRY_BAND_MAX=99,
            AGGRESSIVE_FILL=False,
            MAKER_MOMENTUM_MIN_SLOPE=0.5,
        )
        market = {
            "ticker": "KXBTC15M-26NOV27-T90000",
            "open_time": "2026-11-27T20:00:00Z",
            "close_time": "2026-11-27T20:15:00Z",
            "floor_strike": 90000.0,
            "expiration_value": 90400.0,
            "yes_bid": 93,
            "yes_ask": 95,
            "no_bid": 5,
            "no_ask": 7,
            "minute_quotes": {
                11: (88, 90),
                12: (90, 92),
                13: (92, 94),
                13.5: (93, 95),  # maker bid = 94c (ask-1)
                14: (93, 94),    # ask drops to 94c -> realistic maker fill!
            },
        }
        market["minute_depth"] = {
            m: {"yes_vol": 100, "no_vol": 100} for m in market["minute_quotes"]
        }
        res = be.simulate_trade(market, params, balance=100.0)
        self.assertIsNotNone(res)
        self.assertTrue(res["won"])
        self.assertGreater(res["pnl"], 0.0)



    def test_drawdown_throttles_without_freezing_day_and_auto_resumes_in_probe(self):
        import risk
        saved_daily = config.DAILY_LOSS_LIMIT_PCT
        saved_halt = config.DRAWDOWN_HALT_PCT
        saved_auto = config.HALT_AUTO_RESUME
        saved_min = config.HALT_MIN_MINUTES
        try:
            config.DAILY_LOSS_LIMIT_PCT = 0.12
            config.DRAWDOWN_HALT_PCT = 0.15
            config.HALT_AUTO_RESUME = True
            config.HALT_MIN_MINUTES = 0  # immediate for test

            rm = risk.RiskManager()
            rm.initialize(100.0)
            # Single 5% loss: throttles size to 0.65x, does NOT freeze the day
            rm.record_trade_outcome(False, -5.0)
            rm.update_balance(95.0, 0.0, mark_to_market_exposure=0.0)
            self.assertFalse(rm.state.halted)
            self.assertEqual(rm.compounding_scale_factor(95.0), 0.65)

            # Deeper 16% drawdown trips halt, then auto-resumes in 0.35x probe mode
            rm.update_balance(84.0, 0.0, mark_to_market_exposure=0.0)
            self.assertFalse(rm.state.halted)  # auto-resumed since HALT_MIN_MINUTES=0
            self.assertTrue(rm.state.probe_after_halt)
            self.assertEqual(rm.compounding_scale_factor(84.0), 0.35)
        finally:
            config.DAILY_LOSS_LIMIT_PCT = saved_daily
            config.DRAWDOWN_HALT_PCT = saved_halt
            config.HALT_AUTO_RESUME = saved_auto
            config.HALT_MIN_MINUTES = saved_min



    def test_maker_4c_take_profit_and_final_minute_stale_clear(self):
        saved_exit = config.EXIT_ENABLED
        saved_tp = config.EXIT_TAKE_PROFIT_CENTS
        saved_mtp = config.EXIT_MAKER_TAKE_PROFIT
        saved_min_l = config.EXIT_MIN_MINUTES_LEFT
        saved_no_only = config.NO_ONLY
        saved_dry = config.DRY_RUN
        try:
            config.EXIT_ENABLED = True
            config.EXIT_TAKE_PROFIT_CENTS = 4
            config.EXIT_MAKER_TAKE_PROFIT = True
            config.EXIT_MIN_MINUTES_LEFT = 1.0
            config.NO_ONLY = False
            config.DRY_RUN = False

            mock_client = MagicMock()
            mock_client.sell_position.return_value = {"order_id": "tp-ord-1"}
            trader.state.positions = {
                "KXBTC15M-26NOV27-T90000": {
                    "side": "yes",
                    "entry_price": 88,
                    "contracts": 5,
                }
            }
            trader.state.live_resting_orders = []

            # 1. With 4.0 min left, places GTC post_only maker sell at 88 + 4 = 92c
            with patch.object(trader, "_exit_quote", return_value=(88, 12, 4.0)),                  patch.object(trader, "_save_paper_positions"):
                trader._manage_exits(mock_client)

            mock_client.sell_position.assert_called_once()
            call_kw = mock_client.sell_position.call_args
            self.assertEqual(call_kw.args[3], 92)
            self.assertEqual(call_kw.kwargs["time_in_force"], "good_till_canceled")
            self.assertEqual(trader.state.positions["KXBTC15M-26NOV27-T90000"].get("exit_order_id"), "tp-ord-1")

            # 2. In final minute (0.8 min left), clears stale/resting TP order and holds to expiry
            trader.state.live_resting_orders = [{"order_id": "tp-ord-1", "ticker": "KXBTC15M-26NOV27-T90000"}]
            with patch.object(trader, "_exit_quote", return_value=(90, 10, 0.8)),                  patch.object(trader, "_save_paper_positions"):
                trader._manage_exits(mock_client)

            mock_client.cancel_order.assert_called_once_with("tp-ord-1", market_ticker="KXBTC15M-26NOV27-T90000")
            self.assertNotIn("exit_order_id", trader.state.positions["KXBTC15M-26NOV27-T90000"])
        finally:
            config.EXIT_ENABLED = saved_exit
            config.EXIT_TAKE_PROFIT_CENTS = saved_tp
            config.EXIT_MAKER_TAKE_PROFIT = saved_mtp
            config.EXIT_MIN_MINUTES_LEFT = saved_min_l
            config.NO_ONLY = saved_no_only
            config.DRY_RUN = saved_dry



    def test_rapid_4c_tp_fill_frees_position_for_immediate_reentry(self):
        saved_exit = config.EXIT_ENABLED
        saved_tp = config.EXIT_TAKE_PROFIT_CENTS
        saved_mtp = config.EXIT_MAKER_TAKE_PROFIT
        saved_no_only = config.NO_ONLY
        saved_dry = config.DRY_RUN
        try:
            config.EXIT_ENABLED = True
            config.EXIT_TAKE_PROFIT_CENTS = 4
            config.EXIT_MAKER_TAKE_PROFIT = True
            config.NO_ONLY = False
            config.DRY_RUN = False

            mock_client = MagicMock()
            # Resting TP order no longer in live_resting_orders and position closed on venue
            mock_client.get_positions.return_value = []
            ticker = "KXBTC15M-26NOV27-T90000"
            trader.state.positions = {
                ticker: {"side": "yes", "entry_price": 86, "contracts": 5, "exit_order_id": "tp-rapid-1", "exit_tp_price": 90}
            }
            trader.state.live_resting_orders = []
            booked = []

            def fake_book_exit(client, ticker, pos, exit_cents, filled, reason, exit_order_id=""):
                booked.append((client, ticker, pos, exit_cents, filled, reason, exit_order_id))

            with patch.object(trader, "_exit_quote", return_value=(89, 11, 6.0)),                  patch.object(trader, "_book_exit", side_effect=fake_book_exit),                  patch.object(trader, "_save_paper_positions"):
                trader._manage_exits(mock_client)

            self.assertEqual(len(booked), 1)
            self.assertEqual(booked[0][1], ticker)
            self.assertEqual(booked[0][3], 90)
            self.assertEqual(booked[0][4], 5)
            self.assertEqual(booked[0][6], "tp-rapid-1")
            self.assertNotIn(ticker, trader.state.positions)
        finally:
            config.EXIT_ENABLED = saved_exit
            config.EXIT_TAKE_PROFIT_CENTS = saved_tp
            config.EXIT_MAKER_TAKE_PROFIT = saved_mtp
            config.NO_ONLY = saved_no_only
            config.DRY_RUN = saved_dry


if __name__ == "__main__":
    unittest.main(verbosity=2)
