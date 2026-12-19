"""
binance_us_dry_trader.py - dry/paper trader for Binance US + Predict.fun prediction markets.

Dry-run/paper only: no live orders, no DRY_RUN=false, no CONFIRM_LIVE.
Follows PolyUSPaperTrader patterns from poly_us_trader.py.

Architecture:
- predict_fun_client: read-only market data from Predict.fun REST/WS
- binance_us_client: read-only Binance.us account data (balance, etc.)
- binance_feed: spot price + volatility WebSocket feed
- crossvenue_edge: fair value edge calculation (same module as Poly US trader)
- gates.py: entry gates (cushion_z, distance, etc.) - shared module
- sizing.py: position sizing (Kelly + depth + impact caps) - shared module

State: JSON file under /var/lib/hydrogenbot/ (dry namespace, separate from Poly US)
"""

from __future__ import annotations

import argparse
import json
import logging
import math
import os
import queue
import re
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

import crossvenue_edge
import config
from binance_us_client import BinanceUSClient
from binance_feed import spot_price, sigma_per_minute
from predict_fun_client import PredictFunClient

log = logging.getLogger("binance_us_dry_trader")

STATE_FILE = Path("/var/lib/hydrogenbot/binance_us_dry_state.json")
LEDGER_FILE = Path("/var/lib/hydrogenbot/binance_us_dry_ledger.jsonl")

MAX_OPEN_POSITIONS = 25
MAX_HOURS_TO_EXPIRY = 24.0
# Tier-1 approved band: 85-90c (90-99c loses money per PolyTest 17,002 trades).
# Hardcoded here rather than via config.ENTRY_BAND_MAX (=99) to match Poly US trader.
ENTRY_BAND_MIN = 85
ENTRY_BAND_MAX = 90
MIN_DEPTH_CONTRACTS = float(getattr(config, "MIN_DEPTH_CONTRACTS", 10.0))
DAILY_LOSS_LIMIT_DOLLARS = float(getattr(config, "POLY_DAILY_LOSS_LIMIT_DOLLARS", 5.0))


def _configure_logging() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)-8s %(name)s — %(message)s",
    )


def _slug_static(slug: str, market: dict) -> dict:
    """Extract static facts from a Predict.fun market payload.

    Predict.fun market grammar (measured):
      id: "btc-updown-15m-2026-12-19-0645z"
      question: "Will BTC be above $100,000 at 2026-12-19 06:45 UTC?"
      asset: {"symbol": "BTC"}
      strike: {"value": 100000}
      marketType: "ASSET_PRICE_MARKET_TYPE_ABOVE_BELOW"
      windowEnd: "2026-12-19T06:45:00Z"
      outcomePrices: ["0.87", "0.13"]
    """
    asset = market.get("asset", {}).get("symbol", "").upper()
    strike = market.get("strike", {}).get("value")
    if strike is None:
        strike = market.get("strikePrice")
    end_date = market.get("windowEnd") or market.get("expiry")
    outcome_prices = market.get("outcomePrices", [])
    yes_price = float(outcome_prices[0]) if len(outcome_prices) > 0 else None
    no_price = float(outcome_prices[1]) if len(outcome_prices) > 1 else None

    return {
        "slug": slug,
        "asset": asset,
        "strike_val": float(strike) if strike is not None else None,
        "end_date": end_date,
        "event_slug": market.get("eventId", slug),
        "yes_price": yes_price,
        "no_price": no_price,
    }


def _parse_end_date(end_date: str | None) -> Optional[datetime]:
    if not end_date:
        return None
    for fmt in ("%Y-%m-%dT%H:%M:%SZ", "%Y-%m-%dT%H:%M:%S.%fZ", "%Y-%m-%d %H:%M:%S"):
        try:
            return datetime.strptime(end_date, fmt).replace(tzinfo=timezone.utc)
        except ValueError:
            continue
    try:
        return datetime.fromisoformat(end_date.replace("Z", "+00:00"))
    except ValueError:
        return None


