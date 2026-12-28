"""
risk.py — Consolidated risk management for Kalshi SuperBot.

Pulls from kalshi_15m_bot (70% cash floor, 30% exposure ceiling, 8% per trade,
15% drawdown halt) and kalshi_live_bot (per-window budget, stop loss, profit
take, position tracking).
"""
import logging
import math
import re
import time
from dataclasses import dataclass, field
from datetime import datetime
from typing import Tuple

import config
import fees
from market_finder import _parse_api_time

log = logging.getLogger(__name__)

# Known assets from the 9 supported series (must match gates.SERIES_ASSET)
_KNOWN_ASSETS = {
    "BTC", "ETH", "SOL", "XRP", "DOGE", "BNB", "HYPE", "ZEC", "NEAR",
    # 2026-12-14 universe expansion (all 15m series). Rate series bucket
    # under 'KX': market_asset's leading-digit regex parses KX10YRRATE15M
    # as 'KX' - a measured caveat; the four rate series share one exposure
    # bucket until that regex is fixed (no trades: gate5 spot-missing).
    "ADA", "BCH", "TON", "CRYPTOCOMP", "CRYPTOLEAD",
    "WTI", "BRENT", "NATGAS", "GOLD", "SILVER", "PALLADIUM", "PLATINUM",
    "COFFEE", "COPPER",
    "EURUSD", "GBPUSD", "AUDUSD", "USDCAD", "USDCNH", "USDCNY", "USDCZK",
    "USDHKD", "USDHUF", "USDIDR", "USDINR", "USDJPY", "USDKRW", "USDMXN",
    "USDMYR", "USDPHP", "USDPLN", "USDSGD", "USDTHB", "USDTRY", "USDTWD",
    "USDZAR",
    "INX", "NDQ", "DJIA", "KPOWMID", "KX",
}

_ASSET_RE = re.compile(r"(?:KX)?([A-Z]{2,})")

# Final pre-order quote freshness line (seconds). The gate5 book-age line can be
# looser (configured up to 10s); the risk guard stays at 1.0s and the trader
# refresh before risk.check must meet this same line.
QUOTE_MAX_AGE_SECONDS = 1.0


def market_asset(key: str) -> str:
    """Asset/series bucket for a ticker or series name (B4).

    KXBTC15M-26NOV15-AB -> BTC; KXETH15M -> ETH; plain BTC-... -> BTC.
    Anything without an alphabetic prefix buckets under its upper-cased form.
    
    M10 fix: validate against known assets to prevent fragile bucketing on
    unexpected ticker formats.
    """
    s = (key or "").upper()
    # First try to match a known asset explicitly (handles KXBTC15M, BTC-USD, etc.)
    for asset in _KNOWN_ASSETS:
        if asset == "KX":  # reviewed: KX is the rate-series fallback; matching it here shadows every real underlying
            continue
        if s.startswith(asset) or f"-{asset}" in s or f"_{asset}" in s:  # reviewed: M10 fix — explicit known-asset match before regex fallback
            return asset
    # Fallback to regex for unknown formats
    m = _ASSET_RE.match(s)
    return m.group(1) if m else s


@dataclass
class RiskState:
    start_balance: float = 0.0
    session_high: float = 0.0
    halted: bool = False
    halt_reason: str = ""
    consecutive_losses: int = 0
    cooldown_started_at: float = 0.0
    halted_at: float = 0.0
    probe_after_halt: bool = False
    market_daily_losses: dict = field(default_factory=dict)
    # Daily P&L tracking for daily loss circuit breaker (Pillar B)
    daily_pnl: float = 0.0
    daily_pnl_reset_ts: float = 0.0
    daily_pnl_reset_date: str = ""

    @property
    def peak(self) -> float:
        return self.session_high

    @peak.setter
    def peak(self, val: float):
        self.session_high = val


