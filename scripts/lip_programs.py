#!/usr/bin/env python3
"""Snapshot the public Kalshi + Polymarket reward (incentive) surface. Read-only.

Evidence plane only: writes land under /tmp/opencode/collected (or --out DIR for
tests). No auth, no orders: every call is a public GET. Sources:
  Kalshi  GET /trade-api/v2/incentive_programs?status=active&type=liquidity
          (paginate next_cursor, limit 10000) + GET /incentive_schedules
  Poly    GET clob.polymarket.com/rewards/markets/current (paginate next_cursor,
          500/page; next_cursor "LTE=" marks the last page) and
          GET /clob-markets/{condition_id} for full CLOB parameters (mos, mts,
          mbf, tbf) on the top-rate markets only.

Units (recorded 2026-12-04, evidence in the row):
  Kalshi period_reward / period_seconds / 86400 / 10000 reproduces the
  operator's $158,891/day total to 0.009% (8574 active programs); the
  cents-denominator (/100) reading overshoots by 100x, so /10000 is the
  denominator. Raw fields are kept so the reading can be re-derived.
  Poly rate_per_day is dollars/day as returned by the rewards endpoint.
"""

import argparse
import csv
import datetime
import json
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

KALSHI_BASE = "https://external-api.kalshi.com/trade-api/v2"
POLY_BASE = "https://clob.polymarket.com"
EVIDENCE_ROOT = Path("/tmp/opencode/collected")
FAMILY_PATTERNS = (
    ("perp", ("PERP",)),
    ("15m", ("15M", "M15")),
    ("crypto", ("KXBTC", "KXETH", "KXSOL", "KXXRP", "KXDOGE", "KXBNB", "KXHYPE",
                "BTCPERP", "ETHPERP", "SOLPERP", "XRPPERP", "DOGEPERP",
                "BNBPERP", "HYPEPERP")),
    ("commodity", ("BRENT", "CRUDE", "OIL", "GASOLINE", "NATGAS", "ENERGY")),
)


# shortcut: families come from ticker substrings, refined as evidence lands
def family_flags(*tickers) -> str:
    text = ",".join(t.upper() for t in tickers if t)
    return ",".join(name for name, pats in FAMILY_PATTERNS
                    if any(p in text for p in pats))


def _get(url: str, params: dict) -> dict:
    if params:
        url += "?" + urllib.parse.urlencode(params)
    req = urllib.request.Request(url, headers={"User-Agent": "hydrogenbot-lip/1"})
    with urllib.request.urlopen(req, timeout=60) as resp:
        return json.loads(resp.read().decode())


def _days(start: str, end: str) -> float:
    fmt = "%Y-%m-%dT%H:%M:%S%z"
    try:
        s = datetime.datetime.strptime(start.replace("Z", "+0000"), fmt)
        e = datetime.datetime.strptime(end.replace("Z", "+0000"), fmt)
        return max((e - s).total_seconds() / 86400.0, 0.0)
    except (ValueError, AttributeError):
        return 0.0


def kalshi_programs() -> list:
    """All active liquidity programs (paginated, next_cursor)."""
    rows, cursor = [], None
    for _ in range(50):  # shortcut: 50 pages x 10000 = generous cap
        params = {"status": "active", "type": "liquidity", "limit": 10000}
        if cursor:
            params["cursor"] = cursor
        page = _get(KALSHI_BASE + "/incentive_programs", params)
        rows.extend(page.get("incentive_programs") or [])
        cursor = page.get("next_cursor") or ""
        if not cursor:
            return rows
    return rows


def kalshi_schedules() -> list:
    return (_get(KALSHI_BASE + "/incentive_schedules", {}) or {}).get("schedules") or []


def poly_rewards() -> list:
    """Paginated /rewards/markets/current; next_cursor 'LTE=' marks the last page."""
    rows, cursor = [], ""
    for _ in range(200):  # shortcut: 200 pages x 500
        params = {}
        if cursor:
            params["next_cursor"] = cursor
        page = _get(POLY_BASE + "/rewards/markets/current", params)
        rows.extend(page.get("data") or [])
        cursor = page.get("next_cursor") or ""
        if cursor == "LTE=" or not cursor:
            return rows
    return rows


def poly_market_params(condition_id: str) -> dict:
    """Full CLOB parameters for one market (mos, mts, mbf, tbf, reward config)."""
    return _get(POLY_BASE + "/clob-markets/" + condition_id, {})


def normalize_kalshi(programs: list, schedules: list) -> list:
    """One normalized row per Kalshi market program."""
    out = []
    for p in programs:
        days = _days(p.get("start_date", ""), p.get("end_date", ""))
        raw = float(p.get("period_reward") or 0.0)
        out.append({
            "venue": "kalshi",
            "market_id": p.get("market_ticker") or "",
            "series_id": p.get("series_ticker") or "",
            "incentive_type": p.get("incentive_type") or "",
            "period_reward_units": raw,
            "period_days": round(days, 6),
            "reward_per_day_usd": raw / days / 10000.0 if days > 0 else 0.0,
            "target_size_fp": float(p.get("target_size_fp") or 0.0),
            "discount_factor_bps": int(p.get("discount_factor_bps") or 0),
            "max_spread_cents": None,
            "min_order_size": None,
            "min_tick": None,
            "maker_fee_bps": None,
            "taker_fee_bps": None,
            "start": p.get("start_date") or "",
            "end": p.get("end_date") or "",
            "family": family_flags(p.get("series_ticker"), p.get("event_ticker"),
                                   p.get("market_ticker")),
            "sample_cadence": "1s_walking_book",
            "source_url": KALSHI_BASE + "/incentive_programs",
            "in_schedules": _in_schedules(p, schedules),
        })
    out.sort(key=lambda r: -r["reward_per_day_usd"])
    return out


