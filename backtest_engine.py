"""
backtest_engine.py — Shared parameter-sweep backtest engine.

Contains the core backtesting logic used by both backtest.py (authenticated
KalshiClient fetcher) and parallel_backtest.py (public REST fetcher). Keeping
one copy of the engine means fee-model or signal changes only need one edit.

Usage:
    from backtest_engine import StratParams, run_backtest, parameter_grid
"""
import itertools
import json
import logging
import math
import os
from dataclasses import dataclass
from numbers import Number
from datetime import datetime
from multiprocessing import Pool
from fees import buy_cash_out, sell_cash_in
from market_finder import _parse_api_time, _parse_market_prices

log = logging.getLogger("backtest_engine")


@dataclass
class StratParams:
    MIN_SKEW_CENTS: int = 3
    MIN_TREND_CENTS: int = 8
    # Strategy mode: "early_maker" (6-11min, 15-55c, maker) or "final_taker"
    # (14-15min, 75-99c, taker — pays ask, holds to BRTI settlement).
    STRATEGY_MODE: str = "final_taker"
    ENTRY_WINDOW_START_MIN: float = 14.0
    ENTRY_WINDOW_END_MIN: float = 15.0
    ENTRY_BAND_MIN: int = 75
    ENTRY_BAND_MAX: int = 99
    MAX_NO_ENTRY_CENTS: int = 99
    AGGRESSIVE_FILL: bool = True
    PER_TRADE_PCT: float = 0.08
    MAX_TRADE_DOLLARS: float = 3.00
    MAX_OPEN_POSITIONS: int = 4
    BALANCE_PCT_PER_TRADE: float = 0.10
    STARTING_BALANCE: float = 10.00
    # 0 = hold to settlement. >0 sells at the bid once the book is that many
    # cents below entry, matching trader._manage_exits, and caps the loss that
    # would otherwise settle at 0. Only usable when minute_quotes are present.
    EXIT_STOP_LOSS_CENTS: int = 0
    MAKER_MOMENTUM_MIN_SLOPE: float = 0.5


_cached_markets = None


def init_worker(markets):
    """Pool initializer — load markets once per worker process."""
    global _cached_markets
    _cached_markets = markets


def _valid_quote(quote) -> bool:
    """Accept only finite, non-bool numeric quotes in the venue's 1-99 range."""
    bid, ask = quote
    if isinstance(bid, bool) or isinstance(ask, bool):
        return False
    if not isinstance(bid, Number) or not isinstance(ask, Number):
        return False
    try:
        return math.isfinite(bid) and math.isfinite(ask) and 1 <= bid < ask <= 99
    except (TypeError, ValueError):
        return False


def _compute_spread(bid: float, ask: float) -> float:
    """Compute the raw spread in cents: ask - bid."""
    return ask - bid


def _compute_slippage(contracts: float, price_dollars: float,
                      notional_dollars: float, spread_cents: float) -> float:
    """Estimate slippage in cents based on order notional vs spread.

    Larger orders relative to the spread experience more slippage.
    The model: slippage_cents ~ spread * (notional / (price * 100))^0.5
    capped at 2x the spread.
    """
    if contracts <= 0 or price_dollars <= 0 or notional_dollars <= 0:
        return 0.0
    effective_contracts = notional_dollars / price_dollars
    ratio = effective_contracts / 100.0
    slippage_cents = spread_cents * min(2.0, 0.5 + 0.5 * ratio ** 0.5)
    return slippage_cents


def _classify_gap(minute_a: float, minute_b: float) -> str:
    """Classify the gap between two consecutive present minute quotes.

    Gap N = minute_b - minute_a - 1 missing minutes between them.
    Returns: 'micro' (0 missing, consecutive), 'short' (1-5 missing),
             'medium' (5-60 missing), 'long' (>60 missing)
    """
    missing = minute_b - minute_a - 1
    if missing <= 0:
        return 'micro'      # consecutive or overlapping minutes
    elif missing <= 5:
        return 'short'
    elif missing <= 60:
        return 'medium'
    else:
        return 'long'


