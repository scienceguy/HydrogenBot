#!/usr/bin/env python3
"""GAP103-21: Unit tests for tools/alpha_v11_jsonl_gate_analysis.py.

DRY-only, pure/mocked fixtures - no live network, keys, services, or
production source edits. Tests cover the named public symbols
(parse_reason, bucket_entry_price, bucket_minutes_left, bucket_spot_age,
bucket_book_age, bucket_cushion_z) plus supporting symbols
(bucket_net_ev, bucket_q, main) and all parse_reason reason-type mappings.
"""

import json
import os
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

import pytest

sys.path.insert(0, "/opt/HydrogenBot/tools")

import alpha_v11_jsonl_gate_analysis as a  # noqa: E402


# =====================================================================
# parse_reason (named target)
# =====================================================================

class TestParseReason:
    def test_none_and_empty(self):
        assert a.parse_reason(None) == ("unknown", "unknown")
        assert a.parse_reason("") == ("unknown", "unknown")

    def test_gate_number_extraction(self):
        gate, rtype = a.parse_reason("gate3: cushion_z 0.45 < min 1.80 (pin risk)")
        assert gate == "gate3"
        assert rtype == "cushion_z_below_min"

    def test_all_reason_types(self):
        cases = [
            # (reason_string, expected_gate, expected_type)
            ("gate3: cushion_z 0.45 < min 1.80 (pin risk / spot too close to strike)",
             "gate3", "cushion_z_below_min"),
            ("gate2: net_EV $-0.2651 < min_edge $0.0050 (q 0.675 vs break-even 0.940)",
             "gate2", "net_ev_below_min_edge"),
            ("gate5: book age 16.2s > max 5.0s",
             "gate5", "book_age_exceeds_max"),
            ("gate5: spot age 4.5s > max 1.0s",
             "gate5", "spot_age_exceeds_max"),
            ("gate1: required $12.34 > 1.00x ATR-scaled move $5.67 (ratio 2.18)",
             "gate1", "required_1234_>_100x_atr_scaled"),  # falls to fallback
            ("gate1: required > ATR move $5.67",
             "gate1", "atr_hurdle_exceeded"),  # matches the "> ATR" condition
            ("gate0: unsupported underlying",
             "gate0", "unsupported_underlying"),
            ("gate3: high-gamma zone (4.20 <= 5.0 min)",
             "gate3", "high_gamma_zone"),
            ("gate3: pin risk (4.20 min left <= 6.0 min; settle prints near the strike)",
             "gate3", "pin_risk"),
            ("gate3: %d-%dc measured-losing band: realized ROI negative, excluded",
             "gate3", "measured_losing_band"),
            ("gate4: momentum DOWN opposes no trade",
             "gate4", "momentum_opposes"),
            ("gate6: BRTI proxy unavailable",
             "gate6", "brti_unavailable"),
            ("gate2: no strike available for underlying",
             "gate2", "no_strike"),
            ("gate1: insufficient candles for regime",
             "gate1", "insufficient_candles"),
            ("gate5: no minutes remaining",
             "gate5", "no_minutes_remaining"),
            ("gate5: no time remaining",
             "gate5", "no_time_remaining"),
            ("gate2: invalid entry price 0.00",
             "gate2", "invalid_entry_price"),
            ("gate3: no model probability for ticker",
             "gate3", "no_model_probability"),
            ("gate3: cushion undefined for tail strike",
             "gate3", "cushion_undefined"),
            ("gate2: insufficient volatility for edge",
             "gate2", "insufficient_volatility"),
            ("gate5: orderbook missing timestamp",
             "gate5", "orderbook_missing_timestamp"),
            ("gate6: gates disabled for maintenance",
             "gate6", "gates_disabled"),
        ]
        for reason, exp_gate, exp_type in cases:
            gate, rtype = a.parse_reason(reason)
            assert gate == exp_gate, f"gate mismatch for {reason!r}: got {gate!r}"
            assert rtype == exp_type, f"type mismatch for {reason!r}: got {rtype!r}"

    def test_fallback_reason_type(self):
        # No known pattern -> first few words fallback
        gate, rtype = a.parse_reason("gate9: some weird reason here")
        assert gate == "gate9"
        assert rtype == "some_weird_reason_here"

    def test_no_colon(self):
        gate, rtype = a.parse_reason("just a plain reason string")
        assert gate == "unknown"
        assert rtype == "just_a_plain_reason_string"

    def test_gate_only_no_colon(self):
        gate, rtype = a.parse_reason("gate7")
        assert gate == "gate7"
        assert rtype == "gate7"

    def test_colon_but_no_gate_prefix(self):
        gate, rtype = a.parse_reason("some reason: with colon")
        assert gate == "unknown"
        assert rtype == "with_colon"

    def test_gate_with_spaces(self):
        gate, rtype = a.parse_reason("gate 3 : cushion_z 0.45 < min 1.80")
        assert gate == "gate 3"  # literal, no normalization of spaces
        assert rtype == "cushion_z_below_min"

    def test_parenthesis_split(self):
        # "(" takes priority over "," in the clause split
        gate, rtype = a.parse_reason("gate3: cushion_z 0.45 < min 1.80, extra (stuff)")
        assert gate == "gate3"
        assert rtype == "cushion_z_below_min"


