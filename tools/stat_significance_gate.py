"""Statistical-significance gate for the live L2 queue-validated evaluation.

Phase 2 of the honest-fill evaluation chain. Consumes one row per simulated
honest fill (tools/honest_fill_simulator.py output, or a jsonl slice of the
same schema), stores it as a Parquet partition tree under
/tmp/opencode/collected/sweep_bootstrap/ venue=*/timeframe=*/part-*.parquet,
and decides whether a parameter set may be promoted:

  * (venue, timeframe) bucket must hold >= 300 simulated honest fills AND
    >= 100 resolved expiries (distinct window_id with a known outcome);
  * net fee-adjusted EV per contract must have a 95% LOWER confidence bound
    above zero from a stationary block bootstrap of trade-level PnL;
  * Benjamini-Hochberg FDR correction across swept sub-bands;
  * +30s markout and expiry markout positive, max drawdown inside the Tiered
    Equity Shield (-3% / -6% / -10%).

Standing verdicts this module enforces: placeholder / touch fills are not
admissible input; only the rotated live depth/tape capture and the honest fill
simulator on top of it are. Synthetic rows exist only in tests and are never
evidence. Read-only w.r.t. the recorders: nothing here opens the capture
writer's files for writing. No orders are ever placed.

Fees: Kalshi maker fee is 0 on the KXBTC15M / KXETH15M quadratic series per
the public series record (fee_type "quadratic", no maker component);
Polymarket US maker fee is 0. Any other Kalshi series is a hard error - this
gate never assumes a free maker fee it cannot source.
"""
from __future__ import annotations

import glob
import json
import math
import re
import uuid
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

import numpy as np
import pandas as pd

# -- Constants --------------------------------------------------------------

DEFAULT_PARQUET_ROOT = Path("/tmp/opencode/collected/sweep_bootstrap")

SAMPLE_FLOOR_FILLS = 300
SAMPLE_FLOOR_EXPIRIES = 100

BUCKET_VENUES = ("kalshi", "polymarket_us")
BUCKET_TIMEFRAMES = ("5m", "15m", "1h", "1d")

MARKOUT_COLUMNS = (
    "markout_1s_cents",
    "markout_5s_cents",
    "markout_30s_cents",
    "markout_60s_cents",
)

# Canonical fill schema: one row per simulated honest fill. This is the
# contract with tools/honest_fill_simulator.py; extra columns (e.g.
# contracts, fee_cents, entry_ts) are preserved as-is.
REQUIRED_FILL_COLUMNS = (
    "venue",
    "ticker",
    "timeframe",
    "side",
    "entry_price_cents",
    "filled",
    "pnl_cents",
    "outcome",
    *MARKOUT_COLUMNS,
    "sweep_or_noise",
    "window_id",
)

# Optional columns honoured when present.
OPTIONAL_FILL_COLUMNS = ("contracts", "fee_cents", "entry_ts", "queue_ahead_initial")

FILL_DTYPES: dict[str, Any] = {
    "venue": "str",
    "ticker": "str",
    "timeframe": "str",
    "side": "str",
    "entry_price_cents": "float64",
    "filled": "bool",
    "pnl_cents": "float64",
    "outcome": "float64",
    "markout_1s_cents": "float64",
    "markout_5s_cents": "float64",
    "markout_30s_cents": "float64",
    "markout_60s_cents": "float64",
    "sweep_or_noise": "str",
    "window_id": "str",
    "contracts": "float64",
    "fee_cents": "float64",
    "entry_ts": "float64",
    "queue_ahead_initial": "float64",
}

NUMERIC_FILL_COLUMNS = tuple(c for c, t in FILL_DTYPES.items() if t == "float64")

# Hard-required identity/reporting columns. A markout horizon the producer
# never recorded stays NaN (which the pass criteria treats as NO-GO) rather
# than crashing the whole ingestion.
CORE_FILL_COLUMNS = tuple(c for c in REQUIRED_FILL_COLUMNS if c not in MARKOUT_COLUMNS)

VENUE_ALIASES = {
    "kalshi": "kalshi",
    "polymarket_us": "polymarket_us",
    "polymarket": "polymarket_us",
    "polymarket-us": "polymarket_us",
    "pmus": "polymarket_us",
}

# Kalshi series whose public series record carries fee_type "quadratic"
# (taker-only); resting maker orders never pay a maker fee there.
MAKER_FREE_SERIES = frozenset({"KXBTC15M", "KXETH15M"})

TIERED_EQUITY_SHIELD_DD_PCT = (-3.0, -6.0, -10.0)


def _series_from_ticker(ticker: str) -> str:
    return str(ticker or "").split("-", 1)[0].upper()


def normalize_venue(venue: str) -> str:
    v = str(venue or "").strip().lower()
    if v in VENUE_ALIASES:
        return VENUE_ALIASES[v]
    return v


def maker_fee_dollars_per_contract(venue: str, price_cents: float,
                                    ticker: str | None = None) -> float:
    """Maker fee per contract in dollars (0 on the maker-free venues/series).

    Fails closed: an unrecognised Kalshi series raises rather than being
    priced as free, because a silently-zero fee inflates net EV.
    """
    v = normalize_venue(venue)
    price = float(price_cents) / 100.0
    if v == "polymarket_us":
        return 0.0
    if v != "kalshi":
        raise ValueError(f"unknown venue {venue!r}: cannot price maker fees")
    series = _series_from_ticker(str(ticker or ""))
    if series in MAKER_FREE_SERIES:
        return 0.0
    if not series:
        raise ValueError("Kalshi fee request without a ticker/series")
    raise ValueError(
        f"unknown Kalshi series {series!r}: no sourced maker fee; refusing "
        "to assume 0 (add the series to MAKER_FREE_SERIES with its public "
        "series record first)"
    )


