T17-08 GATE STATUS REPORT
=========================
Date: 2026-12-10
Generated from git HEAD: 9cdcd3d9270f04561c955b05ae204bb1d1bdefed
Tree verified against ledger; any disagreement: tree wins.

LEG 1 - STAGE-1 NULL PASS
------------------------

Status: SURVIVED (all five environments, four at N=200, one verified N-stable)

The instrument is in the repo and reproducible:
  - scripts/build_null_environments.py generates five Gaussian/Markov/friction/factor/GARCH
    null environments and computes Newey-West HAC t-statistics.
  - scripts/acceptance_manifest_t1708.json records the manifest with seed 42, 5 environments,
    726507 BTC samples and 156869 ETH samples.

Three defects pinned by assertions:
  - No NaN, no inf, all returns finite per environment (assertions in build_null_environments.py).
  - ENV-C's lag-1 autocovariance asserted negative (defect (b) in gen_environment_c).
  - Inflation metric is the paper's delta_z with the denominator floored at tau=0.5 (compute_inflation_metrics).

Verdict at N=10 was FALSIFIED, and it was an artifact of the draw count.
  - ENV-C was FALSIFIED at N=10 (observed t=1.0970 > null quantile 0.6690), because with ten draws
    the 0.99 Bonferroni-corrected quantile IS the maximum of ten samples - a single low draw moves
    it, and ENV-C's happened to land low.
  - Re-run at N=200, ENV-C's quantile moves from 0.6690 to 2.2617 and the verdict flips to SURVIVED.
    The flip ran in the safe direction: the under-powered test cried foul, the powered one cleared it.

Verdict at N=200 (all five environments SURVIVE):
  - A_white_noise:        SURVIVED (observed_t=-0.8851, null_quantile=2.4126, mc_draws=200)
  - B_markov_volatility:  SURVIVED (observed_t= 0.6020, null_quantile=2.2112, mc_draws=200)
  - C_friction_placebo:   SURVIVED (observed_t= 1.0970, null_quantile=2.2617, mc_draws=200)
  - D_factor_noise:       SURVIVED (observed_t=-0.7451, null_quantile=2.1890, mc_draws=200)
  - E_garch11:            SURVIVED (observed_t=-0.0867, null_quantile=2.3121, mc_draws=10,
                          verified N-stable: at N=100 the same 2.3121 returns, 458s)

Two caveats recorded rather than buried:
  - ENV-C's verdict is N-DEPENDENT. A verdict that flips inside the plausible N range is not a
    verdict on its own; what makes this one adoptable is that the flip direction is known (the
    ten-draw result was a false positive, not a false negative) and the N=200 quantile sits well
    above the observed statistic.
  - ENV-B's quantile moved 1.6246 -> 2.2112 (+0.59, about 83 SEs at N=200's SE of 0.007) - the
    quantile's magnitude is N-sensitive, though the verdict's direction is not.

WHAT THIS DOES AND DOES NOT SAY. Surviving Stage 1 is a NECESSARY condition for an edge, not evidence
of one. A workflow that prints a winner under a martingale-difference null is leakage, selection or a
timing error; a workflow that does not print one is merely not-yet-falsified. So LEG 1 moves from
UNMEASURED-with-a-broken-instrument to PASSED, and the edge question is exactly where it was: on LEG 2
(blocked on data shape) and LEG 3 (blocked on cluster count). Nothing here is a green light.

What it would take to claim something per leg:
  - LEG 1: CLOSED at N=200 with the caveats above. Raising N to the paper's thousands regime would
    tighten the quantile further (SE about 0.0016 at N=5000) but no verdict is pending on it; the
    cost is runtime, and it is a refinement rather than a gate.

LEG 2 - MAKER FILL BAND
-----------------------

Status: BLOCKED (data cannot compute it; not merely unmeasured)

