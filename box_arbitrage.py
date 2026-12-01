"""box_arbitrage.py — M5: Box arbitrage detection within and across venues.

A "box" in binary options is a set of complementary positions that guarantees
a fixed payoff at expiry. If the sum of bid prices > 1.0 or sum of ask prices < 1.0,
there is an arbitrage opportunity.

Within-venue box: Combining YES and NO contracts on the same event/strike.
Cross-venue box: Combining YES on one venue with NO on another for the same underlying.

Also checks resolution equivalence: Kalshi uses CF Benchmarks BRTI 60s average,
Polymarket uses Binance 1m candle. If resolution sources differ significantly,
the box is a statistical deviation study, not a riskless arb.
"""

import logging
import math
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Dict, List, Optional, Tuple

import config

log = logging.getLogger("box_arbitrage")

# Minimum edge in cents to consider a box viable after fees
MIN_BOX_EDGE_CENTS = float(config.GATES_MIN_EDGE) * 100 if hasattr(config, 'GATES_MIN_EDGE') else 2.0


@dataclass
class BoxOpportunity:
    """A detected box arbitrage opportunity."""
    venue_a: str
    venue_b: str
    market_a_id: str
    market_b_id: str
    strike: float
    side_a: str  # "yes" or "no"
    side_b: str
    price_a: float  # in dollars (0-1)
    price_b: float
    total_cost: float  # price_a + price_b
    edge_cents: float  # (1.0 - total_cost) * 100 for long box, or (total_cost - 1.0) * 100 for short box
    box_type: str  # "within_venue" or "cross_venue"
    resolution_equiv: bool
    notes: str = ""
    max_contracts: Optional[float] = None


@dataclass
class MarketSnapshot:
    """Snapshot of a market's YES/NO prices."""
    venue: str
    market_id: str
    strike: float
    yes_bid: Optional[float] = None
    yes_ask: Optional[float] = None
    no_bid: Optional[float] = None
    no_ask: Optional[float] = None
    yes_mid: Optional[float] = None
    no_mid: Optional[float] = None
    timestamp: float = 0.0
    asset: str = ""
    expiry_ts: Optional[float] = None
    yes_liquidity: Optional[float] = None
    no_liquidity: Optional[float] = None


def extract_kalshi_snapshot(market_data: dict) -> Optional[MarketSnapshot]:
    """Extract YES/NO prices from Kalshi market data."""
    try:
        ticker = market_data.get("ticker", "")
        strike = float(market_data.get("floor_strike", 0))

        def _to_d(d_key, c_key):
            val = market_data.get(d_key)
            if val is not None:
                return float(val)
            cval = market_data.get(c_key)
            return (float(cval) / 100.0) if cval is not None else None

        yes_bid = _to_d("yes_bid_dollars", "yes_bid")
        yes_ask = _to_d("yes_ask_dollars", "yes_ask")
        no_bid = _to_d("no_bid_dollars", "no_bid")
        no_ask = _to_d("no_ask_dollars", "no_ask")

        # Compute mids
        yes_mid = None
        if yes_bid is not None and yes_ask is not None and yes_ask > yes_bid:
            yes_mid = (yes_bid + yes_ask) / 2.0
        elif yes_bid is not None:
            yes_mid = yes_bid
        elif yes_ask is not None:
            yes_mid = yes_ask

        no_mid = None
        if no_bid is not None and no_ask is not None and no_ask > no_bid:
            no_mid = (no_bid + no_ask) / 2.0
        elif no_bid is not None:
            no_mid = no_bid
        elif no_ask is not None:
            no_mid = no_ask

        # Complement check: only when the venue genuinely quotes a single side.
        # Kalshi supplies NO prices directly (NO_PRICE_IS_COMPLEMENT=False), so
        # a missing side must stay None instead of becoming a synthetic book.
        if getattr(config, "NO_PRICE_IS_COMPLEMENT", False):
            if yes_mid is not None and no_mid is None:
                no_mid = 1.0 - yes_mid
                no_bid = 1.0 - yes_ask if yes_ask else None
                no_ask = 1.0 - yes_bid if yes_bid else None
            elif no_mid is not None and yes_mid is None:
                yes_mid = 1.0 - no_mid
                yes_bid = 1.0 - no_ask if no_ask else None
                yes_ask = 1.0 - no_bid if no_bid else None

        asset = ""
        t_up = ticker.upper()
        for sym in ("BTC", "ETH", "SOL", "XRP", "DOGE"):
            if sym in t_up:
                asset = sym
                break
        expiry_ts = None
        exp_str = market_data.get("close_time") or market_data.get("expiration_time")
        if exp_str:
            try:
                expiry_ts = datetime.fromisoformat(str(exp_str).replace("Z", "+00:00")).timestamp()
            except Exception:
                expiry_ts = None
        y_liq = market_data.get("yes_liquidity") or market_data.get("liquidity")
        n_liq = market_data.get("no_liquidity") or market_data.get("liquidity")
        return MarketSnapshot(
            venue="kalshi",
            market_id=ticker,
            strike=strike,
            yes_bid=yes_bid,
            yes_ask=yes_ask,
            no_bid=no_bid,
            no_ask=no_ask,
            yes_mid=yes_mid,
            no_mid=no_mid,
            asset=asset,
            expiry_ts=expiry_ts,
            yes_liquidity=float(y_liq) if y_liq is not None else None,
            no_liquidity=float(n_liq) if n_liq is not None else None,
        )
    except Exception as e:
        log.debug("Failed to extract Kalshi snapshot: %s", e)
        return None