def maker_fee_cents_per_contract(venue: str, price_cents: float,
                                  ticker: str | None = None) -> float:
    return maker_fee_dollars_per_contract(venue, price_cents, ticker) * 100.0


def fee_cents_for_row(row: Mapping[str, Any]) -> float:
    """Fee cents for one fill row, honouring a supplied fee_cents column."""
    supplied = row.get("fee_cents")
    if supplied is not None and not pd.isna(supplied):
        return float(supplied)
    contracts = row.get("contracts")
    contracts = 1.0 if contracts is None or pd.isna(contracts) else float(contracts)
    per_contract = maker_fee_cents_per_contract(
        row.get("venue"), row.get("entry_price_cents"), row.get("ticker")
    )
    return math.ceil(per_contract * contracts * 1e6) / 1e6


def _contracts_series(df: pd.DataFrame) -> pd.Series:
    if "contracts" in df.columns:
        return pd.to_numeric(df["contracts"], errors="coerce").fillna(1.0)
    return pd.Series(1.0, index=df.index)


def fee_cents_series(df: pd.DataFrame) -> pd.Series:
    """Vectorised companion of fee_cents_for_row (fee_cents or computed)."""
    if "fee_cents" in df.columns and df["fee_cents"].notna().any():
        supplied = pd.to_numeric(df["fee_cents"], errors="coerce")
    else:
        supplied = pd.Series(np.nan, index=df.index)

    contracts = _contracts_series(df)
    per_contract = [
        maker_fee_cents_per_contract(v, p, t)
        for v, p, t in zip(df["venue"], df["entry_price_cents"], df["ticker"])
    ]
    computed = pd.Series(per_contract, index=df.index) * contracts
    out = supplied.where(supplied.notna(), computed)
    return (out * 1e6).round() / 1e6


# -- Ingestion --------------------------------------------------------------

_OUTCOME_LABELS = {"1": 1.0, "0": 0.0, "true": 1.0, "false": 0.0, "yes": 1.0,
                  "no": 0.0, "y": 1.0, "n": 0.0, "won": 1.0, "lost": 0.0}


def _outcome_to_numeric(s: pd.Series) -> pd.Series:
    """Map outcome labels ('yes'/'no'/True/False/0/1) to {1.0, 0.0, NaN}."""
    def _one(x):
        if x is None:
            return np.nan
        if isinstance(x, str):
            return _OUTCOME_LABELS.get(x.strip().lower(), np.nan)
        if isinstance(x, (bool, np.bool_)):
            return 1.0 if x else 0.0
        try:
            v = float(x)
        except (TypeError, ValueError):
            return np.nan
        return v if v in (0.0, 1.0) else np.nan

    return s.astype("object").map(_one)


_TIMEFRAME_RE = re.compile(r"(\d+(?:\.\d+)?)([mhd])", re.IGNORECASE)


def timeframe_from_ticker(ticker: str) -> str | None:
    """'KXBTC15M-...' -> '15m'; 'cpceth-updown-1h-...' -> '1h'."""
    m = _TIMEFRAME_RE.search(str(ticker or "").split("-")[0])
    if not m:
        for part in str(ticker or "").split("-"):
            m = _TIMEFRAME_RE.search(part)
            if m:
                break
    if not m:
        return None
    return f"{m.group(1)}{m.group(2).lower()}"


def normalize_fill_frame(df: pd.DataFrame, source: str = "frame") -> pd.DataFrame:
    """Validate + normalise a fill frame to the canonical schema.

    Requires the ten schema columns; fills defaults; missing optional columns
    are created with their defaults. Unfilled rows keep a NaN pnl/markout -
    only filled rows enter the PnL statistics. Columns beyond the schema
    (e.g. the simulator's micro_markout_*s) are preserved verbatim.
    """
    if not isinstance(df, pd.DataFrame):
        df = pd.DataFrame(df)
    out = df.copy()
    missing = [c for c in CORE_FILL_COLUMNS if c not in out.columns]
    if missing:
        raise ValueError(
            f"fill rows from {source} missing required columns: {sorted(missing)}"
        )
    for col, dtype in FILL_DTYPES.items():
        if col not in out.columns:
            if dtype == "str":
                out[col] = None
            elif dtype == "bool":
                out[col] = False
            else:
                out[col] = np.nan
    for col in ("venue", "timeframe", "side", "sweep_or_noise"):
        out[col] = out[col].astype("object").map(
            lambda x: None if x is None or (isinstance(x, float) and pd.isna(x)) else str(x)
        )
    out["venue"] = out["venue"].map(normalize_venue)
    for col in ("ticker", "window_id"):
        out[col] = out[col].astype("object").map(
            lambda x: None if x is None else str(x)
        )
    out["filled"] = out["filled"].astype(bool)
    out["outcome"] = _outcome_to_numeric(out["outcome"])
    for col in list(MARKOUT_COLUMNS) + ["entry_price_cents", "pnl_cents"]:
        out[col] = pd.to_numeric(out[col], errors="coerce")
    keep = list(REQUIRED_FILL_COLUMNS) + [c for c in OPTIONAL_FILL_COLUMNS
                                          if c in out.columns]
    keep += [c for c in out.columns if c not in keep]
    return out[keep]