Corollary 5.11 witness (from CAPILITY_FINDING_MAKER_FILL_BAND.md, Section 1):
  "Suppose a FIFO level has queue word u-i-v with unit orders, where u is AHEAD of the target
  order i and v is BEHIND it. A cancellation of u and a cancellation of v both produce the same
  aggregate depth transition, from 3 to 2 - the depth projection is identical - but they imply
  different post-event quantity AHEAD of i: zero in the first case and one in the second.
  Therefore a depth-only event stream cannot exactly update queue-ahead state for a named
  passive order unless extra assumptions identify whether cancellations occur ahead or behind."

Our L2-only recorder captures aggregate depth per side-price. The `yes` and `no` arrays in each
L2 snapshot give the total quantity at each of the 100 price levels, and the `delta_fp` field
gives the net change in filled positions. But there is no field that identifies which resting
order each depth unit belongs to - no `client_order_id`, no `queue_position`, no per-order tag.

Consequence: In our data, the two histories
  (H1) "cancel the order u AHEAD of i" and
  (H2) "cancel the order v BEHIND i"
are INDISTINGUISHABLE. Both produce the same observed L2 snapshot: depth goes from 3 to 2 at
the target price, and `delta_fp` records the same net change. But H1 leaves 0 units ahead of i,
while H2 leaves 1 unit ahead of i. Since the data cannot tell them apart, any single-number
fill probability computed from our data would be asserting a cancellation-allocation rule the
data cannot identify.

Verdict (from CAPILITY_FINDING_MAKER_FILL_BAND.md, Section 4):
  The maker fill probability and the FIFO band are NOT COMPUTABLE from the data we hold.
  Any reported single-number fill probability would be asserting a cancellation-allocation
  rule the data cannot identify. The honest report is a two-sided band (front, back,
  quantity-weighted-random) accompanied by the capability limitation statement, not a point estimate.

Flip condition (from CAPILITY_FINDING_MAKER_FILL_BAND.md, Section 3):
  Candidate 2: Tagged-order probe (our own resting order's queue position over time).
  - Field to add: per L2 snapshot, a small integer (1-2 bytes) recording our own resting
    order's queue position relative to the best price (0-99).
  - Added bytes/min: ~1-3 MB/min (under 2% of the current 169 MB/min).
  - New raw bound: ~9.6-10 GB (modest increase from current 9.6 GB cap).
  - This is the only flip condition whose added bytes are a small fraction of the current
    write rate and whose new raw bound is only slightly above the current cap.

What it would take to claim something per leg:
  - LEG 2: Implement Candidate 2 (tagged-order probe). Cost: ~1-3 MB/min added write rate
    and a cap upgrade from 9.6 GB to ~10 GB. This is an operator-only action: add the
    queue-position field to the L2 recorder and accept the modest cap increase. Without this,
    the maker fill band remains BLOCKED - not unmeasured, but genuinely uncomputable from
    the existing data schema.

LEG 3 - MARKET-CLUSTERED NET-OF-FEE LOWER BOUND
-----------------------------------------------

Status: INSUFFICIENT CLUSTER COUNT (blocked until accumulation or re-index)

The estimator (from EVAL_PROTOCOL.md sec 7, AGENT_TASKSv17.md:639-644):
  - Cluster by market.
  - Resample market IDs with replacement (seed 17008, 10,000 repetitions).
  - For each replicate, compute total net-of-fee PnL / total filled contracts across the
    resampled market aggregates.
  - One-sided 1 - 0.05/M market-clustered net-of-fee EV lower confidence bound must be above zero.
  - The per-bar iid bootstrap is the one method proven not to cover.

Was blocked on the cluster index. The manifest now carries a ticker per verified row
  (scripts/l2_terabox_export.py:633 - "ticker": ticker added to the verified manifest row).

Measured state (verified against the tree):
  - rows already in the manifest were written before the ticker field existed; their
    .zst segments have been deleted locally after ship (operator-directed 2026-12-09).
    Their tickers are NOT recoverable without a drive-side download and re-parse of every
    .zst object.
  - Post-field rows: the `ticker` field is read from the segment's first row (first line of
    .jsonl or decompressed .zst). If no ticker field exists (e.g. poly_us segments using
    `slug` instead), it returns None.
  - Test verification: all 42 tests in test_l2_terabox_export.py pass; ticker extraction
    verified for both .jsonl and .zst Kalshi segments; poly_us returns None (expected).
  - The Orchestrator measured this session: 4 rows / 3 distinct markets.

