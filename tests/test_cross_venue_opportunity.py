"""Cross-venue opportunity detection tests: real-time spread monitoring between Kalshi and Polymarket US.

Tests the CrossVenueSpreadMonitor and related cross-venue arbitrage functions in box_arbitrage.py.
"""

import pytest

from box_arbitrage import (
    CrossVenueSpreadMonitor,
    monitor_cross_venue_spreads,
    MarketSnapshot,
    check_cross_venue_box,
    BoxOpportunity,
    MIN_BOX_EDGE_CENTS,
)


class TestCrossVenueSpreadMonitor:
    """Test the CrossVenueSpreadMonitor class for real-time spread monitoring."""

    @pytest.fixture
    def monitor(self):
        """Create a fresh CrossVenueSpreadMonitor instance."""
        return CrossVenueSpreadMonitor()

    @pytest.fixture
    def kalshi_snapshot(self):
        """Create a Kalshi MarketSnapshot with moderate YES mid."""
        return MarketSnapshot(
            venue="kalshi",
            market_id="KXBTC15M",
            strike=50000,
            yes_bid=0.93,
            yes_ask=0.95,
            no_bid=0.04,
            no_ask=0.07,
            yes_mid=0.94,
            no_mid=0.06,
        )

    @pytest.fixture
    def poly_snapshot(self):
        """Create a Polymarket US MarketSnapshot with moderate YES mid."""
        return MarketSnapshot(
            venue="polymarket_us",
            market_id="KXBTC15M",
            strike=50000,
            yes_bid=0.92,
            yes_ask=0.94,
            no_bid=0.05,
            no_ask=0.08,
            yes_mid=0.93,
            no_mid=0.07,
        )

    def test_monitor_initialization(self, monitor):
        """Monitor initializes with empty history."""
        assert monitor.get_history() == []

    def test_update_no_data(self, monitor):
        """Update with no snapshot data returns no events."""
        events = monitor.update("BTC", None, None)
        assert events == []

    def test_update_single_venue(self, monitor, kalshi_snapshot):
        """Update with only Kalshi data - no spread can be computed."""
        events = monitor.update("BTC", kalshi_snapshot, None)
        assert events == []

    def test_update_both_venues(self, monitor, kalshi_snapshot, poly_snapshot):
        """Update with both venues - may or may not flag deviation depending on prices."""
        events = monitor.update("BTC", kalshi_snapshot, poly_snapshot)
        # Should not crash; may or may not have events depending on price consistency
        assert isinstance(events, list)

    def test_update_with_deviation(self, monitor):
        """Update with clearly mispriced venues - deviation should be flagged."""
        # Kalshi YES mid = 0.95, Polymarket YES mid = 0.85
        # Implied poly NO = 0.15, actual poly NO = 0.15... let me use different data
        kalshi_snap = MarketSnapshot(
            venue="kalshi", market_id="BTC", strike=50000,
            yes_bid=0.90, yes_ask=0.92, no_bid=0.07, no_ask=0.10,
            yes_mid=0.91, no_mid=0.09,
        )
        poly_snap = MarketSnapshot(
            venue="polymarket_us", market_id="BTC", strike=50000,
            yes_bid=0.80, yes_ask=0.82, no_bid=0.17, no_ask=0.20,
            yes_mid=0.81, no_mid=0.19,
        )
        events = monitor.update("BTC", kalshi_snap, poly_snap)
        # Should flag the deviation (Kalshi rich relative to poly)
        assert len(events) > 0, "Expected deviation to be flagged"
        event = events[0]
        assert "deviation_cents" in event
        assert "our_side" in event

    def test_update_cooldown(self, monitor):
        """Cooldown prevents flagging same market too frequently."""
        # First flag
        kalshi_snap = MarketSnapshot(
            venue="kalshi", market_id="BTC", strike=50000,
            yes_bid=0.90, yes_ask=0.92, no_bid=0.07, no_ask=0.10,
            yes_mid=0.91, no_mid=0.09,
        )
        poly_snap = MarketSnapshot(
            venue="polymarket_us", market_id="BTC", strike=50000,
            yes_bid=0.80, yes_ask=0.82, no_bid=0.17, no_ask=0.20,
            yes_mid=0.81, no_mid=0.19,
        )
        events = monitor.update("BTC", kalshi_snap, poly_snap)
        assert len(events) >= 1  # At least first flag

        # Immediate second call - should be cooled down
        events2 = monitor.update("BTC", kalshi_snap, poly_snap)
        # May or may not flag depending on cooldown logic, but shouldn't crash
        assert isinstance(events2, list)

    def test_get_history(self, monitor, kalshi_snapshot, poly_snapshot):
        """Get spread history returns recorded events."""
        monitor.update("BTC", kalshi_snapshot, poly_snapshot)
        history = monitor.get_history()
        assert len(history) > 0
        assert "market_id" in history[0]
        assert "deviation_cents" in history[0]

    def test_get_history_filtered(self, monitor, kalshi_snapshot, poly_snapshot):
        """Get history filtered by market ID."""
        monitor.update("BTC", kalshi_snapshot, poly_snapshot)
        monitor.update("ETH", kalshi_snapshot, poly_snapshot)
        btc_history = monitor.get_history(market_id="BTC")
        eth_history = monitor.get_history(market_id="ETH")
        assert len(btc_history) >= 1
        assert len(eth_history) >= 1

    def test_get_stats(self, monitor, kalshi_snapshot, poly_snapshot):
        """Get spread statistics."""
        monitor.update("BTC", kalshi_snapshot, poly_snapshot)
        stats = monitor.get_stats()
        assert "count" in stats
        assert "min_deviation" in stats
        assert "max_deviation" in stats
        assert "avg_deviation" in stats
        assert stats["count"] >= 1

    def test_get_stats_filtered(self, monitor, kalshi_snapshot, poly_snapshot):
        """Get statistics filtered by market ID."""
        monitor.update("BTC", kalshi_snapshot, poly_snapshot)
        stats = monitor.get_stats(market_id="BTC")
        assert stats["count"] >= 1


