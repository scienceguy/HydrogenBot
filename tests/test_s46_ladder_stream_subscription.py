"""
Tests for S-46: the trader's S-7 market-data stream must track the ladder the
same cycle evaluates.

Lane BD's D1: the poly trader's stream was started and CONNECTED but tracked
ZERO slugs (0.1 msg/s, "Found 0 ... brackets (0 unheld)"), so _bbo_for_slug's
REST fallback priced the whole ladder. The root cause at HEAD was subtler than
an empty list: the tracked set was built from `m.get("end_date")`, a key the
merged /v1/markets rows do not carry (they carry `endDate`), so the
"soonest-expiry" sort was a stable no-op and the 200-symbol cap took the
ladder in scan-insertion order - the yearly pricerange rows the ladder never
prices - while the polled 15m/1h updown slugs all fell to REST. The set was
also 8x the S-48 firm-wide ingress budget (~24 symbols at ~4 msg/s).

These tests pin the shape: non-empty, own slugs first, then the ladder's
soonest-closing rows, inside POLY_STREAM_SYMBOL_BUDGET, with the deferred rows
named (they keep their REST fallback - never unpriced). Fakes only: no venue
traffic, no real WebSocket.
"""

import poly_us_trader as T


class _FakeStream:
    """Records track_batch calls; the shape under test is the argument."""

    def __init__(self):
        self.batches = []

    def has_credentials(self):
        return True

    def track_batch(self, slugs, private=False):
        self.batches.append(list(slugs))
        return len(slugs)


def _row(slug, end_iso):
    # Real payload shape: `endDate` (camelCase); there is NO `end_date` key.
    return {"slug": slug, "endDate": end_iso}


# Scan-insertion order is NOT expiry order: the four yearly pricerange rows
# lead the scan (exactly what the merged /v1/markets list returns first) and
# close last. The 26 short-window rows close soonest - they are the rows the
# ladder actually prices and polls.
_LADDER = (
    [_row("cpc-btc-pricerange-yr-12-31-2026-above-150k", "2026-12-31T23:00:00Z"),
     _row("cpc-btc-pricerange-yr-12-31-2026-147500", "2026-12-31T23:00:00Z"),
     _row("cpc-btc-pricerange-yr-12-31-2026-142500", "2026-12-31T23:00:00Z"),
     _row("cpc-btc-pricerange-yr-12-31-2026-137500", "2026-12-31T23:00:00Z")]
    + [_row("cpc-btc-updown-15m-2026-12-07-%02d%02dz" % (18 + i // 4, (i * 15) % 60),
            "2026-12-07T%02d:%02d:00Z" % (18 + i // 4, (i * 15) % 60))
       for i in range(26)]
)


def test_subscription_tracks_the_ladder_not_an_empty_set():
    """The tracked set is NEVER empty while the ladder has rows (S-46)."""
    stream = _FakeStream()
    funnel = {}
    T._apply_ladder_stream_subscription(stream, _LADDER, [], funnel)

    assert stream.batches, "track_batch was never called: the stream is wired but inert"
    tracked = stream.batches[0]
    assert tracked, "tracked set is empty - the S-46 defect must not return silently"
    assert funnel["stream_tracked_total"] == len(tracked)
    assert set(tracked) <= {m["slug"] for m in _LADDER}


def test_tracked_order_is_soonest_closing_first():
    """The year-dated pricerange rows must not lead the tracked set.

    At HEAD every row's sort key was inf (`end_date` is absent), the sort was
    a stable no-op, and the cap took scan-insertion order: the yearly
    pricerange slugs the ladder never prices, while the polled 15m updown
    slugs fell to REST. market_end_dt reads the real key.
    """
    stream = _FakeStream()
    T._apply_ladder_stream_subscription(stream, _LADDER, [], {})

    tracked = stream.batches[0]
    assert tracked[0].startswith("cpc-btc-updown-15m-"), (
        "tracked set leads with a row the ladder never prices: %r" % tracked[:3])
    assert not any("pricerange" in s for s in tracked), (
        "a yearly pricerange row is inside the symbol budget while the "
        "soonest-closing ladder rows are not: %r" % [s for s in tracked
                                                     if "pricerange" in s])


def test_tracked_set_fits_the_s48_symbol_budget():
    """S-48: the tracked set fits the ~24-symbol firm-wide ingress budget."""
    budget = T.POLY_STREAM_SYMBOL_BUDGET
    assert 0 < budget <= 24, "the trader's symbol budget must fit the S-48 budget"
    stream = _FakeStream()
    funnel = {}
    T._apply_ladder_stream_subscription(stream, _LADDER, [], funnel)

    tracked = stream.batches[0]
    assert len(tracked) == budget < len(_LADDER)
    assert funnel["stream_symbol_budget"] == budget
    # The deferred rows are NAMED, not dropped: they keep their REST fallback.
    assert funnel["stream_ladder_deferred_rest"] == len(_LADDER) - budget


def test_own_slugs_track_inside_the_budget_and_first():
    """Own positions/resting slugs take budget priority and are never dropped."""
    own = ["cpc-btc-updown-15m-2026-12-07-1845z"]
    stream = _FakeStream()
    T._apply_ladder_stream_subscription(stream, _LADDER, own, {})

    tracked = stream.batches[0]
    assert tracked[0] == own[0]
    # own slugs count against the budget; a ladder row the trader already holds
    # is not spent twice.
    assert len(tracked) <= T.POLY_STREAM_SYMBOL_BUDGET
    assert len(tracked) >= T.POLY_STREAM_SYMBOL_BUDGET - len(own)
    assert len(set(tracked)) == len(tracked), "no duplicate slugs in one subscription"


def test_empty_ladder_and_no_own_slugs_is_named_not_silent():
    """With nothing to track, the funnel SAYS so (0) and no call is made.

    The stream therefore cannot look subscribed while serving nothing, which
    is exactly how S-46 hid for two months.
    """
    stream = _FakeStream()
    funnel = {}
    T._apply_ladder_stream_subscription(stream, [], [], funnel)

    assert stream.batches == []
    assert funnel["stream_tracked_total"] == 0
    assert funnel["stream_tracked_new"] == 0


def test_unmodelled_rows_are_kept_and_tracked():
    """A row with no parseable end time still tracks (never un-priced)."""
    stream = _FakeStream()
    rows = list(_LADDER) + [{"slug": "cpc-btc-updown-15m-2026-12-07-1900z"}]
    T._apply_ladder_stream_subscription(stream, rows, [], {})

    tracked = stream.batches[0]
    assert "cpc-btc-updown-15m-2026-12-07-1900z" in tracked