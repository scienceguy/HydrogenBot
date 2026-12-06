"""Perps funding-carry probe: the patient-window rule, measured re-runnably.

WHY THIS EXISTS (research-to-implementation landing, 2026-12-05): Delta measured
the Kalshi Perps BTC carry on our own recorded tape
(/tmp/opencode/collected/perps, sha256-verified) and found multiple
positive-funding windows clear fees after all frictions - but that verdict
lived only in prose. The family's economics depend on ROUND-TRIP COUNT, not
per-period funding (AGENTS.md G5 net-PnL FAIL is frequent re-trading; patient
one-round-trip windows are the shape that survives). This probe recomputes the
windows from the recorded tape every round as it grows, so the pre-registered
promotion line (5.0% net-of-fee, AGENTS.md sec.12) is checked by arithmetic on
our data, never by a remembered number.

PROVENANCE (independent corroboration, same finding): DavidAyusoPita/
funding-carry-analysis (github, two years, four venues, 18,208 obs/pair) -
holding continuously and revisiting only which venue to short on a 30-day clock
returned +2.7% to +5.4% annualized net with one-to-five round trips; the
spread's DIRECTION is a months-long regime, its LEVEL is hour-to-hour noise
(half-life 1.5-3.5h, round trip 13bps needing 100-135h to repay). Our tape
corroborates the shape, not the magnitude: hold-all +5.225% net over 181 days
(~+10.5% annualized) on ONE round trip.

WINDOW RULE (Delta 2026-12-05, re-derived here): a window is a maximal run of
consecutive 8h funding periods with rate > 0. The short KXBTCPERP leg collects
funding when the rate is positive. One round trip per window: two fills, each
charged Kalshi tier-0 maker 5bps / taker 12bps of notional (venue fee schedule,
tier 0 at ~0 volume).

NOTIONAL BASIS (corrected after re-derivation, 2026-12-05): KXBTCPERP is a
linear USD-margined contract of 0.0001 BTC (BTC contract spec), so a constant
1-BTC position is 10,000 contracts and its USD notional at period t is
price_t. The funding payment is therefore rate_t x price_t, NOT rate_t x a
flat median. Delta's prose said "median notional $65,630" but its numbers
(the best window carry $449.10) reproduce only under per-period valuation
($448.43, rounding) - the prose was wrong, the arithmetic was right. The flat
variant stays available as --flat-notional because the promotion-line verdict
is BRACKETED across the two: price-valued hold-all clears the 5% line, the
flat median does not. A bracket, never a point estimate.

CONTRADICTION RECORDED: Delta's hold-all figure (+$3,428.89 = +5.225%) is not
reproducible under any tested variant (flat median $3,116.06; spot close
$3,552.76; spot open $3,553.64; perp close x10000 $3,554.46) - a $124 gap
whose source is unresolved. The verdict's SHAPE (patient windows clear fees)
is method-independent; the magnitude is reported as the bracket above.

CONSTRAINTS: dry-run analysis only; reads recorded tapes, places no orders;
missing or malformed tape -> exit 2 (never silently skip). Real data only.

RECORDER ADAPTER (Delta, 2026-12-05): the snapshot dir pinned three dated
files (20261202) while the recorder of record (scripts/perps_forward_recorder.py
, hydrogenbot-recorder-perps-forward.service) emits a 60s JSONL cycle row
{recv_ts, cycle, funding_latest{funding_time, funding_rate, mark_price},
perp_bid/perp_ask/perp_mid, spot, basis, cum_short_carry} that nothing read -
5 new funding rows sat invisible. --from-recorder DIR closes that gap: it
reads the live JSONL cycles and synthesizes, IN MEMORY, the same three
structures load_tape() consumes (funding_rates list, Coinbase-style chunks,
Kalshi-style candlesticks), then runs the IDENTICAL rows_from_docs /
carry_windows / summarize path. Only recorded fields are copied: the Coinbase
close carries the recorded spot (the unread OHLC slots mirror it), the
candlestick is the minimal subset the join reads (end_period_ts, bid close =
the recorder's perp_bid, matching the snapshot's bid-close semantics). No
interpolation, no invented prices: a period with no recorded price stays a
price gap and is counted. Empty/missing recorder data -> exit 2. Files are
filtered to perps_forward*.jsonl because the same directory holds other tapes
(the raw-payload 2026-12-02_forward.jsonl). In recorder mode the 1-BTC
notional defaults to the median RECORDED period price (the same estimator
that produced 65,630 on the snapshot); --notional still overrides. The two
sources differ in sample size BY DESIGN - the adapter makes the probe
re-runnable as the tape grows.
"""
import argparse
import json
import statistics
import sys
from pathlib import Path

