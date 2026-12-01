#!/usr/bin/env python3
"""Enrich HF Kalshi 15m parquet with contemporaneous spot & sigma_per_min.

Downloads the HF parquet for each day (reusing the dryrun cache), fetches
1-minute spot candles from Coinbase Exchange with Kraken's public ticker as
the fallback spot source, and backward-asof joins spot to each HF row at or
before its minute timestamp (zero look-ahead bias). Missing minutes are
forward-filled so a missed Coinbase minute never leaves a row unpriced.

Output: one enriched parquet per day under ENRICHED_DIR
(default $TMPDIR/enriched, alongside the HF cache), named
quote_history_{day}.enriched.parquet. All original columns are preserved and
``spot`` (USD) and ``sigma_per_min`` (per-minute log vol) are added.

Assets: BTC, ETH, SOL, XRP, DOGE (from the parquet `coin` column).

USAGE:
  python scripts/enrich_spot.py --days 2026-09-29 2026-09-30 ...
"""
import argparse
import logging
import math
import os
import sys
from datetime import datetime, timezone, timedelta
from pathlib import Path

import pandas as pd
import requests

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

log = logging.getLogger("enrich_spot")
logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")

HF_REPO = "papylove/kalshi-15m-data"
SCRATCH = Path(os.environ.get("TMPDIR") or "/tmp/opencode")
HF_CACHE = SCRATCH / "hf_cache"
ENRICHED_DIR = Path(os.environ.get("ENRICHED_DIR") or SCRATCH / "enriched")

# Coins the GBM model needs spot for (parquet `coin` matches these directly).
COINS = ("BTC", "ETH", "SOL", "XRP", "DOGE")
COINBASE_PRODUCT = {"BTC": "BTC-USD", "ETH": "ETH-USD", "SOL": "SOL-USD",
                    "XRP": "XRP-USD", "DOGE": "DOGE-USD"}
# Kraken fallback pairs (traditional pair names, e.g. XBTUSD for BTC).
KRAKEN_PAIR = {"BTC": "XBTUSD", "ETH": "ETHUSD", "SOL": "SOLUSD",
               "XRP": "XRPUSD", "DOGE": "XDGUSD"}

# Coinbase Exchange caps 1-min (granularity=60) candles at 300 per request
# (= 5 hours), so a day is fetched in 5-hour chunks.
CHUNK_HOURS = 5
CHUNK_SECONDS = CHUNK_HOURS * 3600


def _cache_path(day: str) -> Path:
    return HF_CACHE / f"quote_history_{day}.parquet"


def load_hf_day(day: str) -> pd.DataFrame:
    """Load a day's HF parquet, downloading to the dryrun cache if needed."""
    from huggingface_hub import hf_hub_download
    local = _cache_path(day)
    HF_CACHE.mkdir(parents=True, exist_ok=True)
    if not local.exists():
        src = hf_hub_download(repo_id=HF_REPO,
                              filename=f"quote_history/{day}.parquet",
                              repo_type="dataset")
        local.write_bytes(Path(src).read_bytes())
    return pd.read_parquet(local)


def fetch_coinbase_candles(product: str, start_s: int, end_s: int) -> pd.DataFrame:
    """Fetch 1-minute Coinbase candles for [start_s, end_s) in chunks."""
    frames = []
    cursor = start_s
    while cursor < end_s:
        chunk_end = min(cursor + CHUNK_SECONDS, end_s)
        params = {
            "start": datetime.fromtimestamp(cursor, tz=timezone.utc).isoformat(),
            "end": datetime.fromtimestamp(chunk_end, tz=timezone.utc).isoformat(),
            "granularity": 60,
        }
        try:
            r = requests.get(
                f"https://api.exchange.coinbase.com/products/{product}/candles",
                params=params, timeout=30)
            r.raise_for_status()
        except Exception as e:
            log.warning("candles %s %s-%s failed: %s", product, cursor, chunk_end, e)
            cursor = chunk_end
            continue
        data = r.json()
        if not isinstance(data, list) or not data:
            cursor = chunk_end
            continue
        df = pd.DataFrame(data, columns=["ts", "low", "high", "open", "close", "volume"])
        frames.append(df)
        cursor = chunk_end
    if not frames:
        return pd.DataFrame(columns=["ts", "close"])
    out = pd.concat(frames, ignore_index=True)
    out["ts"] = out["ts"].astype("int64")
    out["close"] = pd.to_numeric(out["close"], errors="coerce")
    return out.dropna(subset=["close"]).drop_duplicates("ts").sort_values("ts")


def fetch_kraken_price(coin: str) -> float | None:
    """Last trade price from Kraken's public ticker (fallback spot source).

    Kraken keys the result by asset-pair name (XXBTZUSD ...) with the
    tradable pair in ``altname``; ``c`` is [last trade price, volume].
    Never synthesises a price: returns None and logs when Kraken is
    unreachable or the pair is missing.
    """
    pair = KRAKEN_PAIR.get(coin)
    if not pair:
        return None
    try:
        r = requests.get("https://api.kraken.com/0/public/Ticker",
                         params={"pair": pair}, timeout=30)
        r.raise_for_status()
        data = r.json()
        if data.get("error"):
            log.warning("kraken %s (%s) API error: %s", coin, pair, data["error"])
            return None
        result = data.get("result") or {}
        # Kraken keys each ticker by its canonical asset-pair name
        # (e.g. requesting XBTUSD returns key XXBTZUSD); altname/wsname are
        # null when a specific pair is requested, so match on any returned
        # entry for the pair we asked for.
        for info in result.values():
            if isinstance(info, dict) and info.get("c"):
                return float(info["c"][0])
        log.warning("kraken %s (%s): no ticker in result keys %s",
                    coin, pair, list(result.keys()))
    except Exception as e:
        log.warning("kraken %s (%s) failed: %s", coin, pair, e)
    return None