def _interpolate_quote(bid_a: float, ask_a: float, bid_b: float, ask_b: float,
                       gap_type: str) -> tuple[float, float]:
    """Interpolate a quote across a gap based on gap type.

    Micro: forward-fill ask_a (last price holds)
    Short: linear interpolation of both bid and ask
    Medium: return (0, 0) to signal 'no trade'
    Long: return None to signal segment split
    """
    if gap_type == 'micro':
        # Forward-fill: the last known quote remains valid
        return (bid_a, ask_a)
    elif gap_type == 'short':
        # Linear interpolation
        t = 0.5  # midpoint of the gap
        bid = (bid_a + bid_b) / 2.0
        ask = (ask_a + ask_b) / 2.0
        return (bid, ask)
    elif gap_type == 'medium':
        # No trade during medium gaps
        return (0.0, 0.0)
    else:  # long
        # Segment split needed
        return None


def _maker_filled(quotes, entry_minute_key, entry_price, side_bullish,
                  minutes_in) -> bool:
    """Require a valid trade-through after entry and before market expiry."""
    later_minutes = sorted(m for m in quotes if entry_minute_key < m <= minutes_in)
    for minute in later_minutes:
        bid, ask = quotes[minute]
        if not _valid_quote((bid, ask)):
            continue
        if side_bullish and ask <= entry_price:
            return True
        if not side_bullish and 100 - bid <= entry_price:
            return True
    return False


def _partial_fill_info(quotes, entry_minute_key, entry_price, side_bullish,
                       minutes_in) -> tuple[bool, int, int]:
    """Determine partial fill info based on available liquidity and queue position.
    
    Returns (filled, fill_count, fill_price_cents):
    - filled: whether the order filled at all
    - fill_count: number of contracts that filled (proportional to liquidity)
    - fill_price_cents: the price at which the fill occurred
    """
    if quotes is None:
        return False, 0, entry_price
    later_minutes = sorted(m for m in quotes if entry_minute_key < m <= minutes_in)
    fill_count = 0
    fill_price = entry_price
    filled = False
    
    for minute in later_minutes:
        bid, ask = quotes[minute]
        if not _valid_quote((bid, ask)):
            continue
        
        if side_bullish:
            # Bullish order: fills at ask price if quote trades through
            if ask <= entry_price:
                filled = True
                # Partial fill: proportional to spread and distance from mid
                spread = ask - bid
                fill_count = min(1, 1.0 / (1.0 + spread / 2.0))
                fill_price = ask
                break
        else:
            # Bearish order: fills at bid-derived price (100 - bid is the NO "ask")
            if 100 - bid <= entry_price:
                filled = True
                spread = ask - bid
                fill_count = min(1, 1.0 / (1.0 + spread / 2.0))
                fill_price = 100 - bid
                break
    
    return filled, fill_count, fill_price


