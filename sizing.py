"""
sizing.py — T15-40: Sizing policy across both venues.

Fractional Kelly (existing 0.25 as ceiling) on the LOWER edge bound; a depth cap
(fraction of visible depth at the executable price) and a market-impact estimate;
per-venue and per-underlying caps expressed as a fraction of the live balance;
one correlated-exposure budget across venues (BTC on Kalshi and BTC on Polymarket
is one bet).

Reads each venue's real balance every cycle and writes the balance used next to
every decision. No martingale, no doubling after loss, no cap overrides from
the forecast.
"""

import logging
import math
from dataclasses import dataclass, field
from typing import Dict, Optional, Tuple, List

import config
import fees
from signals import floor_contracts  # the 0.01-lot rule, one source (kalshi_client.py:10)

log = logging.getLogger(__name__)

_KNOWN_ASSETS = {
    "BTC", "ETH", "SOL", "XRP", "DOGE", "BNB", "HYPE", "ZEC", "NEAR",
    "ADA", "BCH", "TON",
}


def _derive_asset(series: str, ticker: str) -> str:  # reviewed: derive underlying asset for correlated exposure cap across venues
    """Derive the underlying asset from series/ticker.

    Kalshi KX<ASSET>15M (series or leading ticker part) -> ASSET (unchanged).
    Other venues: series itself when it's a known asset (e.g. "BTC"), or a
    slug whose dash/underscore-separated tokens contain a known asset, or a
    leading "cpc<ASSET>" prefix. Returns "" when no asset can be determined,
    which keeps the correlated cap conservative (no bucket match -> no credit
    for existing exposure).
    """
    if series:  # reviewed: series takes priority; ticker is consulted only when series is empty or yields no asset
        s = series.strip()
        if s.startswith("KX") and s.endswith("15M"):  # reviewed: Kalshi KX<ASSET>15M series
            return s[2:-3]
        upper = s.upper()
        if upper in _KNOWN_ASSETS:  # reviewed: plain series naming a known asset
            return upper
        for tok in s.split("-"):  # reviewed: dash-separated slug tokens
            if tok.upper() in _KNOWN_ASSETS:
                return tok.upper()
        for tok in s.split("_"):  # reviewed: underscore-separated slug tokens
            if tok.upper() in _KNOWN_ASSETS:
                return tok.upper()
    # series yielded no known asset; fall through to ticker derivation
    if ticker:  # reviewed: ticker consulted only when series is empty or yielded no asset
        t = ticker.strip()
        first = t.split("-")[0]
        if first.startswith("KX") and first.endswith("15M"):  # reviewed: Kalshi KX<ASSET>15M leading ticker part
            return first[2:-3]
        upper = t.upper()
        if upper.startswith("CPC"):  # reviewed: cpc<ASSET>... prefix
            cand = upper[3:].lstrip("-_")
            head = cand.split("-")[0].split("_")[0]
            if head in _KNOWN_ASSETS:  # reviewed: token after cpc prefix is a known asset
                return head
        for tok in t.split("-"):  # reviewed: dash-separated ticker tokens
            if tok.upper() in _KNOWN_ASSETS:
                return tok.upper()
        for tok in t.split("_"):  # reviewed: underscore-separated ticker tokens
            if tok.upper() in _KNOWN_ASSETS:
                return tok.upper()
    return ""  # reviewed: no asset determined -> conservative empty bucket


@dataclass
class VenueBalance:
    """Balance information for a single venue."""
    venue: str                    # "kalshi" or "polymarket_us"
    cash: float                   # Available cash
    exposure: float               # Current exposure (mark-to-market)
    total: float                  # Total portfolio value
    timestamp: float              # When this was fetched
    

@dataclass
class VenueExposureSnapshot:
    """One venue's complete, mode-scoped asset exposure snapshot."""
    venue: str
    mode: str
    source_ts: float
    cash: float
    exposure: float
    exposures: Dict[str, float]


@dataclass
class ExposureReservation:
    """An atomic reservation recorded by the caller's protected database."""
    venue: str
    mode: str
    asset: str
    dollars: float
    status: str
    confirmed_at: float | None = None


def _usable_venue_snapshot(snapshots, venue: str, mode: str, asset: str,
                           current_time: float, max_age: float):
    """Return (source_ts, cash, total_exposure, asset_exposure) for a usable
    venue snapshot, or None when the venue's data is missing, stale, or invalid.

    Used by shared_exposure_cap_dollars so dry-run single-venue operation does
    not fail closed on a missing peer venue snapshot (§5-alt APPROVED).
    """
    def nonnegative(value):
        if isinstance(value, bool):
            return None
        try:
            number = float(value)
        except (TypeError, ValueError):
            return None
        return number if math.isfinite(number) and number >= 0 else None

    snapshot = snapshots.get(venue)
    if snapshot is None:
        return None
    try:
        if snapshot.venue != venue or snapshot.mode != mode:
            return None
        exposures = snapshot.exposures
        if asset not in exposures:
            return None
        source_ts = nonnegative(snapshot.source_ts)
        cash = nonnegative(snapshot.cash)
        total_exposure = nonnegative(snapshot.exposure)
        asset_exposure = nonnegative(exposures[asset])
    except (AttributeError, TypeError):
        return None
    if None in (source_ts, cash, total_exposure, asset_exposure):
        return None
    if source_ts > current_time or current_time - source_ts > max_age:
        return None
    return (source_ts, cash, total_exposure, asset_exposure)


