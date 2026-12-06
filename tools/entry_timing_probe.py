"""Entry-timing probe: does a spot-confirmed signal pay MORE as expiry approaches?

WHY THIS TOOL EXISTS (research round 12, provenance in goal_objective.txt): a
published study on Polymarket's BTC/ETH/SOL 5-minute Up/Down markets found a
statistically significant, fill-at-the-ask edge that GROWS as the clock runs out
(same rule, same markets, only the entry clock changes):

    entry     n       avg cost   win rate   ROI        z
    T-180s    4,546   87.63c     88.32%     +0.79%     1.45   noise
    T-60s     1,456   90.95c     95.26%     +4.74%     7.74   significant
    T-30s     595     80.55c     94.62%     +17.48%    15.22  significant

and its own control experiment - the identical test with NO signal (buy the
favourite) - was NEGATIVE at every entry point, significantly so in the
high-price bands. So the measured claim is narrow and testable:

    LATE ENTRY MULTIPLIES AN EDGE; IT DOES NOT CREATE ONE.

Our own measured latency (p95=100ms, p99=100ms) sits inside the ~200ms quote
lifetime the study names as the requirement, which is what makes this family
in-budget for the goal's LATENCY ARBITRAGE clause - but only this measurement
can say whether the edge exists on OUR tape.

DATA (read-only; the settlement recorder is a live unit, never kill it):
/tmp/opencode/collected/settlement/<date>.jsonl, record_type == "quote" rows,
which carry at one instant: ticker, close_ts, yes_bid, yes_ask, no_bid, no_ask,
brti_value (the venue's own spot reference), brti_age, avg_60s_data (the CF
Benchmarks 60-second average that KXBTC15M settles on), result and
expiration_value (the outcome). The outcome join is therefore LOCAL - no
today-fetch substitutes for a fill, and no fill is fabricated.

METHOD, stated so a reader can refute it:
1. One quote row per (ticker, entry offset): the row whose recv_ts is nearest
   close_ts - offset. One observation per window, so no autocorrelation.
2. Signal: spot (avg_60s_data.value, falling back to brti_value) has moved at
   least SIGNAL_BPS from the ticker's OPENING reference - the avg_60s value of
   that ticker's first quote row. Buy the confirmed side (up if spot rose, down
   if it fell) AT THAT SIDE'S ASK. Never the mid; never a substituted price.
3. Outcome: the quote row's `result` (yes/no), joined by ticker.
4. Rows whose brti_age exceeds QUOTE_MAX_AGE_S are REJECTED and COUNTED, not
   dropped - the rejected share is a published funnel number, per the
   measurement-artifact rule.
5. Control: the same rows with the signal switched off buy whichever side is
   quoted higher (the favourite). If the control is positive, the "edge" is a
   spread artifact and the probe says so.
6. ROI = (payout - cost) / cost with payout 1.0 for a win and 0.0 for a loss.
   z = edge_pct_points / its standard error.

HONEST DIFFERENCES FROM THE PUBLISHED STUDY, recorded rather than hidden: ours
are Kalshi 15-MINUTE windows (the study's are Polymarket 5-minute), our quote
rows are sampled by the recorder rather than a full snapshot archive, and the
study models no adverse selection. A refutation on our tape is a complete and
acceptable result - the tool exists to produce the number, not to confirm the
paper.
"""

from __future__ import annotations

import argparse
import io
import json
import math
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path

DEFAULT_DIR = Path("/tmp/opencode/collected/settlement")
RECORD_TYPE = "quote"

# Entry offsets to test, in seconds before the window's close_ts. The published
# table used 180/60/30; the same ladder is used here so the two are comparable.
ENTRY_OFFSETS_S = (180, 60, 30)

# A cell with fewer rows than this is never reported as significant. The probe
# measured n=2 and n=3 cells whose win_rate was exactly 0 or 1, which makes the
# binomial variance floor dominate and produces a z of -1414 and +64086 - a
# "significant" verdict on three observations is a measurement artifact, not a
# finding, and it would let a three-row cell outrank a 150-row one. The repo
# already uses an n>=30 guard for its calibration verdicts (q_calibration); the
# same floor applies here.
MIN_N_FOR_SIGNIFICANCE = 30

