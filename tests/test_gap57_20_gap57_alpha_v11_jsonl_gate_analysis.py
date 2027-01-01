"""GAP57-20: tools/alpha_v11_jsonl_gate_analysis.py helper tests.

Contract (from the module source):
- parse_reason returns (gate_num, reason_type). Gate is the literal "gateN"
  prefix or "unknown"; reason_type is one of the normalised names, or a
  5-word fallback of the first clause.
- Buckets are half-open at the upper edge except where a label says so
  (bucket_entry_price's 72-83 / 84 / 85-90 split, bucket_cushion_z's
  1.0-1.8 / 1.8-2.0 / 2.0-3.0 split).
- main() reads a HARDCODED path /var/lib/hydrogenbot/logs/kalshi-gates.jsonl
  (no argv/path option), prints a report and returns an aggregate dict.

GAPS recorded, not asserted as present:
1. No empty-log handling: with 0 candidates the JSONL conversion line does
   0/0 and main() raises ZeroDivisionError.
2. No missing-log handling: a missing/unreadable file propagates
   FileNotFoundError (no friendly error, no exit code).
3. bucket_entry_price(83.5) == ">90": the 83-84 and 84-85 holes fall into the
   ">90" bucket, so the [72,83] band silently loses 83.5-84.99 entries.
4. The near-miss scan is a SUBSTRING scan, so an in-band record whose
   cushion_z reason also contains "pin risk" in its parenthetical is counted
   for pin_risk too.
5. `atr_hurdle_exceeded` never matches the module's own documented example
   "gate1: required $12.34 > 1.00x ATR-scaled move $5.67" - the pattern needs
   the literal "> ATR" but the text has "> 1.00x ATR", so it falls through to
   the 5-word generic fallback.
6. bucket_net_ev bins are lower-edge-inclusive ([-0.10,-0.05) etc.), so
   -0.10/-0.05/-0.01/0 land in the labelled bin, not the one below it.

DRY only - synthetic logs via patched builtins.open, no tape/keys/network.
"""
from __future__ import annotations

import builtins
import importlib.util
import io
import json
from pathlib import Path

import pytest

TOOL_PATH = Path("/opt/HydrogenBot/tools/alpha_v11_jsonl_gate_analysis.py")
_spec = importlib.util.spec_from_file_location("alpha_v11_jsonl_gate_analysis", TOOL_PATH)
av = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(av)

LOG_PATH = "/var/lib/hydrogenbot/logs/kalshi-gates.jsonl"


def _run_main(monkeypatch, content):
    """Run main() with the hardcoded log replaced by `content`."""
    real_open = builtins.open

    def fake_open(file, *args, **kwargs):
        if str(file) == LOG_PATH:
            return io.StringIO(content)
        return real_open(file, *args, **kwargs)

    monkeypatch.setattr(builtins, "open", fake_open)
    return av.main()


# ---------------------------------------------------------------------------
# parse_reason
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    "reason,expected_gate,expected_type",
    [
        # gate + named reason types
        ("gate3: cushion_z 0.45 < min 1.80 (pin risk / spot too close to strike)",
         "gate3", "cushion_z_below_min"),
        ("gate2: net_EV $-0.2651 < min_edge $0.0050 (q 0.675 vs break-even 0.940)",
         "gate2", "net_ev_below_min_edge"),
        ("gate5: book age 16.2s > max 5.0s", "gate5", "book_age_exceeds_max"),
        ("gate5: spot age 4.5s > max 1.0s", "gate5", "spot_age_exceeds_max"),
        ("gate1: required $12.34 > 1.00x ATR-scaled move $5.67 (ratio 2.18)",
         "gate1", "required_1234_>_100x_atr_scaled"),
        ("gate3: high-gamma zone (4.20 <= 5.0 min)", "gate3", "high_gamma_zone"),
        ("gate3: pin risk (4.20 min left <= 6.0 min; settle prints near the strike)",
         "gate3", "pin_risk"),
        ("gate3: %d-%dc measured-losing band: realized ROI negative, excluded",
         "gate3", "measured_losing_band"),
        ("gate4: momentum DOWN opposes no trade", "gate4", "momentum_opposes"),
        ("gate4: momentum misaligned with side", "gate4", "momentum_misaligned"),
        ("gate6: BRTI proxy unavailable", "gate6", "brti_unavailable"),
        ("gate0: unsupported underlying", "gate0", "unsupported_underlying"),
        ("gate1: no strike", "gate1", "no_strike"),
        ("gate2: insufficient candles (need 30, got 12)",
         "gate2", "insufficient_candles"),
        ("gate3: no minutes remaining", "gate3", "no_minutes_remaining"),
        ("gate5: no time remaining", "gate5", "no_time_remaining"),
        ("gate2: invalid entry price", "gate2", "invalid_entry_price"),
        ("gate2: no model probability", "gate2", "no_model_probability"),
        ("gate3: cushion undefined", "gate3", "cushion_undefined"),
        ("gate3: insufficient volatility", "gate3", "insufficient_volatility"),
        ("gate5: orderbook missing timestamp", "gate5", "orderbook_missing_timestamp"),
        ("gate4: gates disabled", "gate4", "gates_disabled"),
    ],
)
def test_parse_reason_named_types(reason, expected_gate, expected_type):
    assert av.parse_reason(reason) == (expected_gate, expected_type)