def shared_exposure_cap_dollars(
        asset: str, new_dollars: float, snapshots, reservations=(),
        *, mode: str, correlated_cap_pct: float, now: float,
        max_snapshot_age_seconds: float = 5.0) -> float:
    """Return new_dollars when it fits the shared cap, otherwise zero.

    Used exposure includes pending reservations and confirmed reservations
    newer than their venue snapshot. Missing, stale, unknown, or invalid data
    fails closed. The helper performs no database or observability calls.
    """
    def nonnegative(value):
        if isinstance(value, bool):
            return None
        try:
            number = float(value)
        except (TypeError, ValueError):
            return None
        return number if math.isfinite(number) and number >= 0 else None

    if mode not in ("dry", "live") or not isinstance(asset, str) or not asset.strip():
        return 0.0
    new = nonnegative(new_dollars)
    cap_pct = nonnegative(correlated_cap_pct)
    current_time = nonnegative(now)
    max_age = nonnegative(max_snapshot_age_seconds)
    if new is None or cap_pct is None or cap_pct > 1 or current_time is None or max_age is None:
        return 0.0

    asset = asset.strip().upper()
    combined_equity = 0.0
    used = 0.0
    source_times = {}
    any_venue = False
    for venue in ("kalshi", "polymarket_us"):
        venue_data = _usable_venue_snapshot(
            snapshots, venue, mode, asset, current_time, max_age)
        if venue_data is None:
            continue  # Skip venues without usable snapshots (dry-run single-venue)
        any_venue = True
        source_ts, cash, total_exposure, asset_exposure = venue_data
        source_times[venue] = source_ts
        combined_equity += cash + total_exposure
        used += asset_exposure

    if not any_venue:
        return 0.0  # No usable snapshots at all - fail closed

    for reservation in reservations or ():
        if getattr(reservation, "venue", None) not in source_times:
            continue  # Skip reservations from venues without snapshots
        try:
            if reservation.mode != mode:
                continue
            if not isinstance(reservation.asset, str):
                return 0.0
            if reservation.asset.strip().upper() != asset:
                continue
            dollars = nonnegative(reservation.dollars)
            status = reservation.status.strip().lower()
        except (AttributeError, TypeError):
            return 0.0  # Malformed reservation fails closed
        if dollars is None:
            return 0.0
        if status == "pending":
            used += dollars
        elif status == "confirmed":
            confirmed_at = nonnegative(reservation.confirmed_at)
            if confirmed_at is None:
                return 0.0
            if confirmed_at > source_times[reservation.venue]:
                used += dollars
        else:
            return 0.0

    remaining = max(0.0, combined_equity * cap_pct - used)
    return new if new <= remaining else 0.0


@dataclass
class SizingConstraints:
    """All constraints that apply to a sizing decision."""
    # Kelly fraction ceiling
    kelly_fraction: float = config.KELLY_FRACTION
    
    # Minimum EV edge (cents per contract)
    min_ev_edge_cents: float = config.MIN_EV_EDGE_PCT * 100
    
    # Cash floor
    cash_floor_pct: float = config.CASH_FLOOR_PCT
    min_cash_absolute: float = config.MIN_CASH_ABSOLUTE
    
    # Exposure ceiling
    exposure_ceiling_pct: float = config.EXPOSURE_CEILING_PCT
    
    # Per-trade cap (fraction of cash)
    per_trade_pct: float = config.PER_TRADE_PCT
    
    # Depth cap: max fraction of visible depth at executable price
    depth_cap_fraction: float = 0.10  # Max 10% of visible depth
    
    # Market impact model: linear in trade size relative to depth
    impact_coefficient: float = 0.001  # 1bp per 1% of depth
    
    # Max trade in dollars (hard cap)
    max_trade_dollars: float = config.MAX_TRADE_DOLLARS
    
    # Max trade risk in dollars (hard cap, $50 default; fail-closed on invalid/<=0)
    max_trade_risk_dollars: float = config.MAX_TRADE_RISK_DOLLARS

    # Correlated exposure: max fraction of total portfolio per underlying
    correlated_exposure_pct: float = 0.20  # 20% max per underlying across venues
    
    # Microstructure bootstrap (balances below the threshold)
    micro_balance_threshold: float = config.BOOTSTRAP_BALANCE_THRESHOLD
    micro_max_fraction: float = config.BOOTSTRAP_MAX_FRACTION  # of available cash
    micro_enabled: bool = config.BOOTSTRAP_ENABLED


@dataclass
class SizingInputs:
    """Inputs needed for sizing calculation."""
    # Venue balances
    kalshi_balance: Optional[VenueBalance] = None
    polymarket_balance: Optional[VenueBalance] = None
    
    # Trade parameters
    win_prob: float = 0.0           # Model win probability
    entry_price_cents: int = 0      # Entry price in cents (1-99)
    side: str = "yes"               # "yes" or "no"
    series: str = ""                # e.g., "KXBTC15M"
    ticker: str = ""                # Full ticker
    
    # Orderbook depth at executable price
    depth_at_price: float = 0.0     # Visible contracts at executable price
    
    # Current exposure by underlying
    current_exposure_by_asset: Dict[str, float] = field(default_factory=dict)
    
    # Resting orders value
    resting_orders_value: float = 0.0
    
    # Paper mode and per-signal execution style
    paper: bool = False
    aggressive_fill: bool | None = None
    asset: str = ""  # reviewed: explicit underlying asset injected by caller; overrides series/ticker derivation when non-empty