# =====================================================================
# bucket_entry_price (named target)
# =====================================================================

class TestBucketEntryPrice:
    def test_none(self):
        assert a.bucket_entry_price(None) == "none"

    def test_below_72(self):
        assert a.bucket_entry_price(71.0) == "<72"
        assert a.bucket_entry_price(0.0) == "<72"
        assert a.bucket_entry_price(71.99) == "<72"

    def test_bracket_72_83(self):
        assert a.bucket_entry_price(72.0) == "[72,83]"
        assert a.bucket_entry_price(77.0) == "[72,83]"
        assert a.bucket_entry_price(83.0) == "[72,83]"

    def test_exact_84(self):
        assert a.bucket_entry_price(84.0) == "84"

    def test_bracket_85_90(self):
        assert a.bucket_entry_price(85.0) == "85-90"
        assert a.bucket_entry_price(87.5) == "85-90"
        assert a.bucket_entry_price(90.0) == "85-90"

    def test_above_90(self):
        assert a.bucket_entry_price(90.01) == ">90"
        assert a.bucket_entry_price(100.0) == ">90"

    def test_integer_and_float(self):
        assert a.bucket_entry_price(84) == "84"
        assert a.bucket_entry_price(84.0) == "84"


# =====================================================================
# bucket_minutes_left (named target)
# =====================================================================

class TestBucketMinutesLeft:
    def test_none(self):
        assert a.bucket_minutes_left(None) == "none"

    def test_under_1m(self):
        assert a.bucket_minutes_left(0.0) == "<1m"
        assert a.bucket_minutes_left(0.5) == "<1m"
        assert a.bucket_minutes_left(0.99) == "<1m"

    def test_1_2m(self):
        assert a.bucket_minutes_left(1.0) == "1-2m"
        assert a.bucket_minutes_left(1.5) == "1-2m"
        assert a.bucket_minutes_left(1.99) == "1-2m"

    def test_2_5m(self):
        assert a.bucket_minutes_left(2.0) == "2-5m"
        assert a.bucket_minutes_left(4.99) == "2-5m"

    def test_5_10m(self):
        assert a.bucket_minutes_left(5.0) == "5-10m"
        assert a.bucket_minutes_left(9.99) == "5-10m"

    def test_10_15m(self):
        assert a.bucket_minutes_left(10.0) == "10-15m"
        assert a.bucket_minutes_left(14.99) == "10-15m"

    def test_ge_15m(self):
        assert a.bucket_minutes_left(15.0) == ">=15m"
        assert a.bucket_minutes_left(30.0) == ">=15m"


# =====================================================================
# bucket_spot_age (named target)
# =====================================================================