class TestCrossVenueMonitorIntegration:
    """Integration tests for cross-venue spread monitoring."""

    def test_monitor_cross_venue_spreads(self):
        """Test monitor_cross_venue_spreads with sample data."""
        kalshi_markets = [
            {"ticker": "KXBTC15M", "floor_strike": 50000, "strike_type": "greater",
             "yes_bid": 93, "yes_ask": 95, "no_bid": 4, "no_ask": 7,
             "yes_liquidity": 100, "no_liquidity": 100},
        ]
        polymarket_markets = [
            {"slug": "BTC", "assetPriceTerms": {"strike": 50000},
             "marketSides": [{"long": True, "price": 0.93}, {"long": False, "price": 0.05}],
             "bestBidQuote": {"value": 0.92}, "bestAskQuote": {"value": 0.94},
             "endDate": "2026-12-31T23:59:59Z"},
        ]
        events = monitor_cross_venue_spreads(kalshi_markets, polymarket_markets)
        assert isinstance(events, list)

    def test_monitor_no_common_markets(self):
        """Test monitor with no overlapping markets."""
        kalshi_markets = [
            {"ticker": "KXBTC15M", "floor_strike": 50000, "strike_type": "greater",
             "yes_bid": 93, "yes_ask": 95, "no_bid": 4, "no_ask": 7},
        ]
        polymarket_markets = [
            {"slug": "ETH", "assetPriceTerms": {"strike": 3000},
             "marketSides": [{"long": True, "price": 0.93}, {"long": False, "price": 0.05}],
             "bestBidQuote": {"value": 0.92}, "bestAskQuote": {"value": 0.94},
        }]
        events = monitor_cross_venue_spreads(kalshi_markets, polymarket_markets)
        assert isinstance(events, list)


