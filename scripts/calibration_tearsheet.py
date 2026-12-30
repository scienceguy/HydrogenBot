"""Read-only calibration tear sheet over settled trades for Kalshi + Poly US.

No DB writes. No secrets. Standard library + existing repo modules only.
"""
import argparse
import json
import os
import sqlite3
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

DEFAULT_KALSHI_DB = "/var/lib/hydrogenbot/kalshi_local_dry.db"
DEFAULT_POLY_DB = "/var/lib/hydrogenbot/superbot_local_poly_dry.db"
DEFAULT_WEIGHTS = "/var/lib/hydrogenbot/orch_rm_weights.json"
REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_POLY_LEDGER = str(
    REPO_ROOT / "local_data" / "poly_us" / "poly_us_paper_ledger.jsonl"
)

# Profit claims require at least this many settled rows in a cohort.
MIN_COHORT_N_FOR_QUOTE = 50


def _open_ro(db_path):
    if not db_path or not os.path.exists(db_path):
        return None
    try:
        return sqlite3.connect("file:%s?mode=ro" % db_path, uri=True)
    except (sqlite3.Error, ValueError, OSError):
        return None


def _fetch_settled(conn):
    if conn is None:
        return []
    try:
        cur = conn.execute(
            "SELECT id, ts, ticker, side, action, contracts, price_cents, "
            "order_id, status, fees_dollars, fill_price_cents, outcome_won, "
            "pnl_dollars, settled_at, edge, minutes_left "
            "FROM orders WHERE status = 'settled' AND pnl_dollars IS NOT NULL "
            "ORDER BY COALESCE(settled_at, ts), id"
        )
        cols = [d[0] for d in cur.description]
        return [dict(zip(cols, r)) for r in cur.fetchall()]
    except sqlite3.Error:
        return []


def _fetch_poly_settled(conn):
    """Read-only fetch of settled Poly US trades from poly_* tables.

    Detects table presence via sqlite_master. If poly_settlements exists,
    maps settlement rows (joined with poly_orders/poly_fills) to the
    tearsheet trade keys. Falls back to _fetch_settled for old-style
    `orders` fixtures. Returns [] on any sqlite error.
    """
    if conn is None:
        return []
    try:
        tables = {r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        ).fetchall()}
    except sqlite3.Error:
        return []
    if "poly_settlements" not in tables:
        return _fetch_settled(conn)
    try:
        settlements = conn.execute(
            "SELECT id, ts, slug, side, qty, payout, pnl, outcome "
            "FROM poly_settlements ORDER BY ts, id"
        ).fetchall()
    except sqlite3.Error:
        return []
    orders_by_slug = {}
    if "poly_orders" in tables:
        try:
            for r in conn.execute(
                "SELECT id, slug, action, price, fee, status FROM poly_orders"
            ).fetchall():
                orders_by_slug.setdefault(r[1], []).append(r)
        except sqlite3.Error:
            pass
    fills_by_slug = {}
    if "poly_fills" in tables:
        try:
            for r in conn.execute(
                "SELECT id, slug, price, fee, order_id, action FROM poly_fills"
            ).fetchall():
                fills_by_slug.setdefault(r[1], []).append(r)
        except sqlite3.Error:
            pass
    out = []
    for s in settlements:
        sid, ts, slug, side, qty, payout, pnl, outcome = s
        order = orders_by_slug.get(slug, [None])[-1] if orders_by_slug.get(slug) else None
        fill = fills_by_slug.get(slug, [None])[-1] if fills_by_slug.get(slug) else None
        action = "buy"
        price = None
        fee = None
        order_id = None
        fill_price = None
        if order is not None:
            action = order[2] or "buy"
            price = order[3]
            fee = order[4]
        if fill is not None:
            fill_price = fill[2]
            if fee is None:
                fee = fill[3]
            order_id = fill[4]
            if fill[5]:
                action = fill[5]
        price_cents = int(round(price * 100)) if price is not None else 0
        fill_price_cents = int(round(fill_price * 100)) if fill_price is not None else None
        outcome_won = None
        if outcome is not None:
            try:
                outcome_won = int(outcome)
            except (TypeError, ValueError):
                outcome_won = outcome
        out.append({
            "id": sid,
            "ts": ts,
            "ticker": slug,
            "side": side,
            "action": action,
            "contracts": float(qty) if qty is not None else 0.0,
            "price_cents": price_cents,
            "order_id": order_id,
            "status": "settled",
            "fees_dollars": float(fee) if fee is not None else 0.0,
            "fill_price_cents": fill_price_cents,
            "outcome_won": outcome_won,
            "pnl_dollars": pnl,
            "settled_at": ts,
            "edge": None,
            "minutes_left": None,
            "venue": "polymarket_us",
        })
    return out