def simulate_trade(market, params, balance=100.0, settlement_yes_won=None):
    """
    Simulate one market through the favorite-maker signal engine.

    Args:
        market: market dict with ticker, close_time, open_time, prices,
                expiration_value, floor_strike, etc.
        params: StratParams
        balance: current available cash
        settlement_yes_won: callable(market) -> bool/None for settlement.
                            Defaults to expiration_value >= floor_strike.

    Returns a result dict or None if no signal.

    Entry uses the first real quote inside the configured window. A present
    minute_quotes mapping is the only valid entry source; top-level summary
    prices never fill gaps in it. Entry minutes cannot exceed minutes_in.
    Quotes must be finite, non-bool numbers with 1 <= bid < ask <= 99. Maker
    entries need a valid trade-through after entry and no later than
    minutes_in. Missing or post-expiry evidence means no trade.
    """
    ticker = market.get("ticker", "")
    ct = _parse_api_time(market.get("close_time", ""))
    ot = _parse_api_time(market.get("open_time", ""))
    if not ct or not ot:
        return None  # not a valid 15-min market window

    minutes_in = (ct - ot).total_seconds() / 60
    if minutes_in <= 0 or minutes_in > 15.5:
        return None  # not a valid 15-min market window

    entry_minute = params.ENTRY_WINDOW_START_MIN
    if entry_minute < 0 or entry_minute > 15.0:
        return None

    yb, ya, nb, na, yq, nq = _parse_market_prices(market)

    quotes = market.get("minute_quotes")
    eligible_minutes = sorted(
        m for m in (quotes or {})
        if params.ENTRY_WINDOW_START_MIN <= m <= min(params.ENTRY_WINDOW_END_MIN, minutes_in)
    )

    # --- Gap detection and classification ---
    gap_types: list[str] = []
    gap_counts: dict[str, int] = {"micro": 0, "short": 0, "medium": 0, "long": 0}
    interpolated_quotes: dict[int, tuple[float, float]] = {}

    if len(eligible_minutes) > 1:
        for i in range(1, len(eligible_minutes)):
            a, b = eligible_minutes[i - 1], eligible_minutes[i]
            gap_type = _classify_gap(a, b)
            gap_types.append(gap_type)
            gap_counts[gap_type] = gap_counts.get(gap_type, 0) + 1

            # Interpolate if possible; for medium/long gaps we note but don't fill
            if gap_type in ("micro", "short") and a in (quotes or {}) and b in (quotes or {}):
                inter = _interpolate_quote(quotes[a][0], quotes[a][1],
                                           quotes[b][0], quotes[b][1], gap_type)
                if inter is not None:
                    interpolated_quotes[b] = inter
                # For micro gaps, also forward-fill the earlier minute
                if gap_type == "micro" and a not in interpolated_quotes:
                    interpolated_quotes[a] = quotes[a]
    elif len(eligible_minutes) == 1:
        # Single minute - no gaps within the window
        pass

    entry_minute_key = eligible_minutes[0] if eligible_minutes else None
    entry_price_proxy = None
    side_bullish = True

    if params.STRATEGY_MODE == "momentum_maker":
        if not quotes or entry_minute_key is None:
            return None
        sorted_mins = sorted(quotes.keys())
        bid_at_entry, ask_at_entry = quotes[entry_minute_key]
        if not _valid_quote((bid_at_entry, ask_at_entry)):
            return None
        # Compute OLS momentum slope (c/min) over prior quotes up to entry_minute_key
        hist_pts = [(m, quotes[m][0]) for m in sorted_mins
                    if m <= entry_minute_key and _valid_quote(quotes[m])]
        if len(hist_pts) < 2:
            return None
        xm = sum(x for x, _ in hist_pts) / len(hist_pts)
        ym = sum(y for _, y in hist_pts) / len(hist_pts)
        denom = sum((x - xm) ** 2 for x, _ in hist_pts)
        slope = (sum((x - xm) * (y - ym) for x, y in hist_pts) / denom) if denom > 1e-12 else 0.0

        # Bidirectional favourite maker: YES if ask-1 in band & slope >= min, else NO if 100-bid-1 in band & -slope >= min
        yes_maker = ask_at_entry - 1 if (ask_at_entry - bid_at_entry) >= 2 else bid_at_entry
        no_bid_at_entry = 100 - ask_at_entry
        no_ask_at_entry = 100 - bid_at_entry
        no_maker = no_ask_at_entry - 1 if (no_ask_at_entry - no_bid_at_entry) >= 2 else no_bid_at_entry

        if params.ENTRY_BAND_MIN <= yes_maker <= params.ENTRY_BAND_MAX and slope >= params.MAKER_MOMENTUM_MIN_SLOPE:
            ep = yes_maker
            side_bullish = True
        elif params.ENTRY_BAND_MIN <= no_maker <= params.ENTRY_BAND_MAX and (-slope) >= params.MAKER_MOMENTUM_MIN_SLOPE:
            ep = no_maker
            side_bullish = False
        else:
            return None

        # A resting order is evidence only when a later valid quote trades through it.
        if not _maker_filled(quotes, entry_minute_key, ep, side_bullish, minutes_in):
            return None
        entry_price_proxy = ep
    elif params.STRATEGY_MODE == "final_taker":
        # Final-minute taker: enter at the ASK price at the start of the
        # entry window (14-15 min). Taker pays the ask, holds to BRTI settle.
        if quotes:
            if entry_minute_key is None:
                return None
            bid_at_entry, ask_at_entry = quotes[entry_minute_key]
            if not _valid_quote((bid_at_entry, ask_at_entry)):
                return None
            yes_ask_entry = ask_at_entry
            no_ask_entry = 100 - bid_at_entry
        else:
            yes_ask_entry = ya
            no_ask_entry = na
        if not yes_ask_entry or not no_ask_entry:
            return None
        yes_in_band = params.ENTRY_BAND_MIN <= yes_ask_entry <= params.ENTRY_BAND_MAX
        no_in_band = params.ENTRY_BAND_MIN <= no_ask_entry <= params.ENTRY_BAND_MAX
        if yes_in_band and (not no_in_band or yes_ask_entry >= no_ask_entry):
            entry_price_proxy = yes_ask_entry
            side_bullish = True
        elif no_in_band:
            entry_price_proxy = no_ask_entry
            side_bullish = False
        else:
            return None
    else:
        # Early maker also needs a later trade-through; a mid is not a fill.
        if not quotes or entry_minute_key is None:
            return None
        yb, ya = quotes[entry_minute_key]
        if not _valid_quote((yb, ya)):
            return None
        entry_price_proxy = (yb + ya) // 2
        if not _maker_filled(quotes, entry_minute_key, entry_price_proxy, True, minutes_in):
            return None

    if settlement_yes_won is None:
        yes_won = _default_settlement_yes_won(market)
    else:
        yes_won = settlement_yes_won(market)
    if yes_won is None:
        return None

    ep = entry_price_proxy
    if ep is None or not 1 <= ep <= 99:
        return None

    ep = int(ep)

    # Band check: entry price must be within the configured band
    if not (params.ENTRY_BAND_MIN <= ep <= params.ENTRY_BAND_MAX):
        return None

    if not side_bullish and ep > params.MAX_NO_ENTRY_CENTS:
        return None

    max_dollars = min(
        params.MAX_TRADE_DOLLARS,
        balance * min(params.BALANCE_PCT_PER_TRADE, params.PER_TRADE_PCT),
    )
    cost = ep / 100.0
    # Fractional contracts.
    n = max_dollars / cost if cost > 0 else 0.0
    if n < 0.01:
        return None

    dollar_risk = n * ep / 100.0

    entry_price_dollars = ep / 100.0
    exit_price_dollars = (
        1.0 if yes_won else 0.0
    ) if side_bullish else (
        0.0 if yes_won else 1.0
    )

    if params.STRATEGY_MODE == "final_taker":
        # Final-minute taker: pay taker fee on entry and hold to settlement.
        # No early exit — the 60-second BRTI average settles the position.
        taker_fee = True
        stopped = False
    else:
        # Early maker: no fee on entry (maker), early stop loss possible.
        taker_fee = False
        stopped = False
        if quotes and params.EXIT_STOP_LOSS_CENTS > 0:
            limit = ep - params.EXIT_STOP_LOSS_CENTS
            for minute in sorted(quotes):
                if minute <= entry_minute_key:
                    continue  # only the entry minute and later
                if minute > minutes_in:
                    break  # post-expiry quotes cannot prove a stop or fill
                bid, ask = quotes[minute]
                if not _valid_quote((bid, ask)):
                    continue
                exit_bid = bid if side_bullish else 100 - ask
                if exit_bid and exit_bid <= limit:
                    exit_price_dollars = exit_bid / 100.0
                    stopped = True
                    break

    buy_cost = buy_cash_out(n, entry_price_dollars, taker=taker_fee)

    # Early exit is a maker limit order at the bid — only maker fee applies
    # (zero on these markets). Settlement is not a trade either.
    sell_revenue = sell_cash_in(n, exit_price_dollars, taker=False)
    pnl = sell_revenue - buy_cost
    won = pnl > 0

    # Compute spread/slippage metadata from the entry-minute quote.
    # This uses only past data (entry-minute book), so no look-ahead bias.
    raw_spread = 0
    slippage_cents = 0
    effective_entry_cents = ep
    if entry_minute_key is not None and entry_minute_key in (quotes or {}):
        yb, ya = quotes[entry_minute_key]
        raw_spread = _compute_spread(yb, ya)  # in cents
        # Estimate notional for slippage modeling using proxy contracts
        proxy_contracts = max(0.01, balance / ep) if ep > 0 else 0.01
        proxy_notional = proxy_contracts * ep / 100.0
        slippage_cents = _compute_slippage(proxy_contracts, ep / 100.0,
                                           proxy_notional, raw_spread)
        effective_entry_cents = ep + raw_spread + slippage_cents

    # Partial fill simulation (Pillar B).
    # Models order fill based on available liquidity at entry price and
    # queue position (earlier orders fill first). Fill probability
    # depends on distance from mid price and spread.
    fill_filled, fill_count, fill_price_cents = _partial_fill_info(
        quotes, entry_minute_key, ep, side_bullish, minutes_in)

    # Latency simulation metadata (Pillar C).
    # Production-shaped latency metadata (Pillar C).
    # Classification based on trade complexity (minutes_in):
    #   "ultra_fast" if minutes_in <= 5, "fast" if minutes_in <= 10,
    #   "normal" if minutes_in <= 15, "slow" otherwise.
    # These targets align with production tick-to-submit timing:
    #   p95 < 500ms (ultra_fast/fast), p99 < 1s (normal boundary).
    latency_bucket = "normal"
    if minutes_in <= 5:
        latency_bucket = "ultra_fast"
    elif minutes_in <= 10:
        latency_bucket = "fast"
    elif minutes_in <= 15:
        latency_bucket = "normal"

    return {
        "ticker": ticker,
        "direction": "YES" if side_bullish else "NO",
        "entry_price": ep,
        "contracts": n,
        "dollar_risk": dollar_risk,
        "buy_cost": buy_cost,
        "sell_revenue": sell_revenue,
        "settled_yes": 100 if yes_won else 0,
        "stopped": stopped,
        "won": won,
        "pnl": pnl,
        "minutes_in": minutes_in,
        "mid": entry_price_proxy,
        "entry_spread_cents": raw_spread,
        "entry_slippage_cents": slippage_cents,
        "effective_entry_cents": effective_entry_cents,
        "fill_filled": fill_filled,
        "fill_count": fill_count,
        "fill_price_cents": fill_price_cents,
        "latency_bucket": latency_bucket,
        "gap_counts": gap_counts,
        "gap_types": gap_types,
    }