# Adapter for tools/honest_fill_simulator.py rows (the Kalshi live-capture
# queue-validated simulator). Its per-window row is
# {ticker, entry_ts_ms, entry_price_c, order_size, queue_ahead, filled,
#  fill_ts_ms, fill_price_c, fill_class, expiry_payout_c, expiry_pnl_c,
#  result, mid_markout_{1,5,30,60}g_c, micro_markout_*g_c, ...}.
# expiry_pnl_c is PER CONTRACT and FEE-FREE (maker fee 0 on KXBTC15M /
# KXETH15M), so pnl_cents = expiry_pnl_c * order_size keeps this module's
# "pnl_cents is the whole fill" convention.
SIMULATOR_ALIASES = {
    "venue": ("venue",),
    "ticker": ("ticker", "market_ticker"),
    "timeframe": ("timeframe",),
    "side": ("side",),
    "entry_price_cents": ("entry_price_cents", "entry_price_c", "fill_price_c"),
    "filled": ("filled", "is_filled"),
    "pnl_cents": ("pnl_cents", "expiry_pnl_c"),
    "outcome": ("outcome", "result"),
    "sweep_or_noise": ("sweep_or_noise", "fill_class"),
    "window_id": ("window_id", "ticker", "market_ticker"),
    "contracts": ("contracts", "order_size"),
    "fee_cents": ("fee_cents",),
    "entry_ts": ("entry_ts", "entry_ts_ms"),
    "queue_ahead_initial": ("queue_ahead_initial", "queue_ahead"),
}

for _h in (1, 5, 30, 60):
    SIMULATOR_ALIASES[f"markout_{_h}s_cents"] = (f"markout_{_h}s_cents",
                                                 f"mid_markout_{_h}g_c")

_FILL_CLASS_MAP = {"informed_sweep": "sweep", "sweep": "sweep",
                   "noise": "noise"}


def rows_from_honest_fill_simulator(rows: pd.DataFrame | Iterable[Mapping[str, Any]],
                                    default_venue: str = "kalshi") -> pd.DataFrame:
    """Convert honest_fill_simulator result rows into the canonical schema.

    Defaults that simulator row omits: venue (kalshi-only capture),
    timeframe (parsed from the ticker), side (yes-side buy), window_id (the
    ticker - one fill observation per window), sweep_or_noise (from
    fill_class). Unresolved results leave outcome NaN, so such windows never
    count toward the resolved-expiry floor.
    """
    df = rows if isinstance(rows, pd.DataFrame) else pd.DataFrame(list(rows))
    df = df.copy()
    if "ticker" not in df.columns:
        raise ValueError("honest_fill_simulator rows need a ticker column")
    df["ticker"] = df["ticker"].astype("object").map(
        lambda x: None if x is None else str(x))
    if "venue" not in df.columns:
        df["venue"] = default_venue
    if "timeframe" not in df.columns:
        df["timeframe"] = df["ticker"].map(timeframe_from_ticker)
    if "side" not in df.columns:
        df["side"] = "YES"
    if "window_id" not in df.columns:
        df["window_id"] = df["ticker"]
    if "contracts" not in df.columns and "order_size" in df.columns:
        df["contracts"] = pd.to_numeric(df["order_size"], errors="coerce")
    if "entry_ts" not in df.columns and "entry_ts_ms" in df.columns:
        df["entry_ts"] = pd.to_numeric(df["entry_ts_ms"], errors="coerce")
    if "queue_ahead_initial" not in df.columns and "queue_ahead" in df.columns:
        df["queue_ahead_initial"] = pd.to_numeric(df["queue_ahead"], errors="coerce")
    if "fill_class" in df.columns and "sweep_or_noise" not in df.columns:
        df["sweep_or_noise"] = df["fill_class"].map(
            lambda x: _FILL_CLASS_MAP.get(str(x).lower(), str(x).lower())
            if x is not None else None)
    # per-contract gross pnl -> whole-fill pnl (contracts carry the size)
    if "expiry_pnl_c" in df.columns and "pnl_cents" not in df.columns:
        size = pd.to_numeric(df.get("order_size", 1.0), errors="coerce").fillna(1.0)
        df["pnl_cents"] = pd.to_numeric(df["expiry_pnl_c"], errors="coerce") * size
    # generic alias pass for the remaining canonical columns
    for canonical, candidates in SIMULATOR_ALIASES.items():
        if canonical in df.columns:
            continue
        for cand in candidates:
            if cand in df.columns:
                df[canonical] = df[cand]
                break
    missing = [c for c in CORE_FILL_COLUMNS if c not in df.columns]
    if missing:
        raise ValueError(
            f"simulator rows missing required columns after aliasing: {missing}")
    return normalize_fill_frame(df, source="honest_fill_simulator")


def load_capture_slices(paths: str | Sequence[str]) -> pd.DataFrame:
    """Read captured jsonl fill slices (one JSON fill object per line).

    Accepts a glob string or a list of paths; blank lines are skipped and a
    row with an explicit non-null ``record_type`` other than ``fill`` is
    ignored so the same writer can interleave metadata lines.
    """
    if isinstance(paths, str):
        paths = sorted(glob.glob(paths))
    rows: list[dict] = []
    for path in paths:
        with open(path) as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                r = json.loads(line)
                rt = r.get("record_type")
                if rt is not None and str(rt).lower() != "fill":
                    continue
                rows.append(r)
    if not rows:
        return normalize_fill_frame(pd.DataFrame(columns=REQUIRED_FILL_COLUMNS),
                                    source="jsonl<no-rows>")
    return normalize_fill_frame(pd.DataFrame(rows), source=f"jsonl:{paths}")