def _parse_dt(s):
    if not s:
        return None
    for fmt in ("%Y-%m-%dT%H:%M:%S", "%Y-%m-%dT%H:%M:%S.%f",
                "%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M:%S.%f"):
        try:
            return datetime.fromisoformat(s.replace("Z", "+00:00"))
        except ValueError:
            pass
    try:
        return datetime.fromisoformat(str(s))
    except ValueError:
        return None


def _parse_iso_utc(s):
    """Parse an ISO8601 string into an aware UTC datetime, or None if invalid."""
    dt = _parse_dt(s)
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _effective_ts(trade):
    """Settlement/created timestamp used by the tearsheet: settled_at else ts."""
    return _parse_iso_utc(trade.get("settled_at") or trade.get("ts"))


def _filter_since(trades, cutoff):
    """Split settled rows into (kept, undated_count) for effective ts >= cutoff."""
    kept = []
    undated = 0
    for t in trades:
        dt = _effective_ts(t)
        if dt is None:
            undated += 1
            continue
        if dt >= cutoff:
            kept.append(t)
    return kept, undated


def _resolve_since_commit(ref, repo_root=None):
    """Resolve a git ref to (committer epoch, ISO8601 UTC) or (None, None).

    Uses the checkout containing this script by default; an explicit
    repo_root is used by tests. Unresolvable refs return (None, None) so the
    caller can report a clear error instead of guessing a cutoff.
    """
    if repo_root is None:
        repo_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    try:
        out = subprocess.check_output(
            ["git", "-C", repo_root, "log", "-1", "--format=%ct", ref],
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=10,
        )
        epoch = int(out.strip())
    except (subprocess.CalledProcessError, FileNotFoundError, ValueError,
            subprocess.TimeoutExpired):
        return None, None
    return epoch, datetime.fromtimestamp(epoch, timezone.utc).isoformat()


