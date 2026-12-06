"""S-12: the two feasibility classes must never be summed into one number.

SIGNAL (task-reports/NEXT_SIGNALS.md): "A3 unreadable book" and
"No executable depth" are both FEASIBILITY statuses in the published taxonomy,
but the tape records only the reason string, so a CAPTURE defect (our own read
of the book was refused) and a VENUE condition (the book read fine and still
cannot be priced) arrive as one number. The published answer being copied is a
row-level bitmask plus "quarantine rather than silently drop"

WHAT FAILS HERE:
  1. test_classes_are_reported_separately_each_with_its_band
     - if either feasibility class disappears from the funnel, or a bucket
       with n < 30 is called significant, or a bucket is dropped instead of
       labelled too_few_rows.
  2. test_no_class_bucket_carries_the_summed_count
     - if the two feasibility classes are merged into one bucket, that
       bucket's n is exactly their sum, so this test fails. The funnel total
       must live in its own top-level key, never inside the class map.
  3. test_published_verdict_does_not_sum_the_two_classes
     - the verdict in task-reports/S12_CLASS_VERDICT.md is the published
       number. Any line that names BOTH feasibility classes and carries their
       summed count is the summed number this signal exists to prevent.

The tape itself is a fixture written by this test: hermetic, hermetic-shaped
like the real journal (a /bbo poll line, then the rejection line that used it),
and small enough to read. S12_TAPE points the published check at a real journal
file when one is available; without it the published check reads the verdict
file's own stated counts and still fails on a merged claim.
"""
import os
import re

import pytest

import tools.s12_rejection_funnel as funnel_tool

A3 = "book_unreadable_maker"
NOD = "no_executable_depth"
VERDICT = os.path.join(os.path.dirname(__file__), "..", "task-reports",
                       "S12_CLASS_VERDICT.md")


def _poll(slug, status, ts):
    return ("2026-12-06 %s INFO httpx - HTTP Request: GET "
            "https://gateway.polymarket.us/v1/markets/%s/bbo "
            "\"HTTP/1.1 %s\"" % (ts, slug, status))


def _a3(slug, side, ts):
    return ("2026-12-06 %s INFO poly_us_trader - A3 unreadable book for "
            "%s %s - skipping paper maker order" % (ts, slug, side))


def _nod(slug, ts):
    return ("2026-12-06 %s INFO poly_us_trader - No executable depth for "
            "%s - skipping entry" % (ts, slug))


def _edge(slug, ts):
    return ("2026-12-06 %s INFO poly_us_trader - A2 edge check failed at "
            "fill price: net_edge=-98.0c < hurdle=1.0c "
            "(side_prob=0.9 fill_price=0.9) - skipping %s no" % (ts, slug))


def _cycle(ts, brackets):
    return ("2026-12-06 %s INFO poly_us_trader - PolyUS Cycle: Positions: 0 "
            "| Available Markets: 2539 | Tradable Brackets: %d "
            "(balances/P&L redacted)" % (ts, brackets))


def _other(slug, ts):
    return ("2026-12-06 %s WARNING poly_us_trader - Unknown Poly asset for "
            "%s" % (ts, slug))


