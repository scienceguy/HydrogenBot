#!/usr/bin/env python3
"""Tests for scripts/poly_us_recorder.py (GAP64-10).

Covers: fetch_page, discover_slugs plus edge cases for write_snapshot,
gap_fields, clock_slugs, apply_book, resync_book. DRY only:
pure/mocked fixtures, no live network/keys/services.
"""

import json
import sys
import time
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

sys.path.insert(0, "/opt/HydrogenBot/scripts")

import poly_us_recorder as MOD


# ---------------------------------------------------------------------------
# fetch_page
# ---------------------------------------------------------------------------


class TestFetchPage:
    def _fake_resp(self, markets):
        fake_resp = MagicMock()
        fake_resp.__enter__.return_value.read.return_value = json.dumps(
            {"markets": markets}
        ).encode("utf-8")
        return fake_resp

    def test_fetch_page_returns_markets(self):
        fake_resp = self._fake_resp([
            {"slug": "cpc-btc-updown-15m-2026-12-01-0000z", "closed": False, "active": True},
            {"slug": "cpc-eth-updown-15m-2026-12-01-0100z", "closed": False, "active": True},
        ])
        with patch.object(MOD.urllib.request, "urlopen", return_value=fake_resp):
            result = MOD.fetch_page(0)
        assert len(result) == 2
        assert result[0]["slug"] == "cpc-btc-updown-15m-2026-12-01-0000z"

    def test_fetch_page_empty(self):
        fake_resp = self._fake_resp([])
        with patch.object(MOD.urllib.request, "urlopen", return_value=fake_resp):
            result = MOD.fetch_page(1000)
        assert result == []

    def test_fetch_page_url_built_correctly(self):
        captured = {}
        def fake_urlopen(req, timeout=None):
            captured["url"] = req.full_url
            captured["timeout"] = timeout
            fake_resp = MagicMock()
            fake_resp.__enter__.return_value.read.return_value = json.dumps(
                {"markets": []}
            ).encode("utf-8")
            return fake_resp
        with patch.object(MOD.urllib.request, "urlopen", side_effect=fake_urlopen):
            MOD.fetch_page(500)
        assert "limit=500&offset=500" in captured["url"]
        assert captured["timeout"] == 30


# ---------------------------------------------------------------------------
# discover_slugs
# ---------------------------------------------------------------------------


class TestDiscoverSlugs:
    def test_discover_slugs_paginates_and_returns(self):
        page1 = [
            {"slug": "cpc-btc-updown-15m-2026-12-01-0000z", "closed": False, "active": True, "endDate": "2026-12-01T00:15:00Z"},
        ]
        page2 = []  # fewer than PAGE_LIMIT => stop
        with patch.object(MOD, "fetch_page", side_effect=[page1, page2]), \
             patch.object(MOD, "time") as mock_time:
            mock_time.sleep = MagicMock()
            slugs, n_seen = MOD.discover_slugs()
        assert "cpc-btc-updown-15m-2026-12-01-0000z" in slugs
        assert n_seen == 1

    def test_discover_slugs_skips_closed_inactive(self):
        markets = [
            {"slug": "closed-one", "closed": True, "active": True},
            {"slug": "inactive-one", "closed": False, "active": False},
            {"slug": "good-one", "closed": False, "active": True},
        ]
        with patch.object(MOD, "fetch_page", return_value=markets), \
             patch.object(MOD, "time") as mock_time:
            mock_time.sleep = MagicMock()
            slugs, _ = MOD.discover_slugs()
        assert slugs == ["good-one"]

    def test_discover_slugs_deduplicates(self):
        markets = [
            {"slug": "dup-one", "closed": False, "active": True},
            {"slug": "dup-one", "closed": False, "active": True},
        ]
        with patch.object(MOD, "fetch_page", return_value=markets), \
             patch.object(MOD, "time") as mock_time:
            mock_time.sleep = MagicMock()
            slugs, _ = MOD.discover_slugs()
        assert slugs.count("dup-one") == 1

    def test_discover_slugs_max_pages_limit(self):
        # Each page returns full PAGE_LIMIT => keeps fetching up to MAX_PAGES
        full_page = [{"slug": f"m{i}", "closed": False, "active": True} for i in range(MOD.PAGE_LIMIT)]
        with patch.object(MOD, "fetch_page", return_value=full_page), \
             patch.object(MOD, "time") as mock_time:
            mock_time.sleep = MagicMock()
            slugs, n_seen = MOD.discover_slugs()
        assert n_seen == MOD.PAGE_LIMIT * MOD.MAX_PAGES

    def test_discover_slugs_updown_priority(self):
        updown = [{"slug": "cpc-btc-updown-15m-2026-12-01-0000z", "closed": False, "active": True, "endDate": "x"}]
        crypto = [{"slug": "cpc-btc-other", "closed": False, "active": True}]
        with patch.object(MOD, "fetch_page", side_effect=[updown + crypto, []]), \
             patch.object(MOD, "time") as mock_time:
            mock_time.sleep = MagicMock()
            slugs, _ = MOD.discover_slugs()
        assert slugs[0].startswith("cpc-btc-updown")


# ---------------------------------------------------------------------------
# clock_slugs
# ---------------------------------------------------------------------------