def _stats(trades):
    n = len(trades)
    if n == 0:
        return {
            "n": 0, "wins": 0, "losses": 0, "gross_profit": 0.0,
            "gross_loss": 0.0, "net_pnl": 0.0, "profit_factor": None,
            "win_rate_pct": None, "avg_pnl": 0.0, "max_drawdown_dollars": 0.0,
            "dollars_per_hour": None, "span_hours": 0.0,
            "claimed_edge_cents_mean": None, "realized_pnl_cents_mean": None,
            "edge_gap_cents": None,
        }
    pnls = [float(t.get("pnl_dollars") or 0.0) for t in trades]
    wins = sum(1 for p in pnls if p > 0)
    losses = sum(1 for p in pnls if p < 0)
    gross_profit = sum(p for p in pnls if p > 0)
    gross_loss = -sum(p for p in pnls if p < 0)
    net_pnl = sum(pnls)
    # PF contract (AGENTS.md): 0.00 ONLY when gp==0 and gl>0; gp==0&gl==0 and
    # gp>0&gl==0 have no finite PF (None, never a fabricated 0.0 or inf);
    # otherwise the gp/gl ratio.
    if gross_profit == 0.0 and gross_loss > 0:
        pf = 0.0
    elif gross_loss == 0.0:
        pf = None
    else:
        pf = gross_profit / gross_loss
    # max drawdown on cumulative realized P&L sequence
    cum = 0.0
    peak = 0.0
    max_dd = 0.0
    for p in pnls:
        cum += p
        if cum > peak:
            peak = cum
        dd = peak - cum
        if dd > max_dd:
            max_dd = dd
    # span hours
    dts = []
    for t in trades:
        dt = _parse_dt(t.get("settled_at") or t.get("ts"))
        if dt is not None:
            dts.append(dt)
    if len(dts) >= 2:
        span = (max(dts) - min(dts)).total_seconds() / 3600.0
    else:
        span = 0.0
    span_hours = max(span, 1e-3)
    dph = net_pnl / span_hours
    # edge calibration
    edges = [t.get("edge") for t in trades if t.get("edge") is not None]
    claimed_edge = (sum(float(e) for e in edges) / len(edges)) if edges else None
    # realized pnl cents per contract
    realized_cents = []
    for t in trades:
        contracts = float(t.get("contracts") or 0.0)
        if contracts > 0:
            realized_cents.append(float(t.get("pnl_dollars") or 0.0) / contracts * 100.0)
    realized_mean = (sum(realized_cents) / len(realized_cents)) if realized_cents else None
    edge_gap = None
    if claimed_edge is not None and realized_mean is not None:
        edge_gap = claimed_edge - realized_mean
    return {
        "n": n, "wins": wins, "losses": losses,
        "gross_profit": round(gross_profit, 6),
        "gross_loss": round(gross_loss, 6),
        "net_pnl": round(net_pnl, 6),
        "profit_factor": (None if pf is None else round(pf, 6)),
        "win_rate_pct": round(100.0 * wins / n, 4) if n else None,
        "avg_pnl": round(net_pnl / n, 6),
        "max_drawdown_dollars": round(max_dd, 6),
        "dollars_per_hour": round(dph, 6),
        "span_hours": round(span_hours, 6),
        "claimed_edge_cents_mean": (None if claimed_edge is None else round(claimed_edge, 6)),
        "realized_pnl_cents_mean": (None if realized_mean is None else round(realized_mean, 6)),
        "edge_gap_cents": (None if edge_gap is None else round(edge_gap, 6)),
    }


def _load_ledger(path):
    """Read a JSONL ledger file into a list of dicts. Returns [] on any error."""
    rows = []
    try:
        with open(path) as f:
            for line in f:
                line = line.strip()
                if line:
                    try:
                        rows.append(json.loads(line))
                    except (json.JSONDecodeError, ValueError):
                        continue
    except (OSError, FileNotFoundError):
        pass
    return rows


def _close_epoch(epoch_id, start_dt, end_dt, trades, net_pnl, pf, dd,
                 halt_reason, has_stats, new_epoch_id=None,
                 triggering_loss=None, epoch_max_dd=None):
    """Build a closed-epoch dict from parsed fields."""
    return {
        "epoch_id": epoch_id,
        "start_ts": start_dt.isoformat() if start_dt else None,
        "end_ts": end_dt.isoformat() if end_dt else None,
        "trades": trades,
        "net_pnl": net_pnl,
        "profit_factor": pf,
        "max_drawdown_dollars": dd,
        "epoch_max_drawdown_dollars": epoch_max_dd,
        "triggering_loss": triggering_loss,
        "halt_reason": halt_reason,
        "has_stats": has_stats,
        "new_epoch_id": new_epoch_id,
    }