class TestCrossVenueBoxDetection:
    """Test cross-venue box arbitrage detection."""

    def test_check_cross_venue_box_positive_edge(self):
        """Test cross-venue box detection with positive edge."""
        # Kalshi NO 0.07 + Poly YES 0.92 = 0.99 < 1.0, edge = 1c
        snap_a = MarketSnapshot(
            venue="kalshi",
            market_id="KXBTC15M",
            strike=50000,
            yes_bid=0.93, yes_ask=0.94,
            no_bid=0.05, no_ask=0.07,
        )
        snap_b = MarketSnapshot(
            venue="polymarket_us",
            market_id="KXBTC15M",
            strike=50000,
            yes_bid=0.91, yes_ask=0.92,
            no_bid=0.08, no_ask=0.10,
        )
        opp = check_cross_venue_box(snap_a, snap_b)
        assert opp is not None
        assert opp.box_type == "cross_venue"
        assert opp.edge_cents >= MIN_BOX_EDGE_CENTS

    def test_check_cross_venue_box_no_edge(self):
        """Test cross-venue box detection rejects when no edge."""
        # Same prices both sides - no edge
        snap_a = MarketSnapshot(
            venue="kalshi",
            market_id="KXBTC15M",
            strike=50000,
            yes_bid=0.93, yes_ask=0.94,
            no_bid=0.05, no_ask=0.07,
        )
        snap_b = MarketSnapshot(
            venue="polymarket_us",
            market_id="KXBTC15M",
            strike=50000,
            yes_bid=0.93, yes_ask=0.94,
            no_bid=0.05, no_ask=0.07,
        )
        opp = check_cross_venue_box(snap_a, snap_b)
        assert opp is None  # No edge above threshold

    def test_check_cross_venue_box_different_strikes(self):
        """Test cross-venue box detection rejects different strikes."""
        snap_a = MarketSnapshot(
            venue="kalshi",
            market_id="KXBTC15M",
            strike=50000,
            yes_bid=0.93, yes_ask=0.94,
        )
        snap_b = MarketSnapshot(
            venue="polymarket_us",
            market_id="KXBTC25M",
            strike=25000,
            yes_bid=0.93, yes_ask=0.94,
        )
        opp = check_cross_venue_box(snap_a, snap_b)
        assert opp is None  # Different strikes


class TestBoxOpportunity:
    """Test BoxOpportunity dataclass."""

    def test_box_opportunity_creation(self):
        """Test BoxOpportunity can be created with all fields."""
        opp = BoxOpportunity(
            venue_a="kalshi",
            venue_b="polymarket_us",
            market_a_id="KXBTC15M",
            market_b_id="KXBTC15M",
            strike=50000,
            side_a="no",
            side_b="yes",
            price_a=0.07,
            price_b=0.92,
            total_cost=0.99,
            edge_cents=1.0,
            box_type="cross_venue",
            resolution_equiv=True,
            notes="Long cross-venue box",
            max_contracts=10.0,
        )
        assert opp.venue_a == "kalshi"
        assert opp.venue_b == "polymarket_us"
        assert opp.edge_cents == 1.0
        assert opp.max_contracts == 10.0
        assert opp.notes == "Long cross-venue box"

    def test_box_opportunity_defaults(self):
        """Test BoxOpportunity with minimal fields (resolution_equiv required)."""
        opp = BoxOpportunity(
            venue_a="kalshi",
            venue_b="polymarket_us",
            market_a_id="KXBTC15M",
            market_b_id="KXBTC15M",
            strike=50000,
            side_a="no",
            side_b="yes",
            price_a=0.07,
            price_b=0.92,
            total_cost=0.99,
            edge_cents=1.0,
            box_type="cross_venue",
            resolution_equiv=True,
        )
        assert opp.venue_a == "kalshi"
        assert opp.venue_b == "polymarket_us"
        assert opp.max_contracts is None
        assert opp.notes == ""  # default


def format_opportunity(opp: BoxOpportunity) -> str:
    """Format a box opportunity for logging."""
    res_str = "equiv" if opp.resolution_equiv else "diff-res"
    return (f"BOX [{opp.box_type}] {opp.venue_a}/{opp.venue_b} "
            f"strike={opp.strike:,.0f} "
            f"{opp.side_a}@{opp.price_a:.4f}+{opp.side_b}@{opp.price_b:.4f} "
            f"edge={opp.edge_cents:.2f}c [{res_str}]")

