"""Tests for skipping feedless non-crypto markets before signal/LLM evaluation."""
from types import SimpleNamespace

import trader


class TestSkipFeedlessMarket:
    def test_skips_asset_without_spot(self, monkeypatch):
        market = SimpleNamespace(ticker="KXINX15M-TEST", series="KXINX15M")
        monkeypatch.setattr(trader.gates, "asset_for", lambda m: "INX")
        monkeypatch.setattr(trader.gates, "spot_for", lambda asset: None)
        assert trader._skip_feedless_market(market) is True

    def test_keeps_crypto_with_spot(self, monkeypatch):
        market = SimpleNamespace(ticker="KXBTC15M-TEST", series="KXBTC15M")
        monkeypatch.setattr(trader.gates, "asset_for", lambda m: "BTC")
        monkeypatch.setattr(trader.gates, "spot_for", lambda asset: 50000.0)
        assert trader._skip_feedless_market(market) is False

    def test_keeps_unknown_series_for_gate0(self, monkeypatch):
        market = SimpleNamespace(ticker="KXUNKNOWN15M-TEST", series="KXUNKNOWN15M")
        monkeypatch.setattr(trader.gates, "asset_for", lambda m: None)
        called = []
        monkeypatch.setattr(trader.gates, "spot_for", lambda asset: called.append(asset))
        assert trader._skip_feedless_market(market) is False
        assert called == []