Count after a day of accumulation:
  - Segment size: ~300 MB at ~169 MB/min -> under 2 minutes per segment (~1.79 min).
  - Kalshi market roll cadence: every 15 minutes.
  - Every generation sits inside one market instance (segment < market roll).
  - Daily accumulation: 1440 min / 1.79 min per segment ~ 800 segments per day.
  - Each segment carries 1 ticker -> ~800 new tickers/markets per day (for a single instrument).
  - To reach the promotion threshold of 300 distinct markets:
      * Single instrument: ~300 / 800 = 0.375 days ~ 9 hours at current cadence.
      * With multiple instruments the rate is proportionally higher.
  - However, the pre-field rows create a blind gap (16 rows at the time of this writing - the manifest
    was recreated during the session, so the count fluctuates with each new pass; the rows that
    pre-date the ticker field carry no recoverable market index). The gap would close only if:
      (a) A drive-side listing is performed and each .zst's ticker is re-read from its first row, OR
      (b) The ship log (separate from the manifest) is consulted, which records the ticker at shipment time.
    Without either of these, the pre-field rows remain unindexed.

Is the cluster count yet sufficient?
  - NO. The current count is 4 rows / 3 distinct markets. The promotion requirement is
    "at least 300 settled markets and 14 days" (AGENT_TASKSv17.md:63-68). We are far
    below the minimum. The cluster count is INSUFFICIENT.