def _hours_left(end_date: str | None) -> Optional[float]:
    dt = _parse_end_date(end_date)
    if dt is None:
        return None
    return (dt - datetime.now(timezone.utc)).total_seconds() / 3600.0


def _own_side_prob(ref_prob: float, side: str) -> float:
    """P(the side we actually buy wins). ref_prob = P(YES/long outcome wins)."""
    return ref_prob if side == "yes" else 1.0 - ref_prob


def _execution_fee_cents(price: float, is_taker: bool) -> float:
    """Taker fee in cents for one contract at price p: 7% * C * P * (1-P).

    Predict.fun fee structure mirrors Kalshi: taker fee = 7% x C x P x (1-P),
    maker fee = 0%. Dry-run default is taker (immediate fill), maker is opt-in.
    """
    if not is_taker:
        return 0.0
    c = 1.0  # one contract = $1
    p = price
    return 0.07 * c * p * (1 - p)


def _fill_buy_price(displayed: float, ask: Optional[float]) -> Optional[float]:
    """Paper taker fill at best ask + 1 tick slippage."""
    if ask is None:
        return None
    return round(ask + 0.01, 4)


def _fill_sell_price(mark: float, bid: Optional[float]) -> Optional[float]:
    """Paper sell fill at best bid - 1 tick slippage."""
    if bid is None:
        return None
    return round(bid - 0.01, 4)


