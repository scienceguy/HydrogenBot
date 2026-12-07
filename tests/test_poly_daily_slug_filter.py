"""Lane AC's condition C1: pin the daily-crypto slug exclusion against real slug grammar.

The measurement behind this test (S-32, Lane AA + Lane AC's independent review): the
daily "above"/"below" crypto slugs were 87.4% of the poly unit's bbo attempts
(1,035 of 1,184 over a 40m01s live window; the reviewer's own 68-minute window gave
1,866 of 2,071 = 90.1%) and 51.6% of all venue GETs, while producing zero usable books
(208 "A3 unreadable book" lines in AA's window) and zero candidates. The exclusion must
drop exactly that class and nothing else - in particular it must NOT touch the 15-minute
and hourly updown markets the strategy actually trades.

The predicate lives in poly_us_trader._daily_crypto_slug_excluded so it can be tested
directly instead of through a full trader instance.
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import poly_us_trader  # noqa: E402


# Real shapes from the live unit's journal and the measured tape (S-32 evidence).
DROP = [
    "cpc-btc-above-day-2026-12-07-43500",
    "cpc-btc-above-day-2026-12-07-42750",
    "cpc-btc-above-day-2026-12-07-43750",
    "cpc-eth-above-day-2026-12-06-3000",
    "cpc-sol-below-day-2026-12-06-90",
    "cpc-btc-below-day-2026-11-28-100000",
]

KEEP = [
    "cpc-btc-updown-15m-2026-12-07-0430",
    "cpc-eth-updown-15m-2026-12-07-0445",
    "cpc-btc-updown-1h-2026-12-07-05",
    "cpc-sol-updown-1h-2026-12-07-06",
    "cpc-btc-range-day-2026-12-07-44000-46000",
    "cpc-nfl-sbw-2026-02-08-kc",
]


def test_daily_crypto_above_below_slugs_are_excluded():
    for slug in DROP:
        assert poly_us_trader._daily_crypto_slug_excluded(slug) is True, slug


def test_every_other_class_is_kept():
    """The 15m and hourly updown markets the strategy trades must never match."""
    for slug in KEEP:
        assert poly_us_trader._daily_crypto_slug_excluded(slug) is False, slug


def test_the_exclusion_is_narrow_not_a_substring_accident():
    """A slug that merely CONTAINS "day" or "above" must survive, and an empty or
    malformed slug must not raise."""
    assert poly_us_trader._daily_crypto_slug_excluded("cpc-btc-above-daytime-x") is False
    assert poly_us_trader._daily_crypto_slug_excluded("cpc-btc-updown-day-x") is False
    assert poly_us_trader._daily_crypto_slug_excluded("") is False
    assert poly_us_trader._daily_crypto_slug_excluded(None) is False