def extract_poly_snapshot(market_data: dict) -> Optional[MarketSnapshot]:
    """Extract YES/NO prices from Polymarket US market data."""
    try:
        slug = market_data.get("slug", "")
        # Extract strike from assetPriceTerms
        apt = market_data.get("assetPriceTerms", {})
        strike_val = apt.get("strike")
        if strike_val is None:
            ptb = apt.get("priceToBeat")
            if ptb is not None:
                strike_val = float(ptb)
        strike = float(strike_val) if strike_val is not None else 0.0

        # Get prices from marketSides
        yes_price = None
        no_price = None
        for side in market_data.get("marketSides", []):
            if side.get("long", False) or side.get("marketSideType", "") == "YES":
                yes_price = float(side.get("price", 0))
            elif side.get("marketSideType", "") == "NO":
                no_price = float(side.get("price", 0))

        # Read separate bid/ask quotes when available
        bid_q = (market_data.get("bestBidQuote") or {}).get("value")
        ask_q = (market_data.get("bestAskQuote") or {}).get("value")
        yes_bid = float(bid_q) if bid_q is not None else yes_price
        yes_ask = float(ask_q) if ask_q is not None else yes_price
        if yes_price is None and yes_bid is not None and yes_ask is not None:
            yes_price = (yes_bid + yes_ask) / 2.0
        elif yes_price is None:
            yes_price = yes_bid if yes_bid is not None else yes_ask

        yes_mid = yes_price
        no_mid = (1.0 - yes_mid) if yes_mid is not None else no_price
        no_bid = (1.0 - yes_ask) if yes_ask is not None else no_mid
        no_ask = (1.0 - yes_bid) if yes_bid is not None else no_mid

        asset = ((apt.get("asset") or {}).get("symbol") or "").upper()
        if not asset:
            s_up = slug.upper()
            for sym in ("BTC", "ETH", "SOL", "XRP", "DOGE"):
                if sym in s_up:
                    asset = sym
                    break
        expiry_ts = None
        exp_str = apt.get("windowEnd") or market_data.get("endDate")
        if exp_str:
            try:
                expiry_ts = datetime.fromisoformat(str(exp_str).replace("Z", "+00:00")).timestamp()
            except Exception:
                expiry_ts = None
        return MarketSnapshot(
            venue="polymarket_us",
            market_id=slug,
            strike=strike,
            yes_bid=yes_bid,
            yes_ask=yes_ask,
            no_bid=no_bid,
            no_ask=no_ask,
            yes_mid=yes_mid,
            no_mid=no_mid,
            asset=asset,
            expiry_ts=expiry_ts,
        )
    except Exception as e:
        log.debug("Failed to extract Polymarket snapshot: %s", e)
        return None