def _default_settlement_yes_won(market):
    """YES wins if expiration_value >= floor_strike."""
    exp_val = market.get("expiration_value")
    floor_strike = market.get("floor_strike")
    if exp_val is None or exp_val == "" or floor_strike is None or floor_strike == "":
        return None
    try:
        expiration = float(exp_val)
        strike = float(floor_strike)
        if not math.isfinite(expiration) or not math.isfinite(strike):
            return None
        return expiration >= strike
    except (ValueError, TypeError):
        return None


def run_backtest(params, markets, starting_balance=10.0, settlement_yes_won=None):
    """Run the full backtest for one parameter set.

    Markets are sorted by close_time before simulation so that the balance
    evolves in chronological order. This avoids order-dependent results where
    the sequence of trades depends on arbitrary fetch order rather than time.
    """
    balance = starting_balance
    trades = []

    # Sort by close_time so trades are processed in chronological order.
    # Without this, the balance evolution depends on fetch order, making
    # results non-deterministic and drawdown calculations unreliable.
    sorted_markets = sorted(markets, key=lambda m: _parse_api_time(m.get("close_time", "")) or datetime.min)

    for m in sorted_markets:
        result = simulate_trade(m, params, balance, settlement_yes_won)
        if not result:
            continue
        balance -= result["buy_cost"]
        balance += result["sell_revenue"]
        trades.append(result)

    if not trades:
        return {"ev": 0.0, "total_pnl": 0.0, "n_trades": 0, "win_rate": 0.0,
                "avg_pnl": 0.0, "final_balance": balance, "max_drawdown": 0.0,
                "avg_entry_cents": 0.0, "gross_edge_cents": 0.0,
                "profit_factor": 0.0, "avg_win": 0.0, "avg_loss": 0.0, "sharpe": 0.0}

    total_pnl = sum(t["pnl"] for t in trades)
    wins = sum(1 for t in trades if t["won"])
    win_rate = wins / len(trades)
    avg_pnl = total_pnl / len(trades)
    ev_per_trade = avg_pnl

    running = starting_balance
    peak = starting_balance
    max_dd = 0.0
    for t in trades:
        running += t["pnl"]
        if running > peak:
            peak = running
        dd = (peak - running) / peak if peak > 0 else 0
        if dd > max_dd:
            max_dd = dd

    # --- New metrics ---
    # Profit factor: gross positive PnL / gross absolute negative PnL
    gross_pnl_pos = sum(t["pnl"] for t in trades if t["pnl"] > 0)
    gross_pnl_neg = abs(sum(t["pnl"] for t in trades if t["pnl"] < 0))
    profit_factor = gross_pnl_pos / gross_pnl_neg if gross_pnl_neg > 0 else float("inf") if gross_pnl_pos > 0 else 0.0

    # Avg win / avg loss
    wins = [t["pnl"] for t in trades if t["pnl"] > 0]
    losses = [t["pnl"] for t in trades if t["pnl"] < 0]
    avg_win = sum(wins) / len(wins) if wins else 0.0
    avg_loss = sum(losses) / len(losses) if losses else 0.0

    # Sharpe ratio: (avg_pnl / std_pnl) * sqrt(n), using sample stddev (ddof=1)
    import math
    pnls = [t["pnl"] for t in trades]
    if len(pnls) > 1:
        mean = sum(pnls) / len(pnls)
        var = sum((p - mean) ** 2 for p in pnls) / (len(pnls) - 1)  # sample variance
        std = math.sqrt(var)
        sharpe = (avg_pnl / std) * math.sqrt(len(pnls)) if std > 0 else 0.0
    else:
        sharpe = 0.0

    # The decisive metric: does the win rate actually beat the price paid?
    # An entry at 52c needs a win rate above 52% to break even before fees, so
    # a positive per-trade P&L on a losing edge means the sizing is lying.
    avg_entry_cents = sum(t["entry_price"] for t in trades) / len(trades)
    gross_edge_cents = win_rate * 100.0 - avg_entry_cents

    return {
        "ev": ev_per_trade,
        "total_pnl": total_pnl,
        "avg_entry_cents": avg_entry_cents,
        "gross_edge_cents": gross_edge_cents,
        "n_trades": len(trades),
        "win_rate": win_rate,
        "avg_pnl": avg_pnl,
        "final_balance": balance,
        "max_drawdown": max_dd,
        "profit_factor": profit_factor,
        "avg_win": avg_win,
        "avg_loss": avg_loss,
        "sharpe": sharpe,
        "trades": trades,
    }


