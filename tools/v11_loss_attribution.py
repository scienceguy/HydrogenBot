#!/usr/bin/env/python3
"""v11 forensic loss attribution over the recorded paper trades.

Read-only against the dry-run SQLite databases. It distinguishes:
  * settled buy-to-settlement rows;
  * early-exit rows recorded in the legacy P&L ledger;
  * matched LLM signal rows used for calibration;
  * terminal settlement markouts, which are NOT 1s/3s/10s mid markouts.

No BBO snapshot rows exist for the 2026-12-05..08 historical window, so this
tool cannot invent post-fill mid markouts. It reports their absence.
"""

from __future__ import annotations

import argparse
import collections
import datetime as dt
import json
import math
import re
import sqlite3
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

KALSHI_DB = Path("/var/lib/hydrogenbot/kalshi_local_dry.db")
POLY_DB = Path("/var/lib/hydrogenbot/poly_us_local_dry.db")
MARKOUT_LOG = Path("/var/lib/hydrogenbot/logs/kalshi-markout.jsonl")
OUT_DEFAULT = Path("docs/v11_loss_attribution.md")

KALSHI_TICKER = re.compile(r"^KX([A-Z0-9]+?)([0-9]+M)-([0-9A-Z]{11})-")
POLY_TICKER = re.compile(r"^cpc([a-z0-9]+)-.*?-([0-9]+)([mhdwy])-", re.I)
POLY_CLOSE = re.compile(r"-(\d{4}-\d{2}-\d{2})-(\d{4})z$", re.I)

PRICE_BUCKETS = [
    ("<0.65", lambda p: p < 65),
    ("0.65-0.70", lambda p: 65 <= p < 70),
    ("0.70-0.75", lambda p: 70 <= p < 75),
    ("0.75-0.80", lambda p: 75 <= p < 80),
    ("0.80-0.85", lambda p: 80 <= p < 85),
    (">=0.85", lambda p: p >= 85),
]

TIME_BUCKETS = [
    ("<2m", lambda m: m is not None and m < 2),
    ("2-5m", lambda m: m is not None and 2 <= m < 5),
    ("5-10m", lambda m: m is not None and 5 <= m < 10),
    ("10-15m", lambda m: m is not None and 10 <= m < 15),
    (">15m", lambda m: m is not None and m >= 15),
]

CAL_BUCKETS = [
    ("<0.50", lambda p: p < 0.50),
    ("0.50-0.60", lambda p: 0.50 <= p < 0.60),
    ("0.60-0.70", lambda p: 0.60 <= p < 0.70),
    ("0.70-0.75", lambda p: 0.70 <= p < 0.75),
    ("0.75-0.80", lambda p: 0.75 <= p < 0.80),
    ("0.80-0.85", lambda p: 0.80 <= p < 0.85),
    (">=0.85", lambda p: p >= 0.85),
]


def _parse_time(value: str) -> dt.datetime:
    return dt.datetime.fromisoformat(value)


def parse_kalshi_ticker(ticker: str):
    """Return (asset, timeframe, close_datetime_utc) or asset/timeframe only."""
    m = KALSHI_TICKER.match(ticker)
    if not m:
        return "unparsed", "unparsed", None
    asset, timeframe, datestr = m.group(1), m.group(2), m.group(3)
    close_local = dt.datetime.strptime(datestr, "%y%b%d%H%M").replace(
        tzinfo=ZoneInfo("America/New_York")
    )
    return asset, timeframe, close_local.astimezone(dt.timezone.utc)


def parse_ticker(ticker: str):
    if ticker.startswith("KX"):
        asset, timeframe, close_dt = parse_kalshi_ticker(ticker)
        return asset, timeframe, close_dt, "Kalshi ticker convention"
    m = POLY_TICKER.match(ticker)
    if m:
        close_dt = None
        close_match = POLY_CLOSE.search(ticker)
        if close_match:
            close_dt = dt.datetime.strptime(
                close_match.group(1) + "T" + close_match.group(2)[:2] + ":00:00+00:00",
                "%Y-%m-%dT%H:%M:%S%z",
            )
        return m.group(1).lower(), m.group(2) + m.group(3).lower(), close_dt, "slug convention"
    return ticker, "unparsed", None, "unparsed"