def check_within_venue_box(snapshot: MarketSnapshot) -> Optional[BoxOpportunity]:
    """Check for box arbitrage within a single venue (YES + NO on same market).

    Long box: Buy YES at ask + Buy NO at ask. Cost = yes_ask + no_ask.
    If cost < 1.0, riskless profit = 1.0 - cost.

    Short box: Sell YES at bid + Sell NO at bid. Revenue = yes_bid + no_bid.
    If revenue > 1.0, riskless profit = revenue - 1.0.
    """
    if snapshot.yes_ask is None or snapshot.no_ask is None:
        return None
    if snapshot.yes_bid is None or snapshot.no_bid is None:
        return None

    # Long box: buy both sides at ask
    long_cost = snapshot.yes_ask + snapshot.no_ask
    long_edge = (1.0 - long_cost) * 100.0  # cents

    # Short box: sell both sides at bid
    short_revenue = snapshot.yes_bid + snapshot.no_bid
    short_edge = (short_revenue - 1.0) * 100.0  # cents

    best_edge = max(long_edge, short_edge)
    if best_edge <= MIN_BOX_EDGE_CENTS:
        return None

    if long_edge >= short_edge:
        return BoxOpportunity(
            venue_a=snapshot.venue,
            venue_b=snapshot.venue,
            market_a_id=snapshot.market_id,
            market_b_id=snapshot.market_id,
            strike=snapshot.strike,
            side_a="yes",
            side_b="no",
            price_a=snapshot.yes_ask,
            price_b=snapshot.no_ask,
            total_cost=long_cost,
            edge_cents=long_edge,
            box_type="within_venue",
            resolution_equiv=True,  # Same venue = same resolution
            notes=f"Long box: buy YES@{snapshot.yes_ask:.4f} + NO@{snapshot.no_ask:.4f} = {long_cost:.4f} < 1.0"
        )
    else:
        return BoxOpportunity(
            venue_a=snapshot.venue,
            venue_b=snapshot.venue,
            market_a_id=snapshot.market_id,
            market_b_id=snapshot.market_id,
            strike=snapshot.strike,
            side_a="yes",
            side_b="no",
            price_a=snapshot.yes_bid,
            price_b=snapshot.no_bid,
            total_cost=short_revenue,
            edge_cents=short_edge,
            box_type="within_venue",
            resolution_equiv=True,
            notes=f"Short box: sell YES@{snapshot.yes_bid:.4f} + NO@{snapshot.no_bid:.4f} = {short_revenue:.4f} > 1.0"
        )


def check_cross_venue_box(
    snap_a: MarketSnapshot,
    snap_b: MarketSnapshot,
    check_resolution: bool = True
) -> Optional[BoxOpportunity]:
    """Check for box arbitrage across two venues.

    We can combine:
    - YES on venue A + NO on venue B
    - NO on venue A + YES on venue B

    Both should sum to ~1.0 if they refer to the same event resolution.
    """
    # Must be same strike
    if abs(snap_a.strike - snap_b.strike) > 0.01 * max(snap_a.strike, 1):
        return None

    # Need prices on both sides
    prices_a = {
        "yes": (snap_a.yes_bid, snap_a.yes_ask, snap_a.yes_mid),
        "no": (snap_a.no_bid, snap_a.no_ask, snap_a.no_mid),
    }
    prices_b = {
        "yes": (snap_b.yes_bid, snap_b.yes_ask, snap_b.yes_mid),
        "no": (snap_b.no_bid, snap_b.no_ask, snap_b.no_mid),
    }

    # Check all four combinations
    best_opportunity = None
    best_edge = -float("inf")

    for side_a in ("yes", "no"):
        for side_b in ("yes", "no"):
            if side_a == side_b:
                continue
            bid_a, ask_a, mid_a = prices_a[side_a]
            bid_b, ask_b, mid_b = prices_b[side_b]

            if ask_a is None or ask_b is None:
                continue
            if bid_a is None or bid_b is None:
                continue

            # Long box: buy at ask on both
            long_cost = ask_a + ask_b
            long_edge = (1.0 - long_cost) * 100.0

            # Short box: sell at bid on both
            short_revenue = bid_a + bid_b
            short_edge = (short_revenue - 1.0) * 100.0

            if long_edge > best_edge and long_edge > MIN_BOX_EDGE_CENTS:
                best_edge = long_edge
                best_opportunity = BoxOpportunity(
                    venue_a=snap_a.venue,
                    venue_b=snap_b.venue,
                    market_a_id=snap_a.market_id,
                    market_b_id=snap_b.market_id,
                    strike=snap_a.strike,
                    side_a=side_a,
                    side_b=side_b,
                    price_a=ask_a,
                    price_b=ask_b,
                    total_cost=long_cost,
                    edge_cents=long_edge,
                    box_type="cross_venue",
                    resolution_equiv=check_resolution and are_resolutions_equivalent(snap_a, snap_b),
                    notes=f"Long cross-venue box: buy {side_a}@{ask_a:.4f} ({snap_a.venue}) + {side_b}@{ask_b:.4f} ({snap_b.venue}) = {long_cost:.4f} < 1.0"
                )

            if short_edge > best_edge and short_edge > MIN_BOX_EDGE_CENTS:
                best_edge = short_edge
                best_opportunity = BoxOpportunity(
                    venue_a=snap_a.venue,
                    venue_b=snap_b.venue,
                    market_a_id=snap_a.market_id,
                    market_b_id=snap_b.market_id,
                    strike=snap_a.strike,
                    side_a=side_a,
                    side_b=side_b,
                    price_a=bid_a,
                    price_b=bid_b,
                    total_cost=short_revenue,
                    edge_cents=short_edge,
                    box_type="cross_venue",
                    resolution_equiv=check_resolution and are_resolutions_equivalent(snap_a, snap_b),
                    notes=f"Short cross-venue box: sell {side_a}@{bid_a:.4f} ({snap_a.venue}) + {side_b}@{bid_b:.4f} ({snap_b.venue}) = {short_revenue:.4f} > 1.0"
                )

    return best_opportunity