DEFAULT_DIR = Path("/tmp/opencode/collected/perps")
# VENUE-CONFIRMED tier-0 perps fees (research round 2026-12-04): Kalshi's own
# fee schedule PDF lists the lowest 30D-trailing-volume tier at taker 12.0bps /
# maker 5.0bps PER FILL (corroborated by an independent reading of the same
# PDF). The previous 2/4bps assumption is SUPERSEDED - it understated the
# round trip by 3x. Our account has never received a funding payment, so its
# 30D volume is ~0 and tier-0 is certain; a higher tier needs measured volume.
MAKER_BPS = 5.0
TAKER_BPS = 12.0
NOTIONAL = 65630.0  # Delta's measured median 1-BTC notional (USD)
PROMOTION_LINE = 0.05  # pre-registered promotion line, net-of-fee (AGENTS.md)
# Collateral interest (kalshi.com/perpetuals/learn + help 13823847): positions
# held with >=1.5x leverage earn 7% APY on the funds backing them (unbacked
# cash 3.5%), min average monthly balance $250, accrues daily, paid monthly.
# Reported as its OWN line - never blended into carry - with the leverage
# assumption explicit; isolated margin is the app's only mode.
INTEREST_APY = 0.07
INTEREST_MIN_LEVERAGE = 1.5
LEVERAGE = 3.0  # the carry's assumed perp leverage (margin = notional/this)
DAYS_PER_YEAR = 365.0
FUNDING_FILE = "KXBTCPERP_funding_20261202T112807Z.json"
SPOT_FILE = "Coinbase_BTC-USD_hourly_20260603_20261202.json"
PERP_FILE = "KXBTCPERP_hourly_20260603_20261202.json"