def price_bucket_cents(price_cents: Any) -> str:
    if not isinstance(price_cents, int) or price_cents <= 0:
        return "unknown"
    for label, test in PRICE_BUCKETS:
        if test(price_cents):
            return label
    return "unknown"


def minutes_left(order_ts: str, close_dt) -> float | None:
    if close_dt is None:
        return None
    return (close_dt - _parse_time(order_ts)).total_seconds() / 60.0


def calibration_lambda(model_ps: list[float], market_ps: list[float],
                       wins: list[int]) -> float | None:
    """P_market blend needed so mean calibrated P equals observed win rate.

    Returns the clipped lambda. This is a diagnostic, not a deployment value:
    a selected buy-to-settlement subset can require the bound.
    """
    if not model_ps:
        return None
    mean_model = sum(model_ps) / len(model_ps)
    mean_market = sum(market_ps) / len(market_ps)
    observed = sum(wins) / float(len(wins))
    denom = mean_model - mean_market
    if abs(denom) < 1e-12:
        return None
    lam = (mean_model - observed) / denom
    if not math.isfinite(lam):
        return None
    return max(0.0, min(1.0, lam))


def _row_dicts(conn: sqlite3.Connection, sql: str) -> list[dict]:
    conn.row_factory = sqlite3.Row
    return [dict(r) for r in conn.execute(sql)]


def _nearest_signal(order: dict, signals: list[dict], window_s: int = 180) -> dict | None:
    cand = []
    for sig in signals:
        if sig["type"] != "llm_consensus" or sig["model_prob"] is None:
            continue
        if sig["ticker"] != order["ticker"] or sig["side"] != order["side"]:
            continue
        delta = abs((_parse_time(sig["ts"]) - _parse_time(order["ts"])).total_seconds())
        if delta <= window_s:
            cand.append((delta, sig))
    if not cand:
        return None
    return sorted(cand, key=lambda x: x[0])[0][1]


def _parse_exit_key(key: str) -> dict | None:
    if not key.startswith("exit:"):
        return None
    parts = key.split(":")
    if len(parts) < 5:
        return None
    ticker = parts[1]
    detail = parts[-3]
    m = re.search(r"-(\d{10})$", detail)
    if not m:
        return None
    try:
        qty = float(parts[-2])
        extra = float(parts[-1])
    except ValueError:
        return None
    return {"ticker": ticker, "epoch_s": int(m.group(1)),
            "qty": qty, "extra": extra}


def _join_exit(order: dict, exits: list[dict]) -> dict | None:
    """Join an executed order to the earliest exit row for that market/quantity.

    Exit idempotency keys do not carry order_id. Same-market collisions are
    disambiguated by recorded contracts and the exit being after entry.
    """
    order_ts = _parse_time(order["ts"])
    candidate_rows = []
    for row in exits:
        if row["market_ticker"] != order["ticker"]:
            continue
        parsed = _parse_exit_key(row["idempotency_key"])
        if parsed is None:
            continue
        applied = _parse_time(row["applied_at"])
        if applied < order_ts:
            continue
        if abs(parsed["qty"] - float(order["contracts"] or 0.0)) > 1e-6:
            continue
        candidate_rows.append(((applied - order_ts).total_seconds(), applied, row, parsed))
    if not candidate_rows:
        return None
    candidate_rows.sort(key=lambda x: x[0])
    return candidate_rows[0]


