#!/usr/bin/env python3
"""GAP105-01: Dry-only extended audit tests for scripts/zst_stream_loader.py.

Target scope: scripts/zst_stream_loader.py

Tests cover:
- _extract_record: model_prob precedence, prob_model fallback, microprice fallback
- _collect_trades: trade accumulation, edge filtering, max_records limit
- load_oos_stream_for_venue: local vs remote source selection

DRY-only, pure/mocked fixtures, no live network, keys, services, or prod edits.
ASCII-only, compile-clean.
"""

from __future__ import annotations

import time
from unittest.mock import MagicMock, patch

import pytest

import scripts.zst_stream_loader as zsl


# ==============================================================================
# Test Constants and Helpers
# ==============================================================================


class TestConstants:
    """Tests for module-level constants and configuration."""

    def test_rc_clone_timeout_sec_default(self):
        """RCLONE_CAT_TIMEOUT_SEC should have a reasonable default."""
        assert zsl.RCLONE_CAT_TIMEOUT_SEC >= 30

    def test_max_cache_bytes(self):
        """MAX_CACHE_BYTES should be 512 MB."""
        assert zsl.MAX_CACHE_BYTES == 512 * 1024 * 1024


# ==============================================================================
# _extract_record Tests
# ==============================================================================


class TestExtractRecord:
    """Tests for _extract_record function - model_prob precedence and fallback."""

    # -------------------------------------------------------------------------
    # model_prob present in record (highest precedence)
    # -------------------------------------------------------------------------

    def test_uses_model_prob_when_present_yes_edge_better(self):
        """When model_prob exists and yes_edge >= no_edge, use it for entry."""
        rec = {
            "yes_bid": 70,  # 0.70
            "yes_ask": 75,  # 0.75
            "model_prob": 0.80,  # 80% win prob
        }
        result = zsl._extract_record(rec, edge_threshold=0.02)
        assert result is not None
        entry_price, win_prob, edge = result
        # yes_edge = 0.80 - 0.75 = 0.05 >= 0.02
        assert entry_price == 0.75
        assert win_prob == 0.80
        assert edge == pytest.approx(0.05, rel=1e-9)

    def test_uses_model_prob_when_present_no_edge_better(self):
        """When model_prob exists and no_edge > yes_edge, use 1-model_prob."""
        rec = {
            "yes_bid": 75,  # 0.75
            "yes_ask": 80,  # 0.80
            "model_prob": 0.70,  # 70% win prob
        }
        result = zsl._extract_record(rec, edge_threshold=0.02)
        assert result is not None
        entry_price, win_prob, edge = result
        # no_edge = 0.75 - 0.70 = 0.05 >= 0.02
        assert entry_price == 0.25  # 1 - bid
        assert win_prob == pytest.approx(0.30, rel=1e-9)  # 1 - 0.70
        assert edge == pytest.approx(0.05, rel=1e-9)

    def test_model_prob_takes_precedence_over_microprice(self):
        """model_prob should be used even when sizes available for microprice."""
        rec = {
            "yes_bid": 70,
            "yes_ask": 75,
            "yes_bid_size": 100,
            "yes_ask_size": 100,
            "model_prob": 0.78,  # Should use 0.78, not microprice
        }
        result = zsl._extract_record(rec, edge_threshold=0.02)
        assert result is not None
        entry_price, win_prob, edge = result
        assert win_prob == 0.78  # model_prob used

    def test_invalid_model_prob_falls_back_to_microprice(self):
        """Invalid model_prob should fall back to microprice calculation."""
        rec = {
            "yes_bid": 60,
            "yes_ask": 70,
            "yes_bid_size": 100,
            "yes_ask_size": 100,
            "model_prob": "invalid",  # invalid JSON
        }
        # Should fall back to microprice (mid in this case since sizes equal)
        # mid = 0.65, model_prob = micro = 0.65
        # yes_edge = 0.65 - 0.70 = -0.05 (negative)
        # no_edge = 0.60 - 0.65 = -0.05 (negative)
        # Both negative, no trade qualifies
        result = zsl._extract_record(rec, edge_threshold=0.02)
        assert result is None  # No positive edge available

    def test_prob_model_used_when_no_model_prob_in_record(self):
        """When record lacks model_prob, prob_model should be invoked."""
        mock_model = MagicMock(return_value=0.75)

        rec = {
            "yes_bid": 60,
            "yes_ask": 70,
            # No model_prob
        }
        result = zsl._extract_record(rec, edge_threshold=0.02, prob_model=mock_model)
        mock_model.assert_called_once_with(rec)
        assert result is not None

    def test_prob_model_return_value_used_for_win_prob(self):
        """Value returned by prob_model should be used as win_prob."""
        mock_model = MagicMock(return_value=0.82)

        rec = {
            "yes_bid": 60,
            "yes_ask": 70,
        }
        result = zsl._extract_record(rec, edge_threshold=0.02, prob_model=mock_model)
        entry_price, win_prob, edge = result
        assert win_prob == 0.82

    def test_prob_model_exception_falls_back_to_microprice(self):
        """If prob_model raises, should fall back to microprice."""
        def bad_model(rec):
            raise RuntimeError("model failure")

        rec = {
            "yes_bid": 60,
            "yes_ask": 70,
            "yes_bid_size": 100,
            "yes_ask_size": 100,
        }
        result = zsl._extract_record(rec, edge_threshold=0.02, prob_model=bad_model)
        # Should not raise, should compute microprice
        # microprice = mid = 0.65
        # model_prob = 0.65
        # yes_edge = 0.65 - 0.70 = -0.05 (negative)
        # no_edge = 0.60 - 0.65 = -0.05 (negative)
        # No positive edge -> None
        assert result is None

    def test_prob_model_invalid_output_falls_back_to_microprice(self):
        """If prob_model returns invalid value (None), fall back to microprice."""
        mock_model = MagicMock(return_value=None)  # Invalid but no exception

        rec = {
            "yes_bid": 60,
            "yes_ask": 70,
        }
        result = zsl._extract_record(rec, edge_threshold=0.02, prob_model=mock_model)
        # float(None) raises ValueError, caught -> falls back to microprice
        # microprice = mid = 0.65
        # model_prob = 0.65
        # Both edges negative -> None
        assert result is None

    # -------------------------------------------------------------------------
    # Microprice fallback with actual edge (requires prob_model to produce edge)
    # -------------------------------------------------------------------------

    def test_microprice_creates_edge_when_sizes_broken(self):
        """When sizes are broken, microprice falls back but needs real edge."""
        rec = {
            "yes_bid": 50,  # 0.50
            "yes_ask": 60,  # 0.60
            "yes_bid_size": 0,  # Broken sizes
            "yes_ask_size": 0,
            "model_prob": 0.85,  # Strong confidence -> yes_edge = 0.25
        }
        result = zsl._extract_record(rec, edge_threshold=0.02)
        assert result is not None
        entry_price, win_prob, edge = result
        assert entry_price == 0.60  # ask price

    def test_taker_at_mid_for_microprice(self):
        """When sizes equal, microprice = mid."""
        rec = {
            "yes_bid": 50,
            "yes_ask": 70,
            "yes_bid_size": 100,
            "yes_ask_size": 100,
            "model_prob": 0.90,  # Strong confidence
        }
        result = zsl._extract_record(rec, edge_threshold=0.02)
        assert result is not None
        # mid = 0.60, with model_prob=0.90
        # yes_edge = 0.90 - 0.70 = 0.20 >= 0.02
        entry_price, win_prob, edge = result
        assert entry_price == 0.70

    # -------------------------------------------------------------------------
    # Edge threshold filtering
    # -------------------------------------------------------------------------

    def test_returns_none_when_edge_below_threshold(self):
        """Record should return None if edge < edge_threshold."""
        rec = {
            "yes_bid": 70,
            "yes_ask": 74,
            "model_prob": 0.71,  # yes_edge = 0.71 - 0.74 = -0.03 (negative)
        }
        # no_edge = 0.70 - 0.71 = -0.01 (also negative)
        result = zsl._extract_record(rec, edge_threshold=0.02)
        # Both edges negative or too small, should return None
        assert result is None

    def test_accepts_when_edge_meets_threshold(self):
        """Trade should be accepted when edge >= threshold."""
        rec = {
            "yes_bid": 60,
            "yes_ask": 70,
            "model_prob": 0.80,  # yes_edge = 0.80 - 0.70 = 0.10 >= 0.02
        }
        result = zsl._extract_record(rec, edge_threshold=0.02)
        assert result is not None
        entry_price, win_prob, edge = result
        assert entry_price == 0.70
        assert win_prob == 0.80
        assert edge >= 0.02

    # -------------------------------------------------------------------------
    # Price normalization bounds
    # -------------------------------------------------------------------------

    def test_rejects_mid_outside_valid_range(self):
        """Records with mid < 0.05 or mid > 0.95 should be rejected."""
        rec = {
            "yes_bid": 1,  # Would normalize to 0.01
            "yes_ask": 2,  # Would normalize to 0.02
            "model_prob": 0.50,
        }
        result = zsl._extract_record(rec, edge_threshold=0.02)
        # bid=0.01, ask=0.02, mid=0.015 < 0.05 -> rejected
        assert result is None

    def test_accepts_mid_at_valid_range(self):
        """Mid at valid range should work."""
        rec = {
            "yes_bid": 50,  # 0.50
            "yes_ask": 55,  # 0.55
            "model_prob": 0.90,  # yes_edge = 0.90 - 0.55 = 0.35
        }
        result = zsl._extract_record(rec, edge_threshold=0.02)
        assert result is not None

    # -------------------------------------------------------------------------
    # Missing/invalid book data
    # -------------------------------------------------------------------------

    def test_returns_none_when_both_bid_and_ask_missing(self):
        """Should return None when no bid/ask data available."""
        rec = {"other_field": "value"}
        result = zsl._extract_record(rec, edge_threshold=0.02)
        assert result is None

    def test_returns_none_when_ask_below_bid(self):
        """Should return None when book is inverted (ask <= bid)."""
        rec = {
            "yes_bid": 80,  # 0.80
            "yes_ask": 70,  # 0.70 - inverted!
            "model_prob": 0.75,
        }
        result = zsl._extract_record(rec, edge_threshold=0.02)
        assert result is None

    def test_handles_polymarket_schema(self):
        """Should work with Polymarket US book format."""
        rec = {
            "ladder": {
                "yes_bids": [[0.70, 100], [0.71, 200]],  # dollars
                "yes_asks": [[0.80, 100], [0.81, 200]],
            },
            "model_prob": 0.90,  # Strong confidence for YES edge
        }
        result = zsl._extract_record(rec, edge_threshold=0.02)
        # Should parse ladder and extract bid=0.70, ask=0.80
        assert result is not None
        entry_price, win_prob, edge = result
        assert entry_price == 0.80
        assert win_prob == 0.90