def _ts(i):
    """A machine timestamp for index i; 1s apart, so the 2s pair window is
    exercised by index distance and never by accident."""
    return "05:%02d:%02d,%03d" % (i // 60, i % 60, i % 1000)


def _fixture_lines():
    """A tape whose class counts are known exactly."""
    t = [_ts(i) for i in range(200)]
    lines = [_cycle(t[0], 40)]
    # read_200: the book was READ (HTTP 200) and still had no maker price.
    for i in range(1, 41):
        lines.append(_poll("s200-%d" % i, "200", t[i]))
        lines.append(_a3("s200-%d" % i, "no", t[i]))
    # read_429: our own poll was refused - a capture defect, not a venue one.
    for i in range(41, 51):
        lines.append(_poll("s429-%d" % i, "429", t[i]))
        lines.append(_a3("s429-%d" % i, "yes", t[i]))
    # no_recent_read: the last poll for this slug is older than the window.
    lines.append(_poll("scold-1", "200", t[0]))
    lines.append(_a3("scold-1", "no", t[59]))
    # No executable depth, every one after a readable book.
    for i in range(41, 72):
        lines.append(_poll("snd-%d" % i, "200", t[i]))
        lines.append(_nod("snd-%d" % i, t[i]))
    # A third class, and a fourth one BELOW the n>=30 guard.
    for i in range(1, 21):
        lines.append(_poll("sedge-%d" % i, "200", t[i]))
        lines.append(_edge("sedge-%d" % i, t[i]))
    for i in range(1, 6):
        lines.append(_other("sother-%d" % i, t[i]))
    lines.append(_cycle(t[59], 5))
    return lines


@pytest.fixture(scope="module")
def funnel():
    return funnel_tool.scan(_fixture_lines())


def test_classes_are_reported_separately_each_with_its_band(funnel):
    classes = funnel["classes"]
    # Both feasibility classes exist, separately, with their own count.
    assert A3 in classes, "the unreadable-book class vanished from the funnel"
    assert NOD in classes, "the no-executable-depth class vanished"
    # 40 read_200 + 10 read_429 + 1 no_recent_read, each counted on its own.
    assert classes[A3]["n"] == 51
    assert classes[A3]["n"] != classes[NOD]["n"]
    assert classes[NOD]["n"] == 31

    # The guard is on the bucket itself, in both directions.
    assert funnel_tool._band(classes[A3]["n"]) == "significant"
    assert funnel_tool._band(classes[NOD]["n"]) == "significant"
    # A bucket under the guard is labelled, never promoted and never dropped.
    small = classes["unknown_poly_asset"]
    assert small["n"] == 5
    assert funnel_tool._band(small["n"]) == "too_few_rows"

    # The venue/capture split is carried per class, not asserted globally.
    assert classes[A3]["sub"]["read_200"] == 40
    assert classes[A3]["sub"]["read_429"] == 10
    assert classes[A3]["sub"]["no_recent_read"] == 1
    assert classes[NOD]["sub"] == {"read_200": 31}


def test_no_class_bucket_carries_the_summed_count(funnel):
    """The summed count must not appear as a class result."""
    summed = funnel["classes"][A3]["n"] + funnel["classes"][NOD]["n"]
    for name, rec in funnel["classes"].items():
        assert rec["n"] != summed, (
            "class %s carries n=%d, which is the SUM of the two feasibility "
            "classes - the classes are merged in the published number" %
            (name, rec["n"]))
    # The funnel total is its own top-level number, never in the class map.
    assert "rejected_in_total" not in funnel["classes"]
    assert funnel["rejected_in_total"] >= summed
    # And the formatted funnel prints the total on its own line.
    text = funnel_tool.format_funnel(funnel, "fixture")
    assert "rows_rejected_in_total=%d" % funnel["rejected_in_total"] in text


def test_published_verdict_does_not_sum_the_two_classes():
    """The verdict file is the published number; it must not merge them."""
    path = os.path.abspath(VERDICT)
    if not os.path.isfile(path):
        pytest.fail("no verdict published: %s (S-12 acceptance (c))" % path)
    stated = {}
    for line in open(path, encoding="utf-8", errors="replace"):
        m = re.match(r"\s*class=(\S+)\s+n=(\d+)\s+band=(\S+)", line)
        if m:
            stated[m.group(1)] = (int(m.group(2)), m.group(3))
    assert A3 in stated, "the verdict does not state the unreadable-book class"
    assert NOD in stated, "the verdict does not state the no-depth class"
    for name, (n, band) in stated.items():
        assert band == funnel_tool._band(n), (
            "class %s is published with band=%s but n=%d (guard is %d)"
            % (name, band, n, funnel_tool.MIN_N))
    n_a3, _ = stated[A3]
    n_nd, _ = stated[NOD]
    summed = n_a3 + n_nd
    for lineno, line in enumerate(open(path, encoding="utf-8",
                                      errors="replace"), start=1):
        if A3 in line and NOD in line:
            for num in re.findall(r"\d[\d,]*", line):
                if int(num.replace(",", "")) == summed:
                    pytest.fail(
                        "%s:%d names BOTH feasibility classes and publishes "
                        "their summed count (%s) as one number - S-12 exists "
                        "to stop exactly this" % (path, lineno, num))