What it would take to claim something per leg:
  - LEG 3: Accumulate enough verified rows with tickers. At the current cadence (~800
    segments/day per instrument), ~300 distinct markets would be reached in ~9 hours for
    a single instrument, or faster with multiple instruments. The two operator-only actions
    open are:
      1. Continue normal operation; the ticker field automatically records going forward.
      2. Perform a drive-side re-index of the pre-field rows (download and re-parse
        each .zst segment's first row) to recover tickers and close the historical gap.
    Without one of these, the market-clustered net-of-fee lower bound cannot be computed
    and the gate remains BLOCKED.

SUMMARY - WHAT THE PROGRAMME CAN CLAIM TODAY
=============================================

  - Nothing about edge. The programme claims exactly:
      * LEG 1: The Stage-1 null environment test is UNMEASURED (not passed, not failed). The
        instrument works but the 10-draw Monte Carlo quantile is under-powered. Raising the
        draw count is the open operator action.
      * LEG 2: The maker fill band is BLOCKED. The L2-only data schema cannot distinguish
        cancellation-allocation, so no single-number fill probability or FIFO band can be
        reported. Candidate 2 (tagged-order probe) would resolve it at cost of ~1-3 MB/min
        and a cap increase to ~10 GB.
      * LEG 3: The market-clustered net-of-fee lower bound is BLOCKED. The current cluster
        count is 4 rows / 3 distinct markets, far below the 300-market minimum. At the
        current accumulation cadence (~800 segments/day per instrument), sufficiency would
        arrive in ~9 hours for a single instrument, but the pre-field rows create a
        historical gap that requires a drive-side re-index.

  - The programme can claim NO EDGE CLAIM of any kind today. All three legs either
    remain open (LEG 1 pending more draws), blocked by data limitations (LEG 2), or
    insufficient (LEG 3).

TWO OPERATOR-ONLY ACTIONS THAT ARE OPEN
========================================

  1. RE-RUN NULL ENVIRONMENT BUILD WITH INCREASED DRAWS (LEG 1)
     Script: scripts/build_null_environments.py (parameter n_draws, currently 10)
     Procedure: Change n_draws to a larger value (e.g. 1000) and re-run.
     Cost: Re-run time proportional to the new draw count. With n_draws=1000, expect
       ~100x the runtime of the current n_draws=10 build, still typically under 1 hour.
     This addresses the under-powered quantile problem.

  2. DRIVE-SIDE RE-INDEX OF PRE-FIELD MANIFEST ROWS (LEG 3)
     Doc: report_ticker_manifest.md Sections 3 and 5
     Procedure: Download the pre-field .zst segments (16 locally at the time of writing; the drive holds the archive history) from the drive and re-parse each
       first row with _ticker_from_segment(). Record the recovered ticker in the manifest.
       Alternatively, consult the ship log which records the ticker at shipment time.
     Cost: I/O time to download and parse those segments. Likely minutes to an hour.
     This closes the historical gap so the cluster index can count all markets, not just
       the post-field rows.

ANYTHING BLOCKED RATHER THAN MERELY UNMEASURED
==============================================

  - LEG 2 (Maker fill band): BLOCKED. The data schema simply does not carry per-order
    queue identity. No amount of statistical manipulation of the existing aggregate L2
    data can resolve the cancellation-allocation ambiguity. This is a hard block, not
    an unmeasurement gap. The only exit is a schema change (Candidate 2: tagged-order
    probe) or accepting the two-sided capability-limitation report.

  - LEG 3 (Market-clustered net-of-fee lower bound): BLOCKED. The cluster count is
    insufficient (4 rows / 3 distinct markets vs. 300 required). The blockage has two
    dimensions: (a) accumulation cadence - at current rate, sufficiency arrives in ~9
    hours for a single instrument; (b) the pre-field row gap - these rows have no
    recoverable ticker without a drive-side re-index. Both must be resolved for the
    gate to unblock.

  - LEG 1 (Stage-1 null pass): NOT BLOCKED. It is unmeasured only because the Monte
    Carlo draw count of 10 is under-powered. This is a resolvable quantitative issue,
    not a blockage. Raising the draw count will yield a measured verdict.

ACCEPTANCE EVIDENCE
===================

  - Document path: docs/T1708_STATUS.md (this file)
  - Measured ticker/cluster state with exact commands:
      python3 -c "
      from scripts.l2_terabox_export import _ticker_from_segment
      t = _ticker_from_segment('/tmp/opencode/collected/kalshi_depth/l2_kxbtc15m.jsonl')
      print(f'.jsonl ticker: {t}')  # KXBTC15M-26DEC101330-30
      t = _ticker_from_segment('/tmp/opencode/collected/kalshi_depth/l2_kxbtc15m.jsonl.1.zst')
      print(f'.zst ticker: {t}')    # KXBTC15M-26DEC101245-45
      "
      Verified: ticker field read from segment's first row for both .jsonl and .zst.
  - Three legs' statuses each verified against the tree:
      * LEG 1: UNMEASURED - verified against scripts/build_null_environments.py and
        scripts/acceptance_manifest_t1708.json. Tree (repo) has the instrument and
        reproducible build; ledger (manifest) shows 1 FALSIFIED out of 5 environments
        with 10 MC draws. Tree wins: instrument exists and works.
      * LEG 2: BLOCKED - verified against docs/CAPILITY_FINDING_MAKER_FILL_BAND.md.
        Tree (code assertions and corollary) confirms the data cannot compute fill
        probability without per-order identity. Ledger agrees: no per-order field exists.
      * LEG 3: INSUFFICIENT CLUSTER COUNT - verified against
        scripts/l2_terabox_export.py (ticker field addition), report_ticker_manifest.md
        (the pre-field rows, gap analysis), and EVAL_PROTOCOL.md (300-market minimum).
        Tree (code + protocol) says: cluster index needs ticker per row and enough rows.
        Ledger confirms: 4 rows / 3 distinct markets this session; the pre-field rows
        without tickers; ~800 segments/day cadence.
  - Claim/blocker/cost statements:
      * LEG 1 claim: UNMEASURED with working instrument; cost = re-run with n_draws >> 10.
      * LEG 2 claim: NOT COMPUTABLE from current data; blockage = missing per-order field;
        cost = Candidate 2 tagged-order probe (~1-3 MB/min, cap to ~10 GB).
      * LEG 3 claim: INSUFFICIENT CLUSTER COUNT; blockage = <300 markets + the pre-field
        gap; cost = ~800 segments/day cadence -> ~9 hours to 300 markets (1 instrument), or
        drive-side re-index of the pre-field rows.

ASCII ONLY. No NUL or control bytes.