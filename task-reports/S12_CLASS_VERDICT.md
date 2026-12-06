# S-12 verdict: which class dominates, and what the split proves

Signal: task-reports/NEXT_SIGNALS.md S-12 (filed 2026-12-06, round 45).
Tool: tools/s12_rejection_funnel.py. Named check:
tests/test_s12_feasibility_classes_not_summed.py.
Date of measurement: 2026-12-06 (clock: the unit journal's own line timestamps).

## The tape and the filter (every number below carries both)

Tape: the poly-us dry unit's own journal, read READ ONLY via journalctl
(`journalctl -u hydrogenbot-poly-us-dry.service --no-pager`), 168,755 lines,
first line 2026-12-04 12:20:05, last line 2026-12-06 11:44:26.
Filter: every line matched by one of the tool's CLASS_PATTERNS; the httpx
`.../bbo` poll line for the SAME slug within PAIR_WINDOW_MS=2000 supplies the
read_* sub-class. No imputation: a row with no readable poll inside the window
is counted as no_recent_read, never guessed.
Nothing under /tmp/opencode/collected was read, written, moved or deleted.

## The funnel (the whole window)

class=book_unreadable_maker n=27741 band=significant
class=no_executable_depth n=2013 band=significant
class=edge_check_at_fill_price n=1840 band=significant

rows_in_cycles=550 admitted_brackets=32113 orders_recorded=0
rows_rejected_in_total=31594

class=book_unreadable_maker sub=read_200 n=27133 band=significant
class=book_unreadable_maker sub=read_429 n=517 band=significant
class=book_unreadable_maker sub=no_recent_read n=91 band=significant
class=no_executable_depth sub=read_200 n=2013 band=significant
class=edge_check_at_fill_price sub=read_200 n=1840 band=significant

A shorter window, the last 60 minutes of the same unit
(`--since '-60 min'`), is reported separately because two of its buckets fall
under the guard and must not be read as findings:

class=book_unreadable_maker n=797 band=significant
class=no_executable_depth n=16 band=too_few_rows
class=edge_check_at_fill_price n=23 band=too_few_rows

rows_in_cycles=104 admitted_brackets=841 orders_recorded=0

## VERDICT: the unreadable-book class dominates, and inside it the dominant
## cause is a VENUE condition, not a capture defect

1. By volume the unreadable-book class dominates: 27,741 rows against 2,013 for
   no-executable-depth, 13.8x, and 87.8% of all 31,594 rejections in the window
   (27741/31594). Both are above the n>=30 guard, so both are findings.

2. The decisive measurement is the sub-class, and it does NOT support the
   capture-defect reading. Of the 27,741 unreadable-book rows, 27,133 (97.8%)
   are preceded within 2s (median gap 4ms, p90 139ms over the full window) by
   an HTTP 200 GET of `/v1/markets/<same-slug>/bbo`. The read SUCCEEDED. Only
   517 (1.9%) follow a refused read (429 - our own polling budget against the
   venue, a transport defect) and 91 (0.3%) have no readable poll in window.

3. So the dominant class is a venue condition: the book is captured and still
   yields no maker price. Reading poly_us_trader.price_for_maker_entry, None is
   returned for a readable book only when `bid >= ask` (crossed book) or when
   `bid + 1 tick > ask - 1 tick` (the spread is narrower than two ticks, so a
   post-only order has nowhere to rest). That is a strategy/pricing condition
   to fix, not a recorder fix.

4. Consequently S-12 acceptance (d)'s branch is NOT taken: the recorder's
   coverage claim is not the next measurement. The next measurement is the one
   the blackforge answer describes - a row-level bitmask that splits the 27,133
   readable-book rows into crossed, sub-two-tick spread, and 200-with-no-levels.
   That split is still unavailable in this tape: the journal records the reason
   string and the HTTP status, never the bbo body, so the three venue
   sub-causes remain merged and are reported as one read_200 bucket here.

## What this does NOT claim

- The MEASURED input's "118,808 book_unreadable over 3,126 cycles" is not
  reproducible on this tape: journald now holds only 550 cycles for this unit
  (2 days), the earlier window having been rotated. The class ratio here
  (27,741 unreadable vs 2,013 no-depth) is a subset of that measurement, not a
  restatement of it.
- A read_200 pairing proves the HTTP read succeeded. It does not prove what the
  response body contained; see item 4.
- orders_recorded=0 is the absence of an order log line in this unit's journal.
  It is not proof that no order was ever attempted.
- Every number above is a dry-run/paper path observation. No live order, size
  change or risk-cap relaxation is implied or performed.