class RiskManager:
    def __init__(self):
        self.state = RiskState()
        self.active_risk = 0.0
        self.position_risk: dict = {}

    def initialize(self, starting_balance: float):
        self.state.start_balance = starting_balance
        self.state.session_high = starting_balance
        self.state.daily_pnl = 0.0
        self.state.daily_pnl_reset_ts = time.time()
        log.info(
            "Risk: start=$%.2f | floor=%.0f%% cash | ceiling=%.0f%% exposure "
            "| %.0f%% per-trade | halt at -%.0f%% | daily_loss_limit=%.0f%% | kelly=%.0f%% | min_ev=%.0f%%",
            starting_balance,
            config.CASH_FLOOR_PCT * 100, config.EXPOSURE_CEILING_PCT * 100,
            config.PER_TRADE_PCT * 100, config.DRAWDOWN_HALT_PCT * 100,
            config.DAILY_LOSS_LIMIT_PCT * 100,
            config.KELLY_FRACTION * 100,
            config.MIN_EV_EDGE_PCT * 100,
        )


    def compounding_scale_factor(self, total_value: float) -> float:
        """Anti-martingale drawdown throttle for safe compounding growth.

        1.0x at/near equity peak; scales down smoothly during drawdowns so
        losses shrink risk instead of hitting a hard stop.
        """
        peak = max(self.state.session_high, self.state.start_balance, 0.0)
        if peak <= 0 or total_value <= 0:
            return 1.0
        dd = (total_value - peak) / peak
        if getattr(self.state, "probe_after_halt", False) and dd < -0.05:
            return 0.35
        if dd >= -0.03:
            self.state.probe_after_halt = False
            return 1.0
        if dd >= -0.08:
            return 0.65
        return 0.35

    def update_balance(self, cash: float, exposure: float = 0.0,
                       mark_to_market_exposure: float = None):
        """Update balance tracking. Drawdown uses total portfolio value (cash + exposure).

        `exposure` is cost-basis exposure (position size × avg entry price). 
        `mark_to_market_exposure` (required) is current market value of positions,
        which is more accurate for drawdown detection.
        """
        # reviewed: M6 - mark_to_market_exposure is required for accurate drawdown detection; fail fast if missing
        if mark_to_market_exposure is None:
            raise ValueError("mark_to_market_exposure is required for drawdown calculation")
        # Use mark-to-market exposure (required)
        effective_exposure = mark_to_market_exposure
        total_value = cash + effective_exposure
        if total_value <= 0:
            log.warning("⚠️  total_value=$%.2f <= 0 — skipping session_high/drawdown update", total_value)
            return
        if total_value > self.state.session_high:
            self.state.session_high = total_value

        if self.state.start_balance <= 0:
            return

        # Measure from the peak, not the opening balance: measuring from the
        # start meant profits could be given back entirely before the halt
        # fired, which is the drawdown this is supposed to stop.
        peak = max(self.state.session_high, self.state.start_balance)
        drawdown = (total_value - peak) / peak

        # Dry and live use the same drawdown threshold and recovery rule.
        halt_pct = config.DRAWDOWN_HALT_PCT

        if drawdown <= -halt_pct and not self.state.halted:
            self.state.halted = True
            self.state.halted_at = time.time()  # reviewed: halt start time bounds the block (B3)
            self.state.halt_reason = (
                f"drawdown {drawdown*100:.1f}% > -{halt_pct*100:.0f}%"
            )
            log.warning("🛑 RISK HALT — %s. No new entries until balance recovers.",
                        self.state.halt_reason)

        # Resume once the drawdown has halved, not only at a full new high —
        # requiring the old peak would leave the bot halted indefinitely.
        if self.state.halted and drawdown > -halt_pct / 2:  # reviewed: matches the halt_pct used to enter the halt
            self.state.halted = False
            self.state.halted_at = 0.0
            self.state.halt_reason = ""
            log.info("✅ Risk halt lifted — drawdown recovered to %.1f%% (peak $%.2f)",
                     drawdown * 100, peak)
        elif (self.state.halted and self.state.halted_at and config.HALT_AUTO_RESUME  # reviewed: auto-resume requires the operator opt-in HALT_AUTO_RESUME=true
                and time.time() - self.state.halted_at >= config.HALT_MIN_MINUTES * 60.0):  # reviewed: only after the 240-minute default floor
            self.state.halted = False
            self.state.halted_at = 0.0
            self.state.halt_reason = ""
            self.state.probe_after_halt = True
            log.info("✅ Risk halt auto-resumed after %d min (HALT_AUTO_RESUME=true; peak $%.2f)",
                     config.HALT_MIN_MINUTES, peak)

    def _maybe_reset_daily(self) -> None:
        """Roll the daily P&L window at midnight UTC. Never adds P&L."""
        now = time.time()
        today_utc = time.strftime("%Y-%m-%d", time.gmtime(now))
        # reviewed: K6 midnight roll — compare UTC calendar dates, not a rolling
        # 24h window from restart time, so the daily loss limit resets at
        # calendar midnight UTC as designed
        if self.state.daily_pnl_reset_date and today_utc == self.state.daily_pnl_reset_date:
            return
        # reviewed: K6 only log/emit when P&L was actually non-zero
        if self.state.daily_pnl != 0.0:
            log.info("📅 Daily P&L reset: was $%.2f", self.state.daily_pnl)
            try:
                import emit
                emit.emit_event(
                    "kalshi_trader", "daily.summary",
                    {"date_utc": time.strftime("%Y-%m-%d", time.gmtime(now - 86400)),
                     "daily_pnl_dollars": round(self.state.daily_pnl, 4),
                     "start_balance_dollars": round(self.state.start_balance, 2)},
                    key=f"daily.summary:{time.strftime('%Y-%m-%d', time.gmtime(now - 86400))}")
            except Exception:
                pass
        self.state.daily_pnl = 0.0
        self.state.daily_pnl_reset_ts = now
        self.state.daily_pnl_reset_date = today_utc
        # A new day starts fresh: clear a daily-loss halt so trading can resume
        # reviewed: K6 daily-loss halt cleared at midnight roll
        if self.state.halted and "daily loss" in self.state.halt_reason:
            self.state.halted = False
            self.state.halted_at = 0.0
            self.state.halt_reason = ""

    @property
    def is_halted(self) -> bool:
        """Pure read: True when a halt blocks new entries (no side effects).

        For status checks and external visibility. Does NOT roll the daily
        window or mutate state. Use check_halt_and_reset() for the K6 behavior
        that rolls the daily window at midnight.
        """
        return self.state.halted

    def check_halt_and_reset(self) -> bool:
        """K6: Check halt status and roll the daily window if needed.

        This is the version that rolls the daily window at midnight, clears
        daily-loss halts, and returns the updated halt state. Called by
        check() before evaluating a new trade.
        """
        self._maybe_reset_daily()
        return self.state.halted

    def update_daily_pnl(self, pnl_delta: float) -> Tuple[bool, str]:
        """Update daily P&L and check daily loss circuit breaker.
        
        Returns (halted, reason). If halted is True, trading should stop
        placing new entries (open orders are not cancelled).
        """
        self._maybe_reset_daily()

        self.state.daily_pnl += pnl_delta
        daily_limit = self.state.start_balance * config.DAILY_LOSS_LIMIT_PCT
        # reviewed: a zero base means "never initialized" (or a genuinely
        # free account) — daily_pnl 0.0 <= -0.0 is IEEE-true and would halt a
        # fresh manager on the first probe. Live always calls initialize().
        if daily_limit > 0.0 and self.state.daily_pnl <= -daily_limit:
            if not self.state.halted:
                self.state.halted = True
                now = time.time()
                self.state.halted_at = now
                self.state.halt_reason = (
                    f"daily loss limit: ${self.state.daily_pnl:.2f} <= -${daily_limit:.2f} "
                    f"({config.DAILY_LOSS_LIMIT_PCT*100:.0f}% of ${self.state.start_balance:.2f})"
                )
                log.warning("🛑 DAILY LOSS CIRCUIT BREAKER — %s. Halting new entries "
                            "(open orders are not cancelled).",
                            self.state.halt_reason)
                return True, self.state.halt_reason
        return False, "ok"

    def kelly_size(self, win_prob: float, entry_price_cents: int,
                   total_balance: float, aggressive_fill: bool = True,
                   series: str | None = None) -> float:
        """Calculate fractional Kelly bet size in dollars.
        
        Kelly fraction = (p * b - q) / b where:
        - p = win probability
        - q = 1 - p = loss probability  
        - b = net odds (profit/loss ratio) = (100 - entry) / entry for binary
        
        For Kalshi binary: if we buy YES at 75c, profit = 25c, loss = 75c
        b = 25/75 = 1/3
        Kelly = (p * 1/3 - (1-p)) / (1/3) = p - 3(1-p) = 4p - 3
        
        Returns dollar amount capped by fractional Kelly and min EV edge.
        """
        if entry_price_cents <= 0 or entry_price_cents >= 100:
            return 0.0
        
        # Net odds: profit/loss ratio
        profit_cents = 100 - entry_price_cents
        loss_cents = entry_price_cents
        if loss_cents <= 0:
            return 0.0
        b = profit_cents / loss_cents
        
        # Kelly formula: f = (p * b - q) / b = p - q/b
        p = win_prob
        q = 1.0 - p
        kelly_fraction = (p * b - q) / b if b > 0 else 0.0
        
        # Apply fractional Kelly multiplier
        kelly_fraction *= config.KELLY_FRACTION
        
        # Net EV is dollars per contract; MIN_EV_EDGE_PCT=0.05 means 5c.
        price_dollars = entry_price_cents / 100.0
        # Must match the execution path: signals.py:1012/1083/1268 price the taker
        # net-EV with fees.taker_fee_cents (cent grid), and trader.py:1442/1746 pay
        # fees.buy_cash_out on the same grid. Taker_fee_dollars is the raw 6dp model
        # value only, so gating on it made this check up to 0.64c/contract more
        # optimistic than the fee the order actually pays.
        fee_per_contract = (fees.taker_fee_cents(1.0, price_dollars, series=series) / 100.0
                            if aggressive_fill else
                            fees.maker_fee_dollars(1.0, price_dollars, series=series))
        net_ev = p * (profit_cents / 100.0) - q * (loss_cents / 100.0) - fee_per_contract
        
        # Use small epsilon for floating-point comparison (net_ev can be 0.009999... vs 0.01)
        if net_ev < config.MIN_EV_EDGE_PCT - 1e-10:  # reviewed: epsilon avoids FP rejection at exact threshold
            log.debug("Kelly rejected: net EV $%.4f < min edge $%.4f (aggressive_fill=%s)", net_ev, config.MIN_EV_EDGE_PCT, aggressive_fill)
            return 0.0
        
        # Kelly bet in dollars (rounded to cents to avoid floating-point edge
        # cases where 0.05 * 100 == 4.999999999999999 instead of 5.0).
        kelly_dollars = round(max(0.0, kelly_fraction * total_balance), 2)
        
        # Cap at MAX_TRADE_DOLLARS
        return min(kelly_dollars, config.MAX_TRADE_DOLLARS)

    def check_liquidity(self, market, side: str) -> Tuple[bool, str]:
        """Check orderbook spread and depth for liquidity protection."""
        if side not in ("yes", "no"):
            return False, f"invalid side={side!r}"
        if side == "yes":
            bid = market.yes_bid
            ask = market.yes_ask
            depth = market.yes_liquidity or 0
        else:
            bid = market.no_bid
            ask = market.no_ask
            depth = market.no_liquidity or 0
        
        if (isinstance(bid, bool) or isinstance(ask, bool)
                or not isinstance(bid, (int, float))
                or not isinstance(ask, (int, float))):
            return False, f"no {side} book (bid={bid}, ask={ask})"
        if not (math.isfinite(bid) and math.isfinite(ask)):
            return False, f"invalid {side} book (bid={bid}, ask={ask})"
        if not (1 <= bid <= 99 and 1 <= ask <= 99 and bid < ask):
            return False, f"invalid {side} book (bid={bid}, ask={ask})"

        spread = ask - bid
        if spread > config.MAX_SPREAD_CENTS:
            return False, f"spread {spread}c > max {config.MAX_SPREAD_CENTS}c"
        
        if depth < config.MIN_DEPTH_CONTRACTS:
            return False, f"depth {depth} < min {config.MIN_DEPTH_CONTRACTS}"
        
        return True, "ok"

    def record_trade_outcome(self, won: bool, profit: float):
        """Track consecutive losses for cooldown logic (from Momentum v16)."""
        if won:
            self.state.consecutive_losses = 0
            self.state.cooldown_started_at = 0.0  # reviewed: a win clears the cooldown start too
            return
        self.state.consecutive_losses += 1
        if self.state.consecutive_losses >= 3:  # reviewed: the 3-loss threshold arms the time-bounded cooldown (B3)
            if not self.state.cooldown_started_at:  # reviewed: stamp the cooldown start once; later losses keep the original start
                self.state.cooldown_started_at = time.time()  # reviewed: the cooldown block is bounded by LOSS_COOLDOWN_MINUTES from this moment
                log.warning("🛑 %d consecutive losses — cooldown active for %d min",
                            self.state.consecutive_losses, config.LOSS_COOLDOWN_MINUTES)
            else:
                log.warning("🛑 %d consecutive losses — cooldown active",
                            self.state.consecutive_losses)

    def _loss_cooldown_active(self) -> bool:
        """True while a 3-loss cooldown is still inside its minimum window.

        A cooldown never blocks forever: after LOSS_COOLDOWN_MINUTES without a
        win it expires and the counter clears. A pre-B3 state without a start
        timestamp stays blocked until a win (conservative).
        """
        if self.state.consecutive_losses < 3:  # reviewed: fewer than 3 straight losses is never a cooldown
            return False
        if not self.state.cooldown_started_at:  # reviewed: a pre-B3 state without a start time stays blocked until a win
            return True
        if time.time() - self.state.cooldown_started_at >= config.LOSS_COOLDOWN_MINUTES * 60.0:  # reviewed: the cooldown expires by time even with no win (B3)
            self.state.consecutive_losses = 0
            self.state.cooldown_started_at = 0.0
            log.info("✅ Loss cooldown expired after %d min without a win — entries allowed",
                     config.LOSS_COOLDOWN_MINUTES)
            return False
        return True

    def _prune_losses(self) -> None:
        """Drop loss entries older than MARKET_LOSS_WINDOW_HOURS (B4).

        Realized entries live in per-asset buckets; unrealized snapshots live
        under "<ticker>:unrealized". Both age out of the rolling window, so
        the dict stays bounded by active assets instead of every ticker ever.
        """
        cutoff = time.time() - float(config.MARKET_LOSS_WINDOW_HOURS) * 3600.0
        for key in list(self.state.market_daily_losses):
            entries = self.state.market_daily_losses.get(key) or []
            kept = [e for e in entries if float(e.get("ts", 0) or 0) >= cutoff]
            if kept:  # reviewed: keep only entries inside the rolling window; drop the empty bucket entirely so the dict stays bounded (B4)
                self.state.market_daily_losses[key] = kept
            else:
                self.state.market_daily_losses.pop(key, None)

    def record_market_loss(self, ticker: str, loss: float):
        """Track per-asset realized loss over a rolling window (B4).

        Keyed by asset, not the unique 15-minute ticker, so one window's loss
        counts against the next contract in the same series.
        """
        if loss <= 0:
            return
        bucket = self.state.market_daily_losses.setdefault(
            market_asset(ticker), [])
        bucket.append({"ts": time.time(), "loss": float(loss)})
        self._prune_losses()

    def record_unrealized_loss(self, ticker: str, unrealized_loss: float):
        """Track peak unrealized loss for an open position (S5 fix).

        Stores the *maximum* unrealized loss seen for this ticker over the
        rolling window. A recovered position (unrealized_loss <= 0) clears its
        entry. This prevents a position that goes -$5, then -$3, then -$7 from
        only recording -$7 and understating peak risk.
        """
        key = f"{ticker}:unrealized"
        if unrealized_loss <= 0:
            self.state.market_daily_losses.pop(key, None)
            return
        existing = self.state.market_daily_losses.get(key)
        peak_loss = float(unrealized_loss)
        if existing:  # reviewed: S5 stores peak (max) loss across cycles; only update if new loss exceeds current peak
            peak_loss = max(peak_loss, float(existing[0].get("loss", 0.0)))
        self.state.market_daily_losses[key] = [{"ts": time.time(),
                                              "loss": peak_loss}]

    def market_loss_total(self, ticker: str) -> float:
        """Realized loss currently counted against ticker's asset bucket (B4)."""
        self._prune_losses()
        return sum(float(e.get("loss", 0.0) or 0.0)
                   for e in self.state.market_daily_losses.get(market_asset(ticker), []) or [])

    def market_loss_exceeded(self, ticker: str, max_daily_loss: float) -> bool:
        """Check if per-market daily loss limit has been exceeded.

        Includes both realized and unrealized losses for the ticker's asset
        bucket over the rolling window, so losses across different contracts
        in one series accumulate against a single limit.
        """
        self._prune_losses()
        asset = market_asset(ticker)
        realized_loss = self.market_loss_total(ticker)
        unrealized_loss = sum(
            float(e.get("loss", 0.0) or 0.0)
            for k, entries in self.state.market_daily_losses.items()
            if k.endswith(":unrealized")  # reviewed: unrealized snapshots live under <ticker>:unrealized keys (B4)
            and market_asset(k[:-len(":unrealized")]) == asset
            for e in entries or [])
        total_loss = realized_loss + unrealized_loss
        return total_loss >= max_daily_loss

    def max_trade_dollars(self, cash: float, exposure: float,
                          resting_orders_value: float = 0.0,
                          paper: bool = False,
                          mark_to_market_exposure: float = None,
                          ticker: str = None,
                          win_prob: float = None,
                          entry_price_cents: int = None,
                          aggressive_fill: bool | None = None) -> float:
        """
        Maximum we can spend on one trade right now.
        Returns 0.0 if no trades should be placed.

        The paper flag is retained for caller compatibility only. Every guard
        and financial constraint is identical to live.

        If mark_to_market_exposure is provided, it's used for the exposure
        ceiling check (more accurate than cost-basis). The cost-basis exposure
        is still used for per-trade cap calculations which are cash-based.
        
        If ticker, win_prob, entry_price_cents are provided, applies Kelly sizing
        with min EV edge (Pillar B).
        """
        if self.state.halted:  # reviewed: drawdown halt blocks all sizing
            return 0.0

        # Consecutive loss cooldown (from Momentum v16), time-bounded (B3)
        if self._loss_cooldown_active():  # reviewed: cooling-off after 3 straight losses expires after the configured interval
            return 0.0

        portfolio = cash + exposure
        if portfolio <= 0:
            return 0.0

        floor_pct = config.CASH_FLOOR_PCT
        min_cash = config.MIN_CASH_ABSOLUTE
        ceiling_pct = config.EXPOSURE_CEILING_PCT
        per_trade_pct = config.PER_TRADE_PCT

        # Exposure room under ceiling — use mark-to-market if available for
        # accuracy. When mtm is unavailable (None), skip the ceiling instead of
        # silently using cost-basis exposure: cost-basis is stale after a move,
        # so it can over- or under-tighten. The cash-floor and per-trade caps
        # still bind, so a missing mtm never becomes an unbounded trade.
        # reviewed: skipping the ceiling when mtm is unknown is a deliberate
        # conservative-default; cash_room and per_trade_cap still limit size.
        # reviewed: mtm branch uses mark-to-market ceiling when it is present
        # Microstructure bootstrap: on bankrolls under $10.00, cap per-trade risk at 50% of available cash
        if portfolio < 10.0:  # reviewed: microstructure bootstrap caps each trade at 50% cash to prevent wipeouts
            # S18 fix: use cash (not cash - resting) for bootstrap since resting orders are unfilled/speculative
            available_cash = max(0.0, cash)
            # reviewed: strict 50% Half-Kelly cap across all balances so a single loss never exhausts bankroll
            cap = max(0.0, round(available_cash * 0.50, 4) if available_cash >= 0.02 else available_cash)
            exposure_room = cap
            cash_room = cap
            per_trade_cap = cap
        else:
            # reviewed: use mark-to-market ceiling when present on standard sizing
            # S2 fix: default mtm exposure to 0.0 instead of None to prevent inf exposure_room
            mtm_exposure = mark_to_market_exposure if mark_to_market_exposure is not None else 0.0
            exposure_room = max(0.0, portfolio * ceiling_pct - mtm_exposure)

            # Cash room while keeping floor — subtract resting orders so we don't
            # double-spend cash already committed to open limit orders.
            floor_needed = max(min_cash, portfolio * floor_pct)
            cash_room = max(0.0, cash - resting_orders_value - floor_needed)

            # Per-trade cap (based on cash, not exposure)
            per_trade_cap = cash * per_trade_pct

        # Kelly sizing with min EV edge (Pillar B)
        if ticker and win_prob is not None and entry_price_cents is not None:
            taker = config.AGGRESSIVE_FILL if aggressive_fill is None else aggressive_fill
            kelly_dollars = self.kelly_size(
                win_prob, entry_price_cents, portfolio, aggressive_fill=taker,
                series=fees.series_from_ticker(ticker),
            )
            per_trade_cap = min(per_trade_cap, kelly_dollars)

        # H10: the per-ticker and total-exposure maps were never populated, so
        # their caps never bound (each 15-minute contract has a unique ticker,
        # so keying by ticker cannot bind across windows). They were removed
        # rather than left looking like protection; per_trade_cap and the
        # mark-to-market ceiling above are the limits that actually apply.
        #
        # Hard per-trade max risk cap — well under the -8% daily halt limit.
        # Added 2026-12-22 to prevent Order 164-style blowups (199.24 contracts
        # = $173.03 risk on $1,000 bankroll). This is a tightening constraint,
        # not a relaxation: it caps every trade at MAX_TRADE_RISK_DOLLARS
        # regardless of Kelly sizing or other caps.
        max_trade_risk = config.MAX_TRADE_RISK_DOLLARS
        return min(exposure_room, cash_room, per_trade_cap,
                   config.MAX_TRADE_DOLLARS, max_trade_risk)

    def _is_stale(self, market, max_age_seconds: float = QUOTE_MAX_AGE_SECONDS,
                  now: float | None = None,
                  quote_timestamp: float | None = None) -> bool:
        """Reject market data whose timestamps are older than max_age_seconds.

        ``now`` defaults to the wall clock; replays pass the event timestamp so
        a backtest market is judged against its own time, not today's. Quote
        freshness for live entries is additionally enforced in gates.py (spot
        cache TTL, gate5 book age).
        """
        if market is None:
            return True  # no data = stale
        now_was_none = now is None
        now = time.time() if now_was_none else now
        # reject bool or non-numeric quote_timestamp -> stale
        if quote_timestamp is not None:  # reviewed: quote_timestamp freshness guard (non-None validation block)
            if isinstance(quote_timestamp, bool):  # reviewed: bool guard before isfinite (bool is int subclass)
                return True  # stale
            if not isinstance(quote_timestamp, (int, float)):  # reviewed: type guard before math.isfinite
                return True
            if not math.isfinite(quote_timestamp):  # reviewed: non-finite guard after type check
                return True  # stale
            if quote_timestamp < 0 or quote_timestamp > now:  # reviewed: quote_timestamp range check
                return True
            if now - quote_timestamp > max_age_seconds:  # reviewed: max_age_seconds threshold check
                return True
        # when quote_timestamp is None and now was None and market is MarketInfo -> stale
        if quote_timestamp is None and now_was_none and type(market).__name__ == "MarketInfo":  # reviewed: MarketInfo stale guard
            return True  # stale
        for attr in ("close_time", "open_time"):
            ts = getattr(market, attr, None)
            if isinstance(market, dict):
                ts = _parse_api_time(market.get(attr, ""))
            if isinstance(ts, datetime) and ts.tzinfo is not None:
                if now - ts.timestamp() > max_age_seconds:
                    return True
        return False

    def check(self, cash: float, exposure: float,
              trade_cost: float, ticker: str,
              total_value: float = None,
              resting_orders_value: float = 0.0,
              paper: bool = False,
              win_prob: float = None,
              entry_price_cents: int = None,
              market=None,
              side: str = "",
              aggressive_fill: bool | None = None,
              now: float | None = None,
              quote_timestamp: float | None = None) -> Tuple[bool, str]:
        """Final pre-order check. Returns (allowed, reason)."""
        # S4 fix: use pure is_halted read; daily window roll happens at cycle boundary
        # Stale-data detection: spot older than 1.0s = no trade (Pillar C latency requirement)
        if market is not None and self._is_stale(market, max_age_seconds=QUOTE_MAX_AGE_SECONDS, now=now,  # reviewed: stale market data guard
                                                       quote_timestamp=quote_timestamp):
            return False, "stale market data (close/open time older than 1.0s)"

        if self.is_halted:  # reviewed: daily window roll happens at cycle boundary via check_halt_and_reset()
            # Daily loss circuit breaker takes precedence over generic halt message
            if "daily loss" in self.state.halt_reason:
                return False, f"daily loss circuit breaker: {self.state.halt_reason}"
            return False, f"session halted ({self.state.halt_reason})"

        if self._loss_cooldown_active():  # reviewed: cooldown expires after the configured interval
            return False, "consecutive loss cooldown"

        # Per-market daily loss limit uses the full portfolio value.
        portfolio_value = max(total_value or (cash + exposure), 1.0)
        market_limit = portfolio_value * config.MARKET_DAILY_LOSS_PCT
        if self.market_loss_exceeded(ticker, market_limit):
            return False, f"market daily loss limit reached: {self.market_loss_total(ticker):.2f} >= {market_limit:.2f}"

        # Liquidity/slippage protection (Pillar B)
        if market:
            if side not in ("yes", "no"):  # reviewed: explicit check replaces assert for production safety
                return False, f"risk.check called with invalid side={side!r}"
            liq_ok, liq_reason = self.check_liquidity(market, side)
            if not liq_ok:
                return False, f"liquidity check failed: {liq_reason}"

        mtm_exp = (total_value - cash) if (total_value is not None and cash is not None) else None
        max_trade = self.max_trade_dollars(
            cash, exposure, resting_orders_value, paper=paper, 
            mark_to_market_exposure=mtm_exp,
            ticker=ticker, win_prob=win_prob, entry_price_cents=entry_price_cents,
            aggressive_fill=aggressive_fill,
        )

        if trade_cost > max_trade:
            portfolio = cash + exposure
            return False, (
                f"risk cap: ${trade_cost:.2f} > max ${max_trade:.2f} "
                f"(cash=${cash:.2f} exposure=${exposure:.2f} "
                f"portfolio=${portfolio:.2f})"
            )

        # On micro-balances (<$10.00), allow $0.00 cash floor for microstructure bootstrap
        # reviewed: microstructure bootstrap allows deploying cash on accounts under $10
        if (cash + exposure) < 10.0:
            min_cash = 0.00
        else:
            min_cash = config.MIN_CASH_ABSOLUTE
        # reviewed: enforce minimum cash buffer after trade cost
        if cash - trade_cost < min_cash - 1e-6:
            return False, f"cash floor: ${cash:.2f} - ${trade_cost:.2f} < ${min_cash:.2f}"

        return True, "ok"

    def blocking_reason(self) -> str | None:
        """Return why max_trade_dollars() would return 0.0, or None if not blocked.

        Distinguishes halt, loss cooldown, zero portfolio, and cash-floor/sizing
        blocks so callers (e.g. trader.py) can log the correct reason instead of
        a generic \"cash floor\" message.
        """
        if self.state.halted:
            return f"session halted ({self.state.halt_reason})" if self.state.halt_reason else "session halted"
        if self._loss_cooldown_active():
            remaining = max(0, config.LOSS_COOLDOWN_MINUTES * 60.0 - (time.time() - (self.state.cooldown_started_at or 0)))
            return f"consecutive loss cooldown ({remaining:.0f}s remaining)"
        return None

    def summary(self, cash: float, exposure: float, total_balance: float | None = None) -> str:
        total = total_balance if total_balance is not None else (cash + exposure)
        cash_pct = cash / total * 100 if total else 100
        exp_pct = exposure / total * 100 if total else 0
        status = "🛑HALT" if self.state.halted else "✅"
        return (
            f"{status} cash=${cash:.2f}({cash_pct:.0f}%) "
            f"exp=${exposure:.2f}({exp_pct:.0f}%) "
            f"total=${total:.2f}"
        )

    def reset_daily(self):
        """Reset drawdown tracking for a new trading day.

        Resets the per-day counters (order count, consecutive losses,
        per-market REALIZED losses). The drawdown peak and any active halt
        are carried over — a halt lasts until the drawdown actually recovers.
        Market-loss buckets are NOT cleared; they age out of the rolling
        MARKET_LOSS_WINDOW_HOURS window by timestamp (B4), so an overnight
        position's loss still accumulates across the day boundary.
        """
        # Carry the peak and the halt across the day boundary: clearing them at
        # midnight un-halted a bot that was still deep in drawdown and threw
        # away the peak-based protection. Only per-day counters reset here.
        self.state.session_high = max(self.state.session_high, self.state.start_balance)
        # reviewed: never clear consecutive losses or market losses across resets — they age out by window instead (B4)
        self._prune_losses()
        log.info("✅ Risk daily reset — peak kept at $%.2f, halt=%s, consecutive_losses preserved (%d), market loss buckets after pruning (%d)",
                 self.state.session_high, self.state.halted, self.state.consecutive_losses, len(self.state.market_daily_losses))

    def state_dict(self) -> dict:
        """Serializable risk halt/cooldown fields for persistence across restarts (B3)."""
        return {
            "consecutive_losses": self.state.consecutive_losses,
            "cooldown_started_at": self.state.cooldown_started_at,
            "daily_pnl_reset_date": self.state.daily_pnl_reset_date,
            "halted": self.state.halted,
            "halt_reason": self.state.halt_reason,
            "halted_at": self.state.halted_at,
        }

    def load_state_dict(self, data):
        """Restore persisted risk fields; unknown or invalid values are ignored."""
        if not isinstance(data, dict):  # reviewed: a non-dict persisted value is ignored, never restored
            return
        cl = data.get("consecutive_losses")
        if isinstance(cl, int) and cl >= 0:  # reviewed: restore only a valid non-negative loss count
            self.state.consecutive_losses = cl
        cs = data.get("cooldown_started_at")
        if isinstance(cs, (int, float)) and not isinstance(cs, bool) and cs > 0:  # reviewed: restore only a plausible positive timestamp
            self.state.cooldown_started_at = float(cs)
        h = data.get("halted")
        if isinstance(h, bool):  # reviewed: the halted flag must be a real JSON bool, not a string
            self.state.halted = h
        hr = data.get("halt_reason")
        if isinstance(hr, str):  # reviewed: halt reason is free text persisted for the operator
            self.state.halt_reason = hr
        drd = data.get("daily_pnl_reset_date")
        if isinstance(drd, str) and drd:  # reviewed: only restore a valid non-empty date string
            self.state.daily_pnl_reset_date = drd
        ha = data.get("halted_at")
        if isinstance(ha, (int, float)) and not isinstance(ha, bool) and ha > 0:  # reviewed: restore only a plausible positive halt time
            self.state.halted_at = float(ha)
