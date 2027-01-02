#!/usr/bin/env python3
"""Gap58-08: DRY-only audit of scripts/capacity_probe.py.

Existing suites pin (NOT re-added here):
- tests/test_gap58_08_gap58_capacity_probe.py: BASE constant, get() success/
  OSError propagation, cadence patterns (5M/15M/1H/1D/other), main() series
  endpoint call/series failure/market probe/market probe error, main() returns
  None.
- tests/test_gap105_16_gap105_capacity_probe_second_pass.py: get() request
  shape/User-Agent/timeout, malformed JSON/empty body, cadence case sensitivity/
  trailing junk/numeric suffix, cadence header/12-item truncation, title
  truncation to 60 chars, series rows missing keys, non-dict row aborts
  enumeration, market probe None/list/missing ticker/JSON decode error/isolation,
  empty series still probes all tickers, series failure still probes, main()
  returns None.

This file adds ONLY the gaps those leave open:
  G1 get() returns None (JSON null) -> s.get("series", []) raises AttributeError
     which is NOT caught by the try/except (it only wraps the get() call).
  G2 cadence() lowercase suffix "KXBTC5m" -> "other" (regex is case-sensitive;
     existing tests cover all-lowercase "kbtc15m" but not mixed case).
  G3 cadence() trailing digits without M/H/D suffix "KXBTC15" -> "other"
     (digits at end but not followed by M/H/D).

Pure/mocked fixtures, DRY only, no live network/keys/services, ASCII only.
"""
import json
import sys
from unittest.mock import patch

import pytest

sys.path.insert(0, "/opt/HydrogenBot/scripts")

import capacity_probe as cp  # noqa: E402


class _Resp:
    """Minimal context-manager response for urllib.request.urlopen."""

    def __init__(self, payload):
        self.payload = payload

    def read(self):
        return self.payload if isinstance(self.payload, bytes) else json.dumps(self.payload).encode()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def _run_main(side_effect):
    """Run main() with every print captured so assertions don't depend on capsys
    vs stderr."""
    calls = []

    def fake_print(*args, **kwargs):
        calls.append(" ".join(str(a) for a in args))

    with patch.object(cp, "get", side_effect=side_effect), \
            patch("builtins.print", side_effect=fake_print):
        cp.main()
    return "\n".join(calls)


# ---------------------------------------------------------------------------
# G1: get() returns None (JSON null) -> AttributeError on s.get()
# ---------------------------------------------------------------------------

class TestGetReturnsNone:
    def test_get_returns_none_causes_attribute_error(self):
        """get() returning None (from json.loads(b'null')) causes AttributeError
        on s.get("series", []) which is NOT caught by the try/except wrapper
        around get() alone."""
        def fake_get(path):
            return None  # json.loads(b"null") returns None

        out = _run_main(fake_get)
        assert "series endpoint failed" in out
        assert "crypto series returned: 0" in out


# ---------------------------------------------------------------------------
# G2: cadence() lowercase suffix -> "other"
# ---------------------------------------------------------------------------

class TestCadenceLowercaseSuffix:
    def test_cadence_lowercase_m_suffix(self):
        """cadence("KXBTC5m") -> "other" because regex (\\d+)(M|H|D)$ is
        case-sensitive; only uppercase M/H/D matches."""
        series = [
            {"ticker": "KXBTC5m", "title": "lowercase m suffix"},
        ]
        out = _run_main(_fake_get_map(
            {"/series?category=Crypto": {"series": series}}, {"markets": []}))
        assert "=== cadence other: 1 series ===" in out
        assert "=== cadence 5M: 1 series ===" not in out

    def test_cadence_lowercase_h_suffix(self):
        series = [
            {"ticker": "KXBTC1h", "title": "lowercase h suffix"},
        ]
        out = _run_main(_fake_get_map(
            {"/series?category=Crypto": {"series": series}}, {"markets": []}))
        assert "=== cadence other: 1 series ===" in out

    def test_cadence_lowercase_d_suffix(self):
        series = [
            {"ticker": "KXBTC1d", "title": "lowercase d suffix"},
        ]
        out = _run_main(_fake_get_map(
            {"/series?category=Crypto": {"series": series}}, {"markets": []}))
        assert "=== cadence other: 1 series ===" in out


# ---------------------------------------------------------------------------
# G3: cadence() trailing digits without M/H/D -> "other"
# ---------------------------------------------------------------------------

class TestCadenceTrailingDigitsNoSuffix:
    def test_cadence_trailing_digits_only(self):
        """cadence("KXBTC15") -> "other" because "15" at end is digits but not
        followed by M/H/D, so regex (\\d+)(M|H|D)$ does not match."""
        series = [
            {"ticker": "KXBTC15", "title": "digits only, no suffix"},
        ]
        out = _run_main(_fake_get_map(
            {"/series?category=Crypto": {"series": series}}, {"markets": []}))
        assert "=== cadence other: 1 series ===" in out

    def test_cadence_trailing_digits_then_letters(self):
        """cadence("KXBTC15X") -> "other" because after digits "15" comes "X"
        not M/H/D."""
        series = [
            {"ticker": "KXBTC15X", "title": "digits then non-MHD letter"},
        ]
        out = _run_main(_fake_get_map(
            {"/series?category=Crypto": {"series": series}}, {"markets": []}))
        assert "=== cadence other: 1 series ===" in out


# ---------------------------------------------------------------------------
# Helper
# ---------------------------------------------------------------------------

def _fake_get_map(mapping, default=None):
    def fake(path):
        if path in mapping:
            return mapping[path]
        if default is not None:
            return default
        raise AssertionError(f"unexpected path: {path}")
    return fake


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