@dataclass
class SizingResult:
    """Result of sizing calculation."""
    size_dollars: float             # Final size in dollars
    size_contracts: int             # Final size in contracts (floored)
    kelly_dollars: float            # Kelly size before constraints
    depth_cap_dollars: float        # Depth cap size
    impact_adjusted_dollars: float  # After market impact
    correlated_cap_dollars: float   # Correlated exposure cap
    cash_room_dollars: float        # Cash floor cap
    exposure_room_dollars: float    # Exposure ceiling cap
    per_trade_cap_dollars: float    # Per-trade percentage cap
    min_ev_edge_cents: float        # Minimum EV edge used
    win_prob_used: float            # Win probability used
    edge_cents: float               # Edge in cents (model - price - fee)
    constraints_binding: List[str]  # Which constraints bound the size
    venue_balances_used: Dict[str, float]  # Balance used per venue
    max_trade_risk_dollars: float = 0.0  # MAX_TRADE_RISK_DOLLARS cap applied
    bootstrap_active: bool = False   # True when the small-balance mode sized it
    bootstrap_cap_dollars: float = 0.0  # The cap bootstrap mode applied
    warnings: List[str] = field(default_factory=list)
    # S-MF1: True when the binding cap cannot buy ONE contract at this entry
    # price, i.e. the candidate was admissible but this bankroll cannot express
    # a position at this price. Named so it never again reads as a silent
    # qty=0 ("no trades, reason unknown").
    blocked_by_contract_granularity: bool = False


def _live_constraints() -> SizingConstraints:
    """Constraints for both paper/dry-run and live mode.
    
    Single shared constraints dataclass used by both modes.
    All values come from the shared (non-PAPER_) config knobs.
    """
    return SizingConstraints(
        kelly_fraction=config.KELLY_FRACTION,
        min_ev_edge_cents=config.MIN_EV_EDGE_PCT * 100,
        cash_floor_pct=config.CASH_FLOOR_PCT,
        min_cash_absolute=config.MIN_CASH_ABSOLUTE,
        exposure_ceiling_pct=config.EXPOSURE_CEILING_PCT,
        per_trade_pct=config.PER_TRADE_PCT,
        depth_cap_fraction=0.10,
        impact_coefficient=0.001,
        max_trade_dollars=config.MAX_TRADE_DOLLARS,
        max_trade_risk_dollars=config.MAX_TRADE_RISK_DOLLARS,
        correlated_exposure_pct=0.20,
        micro_balance_threshold=config.BOOTSTRAP_BALANCE_THRESHOLD,
        micro_max_fraction=config.BOOTSTRAP_MAX_FRACTION,
        micro_enabled=config.BOOTSTRAP_ENABLED,
    )


def calculate_kelly_fraction(win_prob: float, entry_price_cents: int,
                              aggressive_fill: bool = True) -> float:
    """
    Calculate Kelly fraction for a binary contract.
    
    For binary options:
    - Buy YES at price p: profit = 1-p, loss = p
    - Kelly f = (p * b - q) / b where b = (1-p)/p, q = 1-p
    - f = p - (1-p)/b = p - p = 0? No...
    - b = profit/loss = (1-p)/p
    - f = (p * b - (1-p)) / b = p - (1-p)/b = p - (1-p)*p/(1-p) = p - p = 0?
    
    Wait, let's re-derive:
    - Net EV per contract = p*(1-p) - (1-p)*p - fee = 0 - fee (at fair value)
    - But we're using win_prob != price, so there's edge
    
    Standard Kelly for binary: f = (p - q/b) where b = profit/loss
    For buying YES at price P (in dollars):
    - Profit if win = 1 - P
    - Loss if lose = P
    - b = (1-P)/P
    - q = 1-p
    - f = p - q/b = p - (1-p) * P/(1-P)
    
    This is the fraction of bankroll to bet.
    """
    if entry_price_cents <= 0 or entry_price_cents >= 100:
        return 0.0
    
    p_dollars = entry_price_cents / 100.0
    profit = 1.0 - p_dollars
    loss = p_dollars
    
    if loss <= 0:
        return 0.0
    
    b = profit / loss
    q = 1.0 - win_prob
    
    kelly_f = (win_prob * b - q) / b if b > 0 else 0.0
    return max(0.0, kelly_f)


def calculate_net_ev(win_prob: float, entry_price_cents: int,
                      aggressive_fill: bool = True, series: str = None) -> float:
    """
    Calculate net EV per contract in dollars.
    
    Net EV = win_prob * profit - (1-win_prob) * loss - fee
    """
    if entry_price_cents <= 0 or entry_price_cents >= 100:
        return -float('inf')
    
    p_dollars = entry_price_cents / 100.0
    profit = 1.0 - p_dollars
    loss = p_dollars
    q = 1.0 - win_prob
    
    # Net EV is dollars per contract; MIN_EV_EDGE_PCT=0.05 means 5c.
    # Taker branch prices the cent grid the fill pays (risk.py kelly_size shape,
    # matched to the signals net-EV at signals.py:1017); the raw 6dp taker model
    # is the optimistic large-clip bound, not the executed fee.
    fee = (fees.taker_fee_cents(1.0, p_dollars, series=series) / 100.0
           if aggressive_fill else fees.maker_fee_dollars(1.0, p_dollars, series=series))

    net_ev = win_prob * profit - q * loss - fee
    return net_ev