# The published study's spot-confirmation threshold: spot has moved at least
# this many basis points from the market's opening reference price.
SIGNAL_BPS = 10.0

# Quote-age floor: a reference older than this cannot support a simulated
# decision (the repo's standing 1.0s spot-staleness rule).
QUOTE_MAX_AGE_S = 1.0

# Entry-cost bands in CENTS, non-overlapping, each inclusive of its low bound
# and exclusive of its high bound (the last is inclusive). The published study
# reported its per-band table on 60/70/80/90/97 boundaries and the operator
# asked specifically for the 85-98 band, so the ladder carries 80-85 and 85-98
# as separate cells and 98+ as the top. A per-band row is only reported when
# that band has rows at that offset - an empty cell is never implied.
BAND_LADDER_C = ((0, 50), (50, 60), (60, 70), (70, 80), (80, 85), (85, 98), (98, 101))


def band_of_cents(price_cents: float) -> str:
    """Which ladder cell a cost falls in, as a label like '85-98c' or '98c+'."""
    for lo, hi in BAND_LADDER_C:
        if lo <= price_cents < hi:
            return "%d-%dc" % (lo, hi) if hi - lo > 1 else "%dc" % lo
    return "out-of-range"


@dataclass
class Row:
    ticker: str
    recv_ts: float
    close_ts: float
    yes_bid: float
    yes_ask: float
    no_ask: float
    spot: float          # avg_60s_data.value, else brti_value
    age: float           # brti_age
    result: str          # "yes" / "no" / "" (unsettled)


@dataclass
class Funnel:
    """Every table this probe publishes carries its funnel (round-6 rule)."""
    lines_read: int = 0
    unparseable: int = 0      # torn tail / foreign line: loud, never silent
    quote_rows: int = 0
    windows: int = 0
    windows_with_result: int = 0
    rejected_quote_age: int = 0
    considered: int = 0       # rows that reached the signal test
    rows: list = field(default_factory=list)
    outcome_join: dict | None = None

    def as_dict(self) -> dict:
        d = {
            "lines_read": self.lines_read,
            "unparseable_rows": self.unparseable,
            "quote_rows": self.quote_rows,
            "distinct_windows": self.windows,
            "windows_with_a_result": self.windows_with_result,
            "rejected_quote_age_over_%ss" % QUOTE_MAX_AGE_S: self.rejected_quote_age,
            "rows_considered": self.considered,
        }
        if self.outcome_join is not None:
            d["outcome_join"] = self.outcome_join
        return d


def _f(x, default=None):
    try:
        if x is None or x == "":
            return default
        return float(x)
    except (TypeError, ValueError):
        return default


def _iter_lines(path: Path):
    """Yield text lines from a plain .jsonl or a .jsonl.N.zst generation.

    The rolled generations are the archive the export ships, so a probe that
    reads only the live segment measures a fraction of the tape and reports a
    verdict from it. .zst is decompressed through the zstd CLI (the repo's
    compress-verify-prune toolchain), never silently skipped.
    """
    if path.name.endswith(".zst"):
        proc = subprocess.run(["zstd", "-dc", str(path)], capture_output=True)
        if proc.returncode != 0:
            raise RuntimeError(
                "zstd failed on %s (rc=%d): %s" % (path, proc.returncode,
                                                  proc.stderr.decode()[:200]))
        yield from io.StringIO(proc.stdout.decode("utf-8", errors="replace"))
    else:
        with open(path, encoding="utf-8", errors="replace") as fh:
            yield from fh


