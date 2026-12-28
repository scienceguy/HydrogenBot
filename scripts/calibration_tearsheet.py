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

DEFAULT_KALSHI_DB = "/var/lib/hydrogenbot/kalshi_local_dry.db"
DEFAULT_POLY_DB = "/var/lib/hydrogenbot/superbot_local_poly_dry.db"
DEFAULT_WEIGHTS = "/var/lib/hydrogenbot/orch_rm_weights.json"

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
    if gross_profit == 0.0 and gross_loss > 0:
        pf = 0.0
    elif gross_loss == 0.0:
        pf = None if gross_profit > 0 else 0.0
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