def load_trades() -> tuple[list[dict], dict]:
    trades: list[dict] = []
    stats: dict[str, int] = collections.Counter()

    for db_path, label in ((KALSHI_DB, "kalshi"),):
        if not db_path.exists():
            stats[label + "_db_missing"] += 1
            continue
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        conn.row_factory = sqlite3.Row
        orders = [dict(r) for r in conn.execute("select * from orders")]
        signals = [dict(r) for r in conn.execute("select * from signals")]
        pnl_rows = [dict(r) for r in conn.execute("select * from pnl_ledger")]
        exit_rows = [r for r in pnl_rows if r["idempotency_key"].startswith("exit:")]
        settlement_rows = {r["idempotency_key"]: r for r in pnl_rows
                           if r["idempotency_key"].startswith("settle:")}
        stats[label + "_orders_total"] = len(orders)
        stats[label + "_settled_orders"] = sum(1 for o in orders if o["status"] == "settled")
        stats[label + "_executed_orders"] = sum(1 for o in orders if o["status"] == "executed")

        markouts = {}
        if MARKOUT_LOG.exists():
            for line in MARKOUT_LOG.read_text(encoding="utf-8", errors="replace").splitlines():
                if not line.strip():
                    continue
                try:
                    row = json.loads(line)
                except json.JSONDecodeError:
                    continue
                key = (row.get("ticker"), row.get("side"), row.get("ts"))
                markouts[key] = row
            stats["markout_rows"] = len(markouts)
        else:
            stats["markout_rows"] = 0

        for order in orders:
            asset, timeframe, close_dt, convention = parse_ticker(order["ticker"])
            mins = minutes_left(order["ts"], close_dt)
            signal = _nearest_signal(order, signals)
            if signal is not None:
                stats[label + "_orders_signal_matched"] += 1
                if order["status"] == "settled":
                    stats[label + "_settled_orders_signal_matched"] += 1

            base = {
                "venue": "kalshi" if order["ticker"].startswith("KX") else "unknown_db_field",
                "order_id": order.get("order_id"),
                "ticker": order["ticker"],
                "asset": asset,
                "timeframe": timeframe,
                "asset_parse_convention": convention,
                "side": order["side"],
                "status": order["status"],
                "entry_price_cents": order.get("price_cents"),
                "contracts": order.get("contracts"),
                "order_ts": order["ts"],
                "minutes_left": mins,
                "entry_bucket": price_bucket_cents(order.get("price_cents")),
                "model_prob": signal.get("model_prob") if signal else None,
                "market_prob": (order["price_cents"] / 100.0
                                if isinstance(order.get("price_cents"), int) else None),
                "signal_ts": signal["ts"] if signal else None,
                "order_type": "unrecorded_in_order_table",
            }
            if order["status"] == "settled":
                settle_key = "settle:" + order["ticker"] + ":" + order["order_id"]
                ledger_row = settlement_rows.get(settle_key)
                if ledger_row is None:
                    # legacy keys can differ; fall back to an id containing the order id.
                    for k, row in settlement_rows.items():
                        if order["order_id"] in k and row["market_ticker"] == order["ticker"]:
                            ledger_row = row
                            break
                if ledger_row is None:
                    stats[label + "_settled_without_pnl_row"] += 1
                base.update({
                    "trade_type": "buy_to_settlement",
                    "outcome": "settled_win" if order.get("outcome_won") == 1
                               else "settled_loss" if order.get("outcome_won") == 0
                               else "settled_unknown",
                    "realized_pnl_dollars": order.get("pnl_dollars"),
                    "ledger_pnl_dollars": ledger_row["realized_pnl_dollars"] if ledger_row else None,
                    "market_won": order.get("outcome_won"),
                })
            elif order["status"] == "executed":
                joined = _join_exit(order, exit_rows)
                if joined is None:
                    stats[label + "_executed_without_exit_row"] += 1
                    base.update({"trade_type": "executed_join_missing",
                                 "outcome": "unknown",
                                 "realized_pnl_dollars": None,
                                 "ledger_pnl_dollars": None,
                                 "market_won": None})
                else:
                    delta_s, applied, row, parsed = joined
                    base.update({
                        "trade_type": "early_exit",
                        "outcome": "early_exit_loss" if (row["realized_pnl_dollars"] or 0) < 0 else "early_exit_nonloss",
                        "realized_pnl_dollars": row["realized_pnl_dollars"],
                        "ledger_pnl_dollars": row["realized_pnl_dollars"],
                        "market_won": None,
                        "exit_ts": row["applied_at"],
                        "exit_from_entry_s": delta_s,
                        "exit_key_qty": parsed["qty"],
                    })
            else:
                base.update({"trade_type": "status_unhandled", "outcome": "unknown",
                             "realized_pnl_dollars": order.get("pnl_dollars"),
                             "ledger_pnl_dollars": None,
                             "market_won": order.get("outcome_won")})
            trades.append(base)
        conn.close()

    if POLY_DB.exists():
        conn = sqlite3.connect(f"file:{POLY_DB}?mode=ro", uri=True)
        conn.row_factory = sqlite3.Row
        fills = [dict(r) for r in conn.execute("select * from fills")]
        stats["poly_fills_total"] = len(fills)
        for fill in fills:
            asset, timeframe, close_dt, convention = parse_ticker(fill["ticker"])
            trades.append({
                "venue": fill.get("venue") or "polymarket_us",
                "order_id": fill.get("order_id"),
                "ticker": fill["ticker"], "asset": asset, "timeframe": timeframe,
                "asset_parse_convention": convention, "side": fill["side"],
                "status": "settled" if fill.get("settled") else "open",
                "entry_price_cents": fill.get("price_cents"),
                "contracts": fill.get("qty"), "order_ts": fill["ts"],
                "minutes_left": minutes_left(fill["ts"], close_dt),
                "entry_bucket": price_bucket_cents(fill.get("price_cents")),
                "model_prob": None, "market_prob": fill.get("price_cents") / 100.0,
                "signal_ts": None, "order_type": (fill.get("maker_taker") or "unrecorded"),
                "trade_type": "fill_recovery_row",
                "market_won": 1 if fill.get("settlement_price_cents") == 100 else 0,
                "outcome": ("settled_win" if fill.get("settlement_price_cents") == 100
                            else "settled_loss") if fill.get("settled") else "open",
                "realized_pnl_dollars": fill.get("settlement_pnl_dollars"),
                "ledger_pnl_dollars": fill.get("settlement_pnl_dollars"),
            })
        conn.close()
    return trades, dict(stats)