def test_parse_reason_empty_and_none():
    assert av.parse_reason("") == ("unknown", "unknown")
    assert av.parse_reason(None) == ("unknown", "unknown")


def test_parse_reason_no_colon_uses_whole_string_as_type():
    assert av.parse_reason("some bare failure text") == ("unknown", "some_bare_failure_text")


def test_parse_reason_fallback_first_five_words():
    # 4 words here, so the fallback is the whole clause normalised.
    assert av.parse_reason("gate9: totally new failure mode here") == (
        "gate9",
        "totally_new_failure_mode_here",
    )


def test_parse_reason_fallback_strips_money_and_dash():
    # fallback normalises: "$" and "." removed, "-" -> "_", so $-0.50 -> _050
    gate, reason_type = av.parse_reason("gate7: $-0.50 short by 2.0")
    assert gate == "gate7"
    assert reason_type == "_050_short_by_20"


# ---------------------------------------------------------------------------
# bucket_entry_price
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    "price,expected",
    [
        (None, "none"),
        (71.99, "<72"),
        (72, "[72,83]"),
        (83, "[72,83]"),
        (83.5, ">90"),          # GAP: 83-84 hole falls into >90
        (84, "84"),
        (84.5, ">90"),          # GAP: 84-85 hole falls into >90
        (85, "85-90"),
        (90, "85-90"),
        (90.5, ">90"),
    ],
)
def test_bucket_entry_price(price, expected):
    assert av.bucket_entry_price(price) == expected


# ---------------------------------------------------------------------------
# bucket_minutes_left
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    "mins,expected",
    [
        (None, "none"),
        (0, "<1m"),
        (0.99, "<1m"),
        (1, "1-2m"),
        (1.99, "1-2m"),
        (2, "2-5m"),
        (4.99, "2-5m"),
        (5, "5-10m"),
        (9.99, "5-10m"),
        (10, "10-15m"),
        (14.99, "10-15m"),
        (15, ">=15m"),
    ],
)
def test_bucket_minutes_left(mins, expected):
    assert av.bucket_minutes_left(mins) == expected


# ---------------------------------------------------------------------------
# bucket_spot_age / bucket_book_age (identical thresholds)
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    "age,expected",
    [
        (None, "none"),
        (-1.0, "<=1.0s"),       # GAP: negative ages land in the youngest bin
        (0, "<=1.0s"),
        (1.0, "<=1.0s"),
        (1.01, "1-2s"),
        (2.0, "1-2s"),
        (2.01, "2-5s"),
        (5.0, "2-5s"),
        (5.01, "5-10s"),
        (10.0, "5-10s"),
        (10.01, "10-30s"),
        (30.0, "10-30s"),
        (30.01, ">30s"),
    ],
)
def test_bucket_spot_age(age, expected):
    assert av.bucket_spot_age(age) == expected


@pytest.mark.parametrize(
    "age,expected",
    [
        (None, "none"),
        (0.5, "<=1.0s"),
        (2.0, "1-2s"),
        (5.0, "2-5s"),
        (10.0, "5-10s"),
        (30.0, "10-30s"),
        (31.0, ">30s"),
    ],
)
def test_bucket_book_age(age, expected):
    assert av.bucket_book_age(age) == expected