def are_resolutions_equivalent(snap_a: MarketSnapshot, snap_b: MarketSnapshot) -> bool:
    """Check if two venues use equivalent resolution sources.

    Kalshi: CF Benchmarks BRTI 60s average
    Polymarket US: Binance 1m candle close

    These are different sources but both track the same underlying (BTC/ETH/USDT).
    The difference is basis risk, not a fundamental mismatch.
    """
    # For now, consider BTC/ETH crypto markets as equivalent
    # since both reference USDT spot prices
    if "BTC" in str(snap_a.market_id).upper() or "BTC" in str(snap_b.market_id).upper():
        return True
    if "ETH" in str(snap_a.market_id).upper() or "ETH" in str(snap_b.market_id).upper():
        return True
    if "SOL" in str(snap_a.market_id).upper() or "SOL" in str(snap_b.market_id).upper():
        return True
    return False


def scan_kalshi_for_boxes(markets: List[dict]) -> List[BoxOpportunity]:
    """Scan a list of Kalshi markets for within-venue box opportunities."""
    opportunities = []
    for market in markets:
        if market.get("strike_type") != "greater" or market.get("floor_strike") is None:
            continue
        snapshot = extract_kalshi_snapshot(market)
        if snapshot:
            opp = check_within_venue_box(snapshot)
            if opp:
                opportunities.append(opp)
    return opportunities


def scan_polymarket_for_boxes(markets: List[dict]) -> List[BoxOpportunity]:
    """Scan a list of Polymarket markets for within-venue box opportunities."""
    opportunities = []
    for market in markets:
        snapshot = extract_poly_snapshot(market)
        if snapshot:
            opp = check_within_venue_box(snapshot)
            if opp:
                opportunities.append(opp)
    return opportunities


def find_cross_venue_boxes(
    kalshi_markets: List[dict],
    polymarket_markets: List[dict],
    max_expiry_diff_s: float = 120.0,
) -> List[BoxOpportunity]:
    """Find cross-venue box arbitrage between Kalshi and Polymarket."""
    kalshi_snaps = []
    for m in kalshi_markets:
        if m.get("strike_type") != "greater" or m.get("floor_strike") is None:
            continue
        snap = extract_kalshi_snapshot(m)
        if snap:
            kalshi_snaps.append(snap)

    poly_snaps = []
    for m in polymarket_markets:
        snap = extract_poly_snapshot(m)
        if snap:
            poly_snaps.append(snap)

    opportunities = []
    for ks in kalshi_snaps:
        for ps in poly_snaps:
            if round(ks.strike, 2) != round(ps.strike, 2):
                continue
            if ks.asset and ps.asset and ks.asset != ps.asset:
                continue
            if ks.expiry_ts is not None and ps.expiry_ts is not None:
                if abs(ks.expiry_ts - ps.expiry_ts) > max_expiry_diff_s:
                    continue
            opp = check_cross_venue_box(ks, ps)
            if opp:
                liqs = [x for x in (ks.yes_liquidity, ks.no_liquidity, ps.yes_liquidity, ps.no_liquidity) if x is not None and x > 0]
                if liqs:
                    opp.max_contracts = min(liqs)
                opportunities.append(opp)

    return opportunities


