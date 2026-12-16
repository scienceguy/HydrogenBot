"""Shared pytest fixtures.

B16: trader.state is created lazily by get_state() instead of at import time,
so this autouse fixture creates the singleton before each test. That keeps
monkeypatch.setattr(trader.state, ...) and wholesale
monkeypatch.setattr(trader, "state", ...) working as before.
"""
import os
import sys
import tracemalloc

import pytest

# Repository root, for constructing absolute paths to local_data etc.
REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

# Enable tracemalloc so pytest captures the allocation traceback for
# PytestUnhandledThreadExceptionWarning (asyncio loop-cleanup warnings).
tracemalloc.start(10)

sys.argv = ["trader.py"]

import trader


@pytest.fixture(autouse=True)
def _trader_state_singleton():
    """Create the bot state singleton before every test."""
    trader.get_state()
    yield


@pytest.fixture(autouse=True)
def _empty_ws_price_cache():
    """Start every test with no live WS tick (Beta audit item 3, 2026-12-05).

    The entry path reads binance_feed's venue-keyed WS cache for the anti-spoof
    divergence guard, so a tick left behind by an earlier test would be a fresh
    price the guard can measure. Clearing it makes each test's feeds explicit:
    a test that wants the guard to pass seeds both venues itself.
    """
    import binance_feed
    binance_feed._ws_prices.clear()
    yield


@pytest.fixture(autouse=True)
def _empty_poly_book_ttl_caches():
    """Start every test with an empty per-slug book TTL cache (S-21, 2026-12-06).

    MEASURED, and it is the sixth order-dependence defect of its class - caused by
    MY OWN change, which is worth saying plainly. S-21 routed _depth_at_price's
    REST fallback through a module-global _book_ttl_cache so the bracket path
    stops re-fetching what the ladder fetched. That cache is module-global state,
    exactly like binance_feed's above, and the tests predate it: a test that leaks
    a cached book for a slug then makes the next test's patched (and raising)
    get_market_book unreachable - which is exactly how
    test_missing_book_fails_closed failed IN-FILE while passing alone
    (`_market_book` returned the leaked book, so no exception was raised and the
    depth was non-zero instead of 0.0). CLEARING both TTL caches per test restores
    every patch-the-client test to the isolation it was written for, which is the
    same remedy Beta applied to the WS price cache above and the same one Lane K
    applied to `_discovery_lists_cache`.
    """
    import poly_us_trader
    poly_us_trader._book_ttl_cache.clear()
    poly_us_trader._bbo_ttl_cache.clear()
    yield
    poly_us_trader._book_ttl_cache.clear()
    poly_us_trader._bbo_ttl_cache.clear()


@pytest.fixture(autouse=True)
def _reset_shared_db_risk_state():
    """Reset risk state in shared DB after each test (session-scoped shared DB leak fix).

    RENAMED 2026-12-16 (gate-zero): this fixture used to be called
    ``_isolate_config`` - the same name as the autouse ``_isolate_config`` in the
    repository-root conftest.py (config/paper_mode/local_db snapshot-restore,
    ``trader.state = None``, cache clears). A fixture name defined in a conftest
    closer to the test shadows the outer one, so the root restore never ran: the
    suite leaked config overrides, a raw ``trader.state`` (no ``settled_since``)
    and read-cache values between files, and 16 tests/test_trader.py tests failed
    only in the full gate (cash/positions left as MagicMock on a reused state ->
    trader.py:2983, risk.py:143, trader.py:1170 TypeErrors). The unique name lets
    both autouse fixtures run.
    """
    yield
    # -- Reset risk state in shared DB (session-scoped shared DB leak fix) --
    try:
        db_path = os.environ.get("SUPERBOT_LOCAL_DB_DIR", "local_data")
        db_full = os.path.join(REPO, db_path, "superbot_local_dry.db") if not os.path.isabs(
            db_path
        ) else db_path
        if not os.path.isabs(db_full):
            db_full = os.path.join(REPO, "local_data", "superbot_local_dry.db")
        if os.path.exists(db_full):
            import sqlite3

            conn = sqlite3.connect(db_full)
            cursor = conn.cursor()
            for key in (
                "risk_state",
                "risk_consecutive_losses",
                "risk_halted",
                "risk_halt_reason",
                "risk_cooldown_started_at",
                "risk_halted_at",
            ):
                cursor.execute(
                    f"UPDATE bot_state SET value_json = '{{}}' WHERE key = ?", (key,)
                )
            conn.commit()
            conn.close()
    except Exception:
        pass