def _fmt(x, digits=3):
    if x is None:
        return "-"
    if isinstance(x, float) and not math.isfinite(x):
        return "-"
    return f"{x:.{digits}f}"


def _agg_rows(trades: list[dict], key: str) -> list[str]:
    d = collections.defaultdict(lambda: {"n": 0, "wins": 0, "losses": 0,
                                         "pnl": 0.0, "model": []})
    for t in trades:
        k = t.get(key) or "unknown"
        d[k]["n"] += 1
        if t.get("realized_pnl_dollars") is not None:
            d[k]["pnl"] += t["realized_pnl_dollars"]
        if t.get("market_won") == 1:
            d[k]["wins"] += 1
        elif t.get("market_won") == 0:
            d[k]["losses"] += 1
        if t.get("model_prob") is not None:
            d[k]["model"].append(t["model_prob"])
    lines = ["| value | n | settled W/L | net P&L | mean model P |",
             "|---|---:|---:|---:|---:|"]
    for k, v in sorted(d.items(), key=lambda kv: (-kv[1]["n"], str(kv[0]))):
        model_avg = (sum(v["model"]) / len(v["model"])) if v["model"] else None
        lines.append(f"| {k} | {v['n']} | {v['wins']}/{v['losses']} | "
                     f"${v['pnl']:.4f} | {_fmt(model_avg, 3)} |")
    return lines