def write_fill_partition(rows: pd.DataFrame | Iterable[Mapping[str, Any]],
                         root: str | Path = DEFAULT_PARQUET_ROOT,
                         part: str | None = None) -> list[Path]:
    """Write fill rows to venue=*/timeframe=*/part-*.parquet partitions.

    Returns the written paths. Partitioning is by normalized venue and
    timeframe; a part id is minted when not supplied so concurrent writers
    never collide.
    """
    root_path = Path(root)
    df = normalize_fill_frame(rows if isinstance(rows, pd.DataFrame)
                              else pd.DataFrame(list(rows)), source="write")
    if df.empty:
        return []
    written: list[Path] = []
    part = part or uuid.uuid4().hex[:12]
    for (venue, timeframe), g in df.groupby(["venue", "timeframe"], dropna=False):
        v = str(venue) if venue is not None else "unknown"
        tf = str(timeframe) if timeframe is not None else "unknown"
        out_dir = root_path / f"venue={v}" / f"timeframe={tf}"
        out_dir.mkdir(parents=True, exist_ok=True)
        out_path = out_dir / f"part-{part}.parquet"
        g.to_parquet(out_path, index=False)
        written.append(out_path)
    return written


def read_fill_partitions(root: str | Path = DEFAULT_PARQUET_ROOT,
                         venue: str | None = None,
                         timeframe: str | None = None) -> pd.DataFrame:
    """Glob the partition tree back into one normalized fill frame."""
    pattern = str(Path(root) / "venue=*" / "timeframe=*" / "part-*.parquet")
    paths = sorted(glob.glob(pattern, recursive=True))
    if venue is not None:
        v = normalize_venue(venue)
        paths = [p for p in paths
                 if f"/venue={v}/" in p.replace("\\", "/")]
    if timeframe is not None:
        tf = str(timeframe)
        paths = [p for p in paths
                 if f"/timeframe={tf}/" in p.replace("\\", "/")]
    if not paths:
        return normalize_fill_frame(pd.DataFrame(columns=REQUIRED_FILL_COLUMNS),
                                    source="parquet<empty>")
    frames = [pd.read_parquet(p) for p in paths]
    df = pd.concat(frames, ignore_index=True)
    return normalize_fill_frame(df, source=f"parquet:{len(paths)} parts")


# -- Sample floor gate ------------------------------------------------------

def bucket_counts(rows_df: pd.DataFrame) -> dict[tuple[str, str], dict]:
    """Per-(venue, timeframe) counts of honest fills, resolved expiries, markets."""
    df = rows_df
    counts: dict[tuple[str, str], dict] = {}
    for (venue, tf), g in df.groupby(["venue", "timeframe"], dropna=False):
        filled_mask = g["filled"].astype(bool)
        resolved = g[g["outcome"].notna()]
        counts[(normalize_venue(venue), str(tf))] = {
            "n_fill_rows": int(len(g)),
            "n_filled": int(filled_mask.sum()),
            "n_resolved_expiries": int(resolved["window_id"].nunique()),
            "n_distinct_windows": int(g["window_id"].nunique()),
            "n_distinct_markets": int(g["ticker"].nunique()),
        }
    return counts


def sample_gate(rows_df: pd.DataFrame,
                min_fills: int = SAMPLE_FLOOR_FILLS,
                min_expiries: int = SAMPLE_FLOOR_EXPIRIES) -> dict:
    """Floor every (venue, timeframe) bucket before any promotion.

    A bucket counts honest fills (filled rows) and resolved expiries
    (distinct window_id with a non-null outcome). The global verdict blocks
    promotion when a bucket that HAS data is below either floor; buckets
    with no data at all cannot veto other buckets' evidence, but they are
    reported so "nothing captured yet" is never mistaken for "floors met".
    Usage: promote a parameter set bucket-by-bucket (see evaluate_bucket),
    which additionally requires that bucket's own floors to be met.
    """
    df = normalize_fill_frame(rows_df, source="sample_gate")
    raw = bucket_counts(df)
    buckets: dict[str, dict] = {}
    floor_failures: list[str] = []
    empty_buckets: list[str] = []

    def _entry(c: dict | None) -> dict:
        if c is None:
            return {"n_filled": 0, "n_resolved_expiries": 0,
                    "n_distinct_windows": 0, "n_distinct_markets": 0,
                    "meets_fill_floor": False, "meets_expiry_floor": False,
                    "has_data": False}
        return {"n_filled": c["n_filled"],
                "n_resolved_expiries": c["n_resolved_expiries"],
                "n_distinct_windows": c["n_distinct_windows"],
                "n_distinct_markets": c["n_distinct_markets"],
                "meets_fill_floor": bool(c["n_filled"] >= min_fills),
                "meets_expiry_floor": bool(c["n_resolved_expiries"] >= min_expiries),
                "has_data": True}

    for venue in BUCKET_VENUES:
        for tf in BUCKET_TIMEFRAMES:
            entry = _entry(raw.get((venue, tf)))
            buckets[f"{venue}|{tf}"] = entry
            if not entry["has_data"]:
                empty_buckets.append(f"{venue}|{tf}")
            elif not (entry["meets_fill_floor"] and entry["meets_expiry_floor"]):
                floor_failures.append(f"{venue}|{tf}")
    # Buckets observed in the data but outside the declared grid always block:
    # the promotion policy is only sourced for the declared venues/timeframes.
    for key, c in raw.items():
        if key[0] in BUCKET_VENUES and key[1] in BUCKET_TIMEFRAMES:
            continue
        entry = _entry(c)
        buckets[f"{key[0]}|{key[1]}"] = entry
        floor_failures.append(f"{key[0]}|{key[1]} (outside declared grid)")
    floor_failures = sorted(set(floor_failures))
    if not raw:
        floor_failures = ["no fill rows captured (no bucket has data)"]
    return {
        "floors": {"min_fills": min_fills, "min_expiries": min_expiries},
        "buckets": buckets,
        "global": {
            "promote": not floor_failures,
            "blocked": bool(floor_failures),
            "reasons": ([] if not floor_failures else
                        [f"bucket(s) below floor: {floor_failures}"]
                        if raw else floor_failures),
            "empty_buckets": sorted(set(empty_buckets)),
            "n_buckets_at_floor": sum(
                1 for b in buckets.values()
                if b["has_data"] and b["meets_fill_floor"] and b["meets_expiry_floor"]),
        },
    }


