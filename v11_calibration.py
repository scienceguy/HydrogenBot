"""Formula-level v11 calibration and venue-exact net-edge helpers.
Pure, side-effect-free, and importable without configuration side effects.
"""

MODEL_MIN_EDGE_CENTS = 3.0
MIN_EV_EDGE_PCT = 0.035
DEFAULT_SHRINKAGE_LAMBDA = 0.25


def _validate_probability(p, name="probability"):
    if isinstance(p, bool) or not isinstance(p, (int, float)):
        raise TypeError(f"{name} must be numeric, got {type(p).__name__}")
    try:
        val = float(p)
    except (TypeError, ValueError) as e:
        raise TypeError(f"{name} must be numeric") from e
    if not (0.0 <= val <= 1.0):
        raise ValueError(f"{name} must be between 0.0 and 1.0, got {val}")
    return val


def shrink_probability(model_p, market_p, lam=DEFAULT_SHRINKAGE_LAMBDA):
    """Shrink model probability towards market probability using shrinkage lambda.
    
    Formula: calibrated_p = (1 - lam) * model_p + lam * market_p
    """
    if isinstance(lam, bool) or not isinstance(lam, (int, float)):
        raise TypeError(f"lam must be numeric, got {type(lam).__name__}")
    lam_f = float(lam)
    if not (0.0 <= lam_f <= 1.0):
        raise ValueError(f"lam must be between 0.0 and 1.0, got {lam_f}")

    m_p = _validate_probability(model_p, "model_p")
    mk_p = _validate_probability(market_p, "market_p")

    return (1.0 - lam_f) * m_p + lam_f * mk_p


def net_edge_cents(calibrated_p, entry_price_cents, venue_fee_cents, adverse_buffer_cents):
    """Compute net edge in cents for a YES-style probability entry at cents.
    
    Formula: (calibrated_p * 100.0 - entry_price_cents) - venue_fee_cents - adverse_buffer_cents
    """
    p = _validate_probability(calibrated_p, "calibrated_p")

    for val, name in [
        (entry_price_cents, "entry_price_cents"),
        (venue_fee_cents, "venue_fee_cents"),
        (adverse_buffer_cents, "adverse_buffer_cents"),
    ]:
        if isinstance(val, bool) or not isinstance(val, (int, float)):
            raise TypeError(f"{name} must be numeric, got {type(val).__name__}")

    ep = float(entry_price_cents)
    vf = float(venue_fee_cents)
    ab = float(adverse_buffer_cents)

    if ep <= 0.0:
        raise ValueError(f"entry_price_cents must be positive, got {ep}")

    return (p * 100.0 - ep) - vf - ab


def is_entry_eligible(
    model_p,
    market_p,
    entry_price_cents,
    min_edge_cents=MODEL_MIN_EDGE_CENTS,
    min_ev_edge_pct=MIN_EV_EDGE_PCT,
    venue_fee_cents=0.0,
    adverse_buffer_cents=0.5,
    lam=DEFAULT_SHRINKAGE_LAMBDA,
):
    """Determine whether an entry is eligible based on calibrated net edge and EV edge ratio.
    
    Requires both calibrated net edge cents >= min_edge_cents and calibrated edge ratio >= min_ev_edge_pct.
    Ratio denominator uses entry price in cents, handling zero/negative entry safely.
    """
    for val, name in [
        (min_edge_cents, "min_edge_cents"),
        (min_ev_edge_pct, "min_ev_edge_pct"),
        (venue_fee_cents, "venue_fee_cents"),
        (adverse_buffer_cents, "adverse_buffer_cents"),
    ]:
        if isinstance(val, bool) or not isinstance(val, (int, float)):
            raise TypeError(f"{name} must be numeric, got {type(val).__name__}")

    ep = float(entry_price_cents)
    if ep <= 0.0:
        raise ValueError("entry_price_cents must be positive for EV ratio calculation")

    cal_p = shrink_probability(model_p, market_p, lam=lam)
    edge_c = net_edge_cents(cal_p, ep, venue_fee_cents, adverse_buffer_cents)

    if edge_c < float(min_edge_cents):
        return False

    # EV edge ratio denominator: entry price in cents (or normalized value)
    ev_ratio = edge_c / ep
    if ev_ratio < float(min_ev_edge_pct):
        return False

    return True
