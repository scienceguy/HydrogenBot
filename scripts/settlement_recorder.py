#!/usr/bin/env python3
"""Record read-only KXBTC15M/KXETH15M quotes and their settlement index reads."""
import argparse
import json
import logging
import os
import sys
import time
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from kalshi_client import KalshiClient
from kalshi_ws import KalshiWebSocket

OUT_DIR = Path("/tmp/opencode/collected/settlement")
# One (Kalshi series, CF Benchmarks index) tuple per captured coin, so every row
# pairs its quote with the index that series settles against: BTC -> BRTI,
# ETH -> ETHUSD_RTI. Row fields are identical for both coins.
SERIES_COINS = (
    ("KXBTC15M", "BRTI"),
    ("KXETH15M", "ETHUSD_RTI"),
)
INDEX_ID = "BRTI"
log = logging.getLogger(__name__)


def _close_ts(market):
    value = market.get("close_time")
    if not value:
        return None
    return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()


def _active_markets(client, now):
    active = []
    for series, _index_id in SERIES_COINS:
        markets = client.get_markets(series_ticker=series, status="open",
                                     limit=100)
        for market in markets:
            close_ts = _close_ts(market)
            if market.get("ticker") and close_ts is not None and \
                    0 <= close_ts - now <= 15.5 * 60:
                active.append(market)
    return active


def _index_id_for(ticker):
    """The settlement index a ticker settles against; BTC keeps BRTI."""
    for series, index_id in SERIES_COINS:
        if ticker.startswith(series):
            return index_id
    return INDEX_ID


def make_row(ws, market, recv_ts=None):
    """Build one row without substituting values that never arrived."""
    ticker = market["ticker"]
    quote = ws.get_ticker(ticker)
    index_id = _index_id_for(ticker)
    brti_value, brti_age = ws.get_cfb_with_age(index_id)
    averages = ws.get_cfb_averages(index_id)
    no_bid = quote.no_bid if quote else None
    no_ask = quote.no_ask if quote else None
    # Match trader.py: Kalshi ticker frames carry YES; NO is its exact complement.
    if quote and no_bid is None and quote.yes_ask is not None:
        no_bid = round(1.0 - float(quote.yes_ask), 4)
    if quote and no_ask is None and quote.yes_bid is not None:
        no_ask = round(1.0 - float(quote.yes_bid), 4)
    return {
        "recv_ts": time.time() if recv_ts is None else recv_ts,
        "record_type": "settlement" if market.get("result") else "quote",
        "ticker": ticker,
        "close_ts": _close_ts(market),
        "yes_bid": quote.yes_bid if quote else None,
        "yes_ask": quote.yes_ask if quote else None,
        "no_bid": no_bid,
        "no_ask": no_ask,
        "brti_value": brti_value,
        "brti_age": brti_age,
        "avg_60s_data": averages.get("avg_60s_data"),
        "last_60s_windowed_average_15min": averages.get(
            "last_60s_windowed_average_15min"),
        "result": market.get("result") or None,
        "expiration_value": market.get("expiration_value"),
    }


def _trade_number(msg, keys):
    """First parseable numeric field; yes_price is cents, the rest as-is."""
    for key, scale in keys:
        value = msg.get(key)
        if value is None:
            continue
        try:
            return round(float(value) * scale, 6)
        except (TypeError, ValueError):
            continue
    return None


def _on_trade(msg):
    """Append one real venue trade print; unparseable prices are marked, never fatal."""
    price = _trade_number(msg, (
        ("price", 1.0), ("yes_price_dollars", 1.0), ("px", 1.0),
        ("yes_price", 0.01),
    ))
    size = _trade_number(msg, (("size", 1.0), ("count", 1.0), ("count_fp", 1.0)))
    try:
        row = {
            "recv_ts": time.time(),
            "record_type": "trade",
            "ticker": msg.get("market_ticker") or msg.get("ticker"),
            "trade_id": msg.get("trade_id") or msg.get("id"),
            "price": price,
            "size": size,
            "side": msg.get("side") or msg.get("taker_side"),
            "ts": msg.get("ts") or msg.get("timestamp"),
        }
        if price is None:
            row["parse_error"] = "price"
        append_row(_output_path(time.time()), row)
    except Exception as exc:
        log.warning("trade row write failed: %s", exc)


ROLL_BYTES = int(os.environ.get("SETTLEMENT_ROLL_MB", "200")) * 1024 * 1024
ROLL_CHECK_S = 5.0
_last_roll_check = 0.0


def _roll_and_retain(path):
    """Rotate at the cap and hand the cold segment to retention - the depth
    recorder's proven pattern (485f464): a full disk must never kill the
    settlement tape, and the tape must not grow unbounded (Gamma measured
    1.90 GB/day with no roll, an ENOSPC in ~5.7 days at the 2026-12-04 rate)."""
    try:
        if os.path.getsize(path) < ROLL_BYTES:
            return
        for i in range(5, 0, -1):
            src, dst = "%s.%d" % (path, i), "%s.%d" % (path, i + 1)
            if os.path.exists(src):
                os.replace(src, dst)
        os.replace(str(path), str(path) + ".1")
        import recorder_retention
        recorder_retention.retain_async(str(path), log=lambda m: log.warning(m))
    except OSError as exc:
        # Loud, never fatal: the row is already on disk and the tape survives.
        log.warning("SETTLEMENT_ROLL_FAIL path=%s err=%r", path, exc)