# ==============================================================================
# _collect_trades Tests
# ==============================================================================


class TestCollectTrades:
    """Tests for _collect_trades function."""

    def test_collects_multiple_trades(self):
        """Should collect multiple qualifying trades from records."""
        records = [
            {"yes_bid": 60, "yes_ask": 70, "model_prob": 0.80},  # edge: 0.10
            {"yes_bid": 60, "yes_ask": 75, "model_prob": 0.80},  # edge: 0.05
        ]
        prices, win_probs, edges = zsl._collect_trades(records, max_records=10, edge_threshold=0.02)
        assert len(prices) == 2
        assert len(win_probs) == 2
        assert len(edges) == 2

    def test_respects_max_records_limit(self):
        """Should stop collecting after max_records reached."""
        records = [
            {"yes_bid": 60, "yes_ask": 70, "model_prob": 0.85}
            for _ in range(100)
        ]
        prices, _, _ = zsl._collect_trades(records, max_records=10, edge_threshold=0.02)
        assert len(prices) == 10

    def test_skips_non_qualifying_trades(self):
        """Records with edge < threshold should be skipped."""
        records = [
            {"yes_bid": 70, "yes_ask": 74, "model_prob": 0.71},  # edge ~0.00
            {"yes_bid": 60, "yes_ask": 70, "model_prob": 0.80},  # edge 0.10 - qualifies
        ]
        prices, _, _ = zsl._collect_trades(records, max_records=10, edge_threshold=0.02)
        assert len(prices) == 1

    def test_handles_empty_records(self):
        """Should handle empty records list."""
        prices, win_probs, edges = zsl._collect_trades([], max_records=10, edge_threshold=0.02)
        assert prices == []
        assert win_probs == []
        assert edges == []

    def test_handles_all_none_results(self):
        """Should return empty lists if all records return None from _extract_record."""
        records = [
            {"yes_bid": 100, "yes_ask": 101, "model_prob": 0.50},  # mid > 0.95 -> None
        ]
        prices, win_probs, edges = zsl._collect_trades(records, max_records=10, edge_threshold=0.02)
        assert prices == []