# ---------------------------------------------------------------------------
# bucket_cushion_z
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    "z,expected",
    [
        (None, "none"),
        (-0.1, "<0"),
        (0, "0-1.0"),
        (0.999, "0-1.0"),
        (1.0, "1.0-1.8"),
        (1.79, "1.0-1.8"),
        (1.8, "1.8-2.0"),
        (1.99, "1.8-2.0"),
        (2.0, "2.0-3.0"),
        (2.99, "2.0-3.0"),
        (3.0, ">=3.0"),
    ],
)
def test_bucket_cushion_z(z, expected):
    assert av.bucket_cushion_z(z) == expected


# ---------------------------------------------------------------------------
# bucket_net_ev
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    "ev,expected",
    [
        (None, "none"),
        (-0.1, "-0.10 to -0.05"),   # half-open on the lower edge: -0.10 is in this bin
        (-0.05, "-0.05 to -0.01"),
        (-0.01, "-0.01 to 0"),
        (0, "0 to 0.01"),
        (0.009, "0 to 0.01"),
        (0.01, "0.01 to 0.05"),
        (0.05, ">=0.05"),
    ],
)
def test_bucket_net_ev(ev, expected):
    assert av.bucket_net_ev(ev) == expected


# ---------------------------------------------------------------------------
# bucket_q
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    "q,expected",
    [
        (None, "none"),
        (0.49, "<0.50"),
        (0.5, "0.50-0.60"),
        (0.59, "0.50-0.60"),
        (0.6, "0.60-0.70"),
        (0.7, "0.70-0.75"),
        (0.75, "0.75-0.80"),
        (0.8, "0.80-0.85"),
        (0.85, "0.85-0.90"),
        (0.9, "0.90-0.95"),
        (0.95, ">=0.95"),
    ],
)
def test_bucket_q(q, expected):
    assert av.bucket_q(q) == expected


# ---------------------------------------------------------------------------
# main(): aggregation over a synthetic log
# ---------------------------------------------------------------------------

SYNTHETIC_LOG = "\n".join(
    [
        # allow, in-band, clean
        '{"ts":"2026-12-03T10:00:00Z","ticker":"AAA","side":"yes","entry_price_cents":80,'
        '"minutes_left":5,"spot_age_seconds":0.5,"book_age_seconds":0.5,"cushion_z":2.5,'
        '"net_ev":0.02,"q":0.80,"decision":"allow","reasons":[]}',
        # in-band block: cushion_z below min, parenthetical also says "pin risk"
        '{"ts":"2026-12-03T11:00:00Z","ticker":"BBB","side":"no","entry_price_cents":78,'
        '"minutes_left":3,"spot_age_seconds":0.2,"book_age_seconds":0.3,"cushion_z":0.45,'
        '"net_ev":0.01,"q":0.70,"decision":"block",'
        '"reasons":["gate3: cushion_z 0.45 < min 1.80 (pin risk / spot too close to strike)"]}',
        # in-band would_block: spot age > 1.0s
        '{"ts":"2026-12-04T09:00:00Z","ticker":"CCC","side":"yes","entry_price_cents":80,'
        '"minutes_left":12,"spot_age_seconds":4.5,"book_age_seconds":2,"cushion_z":2.0,'
        '"net_ev":-0.02,"q":0.60,"decision":"would_block",'
        '"reasons":["gate5: spot age 4.5s > max 1.0s"]}',
        # in-band block: ATR hurdle exceeded
        '{"ts":"2026-12-05T00:00:00Z","ticker":"DDD","side":"no","entry_price_cents":75,'
        '"minutes_left":20,"spot_age_seconds":3,"book_age_seconds":4,"cushion_z":2.2,'
        '"net_ev":0.03,"q":0.90,"decision":"block",'
        '"reasons":["gate1: required $12.34 > 1.00x ATR-scaled move $5.67 (ratio 2.18)"]}',
        # malformed JSON line
        "not json at all",
        # out-of-band (86c) net_ev block: must NOT enter the in-band near-miss scans
        '{"ts":"2026-12-05T01:00:00Z","ticker":"EEE","side":"yes","entry_price_cents":86,'
        '"minutes_left":8,"spot_age_seconds":1.5,"book_age_seconds":6,"cushion_z":1.5,'
        '"net_ev":-0.2651,"q":0.675,"decision":"block",'
        '"reasons":["gate2: net_EV $-0.2651 < min_edge $0.0050 (q 0.675 vs break-even 0.940)"]}',
    ]
) + "\n"