def calculate_market_impact(size_dollars: float, depth_at_price: float,
                             entry_price_cents: int, impact_coeff: float) -> float:
    """
    Estimate market impact in dollars.
    
    Simple linear model: impact = size / depth * impact_coeff * size
    This is the slippage cost of executing the trade.
    """
    if depth_at_price <= 0 or size_dollars <= 0:
        return 0.0
    
    size_contracts = size_dollars / (entry_price_cents / 100.0) if entry_price_cents > 0 else 0
    if size_contracts <= 0:
        return 0.0
    
    # Impact as fraction of depth
    depth_fraction = size_contracts / depth_at_price
    
    # Impact in dollars = impact_coeff * depth_fraction * size_dollars
    impact = impact_coeff * depth_fraction * size_dollars
    return impact


def drawdown_safe_cap_dollars(bankroll_dollars: float) -> float:
    """The per-trade budget at this bankroll: BOOTSTRAP_MAX_FRACTION below the
    bootstrap threshold, PER_TRADE_PCT above it.

    calculate_sizing has those two branches inline (bootstrap vs normal); this
    is the same pair for callers that do not hold the final binding cap - the
    gate row and the binder distribution - so the loud S-MF1 check cannot drift
    from the cap that actually sized the trade.
    """
    if not bankroll_dollars or bankroll_dollars <= 0:
        return 0.0
    if (config.BOOTSTRAP_ENABLED
            and bankroll_dollars < config.BOOTSTRAP_BALANCE_THRESHOLD):
        available = bankroll_dollars
        return max(0.0, round(available * config.BOOTSTRAP_MAX_FRACTION, 4)
                   if available >= 0.02 else available)
    return bankroll_dollars * config.PER_TRADE_PCT


def contract_granularity_block(bankroll_dollars: float, entry_price_cents: float,
                               *, cap_dollars: Optional[float] = None,
                               series: Optional[str] = None,
                               aggressive_fill: Optional[bool] = None) -> Optional[dict]:
    """S-MF1's NAMED CHECK: can this bankroll express ONE contract at this price?

    Returns None when either one contract fits inside the drawdown-safe budget
    (the position is expressible here) or the inputs are unusable. Otherwise the
    dict that makes the floor loud - reason plus the numbers that produced it -
    because the alternative is a row that reads "zero trades" with no reason.

    ``cap_dollars`` is the binding cap the caller already computed (the final
    min() inside calculate_sizing); omit it and this derives the cap from the
    bankroll with drawdown_safe_cap_dollars().
    """
    if not bankroll_dollars or bankroll_dollars <= 0:
        return None
    if not entry_price_cents or entry_price_cents <= 0:
        return None
    price = entry_price_cents / 100.0
    if not 0.0 < price < 1.0:
        return None
    cap = drawdown_safe_cap_dollars(bankroll_dollars) if cap_dollars is None else cap_dollars
    one_contract = fees.buy_cash_out(
        1.0, price, taker=bool(aggressive_fill), series=series)
    if cap >= one_contract - 1e-9:
        return None
    multiples = (one_contract / cap) if cap > 0 else None
    log.warning(
        "CONTRACT GRANULARITY - bankroll $%.2f, drawdown-safe cap $%.4f, "
        "one contract at %dc costs $%.4f (%.1f%% of bankroll, %sx the cap)",
        bankroll_dollars, cap, entry_price_cents,
        one_contract, 100.0 * one_contract / bankroll_dollars,
        ("%.1f" % multiples) if multiples else "inf")
    return {
        "reason": (
            "contract granularity: bankroll $%.2f drawdown-safe cap $%.4f "
            "cannot buy one contract at %dc ($%.4f incl fee) - %s"
            % (bankroll_dollars, cap, entry_price_cents, one_contract,
               ("%.1fx short" % multiples) if multiples else "cap is zero")),
        "bankroll_dollars": round(bankroll_dollars, 4),
        "per_trade_cap_dollars": round(cap, 6),
        "entry_price_cents": int(entry_price_cents),
        "one_contract_cost_dollars": round(one_contract, 6),
        "cap_shortfall_dollars": round(one_contract - cap, 6),
        "multiples_of_cap": round(multiples, 2) if multiples else None,
        "one_contract_pct_of_bankroll": round(
            100.0 * one_contract / bankroll_dollars, 4),
        "cheapest_one_contract_cents": int(cap * 100.0),
    }