def _build_epochs(ledger_rows):
    """Parse ledger JSONL rows into closed epoch intervals plus open epoch.

    Returns (epochs, open_start_dt, open_epoch_id) where:
      - epochs: list of closed epoch dicts (see _close_epoch)
      - open_start_dt: start of the current open epoch (None if no open epoch)
      - open_epoch_id: epoch_id of the current open epoch (None if unknown)

    Supported ledger events (see design contract):
      epoch_start / epoch_end -- canonical epoch bracket pair
      auto_reset -- ruin-halt auto-reset; carries stats for the ended epoch
      reset -- legacy manual reset; treated as zero-length epoch boundary
    """
    epochs = []
    reset_seq = 0
    current_start = None
    current_epoch_id = None

    for row in ledger_rows:
        event = row.get("event")
        ts = _parse_iso_utc(row.get("timestamp"))

        if event == "epoch_start":
            # Close any open epoch at this timestamp (no stats from ledger).
            if current_start is not None:
                epochs.append(_close_epoch(
                    current_epoch_id, current_start, ts,
                    trades=None, net_pnl=None, pf=None, dd=None,
                    halt_reason=None, has_stats=False,
                ))
            current_epoch_id = row.get("epoch_id")
            current_start = ts

        elif event == "epoch_end":
            end_ts = _parse_iso_utc(row.get("end_ts") or row.get("timestamp"))
            if current_start is not None:
                epochs.append(_close_epoch(
                    row.get("epoch_id", current_epoch_id), current_start, end_ts,
                    trades=row.get("trades"),
                    net_pnl=row.get("net_pnl"),
                    pf=row.get("profit_factor"),
                    dd=row.get("max_drawdown_dollars"),
                    halt_reason=row.get("halt_reason"),
                    has_stats=True,
                    epoch_max_dd=row.get("epoch_max_drawdown"),
                ))
            current_start = None
            current_epoch_id = None

        elif event == "auto_reset":
            end_ts = _parse_iso_utc(row.get("epoch_ended_at") or row.get("timestamp"))
            start_ts = _parse_iso_utc(row.get("epoch_started_at") or row.get("timestamp"))
            start_dt = start_ts or current_start
            if start_dt is not None:
                epochs.append(_close_epoch(
                    row.get("epoch_id"), start_dt, end_ts,
                    trades=row.get("trades_count"),
                    net_pnl=row.get("realized_net_pnl"),
                    pf=row.get("pf"),
                    dd=None,
                    halt_reason=row.get("halt_reason"),
                    has_stats=True,
                    new_epoch_id=row.get("new_epoch_id"),
                    triggering_loss=row.get("triggering_loss"),
                    epoch_max_dd=row.get("max_drawdown"),
                ))
            current_start = end_ts
            current_epoch_id = (row.get("epoch_id") or 0) + 1

        elif event == "reset":
            reset_seq += 1
            if current_start is not None:
                epochs.append(_close_epoch(
                    current_epoch_id, current_start, ts,
                    trades=None, net_pnl=None, pf=None, dd=None,
                    halt_reason=None, has_stats=False,
                ))
            current_epoch_id = reset_seq
            current_start = ts

    return epochs, current_start, current_epoch_id


def _trades_in_range(trades, start_dt, end_dt):
    """Filter trades whose effective timestamp is in [start_dt, end_dt)."""
    out = []
    for t in trades:
        dt = _effective_ts(t)
        if dt is None:
            continue
        if start_dt is not None and dt < start_dt:
            continue
        if end_dt is not None and dt >= end_dt:
            continue
        out.append(t)
    return out


def _epoch_stats(trades):
    """Compute the tearsheet subset of stats for a list of trades."""
    if not trades:
        return {
            "n": 0, "net_pnl": 0.0, "profit_factor": None,
            "max_drawdown_dollars": 0.0, "win_rate_pct": None,
        }
    s = _stats(trades)
    return {
        "n": s["n"],
        "net_pnl": s["net_pnl"],
        "profit_factor": s["profit_factor"],
        "max_drawdown_dollars": s["max_drawdown_dollars"],
        "win_rate_pct": s["win_rate_pct"],
    }


