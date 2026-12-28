"""Behavioral test: PMUS_CYCLE_REQUESTS stays <= 40 even when discovery + event scan coincide."""
import unittest
from unittest.mock import patch, MagicMock


def _make_fake_client(n_events_per_symbol=8, n_updown=2):
    """Build a fake polymarket_us_client module with configurable event counts."""
    client = MagicMock()

    def search_events(query):
        if query == "updown 15m":
            return [{"slug": f"updown-15m-{i}"} for i in range(n_updown)]
        return [{"slug": f"{query.lower()}-event-{i}"} for i in range(n_events_per_symbol)]

    def get_event_by_slug(slug):
        return {"event": {"markets": [{"slug": f"{slug}-mkt", "closed": False}]}}

    client.search_events = search_events
    client.get_event_by_slug = get_event_by_slug
    return client


def _paged_market_list_10_pages(self, query):
    """Simulate _paged_market_list returning 10 full pages (100 rows each)."""
    import poly_us_trader
    # 10 full pages = 10 requests per list
    pages = []
    for i in range(10):
        pages.append([{"slug": f"page{i}-mkt-{j}", "closed": False} for j in range(100)])
    return pages


class TestPolyBudgetV2(unittest.TestCase):
    def _run_scan(self, trader, fake_client, discovery_cached=True, event_cached=True):
        with patch("poly_us_trader.polymarket_us_client", fake_client):
            with patch("poly_us_trader._discovery_lists_get", return_value=None if not discovery_cached else {"cached": True}):
                with patch("poly_us_trader._event_scan_get", return_value=None if not event_cached else [{"slug": "cached-mkt", "closed": False}]):
                    with patch("poly_us_trader._discovery_lists_put"):
                        with patch("poly_us_trader._event_scan_put"):
                            # Patch _paged_market_list to return 10 full pages
                            orig_paged = trader._paged_market_list
                            def fake_paged(q):
                                for _ in range(10):
                                    trader._note_request(1)
                                    yield from [{"slug": f"disc-{_}-{j}", "closed": False} for j in range(100)]
                            trader._paged_market_list = fake_paged
                            markets = trader.scan_markets()
                            trader._paged_market_list = orig_paged
        return trader._cycle_requests, markets

    def test_event_scan_with_cached_lists_stays_under_40(self):
        """Event scan alone (cached discovery lists) must stay <= 40."""
        import poly_us_trader
        trader = poly_us_trader.PolyUSPaperTrader.__new__(poly_us_trader.PolyUSPaperTrader)
        trader._cycle_requests = 0
        trader.client = MagicMock()
        trader.state = {}
        fake = _make_fake_client(n_events_per_symbol=8, n_updown=2)
        reqs, markets = self._run_scan(trader, fake, discovery_cached=True, event_cached=False)
        self.assertLessEqual(reqs, 40, f"event-scan-only requests={reqs} > 40")

    def test_coincident_refresh_stays_under_40(self):
        """Discovery (20 = 10 pages x 2 lists) + event scan must not exceed 40."""
        import poly_us_trader
        trader = poly_us_trader.PolyUSPaperTrader.__new__(poly_us_trader.PolyUSPaperTrader)
        trader._cycle_requests = 0
        trader.client = MagicMock()
        trader.state = {}
        fake = _make_fake_client(n_events_per_symbol=8, n_updown=2)
        reqs, markets = self._run_scan(trader, fake, discovery_cached=False, event_cached=False)
        # Discovery: 10 pages x 2 lists = 20 requests
        # Event scan: 7 searches + up to 13 details = 20 requests
        # Total must be <= 40
        self.assertLessEqual(reqs, 40, f"coincident requests={reqs} > 40")
        # Discovery lists were attempted (20 page requests)
        self.assertGreaterEqual(reqs, 20, "discovery lists not attempted")
        # Updown market surfaced
        slugs = [m.get("slug", "") for m in markets]
        updown_found = any("updown-15m" in s for s in slugs)
        self.assertTrue(updown_found, "updown-15m markets not surfaced")

    def test_updown_markets_still_surfaced(self):
        """Near-expiry updown-15m markets must still appear in scan results."""
        import poly_us_trader
        trader = poly_us_trader.PolyUSPaperTrader.__new__(poly_us_trader.PolyUSPaperTrader)
        trader._cycle_requests = 0
        trader.client = MagicMock()
        trader.state = {}
        fake = _make_fake_client(n_events_per_symbol=8, n_updown=2)
        with patch("poly_us_trader.polymarket_us_client", fake):
            with patch("poly_us_trader._discovery_lists_get", return_value=None):
                with patch("poly_us_trader._event_scan_get", return_value=None):
                    with patch("poly_us_trader._discovery_lists_put"):
                        with patch("poly_us_trader._event_scan_put"):
                            markets = trader.scan_markets()
        slugs = [m.get("slug", "") for m in markets]
        updown_found = any("updown-15m" in s for s in slugs)
        self.assertTrue(updown_found, "updown-15m markets not surfaced")

    def test_events_slice_is_4(self):
        """Per-symbol detail loop must cap at 4 events."""
        import inspect
        src = inspect.getsource(__import__("poly_us_trader", fromlist=["x"]))
        self.assertIn("events[:4]", src)


if __name__ == "__main__":
    unittest.main()
