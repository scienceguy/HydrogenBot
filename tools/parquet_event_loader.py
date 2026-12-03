from __future__ import annotations

import glob
from pathlib import Path
from typing import Mapping, Sequence

import numpy as np
import pandas as pd

from tools.microstructure_features import L2Snapshot, RollingMicrostructureTracker
from tools.sweep_harness import TradeEvent

# Flexible alias map so heterogeneous Kalshi / Polymarket US Parquet schemas normalize cleanly
DEFAULT_COLUMN_ALIASES: dict[str, tuple[str, ...]] = {
    "timestamp_ms": ("timestamp_ms", "ts_ms", "timestamp", "ts"),
    "venue": ("venue", "exchange", "platform"),
    "market_id": ("market_id", "ticker", "market_ticker", "condition_id"),
    "underlying": ("underlying", "asset", "symbol", "base_asset"),
    "timeframe": ("timeframe", "interval", "window", "expiry_bucket"),
    "spot_price": ("spot_price", "index_price", "underlying_price", "spot"),
    "strike_price": ("strike_price", "strike", "floor_strike", "target_price"),
    "secs_to_expiry": ("secs_to_expiry", "tte_sec", "time_remaining_sec", "remaining_seconds"),
    "outcome": ("outcome", "settlement_yes", "resolved_yes", "result"),
}