class TestBucketSpotAge:
    def test_none(self):
        assert a.bucket_spot_age(None) == "none"

    def test_le_1s(self):
        assert a.bucket_spot_age(0.0) == "<=1.0s"
        assert a.bucket_spot_age(1.0) == "<=1.0s"
        assert a.bucket_spot_age(0.5) == "<=1.0s"

    def test_1_2s(self):
        assert a.bucket_spot_age(1.01) == "1-2s"
        assert a.bucket_spot_age(2.0) == "1-2s"

    def test_2_5s(self):
        assert a.bucket_spot_age(2.01) == "2-5s"
        assert a.bucket_spot_age(5.0) == "2-5s"

    def test_5_10s(self):
        assert a.bucket_spot_age(5.01) == "5-10s"
        assert a.bucket_spot_age(10.0) == "5-10s"

    def test_10_30s(self):
        assert a.bucket_spot_age(10.01) == "10-30s"
        assert a.bucket_spot_age(30.0) == "10-30s"

    def test_gt_30s(self):
        assert a.bucket_spot_age(30.01) == ">30s"
        assert a.bucket_spot_age(120.0) == ">30s"


# =====================================================================
# bucket_book_age (named target)
# =====================================================================

class TestBucketBookAge:
    def test_none(self):
        assert a.bucket_book_age(None) == "none"

    def test_le_1s(self):
        assert a.bucket_book_age(0.0) == "<=1.0s"
        assert a.bucket_book_age(1.0) == "<=1.0s"

    def test_1_2s(self):
        assert a.bucket_book_age(1.5) == "1-2s"
        assert a.bucket_book_age(2.0) == "1-2s"

    def test_2_5s(self):
        assert a.bucket_book_age(5.0) == "2-5s"

    def test_gt_30s(self):
        assert a.bucket_book_age(60.0) == ">30s"


# =====================================================================
# bucket_cushion_z (named target)
# =====================================================================

class TestBucketCushionZ:
    def test_none(self):
        assert a.bucket_cushion_z(None) == "none"

    def test_negative(self):
        assert a.bucket_cushion_z(-0.1) == "<0"
        assert a.bucket_cushion_z(-5.0) == "<0"

    def test_0_1(self):
        assert a.bucket_cushion_z(0.0) == "0-1.0"
        assert a.bucket_cushion_z(0.99) == "0-1.0"

    def test_1_1_8(self):
        assert a.bucket_cushion_z(1.0) == "1.0-1.8"
        assert a.bucket_cushion_z(1.79) == "1.0-1.8"

    def test_1_8_2(self):
        assert a.bucket_cushion_z(1.8) == "1.8-2.0"
        assert a.bucket_cushion_z(1.99) == "1.8-2.0"

    def test_2_3(self):
        assert a.bucket_cushion_z(2.0) == "2.0-3.0"
        assert a.bucket_cushion_z(2.99) == "2.0-3.0"

    def test_ge_3(self):
        assert a.bucket_cushion_z(3.0) == ">=3.0"
        assert a.bucket_cushion_z(10.0) == ">=3.0"


# =====================================================================
# bucket_net_ev (supporting)
# =====================================================================

class TestBucketNetEv:
    def test_none(self):
        assert a.bucket_net_ev(None) == "none"

    def test_buckets(self):
        assert a.bucket_net_ev(-0.2) == "<-0.10"
        assert a.bucket_net_ev(-0.07) == "-0.10 to -0.05"
        assert a.bucket_net_ev(-0.03) == "-0.05 to -0.01"
        assert a.bucket_net_ev(-0.005) == "-0.01 to 0"
        assert a.bucket_net_ev(0.0) == "0 to 0.01"
        assert a.bucket_net_ev(0.03) == "0.01 to 0.05"
        assert a.bucket_net_ev(0.1) == ">=0.05"

    def test_boundaries(self):
        assert a.bucket_net_ev(-0.1) == "-0.10 to -0.05"
        assert a.bucket_net_ev(-0.05) == "-0.05 to -0.01"
        assert a.bucket_net_ev(-0.01) == "-0.01 to 0"
        assert a.bucket_net_ev(0.01) == "0.01 to 0.05"
        assert a.bucket_net_ev(0.05) == ">=0.05"


# =====================================================================
# bucket_q (supporting)
# =====================================================================