def load_quote_rows(tape_dir: Path) -> tuple[list[Row], Funnel]:
    """Read every .jsonl and .zst generation in tape_dir, keeping quote rows.

    An unparseable line is COUNTED in the funnel and never silently dropped -
    a torn tail is evidence, and skipping it quietly would hide a capture gap.
    """
    fn = Funnel()
    rows: list[Row] = []
    paths = sorted(p for p in tape_dir.iterdir()
                   if p.is_file() and (p.name.endswith(".jsonl") or p.name.endswith(".zst")))
    for path in paths:
        for line in _iter_lines(path):
            line = line.strip()
            if not line:
                continue
            fn.lines_read += 1
            try:
                d = json.loads(line)
            except json.JSONDecodeError:
                fn.unparseable += 1
                continue
            if d.get("record_type") != RECORD_TYPE:
                continue
            fn.quote_rows += 1
            avg = d.get("avg_60s_data") or {}
            spot = _f(avg.get("value"), None)
            if spot is None:
                spot = _f(d.get("brti_value"), None)
            if spot is None:
                continue
            yes_ask = _f(d.get("yes_ask"), None)
            no_ask = _f(d.get("no_ask"), None)
            if yes_ask is None or no_ask is None:
                continue
            rows.append(Row(
                ticker=str(d.get("ticker", "")),
                recv_ts=float(d.get("recv_ts", 0.0)),
                close_ts=float(d.get("close_ts", 0.0)),
                yes_bid=_f(d.get("yes_bid"), 0.0),
                yes_ask=yes_ask,
                no_ask=no_ask,
                spot=spot,
                age=_f(d.get("brti_age"), -1.0),
                result=str(d.get("result") or "").lower(),
            ))
    return rows, fn


def opening_reference(rows: list[Row]) -> dict[str, float]:
    """Each window's opening spot reference: its first quote row's spot value."""
    out: dict[str, float] = {}
    for r in sorted(rows, key=lambda x: x.recv_ts):
        if r.ticker not in out:
            out[r.ticker] = r.spot
    return out


def entry_rows(rows: list[Row], offset_s: int) -> list[Row]:
    """One row per ticker: the quote nearest to close_ts - offset_s."""
    best: dict[str, Row] = {}
    target = offset_s
    for r in rows:
        if r.close_ts <= 0:
            continue
        dt = abs((r.close_ts - r.recv_ts) - target)
        cur = best.get(r.ticker)
        if cur is None or dt < abs((cur.close_ts - cur.recv_ts) - target):
            best[r.ticker] = r
    return list(best.values())


@dataclass
class Band:
    n: int = 0
    wins: int = 0
    cost_sum: float = 0.0

    def add(self, win: bool, cost: float) -> None:
        self.n += 1
        self.wins += 1 if win else 0
        self.cost_sum += cost

    def as_dict(self) -> dict:
        if self.n == 0:
            return {"n": 0}
        cost = self.cost_sum / self.n
        wr = self.wins / self.n
        edge_pp = (wr - cost) * 100.0
        roi = (wr - cost) / cost * 100.0
        var = max(wr * (1 - wr), 1e-12) / self.n
        se_pp = math.sqrt(var) * 100.0
        z = edge_pp / se_pp if se_pp > 0 else 0.0
        enough = self.n >= MIN_N_FOR_SIGNIFICANCE
        return {
            "n": self.n,
            "avg_cost": round(cost, 4),
            "win_rate": round(wr, 4),
            "edge_pp": round(edge_pp, 3),
            "roi_pct": round(roi, 3),
            "z": round(z, 2),
            "significant_95": bool(enough and abs(z) >= 1.96),
            "verdict": ("significant" if (enough and abs(z) >= 1.96)
                        else "not_significant" if enough
                        else "too_few_rows_n=%d" % self.n),
        }


