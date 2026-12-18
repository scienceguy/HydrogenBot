"""v11 fractional Kelly micro-bankroll sizing (dry/paper helper only).

Pure, side-effect-free, importable without configuration side effects. All
decision functions return decisions (dataclasses/bools/strings/nums); none
place orders, touch venue/risk/sizing/trader code paths, or call wall-clock
time. This file does NOT relax any existing risk cap; it is a dry/paper helper
that caps notional at 2.5% of venue equity per ticker.

Stable reason strings for V11SizingDecision.reason:
    within_equity_cap                    notional at or below the equity cap
    capped_to_equity_cap                 notional exceeded the equity cap;
                                          approved_notional = equity * cap_pct
    within_equity_cap_no_price_conversion  within cap but no price_cents given
    capped_to_equity_cap_no_price_conversion capped and no price_cents given

Stable reasons for single_side_lock:
    single_side_lock_accepted    new side matches every existing side (or none)
    side_conflict                an existing side differs from the new side
    invalid_new_side             new_side is not a usable side string
    invalid_existing_side        an existing side is not a usable side string
"""

from dataclasses import dataclass

DEFAULT_KELLY_FRACTION = 0.25
V11_EQUITY_CAP_PCT = 0.025
DEFAULT_MIN_CONTRACTS = 0.01

REASON_WITHIN_CAP = "within_equity_cap"
REASON_CAPPED = "capped_to_equity_cap"
REASON_WITHIN_CAP_NO_PRICE = "within_equity_cap_no_price_conversion"
REASON_CAPPED_NO_PRICE = "capped_to_equity_cap_no_price_conversion"

REASON_LOCK_ACCEPTED = "single_side_lock_accepted"
REASON_LOCK_CONFLICT = "side_conflict"
REASON_INVALID_NEW_SIDE = "invalid_new_side"
REASON_INVALID_EXISTING_SIDE = "invalid_existing_side"

_VALID_SIDES = {"YES", "NO", "BUY", "SELL"}
_SIDE_CANON = {"YES": "YES", "NO": "NO", "BUY": "YES", "SELL": "NO"}


def _is_number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool)


@dataclass(frozen=True)
class V11SizingDecision:
    """Outcome of apply_v11_caps.

    approved_notional: notional dollars approved after the equity cap (never
        negative).
    contracts: contracts purchasable with approved_notional at entry price
        (0.0 when price_cents is None or unaffordable).
    reason: stable decision reason string.
    capped: True when the requested notional exceeded the equity cap.
    """

    approved_notional: float
    contracts: float
    reason: str
    capped: bool


def kelly_position_notional(win_prob, net_odds, bankroll, fraction=DEFAULT_KELLY_FRACTION):
    """Fractional Kelly notional in dollars.

    Full Kelly fraction f = (p * b - (1 - p)) / b where p is the win
    probability and b is the net odds (profit per unit staked on a win). The
    position notional is f * fraction * bankroll. Never places an order.

    Raises TypeError for non-numeric/None/bool inputs and ValueError for
    out-of-range inputs or when no positive Kelly edge exists, so a zero or
    negative notional is never emitted.
    """
    for val, name in (
        (win_prob, "win_prob"),
        (net_odds, "net_odds"),
        (bankroll, "bankroll"),
        (fraction, "fraction"),
    ):
        if not _is_number(val):
            raise TypeError("%s must be numeric, got %s" % (name, type(val).__name__))

    p = float(win_prob)
    b = float(net_odds)
    br = float(bankroll)
    fr = float(fraction)

    if not (0.0 <= p <= 1.0):
        raise ValueError("win_prob must be between 0.0 and 1.0, got %r" % (p,))
    if b <= 0.0:
        raise ValueError("net_odds must be positive, got %r" % (b,))
    if br <= 0.0:
        raise ValueError("bankroll must be positive, got %r" % (br,))
    if not (0.0 < fr <= 1.0):
        raise ValueError("fraction must be in (0.0, 1.0], got %r" % (fr,))

    full_kelly = (p * b - (1.0 - p)) / b
    if full_kelly <= 0.0:
        raise ValueError(
            "no positive Kelly edge: full_kelly=%r at win_prob=%r net_odds=%r"
            % (full_kelly, p, b)
        )

    notional = full_kelly * fr * br
    if notional <= 0.0:
        raise ValueError("computed notional is not positive: %r" % (notional,))
    return notional