def rows_from_docs(fdoc, sdoc, pd):
    """Join the three tape documents into one period-joined row list: the
    single join path shared by the snapshot dir and the recorder adapter.

    Each row: {ts, rate, spot, perp} where spot/perp are the BTC prices for
    the hour containing the funding timestamp: Coinbase's candle close (USD)
    and Kalshi's candlestick bid close x 10000 (contracts are 0.0001 BTC).
    spot wins when both exist; perp is the fallback.
    """

    def _hourlies(doc):
        rows = {}
        for chunk in doc.get("chunks", []):
            for c in chunk.get("response", []):
                # Coinbase candle shape: [epoch, low, high, open, close, vol]
                rows[int(c[0]) // 3600 * 3600] = float(c[4])
        resp = doc.get("response") or {}
        for cs in resp.get("candlesticks", []):
            # Kalshi candlestick: bid/ask close in contract units (x10000 USD)
            rows[int(cs["end_period_ts"]) // 3600 * 3600] = float(
                cs["bid"]["close"]) * 10000.0
        return rows

    spot = _hourlies(sdoc)
    perp = _hourlies(pd)
    import datetime as _dt

    rows = []
    for fr in fdoc.get("funding_rates", []):
        ts = _dt.datetime.strptime(fr["funding_time"], "%Y-%m-%dT%H:%M:%SZ")
        epoch = int(ts.replace(tzinfo=_dt.timezone.utc).timestamp())
        bucket = epoch // 3600 * 3600
        rows.append({
            "ts": fr["funding_time"], "epoch": epoch,
            "rate": float(fr["funding_rate"]),
            "spot": spot.get(bucket), "perp": perp.get(bucket),
        })
    rows.sort(key=lambda r: r["epoch"])
    return rows


def load_tape(tape_dir):
    """Read the three recorded snapshot files and join them. Returns None on
    a missing/malformed file (the caller fails loudly - see run())."""
    def _read(name):
        p = Path(tape_dir) / name
        if not p.exists():
            return None
        return json.loads(p.read_text())

    fdoc = _read(FUNDING_FILE)
    sdoc = _read(SPOT_FILE)
    pd = _read(PERP_FILE)
    if not (fdoc and sdoc and pd):
        return None
    return rows_from_docs(fdoc, sdoc, pd)


def load_recorder_rows(recorder_dir):
    """Read every recorder cycle row under recorder_dir. Returns
    (rows, unreadable_lines); rows is None for a missing dir and [] for a dir
    with no readable perps_forward*.jsonl row - both are exit-2 for the
    caller (the data-plane rule: never silently skip). Only perps_forward*
    files count: the same directory holds other tapes (raw venue payloads).
    shortcut: rotated segments (perps_forward_*.jsonl.N) are not read; the
    roll needs 400MB and none exist, so add them if the tape ever rolls.
    """
    d = Path(recorder_dir)
    if not d.is_dir():
        return None, 0
    rows, bad = [], 0
    for p in sorted(d.glob("perps_forward*.jsonl")):
        for line in p.read_text().splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except ValueError:
                bad += 1  # a torn line from a mid-write kill costs one cycle
                continue
            if isinstance(rec, dict):
                rows.append(rec)
    return rows, bad


def recorder_docs(cycles):
    """Synthesize, in memory, the three snapshot documents from recorded
    cycles: (funding doc, Coinbase-style chunks, Kalshi-style candlesticks,
    per-structure counts). Nothing is interpolated - the Coinbase close
    carries the recorded spot (its unread OHLC slots mirror it) and the
    candlestick keeps only what the join reads (end_period_ts, bid close =
    the recorder's perp_bid, matching the snapshot's bid-close semantics).
    Cycles are sorted by recv_ts first, so the LATEST recorded cycle wins
    each hour bucket (load_tape's dict overwrite) even across rotations.
    A period whose hour has no recorded price stays a gap and is counted.
    """
    funding = {}
    spot_rows, perp_rows = [], []
    for rec in sorted(cycles, key=lambda r: r.get("recv_ts", 0.0)):
        fl = rec.get("funding_latest")
        if fl and fl.get("funding_time") and fl["funding_time"] not in funding:
            funding[fl["funding_time"]] = {
                "funding_time": fl["funding_time"],
                "funding_rate": fl.get("funding_rate", 0.0),
                "mark_price": fl.get("mark_price"),
            }
        bucket = int(rec.get("recv_ts", 0)) // 3600 * 3600
        if rec.get("spot") is not None:
            s = float(rec["spot"])
            spot_rows.append([bucket, s, s, s, s])
        if rec.get("perp_bid") is not None:
            perp_rows.append({"end_period_ts": bucket,
                              "bid": {"close": float(rec["perp_bid"])}})
    fdoc = {"funding_rates": [funding[k] for k in sorted(funding)]}
    sdoc = {"chunks": [{"response": spot_rows}]}
    pd = {"response": {"candlesticks": perp_rows}}
    return fdoc, sdoc, pd, {"funding": len(funding), "spot": len(spot_rows),
                            "perp": len(perp_rows)}


def recorder_notional(rows):
    """Median recorded period price = the recorder-era 1-BTC notional (the
    same estimator that produced NOTIONAL on the snapshot tape). None when no
    period carries a recorded price."""
    prices = [period_price(r) for r in rows]
    prices = [p for p in prices if p]
    return statistics.median(prices) if prices else None


def period_price(row):
    """USD price of 1 BTC for this funding period: Coinbase close wins, the
    Kalshi candlestick (x10000) is the fallback, None if neither recorded."""
    return row["spot"] if row.get("spot") else row.get("perp")


def carry_windows(rows):
    """Maximal runs of consecutive rate>0 periods. Each window carries its
    funding periods, the summed rate, and the keep-open span in periods."""
    wins, cur = [], []
    for r in rows:
        if r["rate"] > 0:
            cur.append(r)
        else:
            if cur:
                wins.append(cur)
                cur = []
    if cur:
        wins.append(cur)
    return wins


def _period_carry(w, notional, flat):
    """Funding USD for one window: sum of rate_t x price_t (flat=False, the
    correct notional for a constant 1-BTC position) or rate_t x flat median
    (flat=True, the bracket's other edge). Periods without a recorded price
    fall back to the median and are counted in price_gaps."""
    total = gaps = 0.0
    gaps = 0
    for x in w:
        px = period_price(x)
        if px is None:
            gaps += 1
            px = notional
        total += x["rate"] * (notional if flat else px)
    return total, gaps


def summarize(windows, notional=NOTIONAL, maker_bps=MAKER_BPS,
              taker_bps=TAKER_BPS, promotion_line=PROMOTION_LINE,
              rows=None):
    """Fee-inclusive arithmetic per window + the promotion-line verdict.

    Reports BOTH notional bases as a bracket: the promotion-line status is
    method-dependent (see the module docstring), so a point estimate would
    be a false claim about the future.
    """
    nets = []
    price_gaps = 0
    for w in windows:
        carry, gaps = _period_carry(w, notional, flat=False)
        price_gaps += gaps
        flat_carry, _ = _period_carry(w, notional, flat=True)
        maker = 2 * maker_bps / 10000.0 * notional
        taker = 2 * taker_bps / 10000.0 * notional
        nets.append({
            "periods": len(w), "start": w[0]["ts"], "end": w[-1]["ts"],
            "carry_usd": carry, "flat_carry_usd": flat_carry,
            "net_maker_usd": carry - maker, "net_taker_usd": carry - taker,
            "net_maker_pct": (carry - maker) / notional,
            "net_taker_pct": (carry - taker) / notional,
            "flat_net_taker_usd": flat_carry - taker,
        })
    hold_carry, hg = _period_carry(
        [x for w in windows for x in w], notional, flat=False)
    hold_flat, _ = _period_carry(
        [x for w in windows for x in w], notional, flat=True)
    hold_maker = 2 * maker_bps / 10000.0 * notional
    hold_taker = 2 * taker_bps / 10000.0 * notional
    # Collateral interest on the margin behind the short perp over the full
    # hold span (7% APY, >=1.5x leverage, >=$250 balance - see the constants).
    span_days = 0.0
    all_rows = [x for w in windows for x in w]
    epochs = [r.get("epoch") for r in all_rows if r.get("epoch") is not None]
    if len(epochs) > 1:
        span_days = (epochs[-1] - epochs[0]) / 86400.0
    interest = notional / LEVERAGE * INTEREST_APY * span_days / DAYS_PER_YEAR
    pos_rate = sum(1 for r in (rows or []) if r["rate"] > 0)
    return {
        "window_count": len(nets),
        "positive_periods": pos_rate,
        "price_gaps": hg,
        "net_pos_taker": sum(1 for n in nets if n["net_taker_usd"] > 0),
        "net_pos_maker": sum(1 for n in nets if n["net_maker_usd"] > 0),
        "best": max(nets, key=lambda n: n["net_taker_usd"]) if nets else None,
        "hold_all": {
            "carry_usd": hold_carry, "flat_carry_usd": hold_flat,
            "net_maker_usd": hold_carry - hold_maker,
            "net_taker_usd": hold_carry - hold_taker,
            "net_maker_pct": (hold_carry - hold_maker) / notional,
            "net_taker_pct": (hold_carry - hold_taker) / notional,
            "flat_net_maker_pct": (hold_flat - hold_maker) / notional,
            "flat_net_taker_pct": (hold_flat - hold_taker) / notional,
        },
        "promotion_line": promotion_line,
        "clears_promotion_maker": (
            (hold_carry - hold_maker) / notional >= promotion_line),
        "clears_promotion_taker": (
            (hold_carry - hold_taker) / notional >= promotion_line),
        "clears_promotion_flat_taker": (
            (hold_flat - hold_taker) / notional >= promotion_line),
        "interest_usd": interest,
        "interest_span_days": span_days,
        "clears_promotion_with_interest_taker": (
            (hold_carry - hold_taker + interest) / notional >= promotion_line),
        "windows": nets,
    }


def run(tape_dir=DEFAULT_DIR, notional=None, recorder_dir=None,
        maker_bps=MAKER_BPS, taker_bps=TAKER_BPS):
    if recorder_dir is not None:
        cycles, bad = load_recorder_rows(recorder_dir)
        if cycles is None:
            print("PROBE FAILED: recorder dir missing: %s" % recorder_dir)
            return 2
        if not cycles:
            print("PROBE FAILED: recorder tape holds no readable"
                  " perps_forward*.jsonl rows: %s" % recorder_dir)
            return 2
        fdoc, sdoc, pd, counts = recorder_docs(cycles)
        rows = rows_from_docs(fdoc, sdoc, pd)
        if not rows:
            print("PROBE FAILED: recorder tape has no funding rows: %s"
                  % recorder_dir)
            return 2
        if notional is None:
            notional = recorder_notional(rows)
        if notional is None:
            print("PROBE FAILED: recorder tape has no recorded prices: %s"
                  % recorder_dir)
            return 2
        print("source: recorder tape %s (%d cycles, %d funding periods,"
              " %d spot candles, %d perp candlesticks%s; notional $%.2f ="
              " recorded median)" % (
                  recorder_dir, len(cycles), counts["funding"],
                  counts["spot"], counts["perp"],
                  (", %d unreadable lines skipped" % bad) if bad else "",
                  notional))
    else:
        rows = load_tape(tape_dir)
        if rows is None:
            print("PROBE FAILED: tape incomplete under %s (missing %s/%s/%s)"
                  % (tape_dir, FUNDING_FILE, SPOT_FILE, PERP_FILE))
            return 2
        if notional is None:
            notional = NOTIONAL
        print("source: snapshot dir %s (%s / %s / %s; notional $%.2f)"
              % (tape_dir, FUNDING_FILE, SPOT_FILE, PERP_FILE, notional))
    windows = carry_windows(rows)
    s = summarize(windows, notional=notional, rows=rows,
                  maker_bps=maker_bps, taker_bps=taker_bps)
    ha = s["hold_all"]
    print("perps carry probe: %d funding rows, %d positive periods,"
          " %d positive-funding windows" % (
              len(rows), s["positive_periods"], s["window_count"]))
    print("  net-positive after fees: %d taker (%sbps RT), %d maker (%sbps RT)"
          % (s["net_pos_taker"], 2 * taker_bps,
             s["net_pos_maker"], 2 * maker_bps))
    if s["best"]:
        b = s["best"]
        print("  best window: %d periods %s -> %s carry $%.2f net $%.2f taker"
              % (b["periods"], b["start"], b["end"], b["carry_usd"],
                 b["net_taker_usd"]))
    print("  hold-all (1 round trip), price-valued: carry $%.2f"
          " net $%.2f taker / $%.2f maker = %.3f%% / %.3f%%" % (
              ha["carry_usd"], ha["net_taker_usd"], ha["net_maker_usd"],
              ha["net_taker_pct"] * 100, ha["net_maker_pct"] * 100))
    print("  hold-all BRACKET, flat median: %.3f%% maker / %.3f%% taker"
          " (the other edge; promotion status is method-dependent)" % (
              ha["flat_net_maker_pct"] * 100, ha["flat_net_taker_pct"] * 100))
    print("  promotion line %.1f%% net: %s (maker) / %s (taker)"
          " price-valued; %s flat" % (
              s["promotion_line"] * 100,
              "CLEARS" if s["clears_promotion_maker"] else "below",
              "CLEARS" if s["clears_promotion_taker"] else "below",
              "CLEARS" if s["clears_promotion_flat_taker"] else "below"))
    if s["price_gaps"]:
        print("  price_gaps: %d periods fell back to the median (no joined"
              " candle)" % s["price_gaps"])
    print("  collateral interest (7%% APY on margin, >=1.5x leverage, >=$250"
          " balance): $%.2f over %.0f days at %.1fx leverage -> %s the 5%% line"
          " when added to the taker net" % (
              s.get("interest_usd", 0.0), s.get("interest_span_days", 0.0),
              LEVERAGE,
              "CLEARS" if s.get("clears_promotion_with_interest_taker")
              else "below"))
    print("  caveat: G5 net-PnL FAIL is frequent re-trading; only patient")
    print("  one-round-trip windows clear fees (corroborated: funding-carry-")
    print("  analysis, one-to-five round trips = the tradable shape)")
    return 0


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--dir", default=str(DEFAULT_DIR),
                    help="dated snapshot dir (default: %s)" % DEFAULT_DIR)
    ap.add_argument("--from-recorder", default=None, metavar="DIR",
                    help="read the live recorder JSONL tape"
                         " (perps_forward*.jsonl) instead of the snapshot dir")
    ap.add_argument("--notional", type=float, default=None,
                    help="1-BTC notional USD (default: %s on the snapshot,"
                         " the recorded median in --from-recorder mode)"
                         % NOTIONAL)
    ap.add_argument("--maker-bps", type=float, default=MAKER_BPS,
                    help="maker fee per fill, bps of notional"
                         " (default: %s)" % MAKER_BPS)
    ap.add_argument("--taker-bps", type=float, default=TAKER_BPS,
                    help="taker fee per fill, bps of notional"
                         " (default: %s)" % TAKER_BPS)
    a = ap.parse_args()
    sys.exit(run(a.dir, a.notional, recorder_dir=a.from_recorder,
                 maker_bps=a.maker_bps, taker_bps=a.taker_bps))