def test_main_parses_counts_and_decisions(monkeypatch, capsys):
    out = _run_main(monkeypatch, SYNTHETIC_LOG)
    # 6 non-blank lines, 1 malformed, 5 records
    assert out["total_lines"] == 6
    assert out["parse_failures"] == 1
    assert out["records"] == 5
    assert out["decision_counts"] == {"allow": 1, "block": 3, "would_block": 1}
    assert out["daily_counts"] == {
        "2026-12-03": 2,
        "2026-12-04": 1,
        "2026-12-05": 2,
    }


def test_main_reason_and_gate_counts(monkeypatch):
    out = _run_main(monkeypatch, SYNTHETIC_LOG)
    assert out["reason_counts"] == {
        "cushion_z_below_min": 1,
        "spot_age_exceeds_max": 1,
        # GAP: the ATR example falls to the generic fallback (see parametrize)
        "required_1234_>_100x_atr_scaled": 1,
        "net_ev_below_min_edge": 1,
    }
    assert out["gate_reason_counts"] == {
        "gate3:cushion_z_below_min": 1,
        "gate5:spot_age_exceeds_max": 1,
        "gate1:required_1234_>_100x_atr_scaled": 1,
        "gate2:net_ev_below_min_edge": 1,
    }


def test_main_unique_key_sets(monkeypatch):
    out = _run_main(monkeypatch, SYNTHETIC_LOG)
    assert out["jsonl_candidates"] == 5
    assert out["jsonl_allowed"] == 1
    assert out["jsonl_blocked"] == 4


def test_main_in_band_and_near_miss_scans(monkeypatch):
    out = _run_main(monkeypatch, SYNTHETIC_LOG)
    # 3 of the 4 blocked keys are in [72,83]; EEE at 86 is out of band
    assert out["in_band_blocked"] == 3
    assert out["in_band_reasons"] == {
        "cushion_z_below_min": 1,
        "spot_age_exceeds_max": 1,
        "required_1234_>_100x_atr_scaled": 1,
    }
    # GAP: the substring scan counts BBB for pin_risk too, because its
    # cushion_z parenthetical contains the phrase "pin risk".
    assert out["pin_risk_rejected"] == 1
    # out-of-band net_ev rejection is not counted by the in-band scan
    assert out["net_ev_rejected"] == 0
    assert out["spot_age_rejected"] == 1
    assert out["book_age_rejected"] == 0
    assert out["cushion_z_rejected"] == 1
    assert out["high_gamma_rejected"] == 0
    assert out["losing_band_rejected"] == 0
    assert out["momentum_rejected"] == 0


def test_main_prints_report_to_stdout(monkeypatch, capsys):
    _run_main(monkeypatch, SYNTHETIC_LOG)
    out = capsys.readouterr().out
    assert "Total lines: 6" in out
    assert "Parse failures: 1" in out
    assert "Parsed records: 5" in out
    assert "REJECTION REASONS AGGREGATION" in out
    assert "NEAR-MISS ANALYSIS" in out


# ---------------------------------------------------------------------------
# Gaps: no empty/missing-log handling (characterised, not passed as contracts)
# ---------------------------------------------------------------------------

def test_main_empty_log_raises_zero_division_gap(monkeypatch):
    # GAP: with 0 candidates the JSONL conversion line divides 0/0 and raises
    # ZeroDivisionError; there is no empty-input path.
    with pytest.raises(ZeroDivisionError):
        _run_main(monkeypatch, "")


def test_main_missing_log_raises_file_not_found_gap(monkeypatch):
    # GAP: a missing log propagates FileNotFoundError; there is no missing-input
    # path with a readable message/exit code.
    real_open = builtins.open

    def fake_open(file, *args, **kwargs):
        if str(file) == LOG_PATH:
            raise FileNotFoundError(2, "No such file or directory", str(file))
        return real_open(file, *args, **kwargs)

    monkeypatch.setattr(builtins, "open", fake_open)
    with pytest.raises(FileNotFoundError):
        av.main()


# Run via: python3 scripts/run_locked_pytest.py --timeout 600 -q \
#          tests/test_gap57_20_gap57_alpha_v11_jsonl_gate_analysis.py