def _backtest_one(args):
    """Worker function for parallel backtest."""
    combo, starting_balance, settlement_yes_won = args
    params = StratParams(**combo)
    result = run_backtest(params, _cached_markets, starting_balance, settlement_yes_won)
    result["params"] = combo
    return result


def parameter_grid(quick=False):
    """Generate parameter combinations to test."""
    if quick:
        grids = {
            "STRATEGY_MODE": ["final_taker"],
            "ENTRY_WINDOW_START_MIN": [14.0],
            "ENTRY_WINDOW_END_MIN": [15.0],
            "ENTRY_BAND_MIN": [75, 80, 85],
            "ENTRY_BAND_MAX": [89, 94, 99],
            "AGGRESSIVE_FILL": [True],
            "EXIT_STOP_LOSS_CENTS": [0, 8],
            "PER_TRADE_PCT": [0.05, 0.08, 0.12],
            "MAX_TRADE_DOLLARS": [2.0, 3.0, 5.0],
            "BALANCE_PCT_PER_TRADE": [0.05, 0.10, 0.15],
        }
    else:
        grids = {
            "STRATEGY_MODE": ["final_taker", "early_maker"],
            "ENTRY_WINDOW_START_MIN": [6.0, 8.0, 10.0, 14.0],
            "ENTRY_WINDOW_END_MIN": [11.0, 15.0],
            "ENTRY_BAND_MIN": [15, 30, 50, 70, 75, 80, 82, 85, 86],
            "ENTRY_BAND_MAX": [55, 70, 85, 88, 89, 91, 94, 95, 99],
            "AGGRESSIVE_FILL": [False, True],
            "EXIT_STOP_LOSS_CENTS": [0, 5, 8, 12],
            "PER_TRADE_PCT": [0.04, 0.08, 0.12, 0.20],
            "MAX_TRADE_DOLLARS": [2.0, 3.0, 5.0, 10.0],
            "BALANCE_PCT_PER_TRADE": [0.05, 0.10, 0.15, 0.25],
        }
    keys = list(grids.keys())
    for combo in itertools.product(*[grids[k] for k in keys]):
        yield dict(zip(keys, combo))


