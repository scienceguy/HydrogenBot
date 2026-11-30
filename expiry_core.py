"""Dynamic final-minute confidence and Polymarket.US fee helpers."""

from datetime import datetime, timezone
from decimal import Decimal, ROUND_HALF_EVEN
import json
import logging
import math
import os

log = logging.getLogger(__name__)


def _float_env(name, default):
    value = float(os.environ.get(name, str(default)))
    if not math.isfinite(value):
        raise ValueError(f"{name} must be finite")
    return value


EXPIRY_WINDOW_START_SEC = int(os.environ.get("EXPIRY_WINDOW_START_SEC", "60"))
EXPIRY_WINDOW_CUTOFF_SEC = int(os.environ.get("EXPIRY_WINDOW_CUTOFF_SEC", "15"))
EXPIRY_PROB_START = _float_env("EXPIRY_PROB_START", 0.98)
EXPIRY_PROB_END = _float_env("EXPIRY_PROB_END", 0.94)
MODEL_PROB_MIN = _float_env("MODEL_PROB_MIN", 0.90)
if not 0.90 <= EXPIRY_PROB_END <= EXPIRY_PROB_START <= 0.999:
    raise ValueError("require 0.90 <= EXPIRY_PROB_END <= EXPIRY_PROB_START <= 0.999")
if not 0 < EXPIRY_WINDOW_CUTOFF_SEC < EXPIRY_WINDOW_START_SEC:
    raise ValueError("expiry window bounds are invalid")

POLYMARKET_US_TAKER_BASE_COEFF = _float_env("POLYMARKET_US_TAKER_BASE_COEFF", 0.0695)
POLYMARKET_US_PROMO_TAKER_REBATE = _float_env("POLYMARKET_US_PROMO_TAKER_REBATE", 0.70)
POLYMARKET_US_POST_PROMO_REBATE = _float_env("POLYMARKET_US_POST_PROMO_REBATE", 0.0)
for _name in ("POLYMARKET_US_PROMO_TAKER_REBATE", "POLYMARKET_US_POST_PROMO_REBATE"):
    if not 0.0 <= globals()[_name] <= 1.0:
        raise ValueError(f"{_name} must be in [0, 1]")


def _parse_utc(name, value):
    parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError(f"{name} must be timezone-aware UTC")
    if parsed.utcoffset().total_seconds() != 0:
        raise ValueError(f"{name} must be UTC")
    return parsed.astimezone(timezone.utc)


POLYMARKET_US_PROMO_EXPIRES_AT = _parse_utc(
    "POLYMARKET_US_PROMO_EXPIRES_AT",
    os.environ.get("POLYMARKET_US_PROMO_EXPIRES_AT", "2026-12-30T00:00:00Z"),
)


def _require_utc(now_utc):
    if not isinstance(now_utc, datetime) or now_utc.tzinfo is None:
        raise ValueError("now_utc must be timezone-aware UTC")
    if now_utc.utcoffset() is None or now_utc.utcoffset().total_seconds() != 0:
        raise ValueError("now_utc must be UTC")
    return now_utc.astimezone(timezone.utc)


def get_expiry_min_prob(seconds_to_expiry):
    """Return the dynamic floor; raise ValueError inside the entry cutoff."""
    t = float(seconds_to_expiry)
    if not math.isfinite(t):
        raise ValueError("seconds_to_expiry must be finite")
    if t > EXPIRY_WINDOW_START_SEC:
        return MODEL_PROB_MIN
    if t < EXPIRY_WINDOW_CUTOFF_SEC:
        raise ValueError("new entries are blocked inside the final 15 seconds")
    fraction = (t - EXPIRY_WINDOW_CUTOFF_SEC) / (
        EXPIRY_WINDOW_START_SEC - EXPIRY_WINDOW_CUTOFF_SEC
    )
    return EXPIRY_PROB_END + (EXPIRY_PROB_START - EXPIRY_PROB_END) * fraction


def polymarket_us_promo_active(now_utc):
    return _require_utc(now_utc) < POLYMARKET_US_PROMO_EXPIRES_AT


def get_polymarket_us_taker_coeff(now_utc):
    """Return the insertion-time taker coefficient as a plain float."""
    rebate = (
        POLYMARKET_US_PROMO_TAKER_REBATE
        if polymarket_us_promo_active(now_utc)
        else POLYMARKET_US_POST_PROMO_REBATE
    )
    return POLYMARKET_US_TAKER_BASE_COEFF * (1.0 - rebate)


def polymarket_us_taker_fee(contracts, price, inserted_at_utc):
    """Return the per-fill fee rounded to cents with banker's rounding."""
    coefficient = get_polymarket_us_taker_coeff(inserted_at_utc)
    exact = Decimal(str(coefficient)) * Decimal(str(contracts)) * Decimal(str(price)) * (
        1 - Decimal(str(price))
    )
    return float(exact.quantize(Decimal("0.01"), rounding=ROUND_HALF_EVEN))


def evaluate_expiry_candidate(
    venue,
    seconds_to_expiry,
    model_prob,
    fee_adjusted_net_ev,
    now_utc,
):
    """Return admission and redaction-safe structured candidate telemetry."""
    now_utc = _require_utc(now_utc)
    threshold = get_expiry_min_prob(seconds_to_expiry)
    coefficient = (
        get_polymarket_us_taker_coeff(now_utc) if venue == "polymarket.us" else None
    )
    telemetry = {
        "venue": venue,
        "ticks_locked": 60 - math.ceil(float(seconds_to_expiry)),
        "dynamic_threshold": threshold,
        "seconds_to_expiry": float(seconds_to_expiry),
        "model_prob": float(model_prob),
        "fee_adjusted_net_ev": float(fee_adjusted_net_ev),
        "taker_coefficient": coefficient,
        "promo_active": polymarket_us_promo_active(now_utc) if venue == "polymarket.us" else None,
    }
    allowed = model_prob >= threshold and fee_adjusted_net_ev >= 0.05
    log.info("expiry_candidate=%s", json.dumps({**telemetry, "allowed": allowed}, sort_keys=True))
    return allowed, telemetry