def _sigma(close: pd.Series) -> pd.Series:
    """Per-minute log-vol: rolling 60-min std of log returns, filled."""
    logret = (close / close.shift(1)).apply(
        lambda v: math.log(v) if v and v > 0 else float("nan"))
    sigma = logret.rolling(60, min_periods=1).std()
    sigma = sigma.ffill().bfill()
    if sigma.isna().all():
        sigma = pd.Series(0.0, index=close.index)
    return sigma.fillna(0.0)


def enrich_day(day: str) -> pd.DataFrame:
    df = load_hf_day(day)
    df = df.copy()
    df["spot"] = 0.0
    df["sigma_per_min"] = 0.0

    # Row timestamp: minute m covers [open_ts + (m-1)*60, ...); asof keys at
    # that minute's start so spot is always at-or-before the row (no look-ahead).
    df["_row_ts"] = df["open_ts"].astype("int64") + (df["minute"].astype("int64") - 1) * 60

    day_start = int(datetime.strptime(day, "%Y-%m-%d")
                    .replace(tzinfo=timezone.utc).timestamp())
    day_end = day_start + 86400

    for coin in COINS:
        sub = df[df["coin"] == coin]
        if sub.empty:
            continue
        product = COINBASE_PRODUCT[coin]
        candles = fetch_coinbase_candles(product, day_start, day_end)
        if candles.empty:
            kraken = fetch_kraken_price(coin)
            if kraken is None:
                log.warning("no spot source for %s on %s", coin, day)
                continue
            log.warning("%s %s: no Coinbase candles - using Kraken last price %.2f for the whole day",
                        coin, day, kraken)
            candles = pd.DataFrame({"ts": range(day_start, day_end, 60),
                                    "close": kraken})
        else:
            # Forward-fill every minute of the day so a missed Coinbase minute
            # never leaves a row unpriced (zero look-ahead: only past prices
            # are carried forward). Minutes before the first candle fall back
            # to Kraken's last price; with neither source they stay unpriced.
            full = pd.DataFrame({"ts": range(day_start, day_end, 60)})
            candles = full.merge(candles[["ts", "close"]], on="ts",
                                 how="left").sort_values("ts")
            candles["close"] = candles["close"].ffill()
            missing = candles["close"].isna()
            if missing.any():
                kraken = fetch_kraken_price(coin)
                if kraken is not None:
                    candles.loc[missing, "close"] = kraken
                    log.warning("%s %s: %d leading minutes filled from Kraken %.2f",
                                coin, day, int(missing.sum()), kraken)
                else:
                    log.warning("%s %s: %d leading minutes have no spot",
                                coin, day, int(missing.sum()))
        candles = candles.copy()
        candles["sigma_per_min"] = _sigma(candles["close"])
        right = candles[["ts", "close", "sigma_per_min"]].copy()
        right.columns = ["ts", "spot", "sigma_per_min"]
        right = right.sort_values("ts")

        sub_idx = sub.index
        left = sub[["_row_ts"]].copy()
        left["_pos"] = range(len(left))
        left = left.sort_values("_row_ts")
        m = pd.merge_asof(left, right, left_on="_row_ts", right_on="ts",
                          direction="backward")
        m = m.sort_values("_pos")
        df.loc[sub_idx, "spot"] = m["spot"].fillna(0.0).values
        df.loc[sub_idx, "sigma_per_min"] = m["sigma_per_min"].fillna(0.0).values

    df = df.drop(columns=["_row_ts"])
    return df


def main():
    global ENRICHED_DIR, COINS
    ap = argparse.ArgumentParser()
    ap.add_argument("--days", nargs="+", required=True)
    ap.add_argument("--coins", nargs="+", default=list(COINS),
                    help="Coins to enrich (default: %(default)s)")
    ap.add_argument("--out-dir", default=str(ENRICHED_DIR))
    args = ap.parse_args()

    ENRICHED_DIR = Path(args.out_dir)
    COINS = tuple(c.upper() for c in args.coins)
    ENRICHED_DIR.mkdir(parents=True, exist_ok=True)

    for day in args.days:
        try:
            out = enrich_day(day)
            out_path = ENRICHED_DIR / f"quote_history_{day}.enriched.parquet"
            out.to_parquet(out_path, index=False)
            model_rows = out[out["coin"].isin(COINS)]
            n_model = len(model_rows)
            n_spot = int((model_rows["spot"] > 0).sum())
            pct = 100.0 * n_spot / n_model if n_model else 0.0
            print(f"{day}: {len(out)} rows, spot>0 for {n_spot}/{n_model} "
                  f"model-coin rows ({pct:.1f}%) -> {out_path}")
        except Exception as e:
            log.error("failed to enrich %s: %s", day, e)
            return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