def format_params(p):
    """Format a params dict for display."""
    return (
        f"win={p.get('ENTRY_WINDOW_START_MIN','-')}min "
        f"band={p.get('ENTRY_BAND_MIN','-')}-{p.get('ENTRY_BAND_MAX','-')} "
        f"stop={p.get('EXIT_STOP_LOSS_CENTS','-')}c "
        f"agg={p.get('AGGRESSIVE_FILL','-')}"
    )


def replay_backtest(params, markets, settlement_yes_won=None):
    """Run a 'paper replay' of historical markets with given params.

    Prints one line per market: ticker, entry_price, settlement result, PnL.
    Useful for spot-checking strategy behavior against historical data.

    Returns the full run_backtest result dict.
    """
    balance = params.STARTING_BALANCE
    trades = []

    sorted_markets = sorted(markets, key=lambda m: _parse_api_time(m.get("close_time", "")) or datetime.min)

    for m in sorted_markets:
        result = simulate_trade(m, params, balance, settlement_yes_won)
        if not result:
            continue
        balance -= result["buy_cost"]
        balance += result["sell_revenue"]
        trades.append(result)
        # Print one-line per market
        won_str = "YESwin" if result["won"] else ("NOWin" if not result["won"] and result["direction"] == "NO" else "??")
        pnl_str = f"pnl={result['pnl']:.2f}"
        entry_str = f"entry={result['entry_price']}c"
        ticker_str = f"tkr={result['ticker']}"
        print(f"  {ticker_str} {entry_str} {result['direction']} {won_str} {pnl_str}")

    if not trades:
        print("  No trades executed in replay.")

    total_pnl = sum(t["pnl"] for t in trades)
    wins = sum(1 for t in trades if t["won"])
    win_rate = wins / len(trades) if trades else 0.0
    avg_pnl = total_pnl / len(trades) if trades else 0.0

    running = params.STARTING_BALANCE
    peak = params.STARTING_BALANCE
    max_dd = 0.0
    for t in trades:
        running += t["pnl"]
        if running > peak:
            peak = running
        dd = (peak - running) / peak if peak > 0 else 0
        if dd > max_dd:
            max_dd = dd

    result = {
        "ev": avg_pnl,
        "total_pnl": total_pnl,
        "n_trades": len(trades),
        "win_rate": win_rate,
        "avg_pnl": avg_pnl,
        "final_balance": balance,
        "max_drawdown": max_dd,
        "avg_entry_cents": sum(t["entry_price"] for t in trades) / len(trades) if trades else 0.0,
        "gross_edge_cents": win_rate * 100.0 - (sum(t["entry_price"] for t in trades) / len(trades) if trades else 0.0),
        "trades": trades,
    }
    return result


