#!/usr/bin/env python3
# EVIDENCE-PLANE RECORDER OF RECORD - perps forward carry basis, DRY ONLY.
#
# This tracked file is the version of record: it is reviewed, gated and
# versioned. The long-running capture launches from
# /tmp/opencode/perps_forward_recorder.py, which is now a delegation shim
# that runpy-executes this file (same PID, argv, env; the wrapper sets
# cwd=/tmp/opencode/HydrogenBot and PYTHONPATH=/tmp/opencode/HydrogenBot).
# The retention hook inside __roll__ (import recorder_retention /
# recorder_retention.retain(path)) is part of the recorded behaviour as of
# de76f6d, not an optional add-on.
"""Perps forward evidence recorder - DRY ONLY, no orders. Alpha lane 2026-12-03.

Records KXBTCPERP funding / orderbook BBO and Coinbase BTC spot every 60s.
Scale: 1 perp contract = 0.0001 BTC, so perp_usd = price * 10000
(verified on 545 historical funding rows: mean mark*10000/spot = 1.00012).
Sign convention verified on 545 rows: funding_rate > 0 means longs pay shorts
(short receives); mean perp premium +6.6bp when rate>0 vs -22bp when rate<0.
Funding interval is 8h (3/day), so annualization factor = 365*3 = 1095
(sum of rates over 545 rows = 4.636% -> *1095/545 = 9.31% ann, matches the
accepted +9.3% short-carry figure).
"""
import datetime
import json
import os

ROLL_BYTES = int(os.environ.get('RECORDER_ROLL_MB', '400')) * 1024 * 1024

def __roll__(path: str) -> None:
    """Rotate at the configured cap: path -> path.1, so a full disk never
    kills the recorder again (reviewer condition C3 / 2026-12-03 ENOSPC)."""
    try:
        if os.path.getsize(path) >= ROLL_BYTES:
            for i in range(5, 0, -1):
                src, dst = f"{path}.{i}", f"{path}.{i + 1}"
                if os.path.exists(src):
                    os.replace(src, dst)
            os.replace(path, path + ".1")
            # AUDIT 11 (Delta, 2026-12-04): off the event loop. retain_async
            # touches only the COLD path.1 whose handle was closed above, so
            # the active file never waits for a compression.
            import recorder_retention
            recorder_retention.retain_async(path, log=log)
    except OSError:
        pass
import time
import urllib.request

OUT = "/tmp/opencode/collected/perps/forward/perps_forward_20261203.jsonl"
PIDF = "/tmp/opencode/collected/perps/forward/recorder.pid"
LOG = "/tmp/opencode/collected/perps/forward/recorder.log"
FUND_URL = ("https://api.elections.kalshi.com/trade-api/v2/margin/"
            "funding_rates/historical?ticker=KXBTCPERP")
OB_URL = ("https://api.elections.kalshi.com/trade-api/v2/margin/"
          "markets/KXBTCPERP/orderbook")
SPOT_URL = "https://api.coinbase.com/v2/prices/BTC-USD/spot"
SCALE = 10000.0  # 1 contract = 0.0001 BTC (see docstring)
ANN_FACTOR_DEFAULT = 1095.0  # 365 * 3 funding events/day (8h interval)


def get_json(url):
    req = urllib.request.Request(url, headers={
        "User-Agent": "perps-forward-recorder/1.0", "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=15) as r:
        return json.loads(r.read().decode("utf-8"))


def log(msg):
    with open(LOG, "a") as f:
        f.write(time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()) + " " + msg + "\n")


def bbo(ob):
    bids = [float(x[0]) for x in ob.get("bids", [])]
    asks = [float(x[0]) for x in ob.get("asks", [])]
    return (max(bids) if bids else None, min(asks) if asks else None)


def fts(s):
    return datetime.datetime.strptime(
        s, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=datetime.timezone.utc).timestamp()


def annualization_factor(rows):
    # infer funding interval from the two newest rows; fall back to 1095
    try:
        gap = fts(rows[0]["funding_time"]) - fts(rows[1]["funding_time"])
        if gap > 0:
            return 365.0 * 86400.0 / gap
    except Exception:
        pass
    return ANN_FACTOR_DEFAULT


def main():
    # The output directory must exist BEFORE the pid write: the pid file lives
    # inside it, so the old order crashed on a fresh host with FileNotFoundError
    # on recorder.pid while the script itself was otherwise correct.
    os.makedirs(os.path.dirname(OUT), exist_ok=True)
    with open(PIDF, "w") as f:
        f.write(str(os.getpid()) + "\n")
    log("recorder started pid=%d out=%s" % (os.getpid(), OUT))
    seen = set()
    start_ts = time.time()
    cum_carry = 0.0  # sum of funding_rate over rows settled since recorder start; short receives positive
    last_funding_time = None
    cycle = 0
    while True:
        cycle += 1
        recv_ts = time.time()
        rec = {"recv_ts": recv_ts, "cycle": cycle}
        ok = []
        # funding
        try:
            rows = get_json(FUND_URL)["funding_rates"]
            if rows:
                latest = rows[0]
                rec["funding_latest"] = {
                    "funding_time": latest["funding_time"],
                    "funding_rate": latest["funding_rate"],
                    "mark_price": latest["mark_price"],
                }
                last_funding_time = latest["funding_time"]
                af = annualization_factor(rows)
                rec["annualized_funding_rate"] = latest["funding_rate"] * af
                rec["annualization_factor"] = af
                for r in rows[:20]:  # dedupe only the newest slice
                    t = r["funding_time"]
                    if t not in seen:
                        seen.add(t)
                        if fts(t) >= start_ts - 60:
                            cum_carry += r["funding_rate"]
                ok.append("funding")
        except Exception as e:
            log("funding pull failed: %r" % (e,))
        # orderbook
        try:
            bid, ask = bbo(get_json(OB_URL)["orderbook"])
            rec["perp_bid"], rec["perp_ask"] = bid, ask
            if bid is not None and ask is not None:
                rec["perp_mid"] = (bid + ask) / 2.0
            ok.append("orderbook")
        except Exception as e:
            log("orderbook pull failed: %r" % (e,))
        # coinbase spot
        try:
            rec["spot"] = float(get_json(SPOT_URL)["data"]["amount"])
            ok.append("spot")
        except Exception as e:
            log("spot pull failed: %r" % (e,))
        # basis only when both sides present in USD scale; never fabricate
        try:
            if rec.get("perp_mid") is not None and rec.get("spot"):
                rec["basis"] = (rec["perp_mid"] * SCALE - rec["spot"]) / rec["spot"]
        except Exception as e:
            log("basis calc failed: %r" % (e,))
        rec["cum_short_carry"] = cum_carry
        try:
            __roll__(OUT)
            with open(OUT, "a") as f:
                f.write(json.dumps(rec, separators=(",", ":")) + "\n")
        except Exception as e:
            log("write failed: %r" % (e,))
        log("cycle %d pulls_ok=%s last_funding_time=%s cum_short_carry=%.8f ann_rate_now=%.6f"
            % (cycle, "+".join(ok) or "none", last_funding_time, cum_carry,
               rec.get("annualized_funding_rate") or 0.0))
        time.sleep(60)


if __name__ == "__main__":
    main()