def scan_all_venues_for_boxes(
    kalshi_ws=None,
    poly_stream=None,
    kalshi_client=None,
    poly_client=None,
    kalshi_markets: Optional[List[dict]] = None,
) -> List[BoxOpportunity]:
    """Main entry point: scan all available venues for box arbitrage.

    Args:
        kalshi_ws: KalshiWebSocket instance for live orderbook data
        poly_stream: PolyStream instance for live Polymarket data
        kalshi_client: Kalshi REST client for fetching markets
        poly_client: Polymarket US client for fetching markets

    Returns:
        List of BoxOpportunity objects, sorted by edge (highest first)
    """
    all_opportunities = []

    # Get Kalshi markets (reuse pre-fetched markets when supplied)
    if kalshi_markets is None:
        kalshi_markets = []
        if kalshi_client:
            try:
                kalshi_markets = kalshi_client.get_markets(series_ticker="KXBTC15M", status="open", limit=100)
                # Also get ETH
                kalshi_markets.extend(kalshi_client.get_markets(series_ticker="KXETH15M", status="open", limit=100))
            except Exception as e:
                log.warning("Failed to fetch Kalshi markets: %s", e)

    # Get Polymarket markets
    polymarket_markets = []
    if poly_client:
        try:
            if hasattr(poly_client, "get_events"):
                for ev in (poly_client.get_events(limit=100) or []):
                    for m in (ev.get("markets") or []):
                        polymarket_markets.append(m)
            elif hasattr(poly_client, "get_markets"):
                polymarket_markets = poly_client.get_markets() or []
        except Exception as e:
            log.warning("Failed to fetch Polymarket markets: %s", e)

    # Scan within-venue
    all_opportunities.extend(scan_kalshi_for_boxes(kalshi_markets))
    all_opportunities.extend(scan_polymarket_for_boxes(polymarket_markets))

    # Scan cross-venue
    all_opportunities.extend(find_cross_venue_boxes(kalshi_markets, polymarket_markets))

    # Sort by edge (highest first)
    all_opportunities.sort(key=lambda x: x.edge_cents, reverse=True)

    return all_opportunities


def format_opportunity(opp: BoxOpportunity) -> str:
    """Format a box opportunity for logging."""
    res_str = "equiv" if opp.resolution_equiv else "diff-res"
    return (f"BOX [{opp.box_type}] {opp.venue_a}/{opp.venue_b} "
            f"strike={opp.strike:,.0f} "
            f"{opp.side_a}@{opp.price_a:.4f}+{opp.side_b}@{opp.price_b:.4f} "
            f"edge={opp.edge_cents:.2f}c [{res_str}]")




def net_cross_venue_edge_cents(
    opp: BoxOpportunity,
    contracts: float = 1.0,
    maker_a: bool = True,
    maker_b: bool = True,
) -> float:
    """Compute net cross-venue box edge in cents per contract after venue fees."""
    import fees
    fee_a = 0.0
    fee_b = 0.0
    if opp.venue_a == "kalshi":
        series_a = fees.series_from_ticker(opp.market_a_id)
        fee_a = (
            fees.maker_fee_dollars(contracts, opp.price_a, series=series_a)
            if maker_a
            else fees.taker_fee_dollars(contracts, opp.price_a, series=series_a)
        )
    elif opp.venue_a == "polymarket_us" and not maker_a:
        theta = float(getattr(config, "PM_TAKER_COEFFICIENT", 0.095))
        fee_a = theta * contracts * opp.price_a * (1.0 - opp.price_a)

    if opp.venue_b == "kalshi":
        series_b = fees.series_from_ticker(opp.market_b_id)
        fee_b = (
            fees.maker_fee_dollars(contracts, opp.price_b, series=series_b)
            if maker_b
            else fees.taker_fee_dollars(contracts, opp.price_b, series=series_b)
        )
    elif opp.venue_b == "polymarket_us" and not maker_b:
        theta = float(getattr(config, "PM_TAKER_COEFFICIENT", 0.095))
        fee_b = theta * contracts * opp.price_b * (1.0 - opp.price_b)

    total_fee_cents = ((fee_a + fee_b) / max(contracts, 1e-9)) * 100.0
    return opp.edge_cents - total_fee_cents