def bucket_gate_view(sample_gate_result: Mapping[str, Any],
                     venue: str, timeframe: str) -> dict:
    """Bucket-scoped view of a sample_gate result for pass_criteria()."""
    key = f"{normalize_venue(venue)}|{timeframe}"
    b = sample_gate_result.get("buckets", {}).get(key)
    if b is None:
        return {"global": {"blocked": True,
                           "reasons": [f"{key}: no bucket entry"]}}
    if not b.get("has_data", False):
        return {"global": {"blocked": True,
                           "reasons": [f"{key}: no data captured"]}}
    if b.get("meets_fill_floor") and b.get("meets_expiry_floor"):
        return {"global": {"blocked": False, "reasons": []}}
    return {"global": {"blocked": True,
                       "reasons": [f"{key}: fills {b['n_filled']}/"
                                  f"{sample_gate_result['floors']['min_fills']}, "
                                  f"expiries {b['n_resolved_expiries']}/"
                                  f"{sample_gate_result['floors']['min_expiries']}"]}}


# -- Trade-level statistics -------------------------------------------------

def honest_fill_pnl_cents(rows_df: pd.DataFrame) -> pd.Series:
    """Per-row NET fee-adjusted PnL in cents (filled rows only)."""
    df = rows_df
    filled = df[df["filled"].astype(bool) & df["pnl_cents"].notna()].copy()
    if filled.empty:
        return pd.Series(dtype="float64")
    fees = fee_cents_series(filled)
    return pd.Series(filled["pnl_cents"].to_numpy(dtype=float)
                     - fees.to_numpy(dtype=float), index=filled.index)


def equity_metrics(net_pnl_cents: Sequence[float],
                   entry_price_cents: Sequence[float]) -> dict:
    """Per-contract risk metrics on a unit-fractional equity curve.

    Each filled contract risks its entry price and receives net PnL; the
    curve compounds 1.0 -> prod(1 + r_i) with r_i = net_pnl_cents_i /
    entry_price_cents_i (r_i >= -1 by construction: you cannot lose more
    than you paid). Drawdown and Sharpe are measured on that curve, which
    is what the Tiered Equity Shield percentages compare against.
    """
    pnl = np.asarray(net_pnl_cents, dtype=float)
    price = np.asarray(entry_price_cents, dtype=float)
    if pnl.size == 0:
        return {"n_trades": 0, "mean_net_pnl_cents": float("nan"),
                "sharpe": 0.0, "calmar": 0.0, "max_dd_pct": 0.0,
                "total_return_pct": 0.0, "final_equity": 1.0,
                "win_rate_pct": 0.0}
    r = np.divide(pnl, np.where(price > 0, price, np.nan))
    r = np.nan_to_num(r, nan=0.0, posinf=0.0, neginf=-1.0)
    r = np.clip(r, -1.0, None)
    curve = np.cumprod(1.0 + r)
    peak = np.maximum.accumulate(np.concatenate(([1.0], curve)))
    dd = (peak[1:] - curve) / np.maximum(peak[1:], 1e-12)
    max_dd_pct = float(dd.max() * 100.0) if dd.size else 0.0
    std = float(np.std(r, ddof=1)) if r.size > 1 else 0.0
    sharpe = float(np.mean(r) / std) if std > 1e-12 else 0.0
    total_return_pct = float((curve[-1] - 1.0) * 100.0)
    calmar = (total_return_pct / 100.0) / max(max_dd_pct / 100.0, 0.01)
    return {
        "n_trades": int(pnl.size),
        "mean_net_pnl_cents": float(np.mean(pnl)),
        "sharpe": sharpe,
        "calmar": float(calmar),
        "max_dd_pct": max_dd_pct,
        "total_return_pct": total_return_pct,
        "final_equity": float(curve[-1]),
        "win_rate_pct": float((pnl > 0).mean() * 100.0),
    }


def trade_level_statistics(rows_df: pd.DataFrame) -> dict:
    """Net fee-adjusted EV + Calmar/Sharpe/max-DD on honest fills, by bucket."""
    df = normalize_fill_frame(rows_df, source="stats")
    out: dict[str, dict] = {}
    for (venue, tf), g in df.groupby(["venue", "timeframe"], dropna=False):
        filled = g[g["filled"].astype(bool) & g["pnl_cents"].notna()]
        if filled.empty:
            out[f"{normalize_venue(venue)}|{tf}"] = equity_metrics([], [])
            continue
        net = honest_fill_pnl_cents(g).reindex(filled.index)
        m = equity_metrics(net.to_numpy(dtype=float),
                           filled["entry_price_cents"].to_numpy(dtype=float))
        for col in ("markout_1s_cents", "markout_5s_cents", "markout_30s_cents",
                    "markout_60s_cents"):
            s = pd.to_numeric(filled[col], errors="coerce").dropna()
            m[f"mean_{col}"] = float(s.mean()) if not s.empty else None
            m[f"positive_frac_{col}"] = float((s > 0).mean()) if not s.empty else None
        m["mean_price_cents"] = float(filled["entry_price_cents"].mean())
        m["ev_cents_per_contract"] = float(
            net.sum() / max(_contracts_series(filled).sum(), 1e-9))
        settled = filled[filled["outcome"].notna()]
        if not settled.empty:
            m["expiry_markout_cents"] = float(
                (settled["outcome"] * 100.0 - settled["entry_price_cents"]).mean())
        else:
            m["expiry_markout_cents"] = None
        out[f"{normalize_venue(venue)}|{tf}"] = m
    return out