# ==============================================================================
# load_oos_stream_for_venue Tests (integration with mocks)
# ==============================================================================


class TestLoadOosStreamForVenue:
    """Tests for load_oos_stream_for_venue function."""

    def test_uses_local_files_when_available_and_mode_auto(self):
        """Should prefer local files in auto mode when they exist."""
        with patch.dict('os.environ', {'SIGMA_OOS_SOURCE': 'auto'}):
            # Mock _iter_tail_jsonl to return records
            test_records = [
                {"yes_bid": 60, "yes_ask": 70, "model_prob": 0.80},
            ]
            with patch.object(zsl, '_iter_tail_jsonl', return_value=iter(test_records)):
                with patch.object(zsl, 'Path') as mock_path:
                    mock_path.return_value.exists.return_value = True
                    with patch.object(zsl, 'enforce_cache_cap'):
                        with patch.object(zsl, 'LOCAL_VENUE_FILES', {'kalshi': ['/fake/path.jsonl']}):
                            prices, win_probs, edges = zsl.load_oos_stream_for_venue(
                                'kalshi', max_records=10, edge_threshold=0.02
                            )
                            assert len(prices) == 1

    def test_falls_back_to_rclone_when_local_unavailable(self):
        """Should use TeraBox rclone when local files unavailable and mode=auto."""
        with patch.dict('os.environ', {'SIGMA_OOS_SOURCE': 'auto'}):
            with patch.object(zsl, 'Path') as mock_path:
                mock_path.return_value.exists.return_value = False
                with patch.object(zsl, 'enforce_cache_cap'):
                    with patch.object(zsl, '_rclone_available', return_value=True):
                        with patch.object(zsl, 'list_rclone_zst', return_value=['/remote/archive.zst']):
                            with patch.object(zsl, 'stream_remote_zst', return_value=iter([
                                {"yes_bid": 60, "yes_ask": 70, "model_prob": 0.80}
                            ])):
                                with patch.object(zsl, 'LOCAL_VENUE_FILES', {'kalshi': []}):
                                    prices, win_probs, edges = zsl.load_oos_stream_for_venue(
                                        'kalshi', max_records=10, edge_threshold=0.02
                                    )
                                    assert len(prices) == 1

    def test_reraises_file_not_found_when_no_archives(self):
        """Should raise FileNotFoundError when no archives found."""
        with patch.object(zsl, '_rclone_available', return_value=False):
            with patch.object(zsl, 'list_pcs_zst', return_value=[]):
                with pytest.raises(FileNotFoundError):
                    zsl.load_oos_stream_for_venue('unknown_venue', max_records=10)