class BinanceUSDryTrader:
    """Dry/paper trader for Binance US + Predict.fun prediction markets."""

    def __init__(self, initial_cash: float = 35.0, reset: bool = False, live_mode: bool = False):
        self.state_file = STATE_FILE
        self.ledger_file = LEDGER_FILE
        self.max_open_positions = MAX_OPEN_POSITIONS
        self.live_mode = live_mode
        self._preview_validated: set = set()
        self._reject_counts: dict = {}
        self._static_cache: dict = {}
        self._ledger_q: queue.Queue = queue.Queue(maxsize=1024)
        self._ledger_thread: Optional[threading.Thread] = None
        self._ledger_lock = threading.Lock()
        self._ledger_count_lock = threading.Lock()
        self._ledger_pending = 0
        self._ledger_dropped = 0
        self.max_hours_to_expiry = MAX_HOURS_TO_EXPIRY
        self.ruin_halted = False
        self.calibration_halted = False
        self.calibration_reason = "not started"
        self.calibration_probing = False
        self.daily_realized_pnl = 0.0
        self.window_budget = round(initial_cash * 0.03, 2)
        self.window_spent = 0.0
        self.book_unreadable = 0

        if reset:
            self.state = self.reset_state(initial_cash)
        else:
            self.state = self._load_state(initial_cash)

        # Venue clients
        self.binance_client = BinanceUSClient()
        self.predict_client = PredictFunClient()

        # Adaptive vol scaling (same module as Poly US trader)
        try:
            from crossvenue_edge import AdaptiveVolatilityScaler
            base_min_z = float(getattr(config, "GATES_MIN_CUSHION_Z", 0.10))
            self.vol_scaler = AdaptiveVolatilityScaler(
                base_sigma=float(getattr(config, "MODEL_VOLATILITY", 0.80)),
                base_min_z=base_min_z,
            )
        except Exception:
            self.vol_scaler = None
        self.adjusted_sigma = float(getattr(config, "MODEL_VOLATILITY", 0.80))
        self.adjusted_min_z = float(getattr(config, "GATES_MIN_CUSHION_Z", 0.10))

        log.info(
            "Binance US dry trader initialized: cash=%.2f min_z=%.2f entry_band=%d-%d",
            initial_cash, self.adjusted_min_z, ENTRY_BAND_MIN, ENTRY_BAND_MAX,
        )

    # -- State management -----------------------------------------------------

    def reset_state(self, initial_cash: float) -> dict:
        state = {
            "cash": round(initial_cash, 4),
            "realized_pnl": 0.0,
            "lifetime_realized_pnl": 0.0,
            "positions": [],
            "resting_orders": [],
            "cycles": 0,
            "trades": 0,
            "window_budget": round(initial_cash * 0.03, 2),
            "window_spent": 0.0,
            "daily_realized_pnl": 0.0,
            "daily_loss_date": datetime.now(timezone.utc).date().isoformat(),
        }
        self._save_state(state)
        return state

    def _load_state(self, initial_cash: float) -> dict:
        try:
            data = json.loads(self.state_file.read_text())
            # Reset daily P&L if new day
            today = datetime.now(timezone.utc).date().isoformat()
            if data.get("daily_loss_date") != today:
                data["daily_realized_pnl"] = 0.0
                data["daily_loss_date"] = today
            # Reset window budget if needed
            if data.get("window_spent", 0) >= data.get("window_budget", initial_cash * 0.03):
                data["window_spent"] = 0.0
                data["window_budget"] = round((data.get("cash", initial_cash) + sum(p.get("cost", 0) for p in data.get("positions", []))) * 0.03, 2)
            return data
        except (FileNotFoundError, json.JSONDecodeError):
            return self.reset_state(initial_cash)

    def _save_state(self, state: dict) -> None:
        self.state_file.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.state_file.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(state, indent=2))
        tmp.replace(self.state_file)

    def _append_ledger(self, record: dict) -> None:
        self.ledger_file.parent.mkdir(parents=True, exist_ok=True)
        with open(self.ledger_file, "a") as f:
            f.write(json.dumps(record) + "\n")

    def _track_daily_realized(self, pnl: float) -> None:
        today = datetime.now(timezone.utc).date().isoformat()
        if self.state.get("daily_loss_date") != today:
            self.state["daily_realized_pnl"] = 0.0
            self.state["daily_loss_date"] = today
        self.state["daily_realized_pnl"] = round(
            self.state.get("daily_realized_pnl", 0.0) + pnl, 4
        )

    def _daily_loss_halted(self) -> bool:
        return self.state.get("daily_realized_pnl", 0.0) <= -DAILY_LOSS_LIMIT_DOLLARS

    # -- Market scanning ------------------------------------------------------

    def scan_markets(self) -> list[dict]:
        """Fetch crypto markets from Predict.fun REST API (CRYPTO_UP_DOWN variant).

        Filters to crypto up/down markets only — the variant that trades on
        crypto asset price movements. Non-crypto markets are excluded.
        """
        try:
            markets = self.predict_client.get_crypto_markets()
            if not isinstance(markets, list):
                return []
            self._record_market_stats(markets)
            return markets
        except Exception as e:
            log.warning("Failed to fetch Predict.fun crypto markets: %s", type(e).__name__)
            return []

    def _record_market_stats(self, markets: list[dict]) -> None:
        """Log per-asset crypto market statistics for flow monitoring."""
        from collections import Counter

        asset_counts: Counter[str] = Counter()
        price_ranges: dict[str, list[float]] = {}
        for m in markets:
            static = _slug_static(m.get("id") or m.get("slug") or "", m)
            asset = static.get("asset")
            if asset:
                asset_counts[asset] += 1
                yes_price = static.get("yes_price")
                if yes_price is not None:
                    price_ranges.setdefault(asset, []).append(yes_price)

        if asset_counts:
            stats = " | ".join(
                f"{asset}: {n} markets"
                + (f", yes-price {min(ps):.2f}-{max(ps):.2f}" if asset in price_ranges else "")
                for asset, n in asset_counts.most_common()
                for ps in [price_ranges.get(asset, [])]
            )
            log.info("Crypto market stats: %s", stats)

    def evaluate_opportunity(self, market: dict) -> dict | None:
        """Evaluate a Predict.fun market for a tradeable opportunity.

        Returns an opportunity dict or None if rejected.
        """
        slug = market.get("id") or market.get("slug")
        if not slug:
            return None

        _static = _slug_static(slug, market)
        terms = _static
        end_dt = _static["end_date"]
        hours_left = _hours_left(_static["end_date"])

        # Only trade markets expiring within max_hours_to_expiry
        if hours_left is not None:
            if hours_left <= 0.0 or hours_left > self.max_hours_to_expiry:
                return None

        symbol = _static["asset"]
        strike_val = _static["strike_val"]
        yes_price = _static["yes_price"]
        no_price = _static["no_price"]

        # Get spot price from Binance feed
        spot = spot_price(symbol) if symbol else None
        if spot is None or spot <= 0:
            log.debug("No spot price for %s — skipping", symbol)
            return None

        # Get volatility
        vol = sigma_per_minute(symbol) if symbol else None
        if vol is None:
            vol = self.adjusted_sigma

        # Evaluate crossvenue edge (same module as Poly US trader)
        cv_edge = crossvenue_edge.evaluate_crossvenue_edge(
            market, sigma_floor=self.adjusted_sigma
        )

        # Choose best edge
        chosen_edge = cv_edge
        if chosen_edge is None:
            # Fallback: compute simple edge from Predict.fun prices vs spot
            # For updown markets: P(spot > strike) from GBM
            from gbm import prob_above_zero_drift, GBMParams
            params = GBMParams(
                spot=spot, strike=strike_val or spot,
                minutes_left=max(hours_left * 60, 1) if hours_left else 60,
                sigma_per_min=vol / math.sqrt(365.0 * 24.0 * 60.0),
            )
            ref_prob = prob_above_zero_drift(params)
            chosen_edge = {
                "ref_prob": ref_prob,
                "best_side": "yes" if ref_prob >= 0.5 else "no",
                "best_price": yes_price if ref_prob >= 0.5 else no_price,
                "best_edge_cents": abs(ref_prob - 0.5) * 100,
                "spot": spot,
                "strike": strike_val,
            }

        if chosen_edge is None:
            return None

        # Entry band filter: only trade prices in 85-90c (profitable per Tier-1 review)
        best_price = chosen_edge["best_price"]
        if best_price is None:
            return None
        if not (ENTRY_BAND_MIN / 100.0 <= best_price <= ENTRY_BAND_MAX / 100.0):
            log.debug("Price %.4f outside band %d-%dc — skipping %s",
                      best_price, ENTRY_BAND_MIN, ENTRY_BAND_MAX, slug)
            return None

        side = chosen_edge["best_side"]
        ref_prob = float(chosen_edge.get("ref_prob") or 0.0)
        side_prob = _own_side_prob(ref_prob, side)

        # Cushion z gate
        if strike_val and spot and spot > 0 and hours_left:
            minutes_left = hours_left * 60.0
            sigma_per_sqrt_min = self.adjusted_sigma / math.sqrt(525600.0)
            denom = sigma_per_sqrt_min * math.sqrt(minutes_left)
            if denom > 0:
                z = abs(math.log(spot / strike_val)) / denom
                if z < self.adjusted_min_z:
                    log.debug("Cushion z %.2f < min_z %.2f — denying %s",
                              z, self.adjusted_min_z, slug)
                    return None

        # Edge hurdle: net edge must clear fee + margin
        fill_price = _fill_buy_price(best_price, best_price)
        if fill_price is None:
            return None
        net_edge_cents = (side_prob - fill_price) * 100.0
        hurdle_cents = _execution_fee_cents(fill_price, is_taker=True) + 0.5
        if net_edge_cents < hurdle_cents:
            log.debug("Edge %.1fc < hurdle %.1fc — skipping %s",
                      net_edge_cents, hurdle_cents, slug)
            return None

        return {
            "slug": slug,
            "side": side,
            "price": best_price,
            "ref_prob": ref_prob,
            "side_prob": side_prob,
            "spot": spot,
            "strike": strike_val,
            "source": "crossvenue_gbm",
            "fill_price": fill_price,
            "net_edge_cents": net_edge_cents,
            "asset": symbol,
            "hours_left": hours_left,
        }

    # -- Trade execution (paper/dry only) -------------------------------------

    def execute_paper_trade(self, opp: dict) -> bool:
        """Execute a paper trade from the bankroll. Dry-run only."""
        slug = opp["slug"]
        side = opp["side"]
        price = opp["price"]
        fill_price = opp["fill_price"]

        # Ruin halt
        if self.ruin_halted:
            log.info("Ruin halt active — refusing new entries")
            return False

        # Daily loss halt
        if self._daily_loss_halted():
            log.info("Daily loss limit reached — refusing new entries")
            return False

        # Already in this market?
        if any(p["slug"] == slug for p in self.state["positions"]):
            return False

        # Max concurrent positions
        if len(self.state["positions"]) >= self.max_open_positions:
            return False

        # Cash reserve floor (30%)
        total_mtm = sum(p.get("mtm_value", p.get("cost", 0.0)) for p in self.state["positions"])
        total_balance = round(self.state["cash"] + total_mtm, 2)
        min_cash_floor = total_balance * 0.30
        if self.state["cash"] <= min_cash_floor:
            return False

        # Window budget
        window_budget = self.state.get("window_budget", round(total_balance * 0.03, 2))
        window_spent = self.state.get("window_spent", 0.0)
        available_window_budget = max(0.0, window_budget - window_spent)
        if available_window_budget < 0.90:
            return False

        available_cash = max(0.0, self.state["cash"] - min_cash_floor)
        max_trade_dollars = round(total_balance * 0.03, 2)
        max_trade_dollars = min(max_trade_dollars, available_window_budget, available_cash)

        qty = int(max_trade_dollars / fill_price)
        if qty < 1:
            return False

        cost = round(qty * fill_price, 4)
        if cost > available_window_budget or cost > available_cash:
            return False

        # Execute paper trade
        self.state["cash"] = round(self.state["cash"] - cost, 4)
        self.state["window_spent"] = round(self.state.get("window_spent", 0.0) + cost, 4)
        self.state["trades"] = int(self.state.get("trades", 0)) + 1

        position = {
            "slug": slug,
            "side": side,
            "qty": qty,
            "price": fill_price,
            "cost": cost,
            "asset": opp.get("asset", ""),
            "strike": opp.get("strike"),
            "entry_time": datetime.now(timezone.utc).isoformat(),
            "hours_left": opp.get("hours_left"),
        }
        self.state["positions"].append(position)

        self._append_ledger({
            "event": "paper_fill",
            "slug": slug,
            "side": side,
            "qty": qty,
            "fill_price": fill_price,
            "cost": cost,
            "ref_prob": opp.get("ref_prob"),
            "source": opp.get("source"),
            "cash_after": self.state["cash"],
            "timestamp": datetime.now(timezone.utc).isoformat(),
        })
        self._save_state(self.state)

        log.info("PAPER FILL %s %s qty=%d price=%.4f cost=%.4f cash=%.4f",
                 slug, side, qty, fill_price, cost, self.state["cash"])
        return True

    def check_settlements(self, market_map: dict[str, dict]) -> None:
        """Check settled positions and record P&L."""
        now = datetime.now(timezone.utc)
        active = []
        for pos in self.state.get("positions", []):
            slug = pos["slug"]
            m_info = market_map.get(slug)
            if m_info is None:
                active.append(pos)
                continue

            # Check if market has settled
            outcome_prices = m_info.get("outcomePrices", [])
            if not outcome_prices:
                active.append(pos)
                continue

            # Determine winning side
            # For updown markets: outcomePrices[0] = YES price, [1] = NO price
            # Settled: one is 1.0 (winner), one is 0.0 (loser)
            yes_price = float(outcome_prices[0]) if len(outcome_prices) > 0 else None
            no_price = float(outcome_prices[1]) if len(outcome_prices) > 1 else None

            if yes_price is None or no_price is None:
                active.append(pos)
                continue

            yes_won = yes_price >= 0.5
            pos_won = (pos["side"] == "yes" and yes_won) or (pos["side"] == "no" and not yes_won)

            # P&L: if won, payout = qty * 1.0 (contract settles to $1); cost was qty * entry_price
            if pos_won:
                payout = round(pos["qty"] * 1.0, 4)
            else:
                payout = 0.0
            pnl = round(payout - pos["cost"], 4)

            self.state["cash"] = round(self.state["cash"] + payout, 4)
            self.state["realized_pnl"] = round(self.state.get("realized_pnl", 0.0) + pnl, 4)
            self.state["lifetime_realized_pnl"] = round(
                float(self.state.get("lifetime_realized_pnl", 0.0)) + pnl, 4
            )
            self._track_daily_realized(pnl)

            self._append_ledger({
                "event": "settlement",
                "slug": slug,
                "side": pos["side"],
                "qty": pos["qty"],
                "entry_price": pos["price"],
                "payout": payout,
                "pnl": pnl,
                "won": pos_won,
                "cash_after": self.state["cash"],
                "timestamp": now.isoformat(),
            })

            log.info("SETTLED %s %s qty=%d pnl=%.4f cash=%.4f",
                     slug, pos["side"], pos["qty"], pnl, self.state["cash"])
        self.state["positions"] = active
        self._save_state(self.state)

    # -- Main cycle -----------------------------------------------------------

    def cycle(self) -> None:
        """Run one full cycle."""
        self.state["cycles"] = int(self.state.get("cycles", 0)) + 1
        log.info("Cycle %d starting", self.state["cycles"])

        # Refresh balance from Binance.us (read-only)
        try:
            acct = self.binance_client.get_account()
            balances = {b["asset"]: float(b.get("free", 0)) for b in acct.get("balances", [])}
            usd_balance = balances.get("USD", 0.0) + balances.get("USDC", 0.0)
            log.debug("Binance.us USD balance: %.2f", usd_balance)
        except Exception as e:
            log.debug("Binance.us account fetch failed: %s", type(e).__name__)

        # Scan Predict.fun markets
        markets = self.scan_markets()
        market_map = {m.get("id") or m.get("slug"): m for m in markets if m.get("id") or m.get("slug")}

        # Check settlements first
        self.check_settlements(market_map)

        # Evaluate each market
        for market in markets:
            opp = self.evaluate_opportunity(market)
            if opp is None:
                continue
            self.execute_paper_trade(opp)

        self._save_state(self.state)
        log.info("Cycle %d complete: cash=%.4f trades=%d positions=%d",
                 self.state["cycles"], self.state["cash"],
                 self.state.get("trades", 0), len(self.state.get("positions", [])))


def main() -> None:
    _configure_logging()
    parser = argparse.ArgumentParser(description="Binance US Dry/Paper Trader")
    parser.add_argument("--once", action="store_true", help="Run single cycle and exit")
    parser.add_argument("--interval", type=int, default=15, help="Seconds between cycles (default 15)")
    parser.add_argument("--status", action="store_true", help="Show current paper state and exit")
    parser.add_argument("--reset", nargs="?", const=35.0, type=float, default=None,
                        help="Reset paper bankroll to starting balance (default: 35.0)")
    args = parser.parse_args()
    config.DRY_RUN = True  # Always dry-run

    init_cash = args.reset if args.reset is not None else 35.0

    if args.status:
        trader = BinanceUSDryTrader(initial_cash=init_cash)
        print(json.dumps(trader.state, indent=2))
        return

    trader = BinanceUSDryTrader(initial_cash=init_cash, reset=(args.reset is not None))

    if args.once:
        trader.cycle()
        return

    # Continuous mode
    try:
        while True:
            trader.cycle()
            time.sleep(args.interval)
    except KeyboardInterrupt:
        log.info("Shutting down")


if __name__ == "__main__":
    main()