def execute_cross_venue_box(
    opp: BoxOpportunity,
    kalshi_client,
    poly_client,
    contracts: int = 1,
    dry_run: bool | None = None,
    state=None,
) -> dict:
    """Execute a net-positive cross-venue box (Kalshi leg + Polymarket US leg)."""
    if dry_run is None:
        dry_run = bool(getattr(config, "DRY_RUN", True))
    if opp.max_contracts is not None and opp.max_contracts > 0:
        contracts = max(1, min(contracts, int(opp.max_contracts)))
    if opp.box_type != "cross_venue" or opp.side_a == opp.side_b:
        return {"executed": False, "reason": "invalid_box"}
    if not opp.resolution_equiv:
        return {"executed": False, "reason": "resolution_mismatch"}
    net_edge = net_cross_venue_edge_cents(opp, contracts=float(contracts), maker_a=True, maker_b=True)
    min_edge = float(getattr(config, "CROSSVENUE_ARB_MIN_NET_EDGE_CENTS", 1.5))
    if net_edge < min_edge:
        return {"executed": False, "reason": f"net_edge {net_edge:.2f}c < {min_edge:.2f}c", "net_edge_cents": net_edge}

    if dry_run:
        log.info("[DRY RUN] CROSS-VENUE ARB: %s net_edge=%.2fc contracts=%d",
                 format_opportunity(opp), net_edge, contracts)
        return {"executed": True, "dry_run": True, "net_edge_cents": net_edge, "contracts": contracts}

    # Determine which leg is Kalshi vs Polymarket
    if opp.venue_a == "kalshi" and opp.venue_b == "polymarket_us":
        k_id, k_side, k_price = opp.market_a_id, opp.side_a, opp.price_a
        p_id, p_side, p_price = opp.market_b_id, opp.side_b, opp.price_b
    elif opp.venue_b == "kalshi" and opp.venue_a == "polymarket_us":
        k_id, k_side, k_price = opp.market_b_id, opp.side_b, opp.price_b
        p_id, p_side, p_price = opp.market_a_id, opp.side_a, opp.price_a
    else:
        return {"executed": False, "reason": "unsupported_venue_pair"}

    import time
    k_coid = f"xvarb-{k_id}-{int(time.time())}"
    k_resp = kalshi_client.place_order(
        ticker=k_id,
        side=k_side,
        contracts=contracts,
        price_cents=max(1, min(99, int(round(k_price * 100)))),
        client_order_id=k_coid,
        order_type="limit",
        post_only=True,
        time_in_force="good_till_canceled",
    )
    if not k_resp:
        return {"executed": False, "reason": "kalshi_leg_failed"}

    p_resp = poly_client.place_maker_order(
        slug=p_id,
        side=p_side,
        price_dollars=p_price,
        contracts=contracts,
    )
    if not p_resp:
        k_oid = (k_resp.get("order") or {}).get("order_id") or k_resp.get("order_id", "")
        if k_oid:
            try:
                kalshi_client.cancel_order(k_oid, market_ticker=k_id)
            except Exception as e:
                log.error("Failed to unwind Kalshi arb leg %s after Poly failure: %s", k_oid, e)
        return {"executed": False, "reason": "poly_leg_failed_kalshi_unwound"}

    if state is not None and hasattr(state, "positions"):
        arb_key = f"XVARB:{opp.market_a_id}:{opp.market_b_id}"
        state.positions[arb_key] = {
            "side": f"{opp.side_a}+{opp.side_b}",
            "entry_price": int(round(opp.total_cost * 100)),
            "contracts": contracts,
            "cross_venue": True,
        }
    return {"executed": True, "dry_run": False, "net_edge_cents": net_edge, "kalshi": k_resp, "poly": p_resp}




# ═════════════════════════════════════════════════════════════════════
# REAL-TIME CROSS-VENUE SPREAD MONITORING (T17-44)
# ═════════════════════════════════════════════════════════════════════

# Minimum spread deviation to flag as noteworthy (cents)
SPREAD_DEVIATION_THRESHOLD_CENTS = 5.0

# Maximum age of price data to consider "real-time" (seconds)
PRICE_DATA_MAX_AGE = 30.0

# Monitoring window: how many recent spreads to keep in memory
SPREAD_HISTORY_SIZE = 100