def normalize_l2_dataframe(
    df: pd.DataFrame,
    custom_aliases: Mapping[str, Sequence[str]] | None = None,
    default_venue: str = "kalshi",
) -> pd.DataFrame:
    """Normalize heterogeneous Kalshi / Polymarket US L2 Parquet schemas to canonical columns."""
    out = df.copy()
    aliases = {**DEFAULT_COLUMN_ALIASES, **(custom_aliases or {})}

    for canonical, candidates in aliases.items():
        if canonical not in out.columns:
            for cand in candidates:
                if cand in out.columns:
                    out[canonical] = out[cand]
                    break

    if "venue" not in out.columns:
        out["venue"] = default_venue

    # Normalize timestamp_ms if stored in seconds or ISO datetime
    if pd.api.types.is_datetime64_any_dtype(out["timestamp_ms"]):
        out["timestamp_ms"] = (out["timestamp_ms"].astype("int64") // 10**6).astype("int64")
    else:
        ts_num = pd.to_numeric(out["timestamp_ms"], errors="coerce").fillna(0).astype("int64")
        if not ts_num.empty and ts_num.max() < 10**11:
            ts_num = ts_num * 1000
        out["timestamp_ms"] = ts_num

    # Normalize outcome to {0, 1} for YES settlement
    # pandas 3.x stores string columns as `str` dtype, not object, so both
    # string dtypes must take the label-mapping branch.
    if pd.api.types.is_object_dtype(out["outcome"]) or pd.api.types.is_string_dtype(out["outcome"]):
        out["outcome"] = (
            out["outcome"]
            .astype(str)
            .str.upper()
            .isin(("1", "TRUE", "YES", "Y"))
            .astype(int)
        )
    else:
        out["outcome"] = pd.to_numeric(out["outcome"], errors="coerce").fillna(0).astype(int)

    # Map single-level or alternate L2 column names into yes_bid_p1 / yes_ask_p1 if needed
    if "yes_bid_p1" not in out.columns and "bid_prices" not in out.columns:
        for b_cand in ("yes_bid", "best_bid", "bid_price", "bid"):
            if b_cand in out.columns:
                out["yes_bid_p1"] = pd.to_numeric(out[b_cand], errors="coerce")
                break
    if "yes_ask_p1" not in out.columns and "ask_prices" not in out.columns:
        for a_cand in ("yes_ask", "best_ask", "ask_price", "ask"):
            if a_cand in out.columns:
                out["yes_ask_p1"] = pd.to_numeric(out[a_cand], errors="coerce")
                break

    # Convert cents (1..99) to dollars (0.01..0.99) if prices are stored in integer cents
    for col in ("yes_bid_p1", "yes_bid_p2", "yes_bid_p3", "yes_ask_p1", "yes_ask_p2", "yes_ask_p3"):
        if col in out.columns:
            s = pd.to_numeric(out[col], errors="coerce")
            if not s.dropna().empty and s.dropna().max() > 1.0:
                s = s / 100.0
            out[col] = s

    for s_col in ("yes_bid_s1", "yes_ask_s1"):
        if s_col not in out.columns:
            out[s_col] = 50.0

    return out


def _extract_book_levels(row: pd.Series) -> tuple[tuple[float, ...], tuple[float, ...], tuple[float, ...], tuple[float, ...]]:
    """Support both array-typed L2 columns and flattened L1-L3 columns."""
    if "bid_prices" in row and isinstance(row["bid_prices"], (list, tuple, np.ndarray)):
        bp = tuple(float(x) for x in row["bid_prices"][:3])
        bs = tuple(float(x) for x in row["bid_sizes"][:3])
        ap = tuple(float(x) for x in row["ask_prices"][:3])
        asz = tuple(float(x) for x in row["ask_sizes"][:3])
        return bp, bs, ap, asz

    bp_list, bs_list, ap_list, as_list = [], [], [], []
    for lvl in (1, 2, 3):
        bp_key, bs_key = f"yes_bid_p{lvl}", f"yes_bid_s{lvl}"
        ap_key, as_key = f"yes_ask_p{lvl}", f"yes_ask_s{lvl}"
        if bp_key in row and pd.notna(row[bp_key]):
            bp_list.append(float(row[bp_key]))
            bs_list.append(float(row.get(bs_key, 10.0) or 10.0))
        if ap_key in row and pd.notna(row[ap_key]):
            ap_list.append(float(row[ap_key]))
            as_list.append(float(row.get(as_key, 10.0) or 10.0))
    return tuple(bp_list), tuple(bs_list), tuple(ap_list), tuple(as_list)


def load_trade_events_from_parquet(
    parquet_glob: str,
    venue_filter: str | None = None,
    custom_aliases: Mapping[str, Sequence[str]] | None = None,
) -> list[TradeEvent]:
    """Load historical L2 Parquet files, run RollingMicrostructureTracker, and emit dual-side TradeEvents."""
    paths = sorted(glob.glob(parquet_glob, recursive=True))
    if not paths:
        raise FileNotFoundError(f"No Parquet files matched pattern: {parquet_glob}")

    frames = [pd.read_parquet(p) for p in paths]
    raw_df = pd.concat(frames, ignore_index=True)
    df = normalize_l2_dataframe(raw_df, custom_aliases=custom_aliases)

    if venue_filter and "venue" in df.columns:
        df = df[df["venue"].str.lower() == venue_filter.lower()].copy()

    df = df.sort_values(["market_id", "timestamp_ms"]).reset_index(drop=True)
    trackers: dict[str, RollingMicrostructureTracker] = {}
    events: list[TradeEvent] = []

    for row in df.itertuples(index=False):
        r_series = pd.Series(row._asdict())
        mkt_id = str(r_series["market_id"])
        tf = str(r_series["timeframe"])
        tracker = trackers.setdefault(mkt_id, RollingMicrostructureTracker(timeframe=tf))

        bp, bs, ap, asz = _extract_book_levels(r_series)
        if not bp or not ap:
            continue

        snap = L2Snapshot(
            timestamp_ms=int(r_series["timestamp_ms"]),
            bid_prices=bp,
            bid_sizes=bs,
            ask_prices=ap,
            ask_sizes=asz,
            spot_price=float(r_series["spot_price"]),
        )

        # Evaluate both YES and NO favorite candidate sides symmetrically
        yes_maker_cents = int(round(bp[0] * 100.0))
        no_maker_cents = int(round((1.0 - ap[0]) * 100.0))
        yes_won = int(r_series["outcome"])

        for side, price_cents, side_won in (
            ("YES", yes_maker_cents, yes_won),
            ("NO", no_maker_cents, 1 - yes_won),
        ):
            sig = tracker.update_and_extract(
                snap=snap,
                side=side,
                strike_price=float(r_series["strike_price"]),
                secs_to_expiry=float(r_series["secs_to_expiry"]),
            )
            if 65 <= price_cents <= 90:
                events.append(
                    TradeEvent(
                        timestamp=int(r_series["timestamp_ms"] // 1000),
                        market_id=mkt_id,
                        underlying=str(r_series["underlying"]),
                        timeframe=tf,
                        side=side,
                        target_price_cents=price_cents,
                        p_model=sig.p_model,
                        spot_price=float(r_series["spot_price"]),
                        strike_price=float(r_series["strike_price"]),
                        realized_vol_sec=sig.realized_vol_sec,
                        secs_to_expiry=float(r_series["secs_to_expiry"]),
                        vwm_drift=sig.vwm_drift,
                        hurst=sig.hurst,
                        outcome=side_won,
                        obi_l3=sig.obi_l3,
                    )
                )

    events.sort(key=lambda e: e.timestamp)
    return events


def write_sample_l2_parquet(output_path: str | Path, n_markets: int = 24, ticks_per_market: int = 20, seed: int = 42) -> Path:
    """Generate a realistic sample L2 Parquet dataset for schema validation and dry-run testing."""
    rng = np.random.default_rng(seed)
    rows: list[dict] = []
    underlyings = [("BTC", 95000.0), ("ETH", 3400.0), ("SOL", 210.0), ("XRP", 2.35)]
    timeframes = [("5m", 300), ("15m", 900), ("1h", 3600), ("1d", 86400)]

    base_ts_ms = 1_764_720_000_000
    for m in range(n_markets):
        venue = "kalshi" if m % 2 == 0 else "polymarket_us"
        sym, base_spot = underlyings[m % len(underlyings)]
        tf, total_sec = timeframes[m % len(timeframes)]
        fav_yes = (m % 2 == 0)
        strike = base_spot * (0.996 if fav_yes else 1.004)
        spot = base_spot
        yes_won = 1 if (fav_yes and rng.random() < 0.87) or (not fav_yes and rng.random() > 0.87) else 0

        for t in range(ticks_per_market):
            spot *= float(np.exp(rng.normal(0.0, 0.00025)))
            tte = max(30.0, total_sec * (1.0 - (t / (ticks_per_market + 2))))
            yes_bid = float(np.clip(0.77 + rng.normal(0, 0.025) if fav_yes else 0.21 + rng.normal(0, 0.025), 0.05, 0.94))
            yes_ask = round(min(0.98, yes_bid + 0.02), 2)
            yes_bid = round(yes_bid, 2)
            rows.append(
                {
                    "timestamp_ms": base_ts_ms + (m * 60_000) + (t * 1_500),
                    "venue": venue,
                    "market_id": f"{venue[:3].upper()}-{sym}-{tf}-{m:03d}",
                    "underlying": sym,
                    "timeframe": tf,
                    "yes_bid_p1": yes_bid,
                    "yes_bid_s1": float(rng.integers(25, 180)),
                    "yes_bid_p2": round(max(0.01, yes_bid - 0.01), 2),
                    "yes_bid_s2": float(rng.integers(40, 250)),
                    "yes_ask_p1": yes_ask,
                    "yes_ask_s1": float(rng.integers(25, 180)),
                    "yes_ask_p2": round(min(0.99, yes_ask + 0.01), 2),
                    "yes_ask_s2": float(rng.integers(40, 250)),
                    "spot_price": round(spot, 4),
                    "strike_price": round(strike, 4),
                    "secs_to_expiry": round(tte, 1),
                    "outcome": yes_won,
                }
            )

    out_file = Path(output_path)
    out_file.parent.mkdir(parents=True, exist_ok=True)
    pd.DataFrame(rows).to_parquet(out_file, index=False)
    return out_file