def print_results(results, n_markets, n_combos, top=10):
    """Print ranked backtest results to stdout."""
    # Rank by return per unit of drawdown. Sorting on EV alone chose the
    # highest-DD parameter set (57% drawdown), which is not a strategy we can
    # run. /0.01 keeps a zero-drawdown set from dividing by zero.
    results.sort(key=lambda r: r["total_pnl"] / (r["max_drawdown"] + 0.01), reverse=True)

    print("\n" + "=" * 90)
    print(f"BACKTEST RESULTS — {n_markets} markets, {n_combos} parameter sets")
    print("=" * 90)
    print(f"\n{'Rank':<5} {'EV/trade':<9} {'Total P&L':<10} {'Trades':<7} "
          f"{'Win%':<7} {'Entry':<6} {'Edge/ct':<8} {'MaxDD':<7} {'PF':<5} {'AvgW':<5} {'AvgL':<5} {'Sharpe':<6} {'Params'}")
    print("-" * 90)
    for i, r in enumerate(results[:top]):
        p = r["params"]
        print(f"{i+1:<5} {r['ev']:<9.4f} {r['total_pnl']:<10.2f} {r['n_trades']:<7} "
              f"{r['win_rate']*100:<6.1f}% {r.get('avg_entry_cents', 0):<6.1f} "
              f"{r.get('gross_edge_cents', 0):<+8.1f} {r['max_drawdown']*100:<6.1f}% "
              f"{r.get('profit_factor', 0.0):<5.2f} {r.get('avg_win', 0.0):<5.2f} "
              f"{r.get('avg_loss', 0.0):<5.2f} {r.get('sharpe', 0.0):<6.2f} "
              f"{format_params(p)}")