class TestClockSlugs:
    def test_clock_slugs_returns_expected_count(self):
        # ahead=1 => current + next window => 2 windows * 4 families = 8 slugs
        now = 1_700_000_000.0  # fixed time
        slugs = MOD.clock_slugs(now=now, window_min=15, ahead=1)
        assert len(slugs) == 8
        for s in slugs:
            assert "updown" in s
            assert "-15m-" in s

    def test_clock_slugs_ahead_zero(self):
        now = 1_700_000_000.0
        slugs = MOD.clock_slugs(now=now, window_min=15, ahead=0)
        assert len(slugs) == 4

    def test_clock_slugs_format(self):
        now = 1_700_000_000.0
        slugs = MOD.clock_slugs(now=now, window_min=15, ahead=0)
        # Format: <prefix>-<coin>-updown-<window>m-YYYY-MM-DD-HHMMz
        for s in slugs:
            parts = s.split("-")
            assert parts[2] == "updown"
            assert parts[3] == "15m"


# ---------------------------------------------------------------------------
# gap_fields
# ---------------------------------------------------------------------------


class TestGapFields:
    def test_gap_fields_no_slugs(self):
        result = MOD.gap_fields({}, [], 1000.0, 5.0)
        assert "snaps_missing=0" in result
        assert "snaps_stale=0" in result
        assert "max_snap_age_s=0.0" in result

    def test_gap_fields_missing_slug(self):
        result = MOD.gap_fields({"a": 900.0}, ["a", "b"], 1000.0, 5.0)
        assert "snaps_missing=1" in result  # b missing
        # a is 100s old, 100 > 15 (3*interval) => stale
        assert "snaps_stale=1" in result
        assert "max_snap_age_s=100.0" in result

    def test_gap_fields_stale_threshold(self):
        # interval=5, stale threshold = 15s
        result = MOD.gap_fields({"a": 100.0}, ["a"], 1000.0, 5.0)
        age = 900.0
        assert f"max_snap_age_s={age:.1f}" in result
        assert "snaps_stale=1" in result

    def test_gap_fields_not_stale(self):
        result = MOD.gap_fields({"a": 999.0}, ["a"], 1000.0, 5.0)
        assert "snaps_stale=0" in result


# ---------------------------------------------------------------------------
# write_snapshot
# ---------------------------------------------------------------------------


class TestWriteSnapshot:
    def test_write_snapshot_skips_within_interval(self):
        stream = MagicMock()
        stream.get_bbo.return_value = MagicMock(yes_bid=0.05, yes_ask=0.06)
        last_snap = {"s1": time.time()}
        n = MOD.write_snapshot(stream, ["s1"], last_snap)
        assert n == 0  # within SNAPSHOT_MIN_INTERVAL

    def test_write_snapshot_writes_when_due(self, tmp_path, monkeypatch):
        stream = MagicMock()
        stream.get_bbo.return_value = MagicMock(yes_bid=0.05, yes_ask=0.06)
        stream.get_orderbook_depth.return_value = {"levels": 3}
        last_snap = {"s1": 0.0}
        monkeypatch.setattr(MOD, "BOOK_LOG", str(tmp_path / "book.jsonl"))
        monkeypatch.setattr(MOD, "__roll__", lambda p: None)
        n = MOD.write_snapshot(stream, ["s1"], last_snap)
        assert n == 1
        assert last_snap["s1"] > 0


# ---------------------------------------------------------------------------
# apply_book
# ---------------------------------------------------------------------------


class TestApplyBook:
    def test_apply_book_parses_levels(self):
        stream = MagicMock()
        stream._amount_float.side_effect = lambda v: float(v) if v else None
        stream._safe_float.side_effect = lambda v: float(v) if v else None
        stream._orderbook = {}
        stream._orderbook_lock = MagicMock()
        stream._bbo = {}
        stream._bbo_lock = MagicMock()
        book = {
            "bids": [{"px": "0.05", "qty": "10"}, {"px": "0.04", "qty": "20"}],
            "offers": [{"px": "0.06", "qty": "5"}, {"px": "0.07", "qty": "15"}],
        }
        MOD.apply_book(stream, "slug1", book)
        assert "slug1" in stream._orderbook
        assert "slug1" in stream._bbo

    def test_apply_book_empty_levels(self):
        stream = MagicMock()
        stream._amount_float.return_value = None
        stream._safe_float.return_value = None
        stream._orderbook = {}
        stream._orderbook_lock = MagicMock()
        stream._bbo = {}
        stream._bbo_lock = MagicMock()
        book = {"bids": [], "offers": []}
        MOD.apply_book(stream, "slug1", book)
        ob = stream._orderbook["slug1"]
        assert ob.yes_bids == []
        assert ob.yes_asks == []


# ---------------------------------------------------------------------------
# resync_book
# ---------------------------------------------------------------------------


class TestResyncBook:
    def test_resync_book_applies_each(self):
        stream = MagicMock()
        books = {"s1": {"bids": [], "offers": []}, "s2": {"bids": [], "offers": []}}
        def fake_fetch(slug):
            return books.get(slug, {})
        with patch.object(MOD, "fetch_book", side_effect=fake_fetch), \
             patch.object(MOD, "apply_book") as fake_apply, \
             patch.object(MOD, "time") as mock_time:
            mock_time.time.side_effect = [0.0, 1.0]
            n = MOD.resync_book(stream, ["s1", "s2"])
        assert n == 2
        assert fake_apply.call_count == 2

    def test_resync_book_handles_fetch_failure(self):
        stream = MagicMock()
        def fake_fetch(slug):
            raise Exception("boom")
        with patch.object(MOD, "fetch_book", side_effect=fake_fetch), \
             patch.object(MOD, "apply_book") as fake_apply:
            n = MOD.resync_book(stream, ["s1"])
        assert n == 0
        fake_apply.assert_not_called()


if __name__ == "__main__":
    import pathlib
    sys.path.insert(0, str(pathlib.Path(__file__).parent))
    pytest.main([__file__, "-v"])
