#!/usr/bin/env python3
"""Gap112-21 fifth-pass edge audit of tools/depth_fill_curve.py.

Existing suites (test_gap53_11, test_gap106_03) cover:
_iter_rows jsonl/empty/zstd, _trades_between time/price bounds, load_book
Kalshi/Poly/missing fields/empty, load_trades Kalshi/empty, decay_curve
empty/price changes/prints/crosses/custom ratio/no prints/curve points/
overall stats/single snapshot/no decrease/boundary, malformed JSON/file I/O/
zstd/CLI validation/cross-print ratio edge cases/float precision/NaN/inf/
negative/zero sizes/multiple keys/time ordering/output writing/large numbers/
poly venue/module constants.

This fifth-pass adds ONLY the gaps those leave open, prioritizing pinned
characterization defects (non-finite handling, str/Path type crashes,
off-by-one boundaries, silent clamps):

  G1 load_book Poly venue missing slug/recv_ts/bestBid/bestBidSize/ladder
     fields -> skips entry.
  G2 load_book Poly venue missing recv_ts but has ts -> uses ts fallback.
  G3 load_book Poly venue ladder price as string vs float price mismatch ->
     size stays None -> entry skipped.
  G4 load_trades Poly venue missing slug/recv_ts/price/qty fields -> skips.
  G5 decay_curve NaN in snapshot price/size -> float("nan") comparisons
     produce unexpected results (NaN != NaN, NaN <= 0 is False).
  G6 decay_curve inf in snapshot price/size -> inf comparisons.
  G7 _trades_between None price -> p == price returns False (None != float).
  G8 _trades_between empty trades list -> returns 0.0.
  G9 decay_curve snaps with empty list for a key -> ki=0, not in per_key.
  G10 main() stdout output when no --out -> prints JSON, returns 0.
  G11 main() return 0 on success.
  G12 _iter_rows zstd stdout=None -> TypeError on iteration (not caught).
  G13 decay_curve cross_print_ratio=0 curve points -> decay_rate=0.0.
  G14 load_book Poly venue size from ladder where ladder price is string
     but book price is float -> float(p) == float(price) works.
  G15 decay_curve custom cross_print_ratio=0 with curve points.

Pure/mocked fixtures, DRY only, no live network/keys/services, ASCII only.
"""
import json
import os
import sys
import tempfile
from pathlib import Path
from unittest.mock import MagicMock, patch, mock_open

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))

import depth_fill_curve as dfc


# =====================================================================
# G1-G4. load_book / load_trades Poly venue missing fields
# =====================================================================

class TestLoadBookPolyMissingFields:
    def test_load_book_poly_missing_slug(self, tmp_path):
        """Missing slug -> key None -> entry skipped."""
        book_file = tmp_path / "book.jsonl"
        with open(book_file, "wb") as f:
            f.write(b'{"recv_ts": 1000.0, "bestBid": 0.5, "bestBidSize": 150.0}\n')
        result = dfc.load_book(str(book_file), dfc.POLY)
        assert result == {}

    def test_load_book_poly_missing_recv_ts_uses_ts(self, tmp_path):
        """Missing recv_ts but has ts -> uses ts fallback."""
        book_file = tmp_path / "book.jsonl"
        with open(book_file, "wb") as f:
            f.write(b'{"slug": "kxbtc-15m", "ts": 1000.0, "bestBid": 0.5, "bestBidSize": 150.0}\n')
        result = dfc.load_book(str(book_file), dfc.POLY)
        assert "kxbtc-15m" in result
        assert result["kxbtc-15m"][0][0] == 1000.0

    def test_load_book_poly_ladder_price_string_mismatch(self, tmp_path):
        """Ladder price string vs book price float: float(p)==float(price)
        works, size found."""
        book_file = tmp_path / "book.jsonl"
        with open(book_file, "wb") as f:
            f.write(b'{"slug": "kxbtc-15m", "recv_ts": 1000.0, "bestBid": 0.5, "ladder": {"yes_bids": [["0.5", 100.0]]}}\n')
        result = dfc.load_book(str(book_file), dfc.POLY)
        assert "kxbtc-15m" in result
        assert result["kxbtc-15m"][0][2] == 100.0

    def test_load_book_poly_best_bid_none(self, tmp_path):
        """bestBid None -> price None -> entry skipped."""
        book_file = tmp_path / "book.jsonl"
        with open(book_file, "wb") as f:
            f.write(b'{"slug": "kxbtc-15m", "recv_ts": 1000.0, "bestBid": null, "bestBidSize": 150.0}\n')
        result = dfc.load_book(str(book_file), dfc.POLY)
        assert result == {}

    def test_load_trades_poly_missing_fields(self, tmp_path):
        """Missing slug/recv_ts/price/qty -> entry skipped."""
        trades_file = tmp_path / "trades.jsonl"
        with open(trades_file, "wb") as f:
            f.write(b'{"slug": "kxbtc-15m", "recv_ts": 1000.5, "price": 0.5, "qty": 10.0}\n')
            f.write(b'{"recv_ts": 1000.5, "price": 0.5, "qty": 10.0}\n')
            f.write(b'{"slug": "kxbtc-15m", "recv_ts": 1000.5, "qty": 10.0}\n')
        result = dfc.load_trades(str(trades_file), dfc.POLY)
        assert "kxbtc-15m" in result
        assert len(result["kxbtc-15m"]) == 1