def contracts_from_notional(notional_dollars, entry_price_cents, min_contracts=DEFAULT_MIN_CONTRACTS):
    """Convert a notional dollar amount to purchasable contracts.

    contracts = floor(notional / (entry_price_cents / 100.0)) quantized down to
    min_contracts granularity, so contracts * price_per_contract never exceeds
    notional_dollars. Returns 0.0 when the notional cannot afford even one
    min_contracts lot. Never places an order.

    Raises TypeError/ValueError on non-numeric/None/bool or non-positive
    notional/price.
    """
    for val, name in (
        (notional_dollars, "notional_dollars"),
        (entry_price_cents, "entry_price_cents"),
        (min_contracts, "min_contracts"),
    ):
        if not _is_number(val):
            raise TypeError("%s must be numeric, got %s" % (name, type(val).__name__))

    nd = float(notional_dollars)
    ep = float(entry_price_cents)
    mc = float(min_contracts)

    if nd <= 0.0:
        raise ValueError("notional_dollars must be positive, got %r" % (nd,))
    if ep <= 0.0:
        raise ValueError("entry_price_cents must be positive, got %r" % (ep,))
    if mc < 0.0:
        raise ValueError("min_contracts must be non-negative, got %r" % (mc,))

    price_per_contract = ep / 100.0
    affordable = nd / price_per_contract

    if mc > 0.0:
        if affordable < mc - 1e-12:
            return 0.0
        steps = int(round(affordable / mc))
        contracts = steps * mc
        while contracts > 0.0 and contracts * price_per_contract > nd + 1e-9:
            steps -= 1
            contracts = steps * mc
        if contracts < mc:
            return 0.0
        return contracts

    contracts = affordable
    while contracts > 0.0 and contracts * price_per_contract > nd + 1e-9:
        contracts -= 0.01
    return contracts


def apply_v11_caps(notional, equity, cap_pct=V11_EQUITY_CAP_PCT, min_contracts=DEFAULT_MIN_CONTRACTS, price_cents=None):
    """Apply the v11 per-ticker equity cap (default 2.5% of venue equity).

    Returns V11SizingDecision(approved_notional, contracts, reason, capped).
    approved_notional = min(notional, equity * cap_pct). When notional exceeds
    the cap, capped=True and approved_notional is reduced to the cap; a
    documented reason is returned (never a silent pass). contracts is derived
    from approved_notional via contracts_from_notional when price_cents is
    given, otherwise 0.0.

    Raises TypeError/ValueError on non-numeric/None/bool or non-positive
    notional/equity, or an out-of-range cap_pct.
    """
    for val, name in (
        (notional, "notional"),
        (equity, "equity"),
        (cap_pct, "cap_pct"),
        (min_contracts, "min_contracts"),
    ):
        if not _is_number(val):
            raise TypeError("%s must be numeric, got %s" % (name, type(val).__name__))

    nd = float(notional)
    eq = float(equity)
    cp = float(cap_pct)
    mc = float(min_contracts)

    if nd <= 0.0:
        raise ValueError("notional must be positive, got %r" % (nd,))
    if eq <= 0.0:
        raise ValueError("equity must be positive, got %r" % (eq,))
    if not (0.0 < cp <= 1.0):
        raise ValueError("cap_pct must be in (0.0, 1.0], got %r" % (cp,))
    if mc < 0.0:
        raise ValueError("min_contracts must be non-negative, got %r" % (mc,))

    cap_dollars = eq * cp
    if nd <= cap_dollars:
        approved = nd
        capped = False
        base_reason = REASON_WITHIN_CAP
    else:
        approved = cap_dollars
        capped = True
        base_reason = REASON_CAPPED

    if price_cents is None:
        contracts = 0.0
        reason = base_reason + "_no_price_conversion"
    else:
        if not _is_number(price_cents):
            raise TypeError("price_cents must be numeric or None, got %s" % type(price_cents).__name__)
        pc = float(price_cents)
        if pc <= 0.0:
            raise ValueError("price_cents must be positive, got %r" % (pc,))
        contracts = contracts_from_notional(approved, pc, min_contracts=mc)
        reason = base_reason

    return V11SizingDecision(
        approved_notional=approved,
        contracts=contracts,
        reason=reason,
        capped=capped,
    )


def single_side_lock(existing_sides, new_side):
    """Decide whether a new side may join a single-side market.

    Returns (locked: bool, reason: str). existing_sides is normalized
    (whitespace-stripped, uppercased; BUY->YES, SELL->NO). When any existing
    side differs from the new side, the market is locked against the new side
    and (False, side_conflict) is returned. When every existing side matches
    the new side (or there are none), (True, single_side_lock_accepted) is
    returned.

    This is a decision helper only; it does not place or reject orders.
    """
    if not isinstance(new_side, str):
        return (False, REASON_INVALID_NEW_SIDE)
    ns_raw = new_side.strip().upper()
    if ns_raw not in _VALID_SIDES:
        return (False, REASON_INVALID_NEW_SIDE)
    ns = _SIDE_CANON[ns_raw]

    if existing_sides is None:
        existing = ()
    elif isinstance(existing_sides, str):
        existing = (existing_sides,)
    else:
        try:
            existing = tuple(existing_sides)
        except TypeError:
            return (False, REASON_INVALID_EXISTING_SIDE)

    for s in existing:
        if not isinstance(s, str):
            return (False, REASON_INVALID_EXISTING_SIDE)
        sn_raw = s.strip().upper()
        if sn_raw not in _VALID_SIDES:
            return (False, REASON_INVALID_EXISTING_SIDE)
        sn = _SIDE_CANON[sn_raw]
        if sn != ns:
            return (False, REASON_LOCK_CONFLICT)

    return (True, REASON_LOCK_ACCEPTED)


if __name__ == "__main__":
    print(kelly_position_notional(0.6, 1.0, 1000.0, 0.25))
    print(apply_v11_caps(300.0, 10000.0, price_cents=50))
    print(single_side_lock(["YES"], "YES"))