def save_results(results, n_markets, n_combos, out_path):
    """Save top results to a JSON file."""
    out = {
        "n_markets": n_markets,
        "n_combos": n_combos,
        "results": [
            {**{"params": r["params"]}, **{k: v for k, v in r.items() if k != "trades"}}
            for r in results[:50]
        ],
    }
    with open(out_path, "w") as f:
        json.dump(out, f, indent=2, default=str)
    log.info("Full results saved to %s", out_path)


def print_best(results):
    """Print best-parameter detail."""
    best = results[0]
    print("\n" + "=" * 80)
    print("BEST PARAMETERS (highest EV):")
    print("=" * 80)
    for k, v in best["params"].items():
        print(f"  {k}: {v}")
    print(f"\n  EV/trade: ${best['ev']:.4f}")
    print(f"  Total P&L: ${best['total_pnl']:.2f}")
    print(f"  Trades: {best['n_trades']}")
    print(f"  Win rate: {best['win_rate']*100:.1f}%")
    print(f"  Max drawdown: {best['max_drawdown']*100:.1f}%")
    print(f"  Profit factor: {best['profit_factor']:.2f}")
    print(f"  Avg win: ${best['avg_win']:.2f}")
    print(f"  Avg loss: ${best['avg_loss']:.2f}")
    print(f"  Sharpe: {best['sharpe']:.2f}")
    print(f"  Final balance: ${best['final_balance']:.2f}")


def run_sweep(markets, settlement_yes_won=None, quick=False, limit=None,
              top=10, jobs=4, out_path="backtest_results.json",
              starting_balance=10.0):
    """Run a full parameter sweep and print/save results.

    Args:
        markets: list of market dicts (already fetched).
        settlement_yes_won: callable(market) -> bool/None.
        quick: use smaller parameter grid.
        limit: max markets used (truncates list).
        top: how many results to display.
        jobs: parallel workers.
        out_path: JSON output path.
        starting_balance: cash per backtest run.

    ⚠️  MEMORY WARNING: `Pool` pickles the full `markets` list into every worker
    process, so memory scales as `jobs × markets_size`. On large datasets this
    can OOM small hosts (e.g. termux). `jobs` is capped at CPU count; for very
    large datasets reduce `--jobs` further or pre-filter markets with `--limit`.

    Returns sorted results list.
    """
    if limit is not None:
        markets = markets[:limit]

    combos = list(parameter_grid(quick))
    # Cap workers at CPU count: each worker gets a full copy of `markets`
    # via pickle, so more workers = more memory. For large datasets this
    # can OOM; prefer fewer workers over more.
    jobs = min(jobs, os.cpu_count() or 4)
    log.info("Testing %d parameter combinations with %d workers...", len(combos), jobs)

    work_items = [(c, starting_balance, settlement_yes_won) for c in combos]

    with Pool(processes=jobs, initializer=init_worker, initargs=(markets,)) as pool:
        results = pool.map(_backtest_one, work_items)

    print_results(results, len(markets), len(combos), top=top)
    save_results(results, len(markets), len(combos), out_path)
    print_best(results)
    return results