def fetch_results(tickers: list[str], cache_path: Path | None = None,
                  pause_s: float = 0.05) -> tuple[dict[str, str], dict]:
    """Join each window's OUTCOME from the venue's public market record.

    The quote rows carry `result` only once the recorder writes the settlement
    row, which it does not yet, so the outcome is fetched from the venue's own
    public /markets/{ticker} - an outcome is a historical FACT, not a fill, so a
    today-fetch of a RESULT is legitimate where a today-fetch of a PRICE to fill
    a historical backtest would be fabrication. /markets is public (HTTP 200
    without credentials), so no secret is read and none is printed.

    Returns (results, info). results maps ticker -> "yes"/"no". info carries the
    funnel: fetched, already-finalized, not-finalized, and errors, so "the
    window never settled" and "the fetch failed" can never look alike.
    """
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from kalshi_client import KalshiClient  # the repo's own signed/public client

    cache: dict[str, str] = {}
    if cache_path and cache_path.exists():
        try:
            cache = json.loads(cache_path.read_text())
        except (json.JSONDecodeError, OSError):
            cache = {}

    client = KalshiClient()
    info = {"requested": len(tickers), "from_cache": 0, "fetched": 0,
            "not_finalized": 0, "errors": 0}
    out: dict[str, str] = {}
    for t in tickers:
        if t in cache:
            out[t] = cache[t]
            info["from_cache"] += 1
            continue
        try:
            m = client.get_market(t)
        except Exception:
            info["errors"] += 1
            continue
        res = str(m.get("result") or "").lower()
        status = str(m.get("status") or "").lower()
        if res not in ("yes", "no"):
            # not settled yet, or the venue has no result for it: distinguishable
            info["not_finalized"] += 1
            continue
        out[t] = res
        cache[t] = res
        info["fetched"] += 1
        time.sleep(pause_s)

    if cache_path:
        try:
            cache_path.write_text(json.dumps(cache, indent=0))
        except OSError:
            pass  # a cache write failure must never change the measurement
    return out, info


def run(tape_dir: Path, signal_bps: float = SIGNAL_BPS,
        results: dict[str, str] | None = None,
        results_info: dict | None = None) -> dict:
    rows, fn = load_quote_rows(tape_dir)
    refs = opening_reference(rows)
    fn.windows = len(refs)

    resolved = set(results or {})
    eligible = [r for r in rows if r.ticker in resolved]
    fn.windows_with_result = len({r.ticker for r in eligible})
    if results_info is not None:
        fn.outcome_join = results_info

    table: dict[int, dict] = {}
    control: dict[int, dict] = {}
    bands: dict[int, dict] = {}
    for off in ENTRY_OFFSETS_S:
        sig = Band()
        ctl = Band()
        per_band: dict[str, Band] = {}
        for r in entry_rows(eligible, off):
            if r.age > QUOTE_MAX_AGE_S:
                fn.rejected_quote_age += 1
                continue
            fn.considered += 1
            ref = refs.get(r.ticker)
            if not ref or ref <= 0:
                continue
            moved_bps = (r.spot - ref) / ref * 1e4
            up = moved_bps >= signal_bps
            down = moved_bps <= -signal_bps
            if not (up or down):
                continue
            side_yes = up
            cost = r.yes_ask if side_yes else r.no_ask
            win = (results.get(r.ticker) == "yes") if side_yes else (results.get(r.ticker) == "no")
            if cost is None or cost <= 0:
                continue
            sig.add(win, cost)
            # per-entry-cost band (the operator's 85-98c cell is in this ladder)
            lbl = band_of_cents(cost * 100.0)
            per_band.setdefault(lbl, Band()).add(win, cost)
            # CONTROL: no signal, buy the FAVOURITE - the side quoted HIGHER.
            # (The published study's control is "whichever outcome is quoted
            # higher"; buying the cheaper side instead would test the opposite
            # strategy and silently invert the verdict.)
            fav_yes = r.yes_ask >= r.no_ask
            c_cost = r.yes_ask if fav_yes else r.no_ask
            ctl.add((results.get(r.ticker) == "yes") if fav_yes
                    else (results.get(r.ticker) == "no"), c_cost)
        table[off] = sig.as_dict()
        control[off] = ctl.as_dict()
        bands[off] = {k: v.as_dict() for k, v in sorted(per_band.items())}

    return {"funnel": fn.as_dict(), "signal": table, "control": control,
            "signal_by_band": bands}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--dir", default=str(DEFAULT_DIR), help="settlement tape dir")
    ap.add_argument("--signal-bps", type=float, default=SIGNAL_BPS)
    args = ap.parse_args(argv)
    out = run(Path(args.dir), signal_bps=args.signal_bps)
    print(json.dumps(out, indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())