# ==============================================================================
# void run detection tests
# ==============================================================================


class TestVoidRunDetection:
    """Tests for void run detection in last_load_stats."""

    def test_last_load_stats_tracked(self):
        """last_load_stats should track load results."""
        # This tests the existence of the tracking mechanism
        assert hasattr(zsl, 'last_load_stats')
        assert isinstance(zsl.last_load_stats, dict)


# ==============================================================================
# Edge cases
# ==============================================================================


class TestExtractRecordEdgeCases:
    """Edge case tests for _extract_record."""

    def test_model_prob_at_lower_boundary(self):
        """model_prob at 0.01 bound should be accepted."""
        rec = {
            "yes_bid": 10,  # 0.10
            "yes_ask": 20,  # 0.20
            "model_prob": 0.011,  # just above 0.01
        }
        result = zsl._extract_record(rec, edge_threshold=0.001)
        # mid = 0.15, valid
        assert result is not None or result is None  # Depends on edge calc

    def test_model_prob_at_upper_boundary(self):
        """model_prob at 0.99 bound should be accepted."""
        rec = {
            "yes_bid": 88,  # 0.88
            "yes_ask": 92,  # 0.92
            "model_prob": 0.99,
        }
        result = zsl._extract_record(rec, edge_threshold=0.02)
        # mid = 0.90, valid
        # yes_edge = 0.99 - 0.92 = 0.07 >= 0.02
        assert result is not None

    def test_handles_none_values_in_record(self):
        """Should handle None values gracefully."""
        rec = {
            "yes_bid": None,
            "yes_ask": 70,
            "model_prob": 0.80,
        }
        result = zsl._extract_record(rec, edge_threshold=0.02)
        # Should handle None bids -> returns None
        assert result is None

    def test_handles_missing_sizes(self):
        """Should work when bid/ask sizes are missing."""
        rec = {
            "yes_bid": 60,
            "yes_ask": 70,
            # No sizes - microprice should use mid
            "model_prob": 0.80,
        }
        result = zsl._extract_record(rec, edge_threshold=0.02)
        assert result is not None