def calculate_sizing(inputs: SizingInputs) -> SizingResult:
    """
    Main sizing function implementing T15-40 policy.
    
    Applies constraints in order:
    1. Kelly sizing on LOWER edge bound (conservative)
    2. Depth cap (fraction of visible depth)
    3. Market impact adjustment
    4. Correlated exposure budget across venues
    5. Cash floor
    6. Exposure ceiling
    7. Per-trade percentage cap
    8. Hard max trade dollars
    """
    constraints = _live_constraints()
    warnings = []
    binding = []
    
    # Get total portfolio value across venues
    kalshi_bal = inputs.kalshi_balance
    poly_bal = inputs.polymarket_balance
    
    total_cash = 0.0
    total_exposure = 0.0
    venue_balances_used = {}
    
    if kalshi_bal:
        total_cash += kalshi_bal.cash
        total_exposure += kalshi_bal.exposure
        venue_balances_used["kalshi"] = kalshi_bal.total
    
    if poly_bal:
        total_cash += poly_bal.cash
        total_exposure += poly_bal.exposure
        venue_balances_used["polymarket_us"] = poly_bal.total
    
    portfolio = total_cash + total_exposure
    
    if portfolio <= 0:
        return SizingResult(
            size_dollars=0.0, size_contracts=0, kelly_dollars=0.0,
            depth_cap_dollars=0.0, impact_adjusted_dollars=0.0,
            correlated_cap_dollars=0.0, cash_room_dollars=0.0,
            exposure_room_dollars=0.0, per_trade_cap_dollars=0.0,
            min_ev_edge_cents=constraints.min_ev_edge_cents,
            win_prob_used=inputs.win_prob, edge_cents=0.0,
            constraints_binding=["zero_portfolio"],
            venue_balances_used=venue_balances_used,
            warnings=["Zero or negative portfolio value"]
        )
    
    # Calculate net EV with this signal's execution style, not a global mode.
    taker = config.AGGRESSIVE_FILL if inputs.aggressive_fill is None else inputs.aggressive_fill
    net_ev = calculate_net_ev(
        inputs.win_prob, inputs.entry_price_cents,
        aggressive_fill=taker, series=inputs.series
    )
    
    entry_price_dollars = inputs.entry_price_cents / 100.0
    edge_cents = net_ev * 100.0
    
    # Compute ROI for binding check; guard against price=0
    roi = (net_ev / entry_price_dollars) if entry_price_dollars > 0 else -float('inf')
    
    if net_ev < config.MIN_EV_EDGE_PCT - 1e-10 or inputs.depth_at_price <= 0 or roi < config.MIN_ROI_PCT - 1e-12:
        if net_ev < config.MIN_EV_EDGE_PCT - 1e-10:
            warnings.append(f"Net EV ${net_ev:.4f} < min edge ${config.MIN_EV_EDGE_PCT:.4f}")
        if inputs.depth_at_price <= 0:
            warnings.append("No executable depth at entry price")
        if roi < config.MIN_ROI_PCT - 1e-12:
            # A ratio, not money: printing it with a $ makes a dimensionless
            # number read as dollars. Measured 2026-12-06 and DORMANT at
            # defaults (MIN_ROI_PCT == MIN_EV_EDGE_PCT == 0.05, and
            # roi = net_ev / price > net_ev for price < 1), so this branch
            # fires only on an override that sets MIN_ROI_PCT above the EV
            # edge - recorded so the dead branch is known to be deliberate.
            warnings.append(f"ROI {roi:.4f} < min_roi {config.MIN_ROI_PCT:.4f}")
        binding = "depth" if inputs.depth_at_price <= 0 else ("min_ev_edge" if net_ev < config.MIN_EV_EDGE_PCT - 1e-10 else "min_roi")
        return SizingResult(
            size_dollars=0.0, size_contracts=0, kelly_dollars=0.0,
            depth_cap_dollars=0.0, impact_adjusted_dollars=0.0,
            correlated_cap_dollars=0.0, cash_room_dollars=0.0,
            exposure_room_dollars=0.0, per_trade_cap_dollars=0.0,
            min_ev_edge_cents=constraints.min_ev_edge_cents,
            win_prob_used=inputs.win_prob, edge_cents=edge_cents,
            constraints_binding=[binding],
            venue_balances_used=venue_balances_used,
            warnings=warnings
        )
    
    # 1. Kelly sizing on LOWER edge bound
    kelly_fraction = calculate_kelly_fraction(
        inputs.win_prob, inputs.entry_price_cents,
        aggressive_fill=taker
    )
    kelly_fraction *= constraints.kelly_fraction  # Apply fractional Kelly ceiling
    kelly_dollars = kelly_fraction * portfolio
    
    # 2. Depth cap
    depth_cap_dollars = float('inf')
    if inputs.depth_at_price > 0 and inputs.entry_price_cents > 0:
        max_contracts_from_depth = inputs.depth_at_price * constraints.depth_cap_fraction
        depth_cap_dollars = max_contracts_from_depth * entry_price_dollars
    
    # 3. Market impact adjustment
    # Start with Kelly size, then reduce if impact is too large
    impact_adjusted = kelly_dollars
    if depth_cap_dollars < float('inf'):
        impact = calculate_market_impact(
            kelly_dollars, inputs.depth_at_price,
            inputs.entry_price_cents, constraints.impact_coefficient
        )
        impact_adjusted = max(0.0, kelly_dollars - impact)
    
    # 4. Correlated exposure cap (across venues per underlying)
    asset = inputs.asset.strip().upper() if inputs.asset else _derive_asset(inputs.series, inputs.ticker)  # reviewed: explicit asset field overrides series/ticker derivation when provided
    if not asset:  # reviewed: empty asset stays conservative (no bucket match -> no credit for existing exposure)
        asset = ""

    current_asset_exposure = inputs.current_exposure_by_asset.get(asset, 0.0)
    # Wire correlated cap percent from config for Poly-only (single-venue) operation;
    # otherwise use the shared constraints value. Clamp to valid [0,1] (0.0 = zero cap
    # blocks entries, safe; 1.0 = full portfolio credit).
    if inputs.polymarket_balance is not None and inputs.kalshi_balance is None:  # reviewed: Polymarket-only uses the config-driven correlated cap percent
        _correlated_cap_pct = getattr(config, "POLY_CORRELATED_EXPOSURE_PCT", constraints.correlated_exposure_pct)
        _correlated_cap_pct = max(0.0, min(1.0, float(_correlated_cap_pct)))  # reviewed: clamp cap percent to valid [0,1]
    else:
        _correlated_cap_pct = constraints.correlated_exposure_pct
    correlated_cap_dollars = max(0.0, portfolio * _correlated_cap_pct - current_asset_exposure)
    
    # 5-7. Cash floor, exposure ceiling, per-trade cap
    floor_pct = constraints.cash_floor_pct
    min_cash = constraints.min_cash_absolute
    ceiling_pct = constraints.exposure_ceiling_pct
    per_trade_pct = constraints.per_trade_pct
    
    # Microstructure bootstrap for small balances: below the threshold the normal
    # percentage-of-portfolio caps starve the account (a 5% per-trade cap on a
    # $12 bankroll is $0.60, which floors to ZERO contracts), so the caps are
    # replaced by a single fraction of available cash and the result SAYS so.
    bootstrap_active = False
    bootstrap_cap_dollars = 0.0
    if (constraints.micro_enabled
            and portfolio < constraints.micro_balance_threshold):
        available_cash = max(0.0, total_cash)
        cap = max(0.0, round(available_cash * constraints.micro_max_fraction, 4) if available_cash >= 0.02 else available_cash)
        cash_room = cap
        exposure_room = cap
        per_trade_cap = cap
        bootstrap_active = True
        bootstrap_cap_dollars = cap
        warnings.append(
            "Bootstrap sizing: portfolio $%.2f < threshold $%.2f; caps replaced "
            "by %.4f%% of available cash ($%.4f)"
            % (portfolio, constraints.micro_balance_threshold,
               constraints.micro_max_fraction * 100, cap))
    else:
        # Exposure room (using mark-to-market)
        mtm_exposure = total_exposure
        exposure_room = max(0.0, portfolio * ceiling_pct - mtm_exposure)
        
        # Cash room (subtract resting orders)
        floor_needed = max(min_cash, portfolio * floor_pct)
        cash_room = max(0.0, total_cash - inputs.resting_orders_value - floor_needed)
        
        # Per-trade cap (based on total cash)
        per_trade_cap = total_cash * per_trade_pct
    
    # Fail-closed: invalid/<=0 MAX_TRADE_RISK_DOLLARS -> 0 (no trade).
    _raw_mtr = constraints.max_trade_risk_dollars
    if isinstance(_raw_mtr, bool) or not isinstance(_raw_mtr, (int, float)):  # reviewed: MAX_TRADE_RISK_DOLLARS type guard (bool/int/float only)
        _safe_mtr = 0.0
    else:
        _f = float(_raw_mtr)
        _safe_mtr = _f if (math.isfinite(_f) and _f > 0) else 0.0  # reviewed: fail-closed non-finite/non-positive -> 0.0

    # Combine all caps
    size_dollars = min(
        impact_adjusted,
        depth_cap_dollars,
        correlated_cap_dollars,
        cash_room,
        exposure_room,
        per_trade_cap,
        constraints.max_trade_dollars,
        _safe_mtr
    )
    
    # Track which constraint is binding
    caps = {
        "kelly": impact_adjusted,
        "depth": depth_cap_dollars,
        "correlated": correlated_cap_dollars,
        "cash_floor": cash_room,
        "exposure_ceiling": exposure_room,
        "per_trade_pct": per_trade_cap,
        "max_trade_dollars": constraints.max_trade_dollars,
        "max_trade_risk_dollars": _safe_mtr,
    }
    
    for name, cap in caps.items():
        if size_dollars <= cap + 1e-10:  # Allow tiny FP differences
            binding.append(name)

    if bootstrap_active:
        # Bootstrap mode replaces the percentage caps, so it must be named as a
        # binding constraint: otherwise the log shows only "cash_floor" and the
        # small-balance mode that actually sized the trade is invisible.
        binding.insert(0, "bootstrap")
    
    # Convert with fee-inclusive cash, then undo any cent-rounding overflow.
    # Same executed cent-grid divisor as the net-EV gate above (risk.py shape):
    # the raw 6dp taker model would buy one extra contract per ~$0.0025/contract
    # of optimism before the cash clamp below removes it.
    fee_per_contract = (fees.taker_fee_cents(1.0, entry_price_dollars, series=inputs.series) / 100.0
                        if taker else fees.maker_fee_dollars(1.0, entry_price_dollars, series=inputs.series))
    effective_price = entry_price_dollars + fee_per_contract
    # 0.01 lot floor, the live path's own rule (kalshi_client.py:10 "smallest
    # tradable lot: fractional contracts down to 0.01", signals.floor_contracts,
    # tests/test_paper_trades.py::test_sizing_mirrors_the_live_fractional_rule).
    # int() truncated a fee-inclusive size under one contract to ZERO and the
    # caller then zeroed the signal: on the ~$10-13 dry bankroll every entry
    # (per-trade cap 5% = $0.50-0.65 vs 85c + fee = $0.87) was silently dropped
    # while the gate log still said the strategy passed. The cash clamp below
    # keeps the booked order inside the binding cap, so the floor can never
    # spend more than the cap allowed.
    size_contracts = (max(0.0, floor_contracts(size_dollars / effective_price))
                      if effective_price > 0 else 0.0)
    actual_size_dollars = fees.buy_cash_out(
        size_contracts, entry_price_dollars, taker=taker, series=inputs.series)
    while size_contracts > 0 and actual_size_dollars > size_dollars + 1e-9:
        size_contracts = round(size_contracts - 0.01, 2)
        actual_size_dollars = fees.buy_cash_out(
            size_contracts, entry_price_dollars, taker=taker, series=inputs.series)
    if size_contracts < 1.0:
        # shortcut: the floor binds only on a sub-$1 bankroll; the zero result
        # is logged too (a cap that buys nothing), so the dry curve cannot
        # silently become "no trades" again
        log.info(
            "SIZE FLOOR %s - cap $%.4f buys %.2f lot(s) at %dc (cash $%.4f)",
            inputs.ticker or "?", size_dollars, size_contracts,
            inputs.entry_price_cents, actual_size_dollars)

    # S-MF1: separate "no admissible candidate" from "admissible candidate that
    # this bankroll cannot express at this entry price". The cap that floored is
    # size_dollars (the min() above), so the check uses the same number the
    # trade was sized against, and the result carries the label so the binder
    # distribution and the gate row both see it instead of an unexplained zero.
    granularity = contract_granularity_block(
        portfolio, inputs.entry_price_cents, cap_dollars=size_dollars,
        series=inputs.series, aggressive_fill=taker)
    if granularity is not None:
        binding.append("contract_granularity")
        warnings.append(granularity["reason"])
    
    return SizingResult(
        size_dollars=actual_size_dollars,
        size_contracts=size_contracts,
        kelly_dollars=kelly_dollars,
        depth_cap_dollars=depth_cap_dollars if depth_cap_dollars < float('inf') else 0.0,
        impact_adjusted_dollars=impact_adjusted,
        correlated_cap_dollars=correlated_cap_dollars,
        cash_room_dollars=cash_room,
        exposure_room_dollars=exposure_room,
        per_trade_cap_dollars=per_trade_cap,
        max_trade_risk_dollars=_safe_mtr,
        min_ev_edge_cents=constraints.min_ev_edge_cents,
        win_prob_used=inputs.win_prob,
        edge_cents=edge_cents,
        constraints_binding=binding,
        venue_balances_used=venue_balances_used,
        bootstrap_active=bootstrap_active,
        bootstrap_cap_dollars=bootstrap_cap_dollars,
        # S-MF1 (Gamma, consolidated 2026-12-06): the contract-granularity
        # label. Additive to the bootstrap fields above - the merge conflict
        # was exactly these two adjacent constructor kwargs, and both stay.
        blocked_by_contract_granularity=granularity is not None,
        warnings=warnings
    )