def build_epoch_tearsheet(trades, epochs, open_start_dt, open_epoch_id,
                          cutoff_dt=None):
    """Build the epoch-mode tearsheet.

    Args:
        trades: all settled trades (list of dicts with settled_at/ts + pnl_dollars)
        epochs: closed epoch dicts from _build_epochs
        open_start_dt: start of the current open epoch (None if none)
        open_epoch_id: epoch_id of the current open epoch
        cutoff_dt: optional ISO8601 UTC cutoff; trades/epochs fully before it
                   are excluded, partial epochs are clipped

    Returns dict with keys: all_time, epochs, current_epoch.
    """
    epoch_rows = []
    all_epoch_trades = []

    for ep in epochs:
        start_dt = _parse_iso_utc(ep["start_ts"]) if ep["start_ts"] else None
        end_dt = _parse_iso_utc(ep["end_ts"]) if ep["end_ts"] else None

        # Exclude epochs entirely before the cutoff.
        if cutoff_dt is not None and end_dt is not None and end_dt <= cutoff_dt:
            continue

        epoch_trades = _trades_in_range(trades, start_dt, end_dt)

        # Clip trades to the cutoff.
        if cutoff_dt is not None:
            epoch_trades = [
                t for t in epoch_trades
                if _effective_ts(t) is not None and _effective_ts(t) >= cutoff_dt
            ]

        if ep["has_stats"] and ep["trades"] is not None and not epoch_trades:
            # Ledger carried authoritative stats but no trades in range;
            # use ledger stats directly.
            s = {
                "n": ep["trades"] or 0,
                "net_pnl": round(ep["net_pnl"] or 0.0, 6),
                "profit_factor": ep["profit_factor"],
                "max_drawdown_dollars": round(ep["max_drawdown_dollars"] or 0.0, 6),
                "win_rate_pct": None,
            }
        else:
            s = _epoch_stats(epoch_trades)

        epoch_rows.append({
            "epoch_id": ep["epoch_id"],
            "start_ts": ep["start_ts"],
            "end_ts": ep["end_ts"],
            "n": s["n"],
            "net_pnl": s["net_pnl"],
            "profit_factor": s["profit_factor"],
            "max_drawdown_dollars": s["max_drawdown_dollars"],
            "win_rate_pct": s["win_rate_pct"],
            "halt_reason": ep["halt_reason"],
        })
        all_epoch_trades.extend(epoch_trades)

    # Current (open) epoch -- from last boundary to now (no end_ts).
    current = None
    if open_start_dt is not None:
        current_trades = _trades_in_range(trades, open_start_dt, None)
        if cutoff_dt is not None:
            current_trades = [
                t for t in current_trades
                if _effective_ts(t) is not None and _effective_ts(t) >= cutoff_dt
            ]
        current = {
            "epoch_id": open_epoch_id,
            "start_ts": open_start_dt.isoformat(),
            "end_ts": None,
        }
        current.update(_epoch_stats(current_trades))
        all_epoch_trades.extend(current_trades)

    # All-time cumulative across all epochs.
    all_s = _epoch_stats(all_epoch_trades)

    return {
        "mode": "epoch",
        "all_time": {
            "epoch_id": open_epoch_id,
            "n": all_s["n"],
            "net_pnl": all_s["net_pnl"],
            "profit_factor": all_s["profit_factor"],
            "win_rate_pct": all_s["win_rate_pct"],
            "max_drawdown_dollars": all_s["max_drawdown_dollars"],
            "span_hours": all_s.get("span_hours", 0.0),
        },
        "epochs": epoch_rows,
        "current_epoch": current,
    }


def _format_pf(v):
    if v is None:
        return "n/a"
    return "%.4f" % v


def _format_dd(v):
    if v is None:
        return "0.0000"
    return "%.4f" % v