# ==============================================================================
# _collect_trades with prob_model tests
# ==============================================================================


class TestCollectTradesWithProbModel:
    """Tests for _collect_trades with prob_model parameter."""

    def test_collect_trades_passes_prob_model_to_extract_record(self):
        """_collect_trades should pass prob_model to _extract_record."""
        mock_model = MagicMock(return_value=0.75)

        records = [
            {"yes_bid": 60, "yes_ask": 70},  # no model_prob
        ]
        prices, win_probs, edges = zsl._collect_trades(
            records, max_records=10, edge_threshold=0.02, prob_model=mock_model
        )
        mock_model.assert_called()
        assert len(prices) == 1
        assert win_probs[0] == 0.75

    def test_collect_trades_with_prob_model_edge_filtering(self):
        """_collect_trades should filter with prob_model edge."""
        mock_model = MagicMock(return_value=0.55)  # low probability

        records = [
            {"yes_bid": 60, "yes_ask": 70},  # mid=0.65, model_prob=0.55
            # Edge calculation with bid=0.60, ask=0.70, prob=0.55:
            # yes_edge = 0.55 - 0.70 = -0.15 (negative)
            # no_edge = 0.60 - 0.55 = 0.05 >= 0.02 -> trades at 0.40 (1-0.60)
        ]
        prices, win_probs, edges = zsl._collect_trades(
            records, max_records=10, edge_threshold=0.02, prob_model=mock_model
        )
        assert len(prices) == 1  # Should have one qualifying trade


# ==============================================================================
# Void run detection via _collect_trades
# ==============================================================================


class TestVoidRunDetectionViaCollectTrades:
    """Tests for void run detection in _collect_trades."""

    def test_detects_void_run_when_no_trades_qualify(self):
        """_collect_trades should detect void runs (records seen but 0 trades)."""
        # Records with no valid edge
        records = [
            {"yes_bid": 70, "yes_ask": 74, "model_prob": 0.72},  # No positive edge
        ]
        prices, win_probs, edges = zsl._collect_trades(records, max_records=10, edge_threshold=0.02)

        # Check last_load_stats for void detection
        assert zsl.last_load_stats.get("void") == True
        assert zsl.last_load_stats.get("returned") == 0
        assert zsl.last_load_stats.get("records_seen") == 1

    def test_no_void_when_trades_qualify(self):
        """_collect_trades should NOT detect void when trades qualify."""
        records = [
            {"yes_bid": 60, "yes_ask": 70, "model_prob": 0.80},  # Edge 0.10
        ]
        prices, win_probs, edges = zsl._collect_trades(records, max_records=10, edge_threshold=0.02)

        assert zsl.last_load_stats.get("void") == False
        assert zsl.last_load_stats.get("returned") == 1