# Minimum notional to consider for spread monitoring
MIN_NOTIONAL_DOLLARS = 10.0


class CrossVenueSpreadMonitor:
    """Real-time spread monitoring between Kalshi and Polymarket US.

    Tracks the best bid/ask from each venue for the same market
    and flags when the cross-venue spread deviates from fair value.
    """

    def __init__(self):
        self._spread_history: list[dict] = []  # timestamp, spread_cents, venues
        self._last_flagged: dict = {}  # market_id -> timestamp of last flag

    def update(self, market_id: str, kalshi_snapshot: MarketSnapshot | None,
                poly_snapshot: MarketSnapshot | None) -> List[dict]:
        """Update spread monitoring with latest price data.

        Args:
            market_id: The market identifier (ticker slug)
            kalshi_snapshot: Latest Kalshi MarketSnapshot, or None
            poly_snapshot: Latest Polymarket MarketSnapshot, or None

        Returns:
            List of spread deviation events flagged (empty if none)
        """
        events = []

        # Only proceed if we have data from at least one venue
        if kalshi_snapshot is None and poly_snapshot is None:
            return events

        # Calculate mid prices from available venues
        kalshi_mid = None
        if kalshi_snapshot and kalshi_snapshot.yes_mid is not None:
            kalshi_mid = kalshi_snapshot.yes_mid
        elif kalshi_snapshot and kalshi_snapshot.no_mid is not None:
            kalshi_mid = kalshi_snapshot.no_mid

        poly_mid = None
        if poly_snapshot and poly_snapshot.yes_mid is not None:
            poly_mid = poly_snapshot.yes_mid
        elif poly_snapshot and poly_snapshot.no_mid is not None:
            poly_mid = poly_snapshot.no_mid

        # Need both mids to compute a spread
        if kalshi_mid is None or poly_mid is None:
            return events

        # Calculate the implied cross-venue spread
        # If both quote YES mids, the "fair" relationship is: poly_mid ≈ 1 - kalshi_mid
        # A deviation means one venue is mispriced relative to the other
        implied_poly = 1.0 - kalshi_mid
        implied_kalshi = 1.0 - poly_mid

        # Spread in cents: how far off each venue is from the other's implied price
        # Positive kalshi_deviation means Kalshi YES is richer than Polymarket NO would imply
        kalshi_deviation_cents = (implied_poly - poly_mid) * 100.0
        poly_deviation_cents = (implied_kalshi - kalshi_mid) * 100.0

        # Use the larger absolute deviation as the flag
        if abs(kalshi_deviation_cents) > abs(poly_deviation_cents):
            deviation_cents = kalshi_deviation_cents
            our_side = "kalshi"
        else:
            deviation_cents = poly_deviation_cents
            our_side = "polymarket"

        # Only flag significant deviations
        if abs(deviation_cents) >= SPREAD_DEVIATION_THRESHOLD_CENTS:
            # Check cooldown: don't flag same market too frequently
            last_flag = self._last_flagged.get(market_id, 0)
            now = time.time()
            if now - last_flag < 60.0:  # 1-minute cooldown
                # Still record the observation but don't flag
                self._spread_history.append({
                    "timestamp": now,
                    "market_id": market_id,
                    "deviation_cents": deviation_cents,
                    "kalshi_mid": kalshi_mid,
                    "poly_mid": poly_mid,
                    "our_side": our_side,
                })
                # Trim history
                if len(self._spread_history) > SPREAD_HISTORY_SIZE:
                    self._spread_history = self._spread_history[-SPREAD_HISTORY_SIZE:]
                return events

            # Flag this deviation
            self._last_flagged[market_id] = now
            event = {
                "timestamp": now,
                "market_id": market_id,
                "deviation_cents": round(deviation_cents, 2),
                "kalshi_mid": round(kalshi_mid, 4),
                "poly_mid": round(poly_mid, 4),
                "our_side": our_side,
                "notional_kalshi": round(kalshi_snapshot.yes_ask * 100 if kalshi_snapshot and kalshi_snapshot.yes_ask else 0, 0),
                "notional_poly": round(poly_snapshot.yes_ask * 100 if poly_snapshot and poly_snapshot.yes_ask else 0, 0),
            }
            self._spread_history.append(event)
            if len(self._spread_history) > SPREAD_HISTORY_SIZE:
                self._spread_history = self._spread_history[-SPREAD_HISTORY_SIZE:]
            events.append(event)

        # Always record the observation even if not flagging
        self._spread_history.append({
            "timestamp": now if 'now' in dir() else time.time(),
            "market_id": market_id,
            "deviation_cents": round(deviation_cents, 2),
            "kalshi_mid": round(kalshi_mid, 4),
            "poly_mid": round(poly_mid, 4),
            "our_side": our_side,
        })
        # Trim history
        if len(self._spread_history) > SPREAD_HISTORY_SIZE:
            self._spread_history = self._spread_history[-SPREAD_HISTORY_SIZE:]

        return events

    def get_history(self, market_id: str | None = None,
                    since: float | None = None) -> list[dict]:
        """Get spread history, optionally filtered by market or time.

        Args:
            market_id: Filter by this market only
            since: Only return events after this timestamp

        Returns:
            List of spread events matching the filters
        """
        results = self._spread_history
        if market_id is not None:
            results = [e for e in results if e["market_id"] == market_id]
        if since is not None:
            results = [e for e in results if e["timestamp"] > since]
        return results

    def get_stats(self, market_id: str | None = None) -> dict:
        """Get statistics for spread deviations on a market.

        Args:
            market_id: Filter by this market only

        Returns:
            Dict with min, max, avg deviation and count
        """
        events = self.get_history(market_id=market_id)
        if not events:
            return {"count": 0, "min_deviation": 0, "max_deviation": 0, "avg_deviation": 0}

        deviations = [e["deviation_cents"] for e in events]
        return {
            "count": len(events),
            "min_deviation": min(deviations),
            "max_deviation": max(deviations),
            "avg_deviation": sum(deviations) / len(deviations),
        }