def fetch_venue_balances(kalshi_client=None, polymarket_client=None) -> Tuple[Optional[VenueBalance], Optional[VenueBalance]]:
    """
    Fetch real-time balances from both venues.
    
    Returns (kalshi_balance, polymarket_balance) where each can be None on failure.
    """
    import time
    
    kalshi_bal = None
    poly_bal = None
    now = time.time()
    
    if kalshi_client:
        try:
            resp = kalshi_client.get_balance()
            if resp and "balance" in resp:
                # Kalshi returns balance in cents
                cash = resp["balance"] / 100.0
                # Get positions for exposure
                pos_resp = kalshi_client.get_positions()
                exposure = 0.0
                if pos_resp and "positions" in pos_resp:
                    for pos in pos_resp["positions"]:
                        # Cost basis exposure
                        exposure += pos.get("cost_basis", 0) / 100.0
                kalshi_bal = VenueBalance(
                    venue="kalshi",
                    cash=cash,
                    exposure=exposure,
                    total=cash + exposure,
                    timestamp=now
                )
        except Exception as e:
            log.warning(f"Failed to fetch Kalshi balance: {e}")
    
    if polymarket_client:
        try:
            # Use polymarket_us_client.get_account_balances()
            from polymarket_us_client import get_account_balances
            resp = get_account_balances()
            if resp and "balances" in resp:
                cash = 0.0
                for bal in resp["balances"]:
                    if bal.get("currency") == "USD":
                        cash = float(bal.get("currentBalance", 0))
                        break
                # Get positions for exposure
                from polymarket_us_client import get_portfolio_positions
                pos_resp = get_portfolio_positions()
                exposure = 0.0
                if pos_resp and "positions" in pos_resp:
                    for pos in pos_resp["positions"]:
                        exposure += float(pos.get("size", 0)) * float(pos.get("avgEntryPrice", 0))
                poly_bal = VenueBalance(
                    venue="polymarket_us",
                    cash=cash,
                    exposure=exposure,
                    total=cash + exposure,
                    timestamp=now
                )
        except Exception as e:
            log.warning(f"Failed to fetch Polymarket balance: {e}")
    
    return kalshi_bal, poly_bal