# -- Stationary block bootstrap ----------------------------------------------

def geometric_block_lengths(mean_block: float, size,
                             rng: np.random.Generator) -> np.ndarray:
    """Geometric block lengths on {1, 2, ...} with mean = mean_block."""
    return rng.geometric(1.0 / max(float(mean_block), 1.0), size=size)


def _block_index_matrix(n: int, m: int, mean_block: float,
                        rng: np.random.Generator) -> np.ndarray:
    """(m, n) index matrix: m independent stationary block-bootstrap resamples.

    Construction (Politis-Romano 1994): a resample is a concatenation of
    geometric-length runs; run k starts at a uniform index on the circle
    0..n-1, so a run wraps modulo n. Runs are laid end to end until n output
    positions are filled and the last run is truncated at n. mean_block = 1
    degenerates to iid resampling (every run has length 1).

    Runs are drawn at FULL length and only the LAYOUT is cut at n: cutting
    each run's start distribution back to n - mean_block + 1 (the Politis &
    White 2004 moving-block correction) still leaves the O(mean_block/n) mean
    bias of a cut circular resample. This circular layout keeps
    E[replicate mean] = sample mean, which is what an LCB must sit on.
    """
    n = int(n)
    m = int(m)
    if mean_block <= 1.0 or n <= 1:
        return rng.integers(0, n, size=(m, n))
    # Enough runs so every row's concatenated length covers n with slack. The
    # slack scales as sqrt(n / mean_block): the run-sum has sd ~
    # mean_block * sqrt(n_blocks), so this puts the coverage point several sd
    # above n. The guard tops up anyway - a short row would silently drop a
    # replicate and bias the distribution.
    n_blocks = (int(math.ceil(n / mean_block))
                + int(8 * math.sqrt(n / mean_block)) + 16)
    while True:
        lengths = geometric_block_lengths(mean_block, (m, n_blocks), rng)
        starts = rng.integers(0, n, size=(m, n_blocks))
        totals = lengths.sum(axis=1)
        if totals.min() >= n:
            break
        pad = 16
        lengths = np.concatenate([
            lengths, geometric_block_lengths(mean_block, (m, pad), rng)], axis=1)
        starts = np.concatenate([
            starts, rng.integers(0, n, size=(m, pad))], axis=1)
        totals = lengths.sum(axis=1)
        n_blocks += pad
    # Flatten the run layout across all rows; each row keeps its first n
    # output positions (m rows x n columns, ordered).
    row_cum = np.zeros(m, dtype=np.int64)
    np.cumsum(totals[:-1], out=row_cum[1:])
    len_flat = lengths.ravel()
    start_flat = starts.ravel()
    row_base = np.repeat(row_cum, n_blocks)            # per block
    run_off = (np.cumsum(len_flat) - len_flat) - row_base
    total_len = int(totals.sum())
    flat_pos = np.arange(total_len, dtype=np.int64)
    row_of = np.repeat(np.arange(m, dtype=np.int64), totals)
    within_row = flat_pos - row_cum[row_of]
    within_run = within_row - np.repeat(run_off, len_flat)
    flat_idx = (np.repeat(start_flat, len_flat) + within_run) % n
    keep = within_row < n
    return flat_idx[keep].reshape(m, n)


def stationary_block_indices(n: int, mean_block: float,
                              rng: np.random.Generator) -> np.ndarray:
    """One length-n stationary block-bootstrap index array (see above)."""
    if n <= 0:
        return np.empty(0, dtype=np.int64)
    return _block_index_matrix(int(n), 1, mean_block, rng)[0]