def _format_wr(v):
    if v is None:
        return "n/a"
    return "%.2f%%" % v


def _format_net(v):
    if v is None:
        return "0.0000"
    return "%+.4f" % v


def _print_epoch_tearsheet(ts):
    """Human-readable output for --epoch mode."""
    at = ts["all_time"]
    print("ALL-TIME: epoch_id=%s n=%d net=%s pf=%s wr=%s dd=%s span=%.2fh" % (
        at["epoch_id"] if at["epoch_id"] is not None else "-",
        at["n"], _format_net(at["net_pnl"]), _format_pf(at["profit_factor"]),
        _format_wr(at["win_rate_pct"]), _format_dd(at["max_drawdown_dollars"]),
        at["span_hours"],
    ))
    print("EPOCHS:")
    for ep in ts["epochs"]:
        print("  epoch_id=%s start=%s end=%s n=%d net=%s pf=%s wr=%s dd=%s %s" % (
            ep["epoch_id"],
            ep["start_ts"] or "-",
            ep["end_ts"] or "-",
            ep["n"], _format_net(ep["net_pnl"]), _format_pf(ep["profit_factor"]),
            _format_wr(ep["win_rate_pct"]), _format_dd(ep["max_drawdown_dollars"]),
            ("halt=%s" % ep["halt_reason"]) if ep["halt_reason"] else "",
        ))
    cur = ts["current_epoch"]
    if cur is not None:
        print("CURRENT EPOCH: epoch_id=%s start=%s end=open n=%d net=%s pf=%s wr=%s dd=%s" % (
            cur["epoch_id"],
            cur["start_ts"] or "-",
            cur["n"], _format_net(cur["net_pnl"]), _format_pf(cur["profit_factor"]),
            _format_wr(cur["win_rate_pct"]), _format_dd(cur["max_drawdown_dollars"]),
        ))
    else:
        print("CURRENT EPOCH: none (no open epoch)")


def _reward_summary(weights_path, all_trades):
    try:
        from scripts import orch_rm as orm
    except Exception:
        return None
    try:
        weights = {}
        if weights_path and os.path.exists(weights_path):
            try:
                import json as _j
                with open(weights_path) as f:
                    doc = _j.load(f)
                if isinstance(doc, dict):
                    weights = doc.get("features", {}) or {}
            except (OSError, ValueError):
                weights = {}
        # Use load_reward_weights if available for validated weights
        try:
            lw = orm.load_reward_weights(weights_path)
            if lw:
                weights = lw
        except Exception:
            pass
        res = orm.reward_settled_trades(all_trades)
        if not isinstance(res, dict):
            return None
        n_z_w = res.get("n_z_w", res.get("n_positive"))
        n_z_l = res.get("n_z_l", res.get("n_negative"))
        n_neutral = res.get("n_neutral")
        total_reward = res.get("total_reward")
        return {
            "total_reward": total_reward,
            "n_z_w": n_z_w,
            "n_z_l": n_z_l,
            "n_neutral": n_neutral,
            "weights_loaded": bool(weights),
        }
    except Exception:
        return None


def build_tearsheet(kalshi_db, poly_db, weights_path, since_dt=None, since_meta=None):
    kc = _open_ro(kalshi_db)
    pc = _open_ro(poly_db)
    kalshi_trades = _fetch_settled(kc)
    poly_trades = _fetch_poly_settled(pc)
    if kc is not None:
        kc.close()
    if pc is not None:
        pc.close()
    for t in kalshi_trades:
        t.setdefault("venue", "kalshi")
    for t in poly_trades:
        t.setdefault("venue", "polymarket_us")
    combined = kalshi_trades + poly_trades
    result = {
        "kalshi": _stats(kalshi_trades),
        "polymarket_us": _stats(poly_trades),
        "combined": _stats(combined),
        "reward_summary": _reward_summary(weights_path, combined),
        "kalshi_db": kalshi_db,
        "poly_db": poly_db,
        "weights_path": weights_path,
    }
    if since_dt is not None:
        k_cohort, k_undated = _filter_since(kalshi_trades, since_dt)
        p_cohort, p_undated = _filter_since(poly_trades, since_dt)
        cohort = _stats(k_cohort + p_cohort)
        cohort["claim_ready"] = cohort["n"] >= MIN_COHORT_N_FOR_QUOTE
        cohort["excluded_undated"] = k_undated + p_undated
        if since_meta:
            cohort.update(since_meta)
        result["cohort"] = cohort
    return result