def append_row(path, row):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(row, separators=(",", ":")) + "\n")
    global _last_roll_check
    now = time.time()
    if now - _last_roll_check >= ROLL_CHECK_S:
        _last_roll_check = now
        _roll_and_retain(path)


def _output_path(now):
    day = datetime.fromtimestamp(now, tz=timezone.utc).date().isoformat()
    return OUT_DIR / (day + ".jsonl")


def contested_summary(asks):
    values = [float(ask) for ask in asks if ask is not None]
    return {
        "yes_ask_min": min(values) if values else None,
        "yes_ask_max": max(values) if values else None,
        "seconds_5c_95c": sum(0.05 <= ask <= 0.95 for ask in values),
    }


def record(client, ws, minutes=20.0, once=False, startup_seconds=10.0):
    markets = {m["ticker"]: m for m in _active_markets(client, time.time())}
    ws.subscribe_ticker(list(markets))
    ws.subscribe_trade(list(markets))
    ws.set_trade_callback(_on_trade)
    log.info("Ticker subscription sent for active markets: %s", sorted(markets))
    ws.subscribe_cfb_value([index_id for _, index_id in SERIES_COINS])
    ws.subscribe_cfb_value_5hz([index_id for _, index_id in SERIES_COINS])
    ws.start()
    deadline = time.time() + minutes * 60
    next_discovery = time.time() + 30
    next_settlement_poll = time.time() + 15
    final_minute_ts = defaultdict(list)
    final_minute_asks = defaultdict(list)
    summarized = set()
    settled = set()
    rows = 0
    try:
        if once:
            end = time.time() + startup_seconds
            while time.time() < end and ws.get_cfb_value(INDEX_ID) is None:
                time.sleep(0.1)
        while once or time.time() < deadline:
            now = time.time()
            if not once and now >= next_discovery:
                try:
                    fresh = _active_markets(client, now)
                    new = [m["ticker"] for m in fresh if m["ticker"] not in markets]
                    markets.update({m["ticker"]: m for m in fresh})
                    if new:
                        ws.subscribe_ticker(new)
                        ws.subscribe_trade(new)
                        log.info("Ticker subscription sent for new active window: %s", new)
                except Exception as exc:
                    log.error("Market discovery failed: %s", exc)
                next_discovery = now + 30

            for ticker, market in list(markets.items()):
                close_ts = market.get("close_ts") or _close_ts(market)
                if ticker in settled or (close_ts is not None and now > close_ts):
                    continue
                row = make_row(ws, market, recv_ts=now)
                append_row(_output_path(now), row)
                rows += 1
                if close_ts is not None and close_ts - 60 <= now <= close_ts:
                    final_minute_ts[ticker].append(now)
                    final_minute_asks[ticker].append(row["yes_ask"])
            if once:
                break

            for ticker, stamps in final_minute_ts.items():
                close_ts = _close_ts(markets[ticker])
                if ticker not in summarized and close_ts is not None and now > close_ts:
                    stats = contested_summary(final_minute_asks[ticker])
                    log.info(
                        "Final minute %s: yes_ask_min=%s yes_ask_max=%s "
                        "seconds_5c_95c=%d rows=%d",
                        ticker, stats["yes_ask_min"], stats["yes_ask_max"],
                        stats["seconds_5c_95c"], len(stamps),
                    )
                    summarized.add(ticker)

            if now >= next_settlement_poll:
                for ticker, market in markets.items():
                    close_ts = _close_ts(market)
                    if ticker in settled or close_ts is None or now < close_ts + 5:
                        continue
                    try:
                        official = client.get_market(ticker, timeout=10)
                        if official.get("result"):
                            settled_market = {**market, **official}
                            append_row(_output_path(time.time()),
                                       make_row(ws, settled_market))
                            rows += 1
                            settled.add(ticker)
                            log.info("Settlement recorded for %s", ticker)
                    except Exception as exc:
                        log.error("Settlement fetch failed for %s: %s", ticker, exc)
                next_settlement_poll = now + 15
            time.sleep(max(0.0, 1.0 - (time.time() - now)))
    finally:
        ws.stop()
    return {"rows": rows, "markets": len(markets), "settled": len(settled),
            "final_minute_rows": sum(map(len, final_minute_ts.values()))}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--minutes", type=float, default=20.0)
    parser.add_argument("--once", action="store_true",
                        help="Wait briefly for the feed, then write one snapshot")
    parser.add_argument("--startup-seconds", type=float, default=10.0)
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    stats = record(KalshiClient(), KalshiWebSocket(), minutes=args.minutes,
                   once=args.once, startup_seconds=args.startup_seconds)
    print(json.dumps(stats, sort_keys=True))


if __name__ == "__main__":
    main()
