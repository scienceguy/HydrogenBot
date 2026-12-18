"""Pure v11 walk-forward sweep metrics.

No database, file, network, venue, or config access. Every metric either uses
recorded values or reports None; it never invents a trade, settlement, fee, P&L,
profit factor, drawdown, or win rate.
"""

from __future__ import annotations

from typing import Any, Iterable

V11_MIN_EDGE_CENTS_GRID = (2.5, 3.0, 3.5)
V11_SHRINKAGE_GRID = (0.20, 0.25, 0.30)
V11_ENTRY_BAND_GRID = ((0.72, 0.83), (0.72, 0.84))

ACCEPT_PNL_PCT_GT = 0.0
ACCEPT_PROFIT_FACTOR_GT = 1.25
ACCEPT_BAND_WIN_RATE_GTE = 0.84
ACCEPT_TRADES_GTE = 50
ACCEPT_MAX_DRAWDOWN_PCT_LT = 0.025

FAIL_PNL_PCT = "pnl_pct_must_be_gt_0"
FAIL_PROFIT_FACTOR = "profit_factor_must_be_gt_1.25"
FAIL_BAND_WIN_RATE = "band_win_rate_must_be_gte_0.84"
FAIL_TRADES = "trades_must_be_gte_50"
FAIL_DRAWDOWN = "max_drawdown_pct_must_be_lt_0.025"


def _clean_pnl(value: Any) -> float | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TypeError(f"pnl must be numeric or None, got {type(value).__name__}")
    return float(value)


def profit_factor(pnls: Iterable[Any]) -> float | None:
    """Gross profit / gross loss.

    Returns None when either there are no P&L values or no losses: profit
    factor is undefined at zero loss and must not read as an infinite edge.
    Booleans and non-numeric values raise TypeError; None is skipped.
    """
    values = []
    for raw in pnls:
        cleaned = _clean_pnl(raw)
        if cleaned is not None:
            values.append(cleaned)
    if not values:
        return None
    gross_profit = sum(v for v in values if v > 0.0)
    gross_loss = -sum(v for v in values if v < 0.0)
    if gross_loss <= 0.0:
        return None
    return gross_profit / gross_loss


def _clean_equity(value: Any) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TypeError(f"equity must be numeric, got {type(value).__name__}")
    return float(value)


def max_drawdown_pct(equity_curve: Iterable[Any]) -> float | None:
    """Max drawdown percent from running peak to later trough.

    Formula: min over t of ((equity[t] - peak_before_or_at_t) / peak) * 100.
    Result is <= 0.0 and None when input is insufficient or peak is zero,
    because divide-by-zero must not be silently treated as 0.
    """
    curve = [_clean_equity(v) for v in equity_curve]
    if len(curve) < 2:
        return None
    peak = curve[0]
    max_dd = 0.0
    for value in curve:
        if value > peak:
            peak = value
        if peak == 0.0:
            return None
        dd = (value - peak) / peak * 100.0
        if dd < max_dd:
            max_dd = dd
    return max_dd


def win_rate(outcomes: Iterable[Any]) -> float | None:
    """Win rate over strictly boolean outcomes; None when empty."""
    flags = list(outcomes)
    if not flags:
        return None
    for flag in flags:
        if not isinstance(flag, bool):
            raise TypeError(f"outcomes must be bool, got {type(flag).__name__}")
    return sum(1 for flag in flags if flag) / float(len(flags))


def band_win_rate(trades: Iterable[dict], low: float = 0.72,
                   high: float = 0.83) -> tuple[float | None, int]:
    """Win rate for entry_price in [low, high]; boundaries are inclusive.

    Returns (win_rate_or_None, selected_count). Missing required keys,
    non-bool wins, non-numeric prices, empty selection, or an empty trade set
    never fabricate a rate.
    """
    selected = 0
    wins = 0
    for trade in trades:
        if not isinstance(trade, dict):
            raise TypeError(f"trades must be dicts, got {type(trade).__name__}")
        if "entry_price" not in trade or "won" not in trade:
            raise ValueError("trade requires entry_price and won")
        price = trade["entry_price"]
        won = trade["won"]
        if isinstance(price, bool) or not isinstance(price, (int, float)):
            raise TypeError(f"entry_price must be numeric, got {type(price).__name__}")
        if not isinstance(won, bool):
            raise TypeError(f"won must be bool, got {type(won).__name__}")
        if low <= float(price) <= high:
            selected += 1
            if won:
                wins += 1
    if selected == 0:
        return None, 0
    return wins / float(selected), selected


def meets_v11_acceptance(metrics: dict) -> tuple[bool, list[str]]:
    """Determine whether a metric dict passes all v11 acceptance criteria.

    Required keys:
      pnl_pct, profit_factor, band_win_rate, trades, max_drawdown_pct
    Missing or None values are failures, never silent passes.
    """
    failures: list[str] = []

    pnl_pct = metrics.get("pnl_pct")
    if pnl_pct is None:
        failures.append(FAIL_PNL_PCT)
    elif isinstance(pnl_pct, bool) or not isinstance(pnl_pct, (int, float)) or not (pnl_pct > ACCEPT_PNL_PCT_GT):
        failures.append(FAIL_PNL_PCT)

    profit_factor_value = metrics.get("profit_factor")
    if profit_factor_value is None:
        failures.append(FAIL_PROFIT_FACTOR)
    elif isinstance(profit_factor_value, bool) or not isinstance(profit_factor_value, (int, float)) or not (profit_factor_value > ACCEPT_PROFIT_FACTOR_GT):
        failures.append(FAIL_PROFIT_FACTOR)

    band_win_rate_value = metrics.get("band_win_rate")
    if band_win_rate_value is None:
        failures.append(FAIL_BAND_WIN_RATE)
    elif isinstance(band_win_rate_value, bool) or not isinstance(band_win_rate_value, (int, float)) or not (band_win_rate_value >= ACCEPT_BAND_WIN_RATE_GTE):
        failures.append(FAIL_BAND_WIN_RATE)

    trades = metrics.get("trades")
    if trades is None:
        failures.append(FAIL_TRADES)
    elif isinstance(trades, bool) or not isinstance(trades, int) or not (trades >= ACCEPT_TRADES_GTE):
        failures.append(FAIL_TRADES)

    max_drawdown = metrics.get("max_drawdown_pct")
    if max_drawdown is None:
        failures.append(FAIL_DRAWDOWN)
    elif isinstance(max_drawdown, bool) or not isinstance(max_drawdown, (int, float)) or not (max_drawdown < ACCEPT_MAX_DRAWDOWN_PCT_LT):
        failures.append(FAIL_DRAWDOWN)

    return (not failures), failures