def check_rollback(ts, min_n, dd_threshold):
    combined = ts["combined"]
    n = combined["n"]
    if n < min_n:
        return "INSUFFICIENT", 0
    triggers = []
    if combined["net_pnl"] is not None and combined["net_pnl"] < 0:
        triggers.append("net_pnl<0")
    pf = combined["profit_factor"]
    if pf is not None and pf < 1.0:
        triggers.append("profit_factor<1.0")
    dd = combined["max_drawdown_dollars"]
    if dd is not None and dd >= dd_threshold:
        triggers.append("max_drawdown>=%.2f" % dd_threshold)
    # edge gap: claimed positive but realized negative
    ce = combined["claimed_edge_cents_mean"]
    rm = combined["realized_pnl_cents_mean"]
    if ce is not None and rm is not None and ce > 0 and rm < 0 and n >= min_n:
        triggers.append("edge_gap_negative_realized")
    if triggers:
        return "ROLLBACK", 1
    return "PASS", 0


def main(argv=None):
    parser = argparse.ArgumentParser(description="Calibration tear sheet")
    parser.add_argument("--kalshi-db", default=DEFAULT_KALSHI_DB)
    parser.add_argument("--poly-db", default=DEFAULT_POLY_DB)
    parser.add_argument("--weights-path", default=DEFAULT_WEIGHTS)
    parser.add_argument("--json", action="store_true", dest="as_json")
    parser.add_argument("--check", action="store_true",
                        help="rollback check on the all-time combined cohort "
                             "(the slice is reported in JSON but does not "
                             "change the check)")
    parser.add_argument("--min-n", type=int, default=20)
    parser.add_argument("--dd-threshold", type=float, default=15.0)
    parser.add_argument("--since-ts", default=None,
                        help="ISO8601 cutoff; include settled rows whose "
                             "settlement/created timestamp is >= this "
                             "(naive treated as UTC)")
    parser.add_argument("--since-commit", default=None,
                        help="git ref (commit/tag/branch) resolved via local git "
                             "to its committer timestamp, used as --since-ts")
    parser.add_argument("--epoch", action="store_true",
                        help="Output per-epoch P&L/DD rows plus all-time "
                             "cumulative and current-epoch rows, parsed from "
                             "the poly ledger JSONL (--poly-ledger).")
    parser.add_argument("--poly-ledger", default=DEFAULT_POLY_LEDGER,
                        help="Path to the Polymarket US paper ledger JSONL "
                             "(required with --epoch; default: %(default)s)")
    args = parser.parse_args(argv)

    cutoff = None
    since_meta = None
    if args.since_ts and args.since_commit:
        print("error: --since-ts and --since-commit are mutually exclusive",
              file=sys.stderr)
        return 2
    if args.since_commit:
        epoch, iso = _resolve_since_commit(args.since_commit)
        if epoch is None:
            print("error: --since-commit %r: cannot resolve via local git "
                  "in the script's checkout" % args.since_commit, file=sys.stderr)
            return 2
        cutoff = _parse_iso_utc(iso)
        since_meta = {"since_ts": iso, "since_commit": args.since_commit,
                      "commit_ts": epoch}
    elif args.since_ts:
        cutoff = _parse_iso_utc(args.since_ts)
        if cutoff is None:
            print("error: --since-ts %r is not a valid ISO8601 timestamp"
                  % args.since_ts, file=sys.stderr)
            return 2
        since_meta = {"since_ts": cutoff.isoformat(), "since_commit": None,
                      "commit_ts": None}

    ts = build_tearsheet(args.kalshi_db, args.poly_db, args.weights_path,
                         since_dt=cutoff, since_meta=since_meta)

    # ==== Epoch mode ====
    if args.epoch:
        ledger_rows = _load_ledger(args.poly_ledger)
        epochs, open_start_dt, open_epoch_id = _build_epochs(ledger_rows)

        # Collect all trades from both DBs (already fetched inside
        # build_tearsheet but not returned; re-fetch here read-only).
        kc = _open_ro(args.kalshi_db)
        pc = _open_ro(args.poly_db)
        kalshi_trades = _fetch_settled(kc)
        poly_trades = _fetch_poly_settled(pc)
        if kc is not None:
            kc.close()
        if pc is not None:
            pc.close()
        all_trades = kalshi_trades + poly_trades

        cutoff_dt = cutoff  # already parsed ISO8601 UTC or None
        ets = build_epoch_tearsheet(
            all_trades, epochs, open_start_dt, open_epoch_id, cutoff_dt
        )

        if args.as_json:
            print(json.dumps(ets, indent=2, default=str))
        else:
            _print_epoch_tearsheet(ets)
        return 0

    if args.check:
        status, code = check_rollback(ts, args.min_n, args.dd_threshold)
        ts["check_status"] = status
        if args.as_json:
            print(json.dumps(ts, indent=2, default=str))
        else:
            print("check_status=%s min_n=%d dd_threshold=%.2f" % (status, args.min_n, args.dd_threshold))
            c = ts["combined"]
            print("combined n=%d net=%.4f pf=%s max_dd=%.4f" % (
                c["n"], c["net_pnl"],
                ("%.4f" % c["profit_factor"]) if c["profit_factor"] is not None else "n/a",
                c["max_drawdown_dollars"]))
        return code

    if args.as_json:
        print(json.dumps(ts, indent=2, default=str))
    else:
        for venue in ("kalshi", "polymarket_us", "combined"):
            s = ts[venue]
            print("%s: n=%d wins=%d losses=%d net=%.4f pf=%s wr=%.2f%% avg=%.4f dd=%.4f $/hr=%.4f" % (
                venue, s["n"], s["wins"], s["losses"], s["net_pnl"],
                ("%.4f" % s["profit_factor"]) if s["profit_factor"] is not None else "n/a",
                s["win_rate_pct"] if s["win_rate_pct"] is not None else 0.0,
                s["avg_pnl"], s["max_drawdown_dollars"], s["dollars_per_hour"] or 0.0))
        if "cohort" in ts:
            c = ts["cohort"]
            print("cohort[since=%s]: n=%d net=%.4f pf=%s wr=%.2f%% dd=%.4f "
                  "$/hr=%.4f span=%.2fh claim_ready=%s excluded_undated=%d" % (
                      c["since_ts"], c["n"], c["net_pnl"],
                      ("%.4f" % c["profit_factor"])
                      if c["profit_factor"] is not None else "n/a",
                      c["win_rate_pct"] if c["win_rate_pct"] is not None else 0.0,
                      c["max_drawdown_dollars"],
                      c["dollars_per_hour"] or 0.0,
                      c["span_hours"],
                      "yes" if c["claim_ready"] else "no",
                      c["excluded_undated"]))
        rs = ts["reward_summary"]
        if rs is not None:
            print("reward: total=%.4f z_w=%s z_l=%s neutral=%s" % (
                rs.get("total_reward") or 0.0, rs.get("n_z_w"), rs.get("n_z_l"),
                rs.get("n_neutral")))
        else:
            print("reward: n/a")
    return 0


if __name__ == "__main__":
    sys.exit(main())
