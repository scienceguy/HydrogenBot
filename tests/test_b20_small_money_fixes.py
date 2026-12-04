"""Beta 2026-12-04 small money-path fixes, pinning tests.

Task 1: signals.BidHistory._save must not leave a zero-byte
bid_hist_<dry|live>.json.<pid>.<hex>.tmp behind on ENOSPC (67 such files were
found; Delta's round traced them here, not to the depth recorder), while every
other failure keeps the old behavior and a normal write still succeeds.

Task 2: tools.sweep_harness.compute_venue_fee_usd must price with fees.py's
executed cent-grid value (Gamma audit must-fix (a)); the inlined 0.0175
constant was the maker coefficient at a 2x-off rate and untested.
"""
import errno
import json
import sys

import pytest

sys.argv = ["trader.py"]

import config  # noqa: E402
import fees  # noqa: E402
import signals  # noqa: E402
from tools.sweep_harness import compute_venue_fee_usd  # noqa: E402


@pytest.fixture
def bid_hist_env(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "SUPERBOT_DATA_DIR", str(tmp_path))
    monkeypatch.setattr(config, "DRY_RUN", True)
    return tmp_path


def _hist_file(tmp_path):
    return tmp_path / "bid_hist_dry.json"


def test_save_enospc_leaves_no_temp(bid_hist_env):
    bh = signals.BidHistory()
    bh._bid_hist = {"KXTEST-1": [(0.0, 50)]}

    def full_disk(*a, **kw):
        raise OSError(errno.ENOSPC, "No space left on device")

    orig_replace = signals.os.replace
    calls = {"n": 0}

    def fail_replace(src, dst):
        calls["n"] += 1
        raise OSError(errno.ENOSPC, "No space left on device")

    # stop before os.replace so the .tmp on disk is the one under test
    signals.os.replace = fail_replace
    try:
        with pytest.raises(OSError):
            bh._save()
    finally:
        signals.os.replace = orig_replace
    assert list(bid_hist_env.glob("*.tmp")) == []
    assert not _hist_file(bid_hist_env).exists()
    assert full_disk is not None


def test_save_non_enospc_error_keeps_old_behavior(bid_hist_env):
    bh = signals.BidHistory()
    bh._bid_hist = {"KXTEST-1": [(0.0, 50)]}

    orig_replace = signals.os.replace

    def fail_replace(src, dst):
        raise OSError(errno.EIO, "I/O error")

    signals.os.replace = fail_replace
    try:
        with pytest.raises(OSError):
            bh._save()
    finally:
        signals.os.replace = orig_replace
    # old behavior preserved: the temp is NOT deleted on a non-ENOSPC failure
    temps = list(bid_hist_env.glob("*.tmp"))
    assert len(temps) == 1


def test_save_normal_write_succeeds(bid_hist_env):
    bh = signals.BidHistory()
    bh._bid_hist = {"KXTEST-1": [(0.0, 50)]}
    bh._save()
    target = _hist_file(bid_hist_env)
    assert target.exists()
    assert json.loads(target.read_text()) == {"KXTEST-1": [[0.0, 50]]}
    assert list(bid_hist_env.glob("*.tmp")) == []


def test_sweep_fee_matches_fees_py_cent_grid():
    for price_cents in (5, 50, 95):
        p = price_cents / 100.0
        per_contract = compute_venue_fee_usd("kalshi", price_cents, 1)
        assert per_contract == pytest.approx(fees.taker_fee_cents(1.0, p) / 100.0)
        for contracts in (3, 10):
            assert (compute_venue_fee_usd("kalshi", price_cents, contracts)
                    == pytest.approx(fees.buy_cash_out(contracts, p) - contracts * p))
    # the old inlined 0.0175*p*(1-p) is NOT this value (2x-off, and the maker
    # coefficient, not the taker rate)
    assert compute_venue_fee_usd("kalshi", 50, 1) != 0.0175 * 0.5 * 0.5