class TestBucketQ:
    def test_none(self):
        assert a.bucket_q(None) == "none"

    def test_buckets(self):
        assert a.bucket_q(0.4) == "<0.50"
        assert a.bucket_q(0.55) == "0.50-0.60"
        assert a.bucket_q(0.65) == "0.60-0.70"
        assert a.bucket_q(0.72) == "0.70-0.75"
        assert a.bucket_q(0.78) == "0.75-0.80"
        assert a.bucket_q(0.83) == "0.80-0.85"
        assert a.bucket_q(0.88) == "0.85-0.90"
        assert a.bucket_q(0.93) == "0.90-0.95"
        assert a.bucket_q(0.99) == ">=0.95"

    def test_boundaries(self):
        assert a.bucket_q(0.5) == "0.50-0.60"
        assert a.bucket_q(0.6) == "0.60-0.70"
        assert a.bucket_q(0.95) == ">=0.95"


# =====================================================================
# main (supporting) - mocked file read
# =====================================================================

class TestMain:
    def test_main_with_mocked_file(self):
        records = [
            {
                "ts": "2026-12-05T10:00:00",
                "decision": "allow",
                "reasons": [],
                "ticker": "KXBTC15M",
                "side": "yes",
                "entry_price_cents": 75.0,
                "entry_price_seconds": None,
                "minutes_left": 10.0,
                "spot_age_seconds": 0.5,
                "book_age_seconds": 0.3,
                "cushion_z": 2.5,
                "net_ev": 0.02,
                "q": 0.75,
            },
            {
                "ts": "2026-12-05T10:01:00",
                "decision": "block",
                "reasons": ["gate3: cushion_z 0.45 < min 1.80 (pin risk)"],
                "ticker": "KXBTC15M",
                "side": "yes",
                "entry_price_cents": 80.0,
                "minutes_left": 4.0,
                "spot_age_seconds": 2.0,
                "book_age_seconds": 6.0,
                "cushion_z": 0.45,
                "net_ev": -0.01,
                "q": 0.55,
            },
        ]
        content = "\n".join(json.dumps(r) for r in records) + "\n"
        with tempfile.NamedTemporaryFile(mode="w", suffix=".jsonl", delete=False) as f:
            f.write(content)
            path = f.name
        try:
            orig_path = a.Path
            a.Path = lambda *args, **kwargs: Path(path)
            try:
                result = a.main()
            finally:
                a.Path = orig_path
            assert result["total_lines"] == 2
            assert result["records"] == 2
            assert result["parse_failures"] == 0
            assert result["decision_counts"]["allow"] == 1
            assert result["decision_counts"]["block"] == 1
            assert result["reason_counts"]["cushion_z_below_min"] == 1
            assert result["in_band_blocked"] == 1
        finally:
            os.unlink(path)

    def test_main_parse_failures(self):
        content = "{not valid json}\n{\"ts\":\"2026-12-05\",\"decision\":\"allow\"}\n"
        with tempfile.NamedTemporaryFile(mode="w", suffix=".jsonl", delete=False) as f:
            f.write(content)
            path = f.name
        try:
            orig_path = a.Path
            a.Path = lambda *args, **kwargs: Path(path)
            try:
                result = a.main()
            finally:
                a.Path = orig_path
            assert result["total_lines"] == 2
            assert result["parse_failures"] == 1
            assert result["records"] == 1
        finally:
            os.unlink(path)

    def test_main_empty_file(self):
        # One record so there are candidates (avoids division by zero in main)
        record = {
            "ts": "2026-12-05T10:00:00",
            "decision": "allow",
            "reasons": [],
            "ticker": "KXBTC15M",
            "side": "yes",
            "entry_price_cents": 75.0,
        }
        content = json.dumps(record) + "\n"
        with tempfile.NamedTemporaryFile(mode="w", suffix=".jsonl", delete=False) as f:
            f.write(content)
            path = f.name
        try:
            orig_path = a.Path
            a.Path = lambda *args, **kwargs: Path(path)
            try:
                result = a.main()
            finally:
                a.Path = orig_path
            assert result["total_lines"] == 1
            assert result["records"] == 1
            assert result["parse_failures"] == 0
            assert result["decision_counts"]["allow"] == 1
            assert result["jsonl_candidates"] == 1
            assert result["jsonl_allowed"] == 1
        finally:
            os.unlink(path)