def stationary_block_bootstrap(values: Sequence[float], n_boot: int = 10_000,
                               mean_block: float | None = None,
                               seed: int | None = None) -> dict:
    """95% LCB of the mean of trade-level PnL via stationary block bootstrap.

    Geometric block lengths preserve short-range dependence (window
    clustering, shared spot paths) that an iid bootstrap would erase.
    ``mean_block`` defaults to max(4, ceil(sqrt(n))) - shorter than n, so the
    resample stays a mixture of many blocks rather than one long replay.
    Resampling is vectorised and chunked (~2M index cells per chunk), so
    10,000 iterations stay cheap on real fill counts.
    """
    x = np.asarray(values, dtype=float)
    n = x.size
    if n == 0:
        return {"n": 0, "n_boot": 0, "mean_block": None,
                "mean": float("nan"), "lcb95": float("nan"),
                "ucb95": float("nan"), "std": float("nan"),
                "frac_below_zero": float("nan"), "seed": seed}
    if mean_block is None:
        mean_block = max(4.0, float(math.ceil(math.sqrt(n))))
    mean_block = max(float(mean_block), 1.0)
    rng = np.random.default_rng(seed)
    n_boot = int(n_boot)
    est = np.empty(n_boot, dtype=float)
    chunk = max(1, min(n_boot, 2_000_000 // n))
    done = 0
    while done < n_boot:
        m = min(chunk, n_boot - done)
        idx = _block_index_matrix(n, m, mean_block, rng)
        est[done:done + m] = x[idx].mean(axis=1)
        done += m
    return {
        "n": int(n),
        "n_boot": int(n_boot),
        "mean_block": float(mean_block),
        "mean": float(np.mean(x)),
        "boot_mean": float(np.mean(est)),
        "lcb95": float(np.percentile(est, 2.5)),
        "ucb95": float(np.percentile(est, 97.5)),
        "std": float(np.std(est, ddof=1)) if est.size > 1 else 0.0,
        "frac_below_zero": float((est < 0).mean()),
        # mass at or below zero: the one-sided p-value for H1: EV > 0 counts
        # replicates that do not beat zero, so an all-zero PnL band cannot
        # look like a positive edge.
        "frac_nonpositive": float((est <= 0).mean()),
        "seed": seed,
    }


def bootstrap_ev_lcb(rows_df: pd.DataFrame, n_boot: int = 10_000,
                     mean_block: float | None = None,
                     seed: int | None = None) -> dict:
    """Bootstrap the net fee-adjusted EV per contract for one bucket frame.

    Returns the point EV, the 95% LOWER bound in cents per contract, and the
    per-row net PnL used. Takes a single (venue, timeframe) frame; callers
    slice by bucket first.
    """
    net = honest_fill_pnl_cents(rows_df)
    filled = rows_df[rows_df["filled"].astype(bool) & rows_df["pnl_cents"].notna()]
    if net.empty:
        return {"n": 0, "ev_cents_per_contract": float("nan"),
                "lcb95_cents_per_contract": float("nan")}
    boot = stationary_block_bootstrap(net.to_numpy(dtype=float), n_boot=n_boot,
                                      mean_block=mean_block, seed=seed)
    contracts = _contracts_series(filled)
    # pnl_cents is per fill (all contracts); per-contract EV scales it back.
    per_contract = float(net.sum() / max(contracts.sum(), 1e-9))
    boot_per_contract = float(boot["lcb95"] / max(contracts.sum() / len(net), 1e-9))
    return {
        "n": int(net.size),
        "ev_cents_per_contract": per_contract,
        "lcb95_cents_per_contract": boot_per_contract,
        "lcb95_total_cents": boot["lcb95"],
        "boot": boot,
    }


# -- Benjamini-Hochberg FDR -------------------------------------------------

def benjamini_hochberg(p_values: Sequence[float],
                       alpha: float = 0.05) -> dict:
    """BH step-up FDR control; returns per-test reject flags + adjusted p.

    adjusted p_i = min_{j >= i} (n * p_(j) / j), capped at 1 (the standard
    monotone-enforced step-up adjusted p-value).
    """
    p = np.asarray(list(p_values), dtype=float)
    n = p.size
    if n == 0:
        return {"reject": np.zeros(0, dtype=bool),
                "p_adjusted": np.zeros(0, dtype=float),
                "alpha": float(alpha), "n_tests": 0}
    order = np.argsort(p, kind="stable")
    ranked = p[order]
    scaled = ranked * n / np.arange(1, n + 1)
    # running minimum from the largest rank downwards, then cap at 1
    adjusted = np.minimum.accumulate(scaled[::-1])[::-1]
    adjusted = np.minimum(adjusted, 1.0)
    out = np.empty(n, dtype=float)
    out[order] = adjusted
    reject = np.empty(n, dtype=bool)
    reject[order] = ranked <= alpha * np.arange(1, n + 1) / n
    return {"reject": reject, "p_adjusted": out, "alpha": float(alpha),
            "n_tests": int(n)}


# -- Promotion pass criteria ------------------------------------------------

# Default entry sub-bands of the 70-85c maker band, in cents (last band
# inclusive on both edges). A cancellation-threshold sweep passes its own
# band list; the FDR machinery is identical.
DEFAULT_SUBBANDS = ((70, 75), (75, 80), (80, 85))


def subband_bands(rows_df: pd.DataFrame,
                  bands: Sequence[tuple[float, float]] | None = None
                  ) -> list[tuple[str, pd.DataFrame]]:
    """Slice filled rows into entry-price sub-bands (cents, inclusive upper)."""
    bands = list(bands) if bands is not None else list(DEFAULT_SUBBANDS)
    filled = rows_df[rows_df["filled"].astype(bool) & rows_df["pnl_cents"].notna()]
    out: list[tuple[str, pd.DataFrame]] = []
    for lo, hi in bands:
        sub = filled[(filled["entry_price_cents"] >= float(lo))
                     & (filled["entry_price_cents"] <= float(hi))]
        out.append((f"{lo:g}-{hi:g}c", sub))
    return out


def sweep_subbands_with_fdr(rows_df: pd.DataFrame,
                            bands: Sequence[tuple[float, float]] | None = None,
                            n_boot: int = 10_000,
                            mean_block: float | None = None,
                            seed: int | None = None,
                            alpha: float = 0.05) -> dict:
    """Bootstrap every swept sub-band, then Benjamini-Hochberg across them.

    Sweeping sub-bands (70-85c, cancellation thresholds, ...) multiplies the
    number of "is this band positive?" tests, so a per-band p < alpha is a
    p-hacking invitation. Each band gets a one-sided bootstrap p-value
    (fraction of block-bootstrap replicate means at or below zero, with the
    standard +1/+1 correction) and the verdict per band is the BH-adjusted
    one: only a band whose adjusted p survives alpha may be promoted.
    """
    slices = subband_bands(rows_df, bands)
    per_band: list[dict] = []
    for label, sub in slices:
        net = honest_fill_pnl_cents(sub) if not sub.empty else pd.Series(dtype=float)
        if net.empty:
            per_band.append({"band": label, "n": 0, "ev_cents_per_contract": None,
                             "lcb95_cents_per_contract": None, "p_value": 1.0,
                             "boot": None})
            continue
        contracts = _contracts_series(sub)
        per_contract = float(net.sum() / max(contracts.sum(), 1e-9))
        boot = stationary_block_bootstrap(net.to_numpy(dtype=float), n_boot=n_boot,
                                          mean_block=mean_block, seed=seed)
        # one-sided bootstrap p for H1: EV > 0 (mass at/below zero), with the
        # standard +1/+1 correction so an all-positive sweep cannot report 0.
        p_val = (boot["frac_nonpositive"] * n_boot + 1.0) / (n_boot + 1.0)
        per_band.append({
            "band": label, "n": int(net.size),
            "ev_cents_per_contract": per_contract,
            "lcb95_cents_per_contract": float(
                boot["lcb95"] / max(contracts.sum() / len(net), 1e-9)),
            "p_value": float(min(p_val, 1.0)),
            "lcb95_total_cents": boot["lcb95"],
            "boot": boot,
        })
    p_values = [b["p_value"] for b in per_band]
    bh = benjamini_hochberg(p_values, alpha=alpha)
    for band, p_adj, reject in zip(per_band, bh["p_adjusted"], bh["reject"]):
        band["p_adjusted"] = float(p_adj)
        band["fdr_survives"] = bool(reject)
        band["promotable"] = bool(reject and band["ev_cents_per_contract"] is not None
                                  and band["ev_cents_per_contract"] > 0.0
                                  and band["lcb95_cents_per_contract"] is not None
                                  and band["lcb95_cents_per_contract"] > 0.0)
    return {"alpha": float(alpha), "n_boot": int(n_boot), "bands": per_band,
            "bh": bh,
            "n_promotable": sum(1 for b in per_band if b["promotable"]),
            "surviving_bands": [b["band"] for b in per_band if b["fdr_survives"]]}


def pass_criteria(bucket_stats: Mapping[str, Any], sample_gate_result: Mapping[str, Any],
                  lcb95_cents_per_contract: float, markout_30s_cents: float | None,
                  expiry_markout_cents: float | None, max_dd_pct: float,
                  dd_tiers: Sequence[float] = TIERED_EQUITY_SHIELD_DD_PCT) -> dict:
    """Go/No-Go for one parameter set on one bucket.

    All four must hold: LCB95 > $0.00/contract, +30s markout positive, expiry
    markout positive, and max drawdown inside the Tiered Equity Shield
    (-3% / -6% / -10%; -10% is the hard stop, so the worst tier is the limit).
    """
    checks: list[tuple[str, bool, str]] = []

    def add(name: str, ok: bool, detail: str) -> None:
        checks.append((name, bool(ok), detail))

    floor_ok = not sample_gate_result.get("global", {}).get("blocked", True)
    add("sample_floor", floor_ok,
        "bucket floors met" if floor_ok else
        str(sample_gate_result.get("global", {}).get("reasons")))
    lcb = lcb95_cents_per_contract
    add("lcb95_positive", lcb == lcb and lcb > 0.0,
        f"LCB95 = {lcb:.4f} c/contract (need > 0.0000)")
    m30 = markout_30s_cents
    add("markout_30s_positive", m30 is not None and not pd.isna(m30) and m30 > 0,
        f"mean +30s markout = {m30}")
    mexp = expiry_markout_cents
    add("expiry_markout_positive",
        mexp is not None and not pd.isna(mexp) and mexp > 0,
        f"expiry markout = {mexp}")
    dd_limit = abs(float(dd_tiers[-1])) if dd_tiers else 10.0
    dd_ok = max_dd_pct == max_dd_pct and max_dd_pct <= dd_limit
    add("drawdown_within_shield", dd_ok,
        f"max drawdown {max_dd_pct:.2f}% (hard stop at -{dd_limit:.0f}%)")
    ready = all(ok for _, ok, _ in checks)
    return {
        "bucket": bucket_stats,
        "verdict": "GO" if ready else "NO-GO",
        "ready": ready,
        "checks": [{"name": n, "pass": ok, "detail": d} for n, ok, d in checks],
        "reasons": [f"{n}: {d}" for n, ok, d in checks if not ok],
    }


def evaluate_bucket(rows_df: pd.DataFrame, venue: str, timeframe: str,
                    n_boot: int = 10_000, mean_block: float | None = None,
                    seed: int | None = None,
                    min_fills: int = SAMPLE_FLOOR_FILLS,
                    min_expiries: int = SAMPLE_FLOOR_EXPIRIES) -> dict:
    """Full Phase-2 report for one (venue, timeframe) bucket."""
    gate = sample_gate(rows_df, min_fills=min_fills, min_expiries=min_expiries)
    bucket_key = f"{normalize_venue(venue)}|{timeframe}"
    stats = trade_level_statistics(rows_df).get(bucket_key, {})
    sub = rows_df[(rows_df["venue"].map(normalize_venue) == normalize_venue(venue))
                  & (rows_df["timeframe"].astype(str) == str(timeframe))]
    boot = bootstrap_ev_lcb(sub, n_boot=n_boot, mean_block=mean_block, seed=seed)
    criteria = pass_criteria(
        bucket_stats={**stats, "venue": normalize_venue(venue),
                      "timeframe": str(timeframe), **boot},
        sample_gate_result=bucket_gate_view(gate, venue, timeframe),
        lcb95_cents_per_contract=boot.get("lcb95_cents_per_contract",
                                           float("nan")),
        markout_30s_cents=stats.get("mean_markout_30s_cents"),
        expiry_markout_cents=stats.get("expiry_markout_cents"),
        max_dd_pct=stats.get("max_dd_pct", 0.0),
    )
    return {"bucket": bucket_key, "stats": stats, "sample_gate": gate,
            "bootstrap": boot, "criteria": criteria}