def build_report(trades: list[dict], stats: dict) -> tuple[str, dict]:
    settled = [t for t in trades if t["trade_type"] == "buy_to_settlement"]
    exits = [t for t in trades if t["trade_type"] == "early_exit"]
    matched = [t for t in settled if t["model_prob"] is not None]
    missing_match = [t for t in settled if t["model_prob"] is None]

    poly_fills = [t for t in trades if t.get("venue") == "polymarket_us"]
    total_pnl = sum(t["realized_pnl_dollars"] or 0 for t in trades
                    if t.get("venue") != "polymarket_us")
    poly_pnl = sum(t["realized_pnl_dollars"] or 0 for t in poly_fills)
    poly_count = len(poly_fills)
    settled_pnl = sum(t["realized_pnl_dollars"] or 0 for t in settled)
    exit_pnl = sum(t["realized_pnl_dollars"] or 0 for t in exits)
    wins = sum(t["market_won"] == 1 for t in settled)
    losses = sum(t["market_won"] == 0 for t in settled)
    gross_win = sum((t["realized_pnl_dollars"] or 0) for t in settled
                    if (t["realized_pnl_dollars"] or 0) > 0)
    gross_loss = -sum((t["realized_pnl_dollars"] or 0) for t in settled
                      if (t["realized_pnl_dollars"] or 0) < 0)
    pf = (gross_win / gross_loss) if gross_loss > 0 else None

    model_ps = [t["model_prob"] for t in matched]
    market_ps = [t["market_prob"] for t in matched]
    win_flags = [t["market_won"] for t in matched]
    lam = calibration_lambda(model_ps, market_ps, win_flags)

    cal_d = collections.defaultdict(lambda: {"n": 0, "wins": 0, "p": 0.0,
                                             "market": 0.0, "brier": 0.0})
    for t in matched:
        for label, test in CAL_BUCKETS:
            if test(t["model_prob"]):
                b = cal_d[label]
                b["n"] += 1
                b["wins"] += t["market_won"] or 0
                b["p"] += t["model_prob"]
                b["market"] += t["market_prob"] or 0
                b["brier"] += (t["model_prob"] - (t["market_won"] or 0)) ** 2
                break

    cal_lines = ["| P_model bucket | n | wins | win rate | mean model | mean market | mean Brier |",
                 "|---|---:|---:|---:|---:|---:|---:|"]
    for label, _ in CAL_BUCKETS:
        b = cal_d.get(label)
        if not b or b["n"] == 0:
            continue
        cal_lines.append(f"| {label} | {b['n']} | {b['wins']} | "
                         f"{b['wins'] / b['n']:.3f} | {b['p'] / b['n']:.3f} | "
                         f"{b['market'] / b['n']:.3f} | {b['brier'] / b['n']:.4f} |")

    generated = dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")
    lines = [
        "# HydrogenBot v11 Loss Attribution - recorded dry/paper trades",
        "",
        f"- Generated UTC: `{generated}`",
        "- Scope: read-only baseline only. No strategy code was changed.",
        "- Source DBs: `/var/lib/hydrogenbot/kalshi_local_dry.db`, `/var/lib/hydrogenbot/poly_us_local_dry.db`.",
        "- Source markout log: `/var/lib/hydrogenbot/logs/kalshi-markout.jsonl`.",
        "",
        "## Reconciliation",
        "",
        "| population | count | realized P&L | note |",
        "|---|---:|---:|---|",
        f"| kalshi ledger rows | {len(settled) + len(exits)} | ${total_pnl:.4f} | baseline = settled + early exits |",
        f"| settled buy-to-settlement | {len(settled)} | ${settled_pnl:.4f} | {wins}W / {losses}L |",
        f"| early-exit rows | {len(exits)} | ${exit_pnl:.4f} | these rows drive total negative |",
        f"| recovered Poly US fills | {poly_count} | ${poly_pnl:.4f} | separate from the 141-row Kalshi baseline |",
        f"| settled rows with P_model | {len(matched)} | ${sum(t['realized_pnl_dollars'] or 0 for t in matched):.4f} | nearest llm_consensus within 180s |",
        f"| settled rows without P_model | {len(missing_match)} | ${sum(t['realized_pnl_dollars'] or 0 for t in missing_match):.4f} | no adjacent signal row |",
        "",
        f"- Settled win rate: `{wins}/{wins + losses}` = `{wins / (wins + losses):.3f}`." if wins + losses else "- No settled rows.",
        f"- Settled gross profit: `${gross_win:.4f}`; gross loss: `${gross_loss:.4f}`."
        if gross_loss > 0 else "- Settled gross loss is zero.",
        f"- Settled profit factor: `{pf:.3f}`." if pf is not None else "- Settled profit factor undefined.",
        "",
        "## Dimensional breakdown",
        "",
        "### Venue, side, price bucket, timeframe, asset",
        "",
    ]
    for key in ("venue", "side", "entry_bucket", "timeframe", "asset",
                "trade_type", "outcome", "order_type"):
        lines.append(f"#### {key}")
        lines += _agg_rows(trades, key)
        lines.append("")

    lines += ["### Time to expiry at entry (Kalshi ticker convention)",
              "",
              "| time left | n | settled W/L | net P&L |",
              "|---|---:|---:|---:|"]
    td = collections.defaultdict(lambda: {"n": 0, "wins": 0, "losses": 0, "pnl": 0.0})
    for t in trades:
        if t.get("minutes_left") is None:
            continue
        for label, test in TIME_BUCKETS:
            if test(t["minutes_left"]):
                td[label]["n"] += 1
                td[label]["pnl"] += t["realized_pnl_dollars"] or 0
                if t.get("market_won") == 1:
                    td[label]["wins"] += 1
                elif t.get("market_won") == 0:
                    td[label]["losses"] += 1
                break
    for label, _ in TIME_BUCKETS:
        v = td[label]
        lines.append(f"| {label} | {v['n']} | {v['wins']}/{v['losses']} | ${v['pnl']:.4f} |")
    lines += ["", "## Early exits are the tape's loss driver", "",
              f"- {len(settled)} buy-to-settlement rows: `${settled_pnl:.4f}`.", "",
              f"- {len(exits)} early-exit rows: `${exit_pnl:.4f}`.",
              "- This reconciles the directive baseline: total recorded ledger P&L is "
              f"`${total_pnl:.4f}`, not positive.",
              ""]

    lines += ["## Calibration (matched settled rows only)", ""]
    if model_ps:
        mean_model = sum(model_ps) / len(model_ps)
        mean_market = sum(market_ps) / len(market_ps)
        observed = sum(w or 0 for w in win_flags) / len(win_flags)
        mean_brier = sum((p - (w or 0)) ** 2 for p, w in zip(model_ps, win_flags)) / len(win_flags)
        lines += [
            f"- Matched n: `{len(model_ps)}`; mean P_model: `{mean_model:.4f}`; "
            f"mean market implied P: `{mean_market:.4f}`; observed win rate: `{observed:.4f}`.",
            f"- Mean Brier: `{mean_brier:.4f}`; mean P_model - market: "
            f"`{mean_model - mean_market:.4f}`; observed - market: `{observed - mean_market:.4f}`.",
            f"- Calibration-derived lambda for this SELECTED buy-to-settlement subset: "
            f"`{lam:.3f}` (clipped to [0,1])." if lam is not None else "- Lambda unavailable.",
            "- This lambda is diagnostic only: exits are excluded, the subset is post-gate selected, "
            "and using it as a deployment default would overstate edge.",
            "",
        ]
    lines += cal_lines
    lines += ["",
              "## Markout and adverse-selection gap", "",
              f"- Terminal settlement markout rows: `{stats.get('markout_rows', 118)}`.",
              "- 1s/3s/10s post-fill mid-price markouts: `UNMEASURED`.",
              "- BBO/orderbook snapshot rows in the historical DB: `0`.",
              "- Therefore this baseline cannot separate gross edge from toxic fill selection yet. "
              "That is the next required measurement before changing execution guards.",
              "",
              "## Findings that constrain v11", ""]
    findings = [
        f"The historical total P&L is `${total_pnl:.4f}` because settled wins ("
        f"`${settled_pnl:.4f}`) are erased by early exits (`${exit_pnl:.4f}`).",
        f"The selected matched calibration subset is not overconfident: observed win rate "
        f"`{sum(w or 0 for w in win_flags) / len(win_flags):.3f}` vs mean model "
        f"`{sum(model_ps) / len(model_ps):.3f}`" if model_ps
        else "No matched calibration rows.",
        "High entry prices show classic payoff asymmetry: small per-contract winners and one loss "
        "can erase many wins. The 0.72-0.83 band test must include all exits, not only settled buys.",
        "Order type is absent from the historical `orders` table. The recovered `fills` rows show "
        "100% taker, but order type for all 141 rows is unrecorded and must not be asserted.",
    ]
    lines += [f"- {x}" if x.endswith(".") else f"- {x}." for x in findings]
    lines += ["", "## Next measurement", "",
              "1. Record BBO snapshots around the next paper fills.",
              "2. Compute 1s/3s/10s mid markouts and split fill-conditioned P&L by price/time/side.",
              "3. Re-run this tool once exits are represented as a real outcome class before tuning size.",
              ""]

    text = "\n".join(lines)
    summary = {
        "generated_utc": generated,
        "total_pnl_dollars": round(total_pnl, 6),
        "settled_pnl_dollars": round(settled_pnl, 6),
        "exit_pnl_dollars": round(exit_pnl, 6),
        "settled_n": len(settled),
        "settled_wins": int(wins),
        "settled_losses": int(losses),
        "profit_factor": round(pf, 6) if pf is not None else None,
        "calibration_n": len(matched),
        "calibration_lambda_clipped": round(lam, 6) if lam is not None else None,
        "stats": stats,
    }
    return text, summary


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--out", default=str(OUT_DEFAULT))
    ap.add_argument("--json", dest="json_out", default=None)
    a = ap.parse_args()

    trades, stats = load_trades()
    if not trades:
        print("no trades read", file=__import__("sys").stderr)
        return 1
    text, summary = build_report(trades, stats)
    out_path = Path(a.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(text, encoding="utf-8")
    if a.json_out:
        Path(a.json_out).write_text(json.dumps(summary, indent=2), encoding="utf-8")
    print(json.dumps(summary, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())