def monitor_cross_venue_spreads(kalshi_markets: List[dict],
                                polymarket_markets: List[dict],
                                monitor: CrossVenueSpreadMonitor | None = None) -> List[dict]:
    """Scan Kalshi and Polymarket markets for cross-venue spread deviations.

    Args:
        kalshi_markets: List of Kalshi market dicts
        polymarket_markets: List of Polymarket market dicts
        monitor: CrossVenueSpreadMonitor instance (creates new if None)

    Returns:
        List of spread deviation events flagged
    """
    import time
    if monitor is None:
        monitor = CrossVenueSpreadMonitor()

    kalshi_snaps = []
    for m in kalshi_markets:
        if m.get("strike_type") != "greater" or m.get("floor_strike") is None:
            continue
        from box_arbitrage import extract_kalshi_snapshot
        snap = extract_kalshi_snapshot(m)
        if snap:
            kalshi_snaps.append(snap)

    poly_snaps = []
    for m in polymarket_markets:
        from box_arbitrage import extract_poly_snapshot
        snap = extract_poly_snapshot(m)
        if snap:
            poly_snaps.append(snap)

    # Group by market ID (strike + asset)
    # Use a dict keyed by (strike rounded, asset)
    market_groups: dict[tuple[str, str], list[tuple[str, MarketSnapshot]]] = {}
    for snap in kalshi_snaps:
        key = (f"{snap.strike:.0f}", snap.asset or "unknown")
        market_groups.setdefault(key, []).append(("kalshi", snap))
    for snap in poly_snaps:
        key = (f"{snap.strike:.0f}", snap.asset or "unknown")
        market_groups.setdefault(key, []).append(("polymarket", snap))

    # Update monitor for each group that has data from both venues
    all_events = []
    for key, venues in market_groups.items():
        kalshi_data = next((s for v, s in venues if v == "kalshi"), None)
        poly_data = next((s for v, s in venues if v == "polymarket"), None)
        if kalshi_data and poly_data:
            events = monitor.update(key[1], kalshi_data, poly_data)
            all_events.extend(events)

    return all_events


if __name__ == "__main__":
    import logging
    logging.basicConfig(level=logging.INFO)

    # Quick test
    snap1 = MarketSnapshot(
        venue="kalshi",
        market_id="KXBTC15M-...",
        strike=50000,
        yes_bid=0.94, yes_ask=0.95,
        no_bid=0.04, no_ask=0.05,
    )
    opp = check_within_venue_box(snap1)
    if opp:
        print(format_opportunity(opp))
    else:
        print("No box opportunity found (expected for normal spreads)")