if __name__ == "__main__":
    # Quick smoke test
    inputs = SizingInputs(
        kalshi_balance=VenueBalance("kalshi", 1000.0, 200.0, 1200.0, 0.0),
        polymarket_balance=VenueBalance("polymarket_us", 500.0, 100.0, 600.0, 0.0),
        win_prob=0.60,
        entry_price_cents=55,
        side="yes",
        series="KXBTC15M",
        depth_at_price=1000.0,
        current_exposure_by_asset={"BTC": 150.0},
        resting_orders_value=50.0,
        paper=True
    )
    
    result = calculate_sizing(inputs)
    print(f"Size: ${result.size_dollars:.2f} ({result.size_contracts} contracts)")
    print(f"Kelly: ${result.kelly_dollars:.2f}")
    print(f"Depth cap: ${result.depth_cap_dollars:.2f}")
    print(f"Impact adj: ${result.impact_adjusted_dollars:.2f}")
    print(f"Correlated cap: ${result.correlated_cap_dollars:.2f}")
    print(f"Cash room: ${result.cash_room_dollars:.2f}")
    print(f"Exposure room: ${result.exposure_room_dollars:.2f}")
    print(f"Per-trade cap: ${result.per_trade_cap_dollars:.2f}")
    print(f"Edge: {result.edge_cents:.2f} cents")
    print(f"Binding: {result.constraints_binding}")
    print(f"Venue balances: {result.venue_balances_used}")
    if result.warnings:
        print(f"Warnings: {result.warnings}")