def _in_schedules(program: dict, schedules: list) -> bool:
    series = program.get("series_ticker") or ""
    event = program.get("event_ticker") or ""
    return any(s.get("series_ticker") == series or s.get("event_ticker") == event
               for s in schedules)


def normalize_poly(markets: list, clob_params: dict) -> list:
    """One normalized row per Polymarket reward-paying market.

    clob_params maps condition_id -> the /clob-markets/{condition_id} response.
    """
    out = []
    for m in markets:
        cfg = (m.get("rewards_config") or [{}])[0]
        rate = float(m.get("total_daily_rate") or cfg.get("rate_per_day") or 0.0)
        params = clob_params.get(m.get("condition_id") or "", {}) or {}
        rewards_cfg = params.get("r") or {}
        out.append({
            "venue": "polymarket",
            "market_id": m.get("condition_id") or "",
            "series_id": "",
            "incentive_type": "liquidity",
            "period_reward_units": None,
            "period_days": None,
            "reward_per_day_usd": rate,
            "target_size_fp": float(m.get("rewards_min_size") or 0.0),
            "discount_factor_bps": None,
            "max_spread_cents": float(m.get("rewards_max_spread") or 0.0),
            "min_order_size": params.get("mos"),
            "min_tick": params.get("mts"),
            "maker_fee_bps": params.get("mbf"),
            "taker_fee_bps": params.get("tbf"),
            "start": cfg.get("start_date") or "",
            "end": cfg.get("end_date") or "",
            "family": family_flags(m.get("question") or ""),
            "sample_cadence": "60s_random_sample",
            "source_url": POLY_BASE + "/rewards/markets/current",
            "rewards_max_spread": m.get("rewards_max_spread"),
            "rewards_min_size": m.get("rewards_min_size"),
            "asset_address": cfg.get("asset_address") or "",
        })
    return out


def write_surface(rows: list, out_dir: Path, stem: str) -> tuple:
    """Write ONE JSON + ONE CSV inside out_dir; refuse anything else."""
    out_dir = Path(out_dir)
    today = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d")
    json_path = out_dir / (stem + "_" + today + ".json")
    csv_path = out_dir / (stem + "_" + today + ".csv")
    for path in (json_path, csv_path):
        if not str(path.resolve()).startswith(str(out_dir.resolve())):
            raise ValueError("refusing to write outside " + str(out_dir))
    payload = {"fetched_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
               "count": len(rows), "rows": rows}
    json_path.write_text(json.dumps(payload, indent=1))
    if rows:
        with csv_path.open("w", newline="") as fh:
            writer = csv.DictWriter(fh, fieldnames=sorted(rows[0].keys()))
            writer.writeheader()
            for row in rows:
                writer.writerow({k: ("" if v is None else v) for k, v in row.items()})
    return json_path, csv_path


def _summary(rows: list, venue: str) -> str:
    active = [r for r in rows if r["reward_per_day_usd"] > 0]
    fam = [r for r in active if r["family"]]
    return ("%s: rows=%d paying=%d total_usd_per_day=%.0f "
            "family_flagged=%d family_usd_per_day=%.0f"
            % (venue, len(rows), len(active),
               sum(r["reward_per_day_usd"] for r in active), len(fam),
               sum(r["reward_per_day_usd"] for r in fam)))


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--out", default=None,
                    help="output directory override (tests); default is the evidence plane")
    ap.add_argument("--top-enrich", type=int, default=25,
                    help="enrich this many top-rate Poly markets with /clob-markets params")
    ap.add_argument("--max-poly-rows", type=int, default=20000)
    args = ap.parse_args(argv)

    try:
        programs = kalshi_programs()
        schedules = kalshi_schedules()
        k_rows = normalize_kalshi(programs, schedules)
    except (urllib.error.URLError, OSError) as exc:
        print("kalshi fetch failed:", exc, file=sys.stderr)
        k_rows = []
    try:
        p_rows_all = poly_rewards()[:args.max_poly_rows]
        clob = {}
        for m in sorted(p_rows_all,
                        key=lambda r: -(float(r.get("total_daily_rate") or 0.0)))[:args.top_enrich]:
            try:
                clob[m["condition_id"]] = poly_market_params(m["condition_id"])
            except (urllib.error.URLError, OSError, KeyError):
                continue
        p_rows = normalize_poly(p_rows_all, clob)
    except (urllib.error.URLError, OSError) as exc:
        print("polymarket fetch failed:", exc, file=sys.stderr)
        p_rows = []

    if not args.out:
        k_dir = EVIDENCE_ROOT / "kalshi_incentives"
        p_dir = EVIDENCE_ROOT / "polymarket_incentives"
    else:
        k_dir = p_dir = Path(args.out)
    for d in {k_dir, p_dir}:
        d.mkdir(parents=True, exist_ok=True)
    kj = write_surface(k_rows, k_dir, "reward_surface")[0]
    pj = write_surface(p_rows, p_dir, "reward_surface")[0]
    print(_summary(k_rows, "kalshi"))
    print(_summary(p_rows, "polymarket"))
    print("wrote", kj)
    print("wrote", pj)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())