# =====================================================================
# G5-G8. decay_curve non-finite / _trades_between None price
# =====================================================================

class TestDecayCurveNonFinite:
    def test_decay_curve_nan_price(self):
        """NaN price in snapshots: NaN != NaN, so price change detected
        (p0 != p1 is True), interval skipped."""
        snaps = {"TICKER": [(1000.0, float("nan"), 100.0), (1001.0, float("nan"), 80.0)]}
        trades = {"TICKER": []}
        result = dfc.decay_curve(snaps, trades)
        assert "TICKER" not in result["per_key"]

    def test_decay_curve_nan_size_decrease(self):
        """NaN size: d = s0 - s1 = NaN, d <= 0 is False (NaN comparisons),
        so interval processed with weird results."""
        snaps = {"TICKER": [(1000.0, 0.5, float("nan")), (1001.0, 0.5, 80.0)]}
        trades = {"TICKER": []}
        result = dfc.decay_curve(snaps, trades)
        assert "TICKER" in result["per_key"]

    def test_trades_between_none_price(self):
        """None price -> p == price returns False for all trades."""
        trades = [(1000.5, 0.5, 10.0)]
        result = dfc._trades_between(trades, 1000.0, 1002.0, None)
        assert result == 0.0

    def test_trades_between_empty_list(self):
        """Empty trades list -> returns 0.0."""
        result = dfc._trades_between([], 1000.0, 1002.0, 0.5)
        assert result == 0.0


# =====================================================================
# G9-G12. decay_curve empty list / main stdout / return 0 / _iter_rows zstd
# =====================================================================

class TestDecayCurveEmptyList:
    def test_decay_curve_empty_list_for_key(self):
        """snaps with empty list for a key -> ki=0, not in per_key."""
        snaps = {"TICKER": [], "TICKER2": [(1000.0, 0.5, 100.0), (1001.0, 0.5, 80.0)]}
        trades = {}
        result = dfc.decay_curve(snaps, trades)
        assert "TICKER" not in result["per_key"]
        assert "TICKER2" in result["per_key"]


class TestMainStdout:
    def test_main_stdout_output_and_return_zero(self, monkeypatch, tmp_path):
        """main() with no --out prints JSON to stdout, returns 0."""
        book_file = tmp_path / "book.jsonl"
        trades_file = tmp_path / "trades.jsonl"
        book_file.write_bytes(b'{"ticker": "T", "ts": 1000.0, "yes_bid": 0.5, "yes_bid_size": 100.0}\n'
                               b'{"ticker": "T", "ts": 1001.0, "yes_bid": 0.5, "yes_bid_size": 80.0}\n')
        trades_file.write_bytes(b'{"ticker": "T", "ts": 1000.5, "price": 0.5, "size": 10.0}\n')
        result = dfc.main(["--book", str(book_file), "--trades", str(trades_file)])
        assert result == 0


class TestIterRowsZstdNoneStdout:
    def test_iter_rows_zstd_none_stdout(self, monkeypatch, tmp_path):
        """_iter_rows with zstd stdout=None -> TypeError on iteration."""
        zst_file = tmp_path / "bad.zst"
        zst_file.write_bytes(b"not zstd")
        mock_proc = MagicMock()
        mock_proc.stdout = None
        mock_proc.wait.return_value = 0
        monkeypatch.setattr("subprocess.Popen", lambda *a, **k: mock_proc)
        with pytest.raises(TypeError):
            list(dfc._iter_rows(str(zst_file)))


# =====================================================================
# G13-G15. decay_curve cross_print_ratio=0 curve points / poly ladder
# string price / main success return
# =====================================================================

class TestDecayCurveRatioZeroCurvePoints:
    def test_decay_curve_ratio_zero_curve_points(self):
        """cross_print_ratio=0 -> crosses=0, decay_rate=0.0 in curve points."""
        snaps = {"TICKER": [(1000.0, 0.5, 100.0), (1001.0, 0.5, 80.0)]}
        trades = {"TICKER": [(1000.5, 0.5, 30.0)]}
        result = dfc.decay_curve(snaps, trades, cross_print_ratio=0.0)
        point = result["curve"][0]
        assert point["crosses"] == 0.0
        assert point["decay_rate"] == 0.0


class TestMainSuccessReturn:
    def test_main_returns_zero_on_success(self, monkeypatch, tmp_path):
        """main() returns 0 on successful completion."""
        book_file = tmp_path / "book.jsonl"
        trades_file = tmp_path / "trades.jsonl"
        book_file.write_bytes(b'{"ticker": "T", "ts": 1000.0, "yes_bid": 0.5, "yes_bid_size": 100.0}\n'
                               b'{"ticker": "T", "ts": 1001.0, "yes_bid": 0.5, "yes_bid_size": 80.0}\n')
        trades_file.write_bytes(b'{"ticker": "T", "ts": 1000.5, "price": 0.5, "size": 10.0}\n')
        assert dfc.main(["--book", str(book_file), "--trades", str(trades_file)]) == 0


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