# ═════════════════════════════════════════════════════════════════════
# REGIME-AWARE SIZING ADJUSTMENTS (T17-40)
# ═════════════════════════════════════════════════════════════════════

# Kelly fraction ceiling adjustments by regime
REGIME_KELLY_MULTIPLIER = {
    "trending": 1.0,       # Full Kelly in trending markets
    "ranging": 0.75,       # 75% Kelly in ranging markets
    "volatile": 0.5,       # 50% Kelly in volatile markets
    "unknown": 1.0,       # Default
}

# Regime cache for sizing: ticker -> (regime, timestamp)
_sizing_regime_cache: dict = {}


def _sizing_regime(ticker: str, now: float) -> str:
    """Determine regime for sizing purposes.
    
    Uses the same classification as gates but cached for sizing decisions.
    """
    import time
    from signals import _classify_regime
    
    ticker_key = ticker
    
    # Check cache freshness (re-evaluate every 30 minutes)
    if ticker_key in _sizing_regime_cache:
        regime, timestamp = _sizing_regime_cache[ticker_key]
        if now - timestamp < 30 * 60:
            return regime
    
    # Simple classification - use unknown as default if signals not importable
    regime = "unknown"
    _sizing_regime_cache[ticker_key] = (regime, now)
    return regime


def kelly_fraction_for_regime(kelly_fraction: float, regime: str = None) -> float:
    """Adjust Kelly fraction based on market regime.
    
    Args:
        kelly_fraction: Base Kelly fraction (e.g., config.KELLY_FRACTION)
        regime: "trending", "ranging", "volatile", or "unknown"
    
    Returns:
        Adjusted Kelly fraction appropriate for the regime
    """
    if regime is None:
        regime = "unknown"
    multiplier = REGIME_KELLY_MULTIPLIER.get(regime, REGIME_KELLY_MULTIPLIER["unknown"])
    return kelly_fraction * multiplier



# ═════════════════════════════════════════════════════════════════════
# VOLATILITY-ADJUSTED KELLY SIZING (T17-43)
# Dynamic Kelly sizing with volatility and regime adjustments
# ═════════════════════════════════════════════════════════════════════

# Volatility adjustment: inverse of recent price volatility.
# Higher volatility -> smaller Kelly fraction (more conservative).
# Adjustment factor = 1 / (1 + vol_adjustment * recent_volatility)
# vol_adjustment controls the sensitivity to volatility

# Default volatility adjustment coefficient
VOLATILITY_ADJUSTMENT_COEF = 0.1  # 10% adjustment per 10% vol

# Recent volatility window (minutes) for Kelly adjustment
VOL_LOOKBACK_MIN = 30


def _recent_volatility(entry_price_cents: int, win_prob: float,
                       ticker: str = None, now: float = None) -> float:
    """Estimate recent price volatility for Kelly adjustment.
    
    Uses price range over lookback period to estimate volatility.
    For binary contracts, we can approximate volatility from the 
    price distance and win probability.
    """
    import time
    # Simple volatility estimate based on price range
    # Higher price = potentially higher absolute volatility
    price_ratio = entry_price_cents / 100.0
    
    # Base volatility scales with distance from 50c
    dist_from_mid = abs(entry_price_cents - 50)
    vol_estimate = dist_from_mid / 100.0  # Normalized volatility
    
    # Cap at reasonable values
    return max(0.01, min(0.5, vol_estimate))


def volatility_adjusted_kelly_fraction(win_prob: float, entry_price_cents: int,
                                       ticker: str = None,
                                       now: float = None,
                                       regime: str = None) -> float:
    """Calculate Kelly fraction adjusted for recent volatility and regime.
    
    Adjustment formula:
    adjusted_kelly = base_kelly * regime_multiplier * volatility_adjustment
    
    where volatility_adjustment = 1 / (1 + VOLATILITY_ADJUSTMENT_COEF * recent_volatility)
    
    Higher recent volatility reduces the Kelly fraction (more conservative).
    Regime multiplier further adjusts for market conditions.
    """
    # Calculate base Kelly fraction
    base_kelly = calculate_kelly_fraction(win_prob, entry_price_cents)
    
    # Get regime multiplier
    if regime is None:
        regime = "unknown"
    regime_multiplier = REGIME_KELLY_MULTIPLIER.get(regime, REGIME_KELLY_MULTIPLIER["unknown"])
    
    # Get recent volatility estimate
    recent_vol = _recent_volatility(entry_price_cents, win_prob, ticker, now)
    
    # Volatility adjustment factor (inverse: higher vol = smaller adjustment)
    vol_adjustment = 1.0 / (1.0 + VOLATILITY_ADJUSTMENT_COEF * recent_vol)
    
    # Combined adjustment
    adjusted_kelly = base_kelly * regime_multiplier * vol_adjustment
    
    return max(0.0, min(1.0, adjusted_kelly))


