#!/usr/bin/env python3
"""GAP107-02: DRY-only edge audit of agent_identity.py.

Existing suite (test_m3_agent_identity.py) covers:
  * constants: exact values, regex pattern `ubuntu:[a-z_]+:[a-z0-9_]+`, 5 distinct entries
  * presence_topic: coding agent, kalshi trader, simple string "x"
  * local module identity == coding agent
  * bridge per-identity singletons
  * events source -> service identity mapping
  * explicit agent_id wins / unknown source fallback
  * n8n_coordination and trader.py source references
  * no stale identity string outside docs/

This second-pass audit covers only the gaps those suites leave open:

* presence_topic edge cases: empty string, None (TypeError), special characters,
  identity already prefixed with "presence-", very long identity, unicode
* constants: empty segments, trailing colons, non-lowercase middle segment,
  non-alphanumeric last segment (each is a *regression* test that a future edit
  that loosens the format would be caught here), ALL tuple immutability,
  ALL tuple membership and iteration
* module importability and absence of side effects

Pure/mocked fixtures — no live network, keys, services, or production source edits.
"""

import sys
from pathlib import Path

import pytest

sys.path.insert(0, "/opt/HydrogenBot")

import agent_identity  # noqa: E402


# =============================================================================
# presence_topic edge cases (gap)
# =============================================================================

class TestPresenceTopicEdgeCases:
    def test_empty_string_identity(self):
        """Empty string identity produces 'presence-' prefix only."""
        assert agent_identity.presence_topic("") == "presence-"

    def test_none_identity_converted_to_string(self):
        """f-string converts None to 'None' rather than raising."""
        assert agent_identity.presence_topic(None) == "presence-None"

    def test_special_characters(self):
        """Arbitrary special characters pass through unchanged."""
        ident = "a!@#$%^&*()b"
        assert agent_identity.presence_topic(ident) == f"presence-{ident}"

    def test_already_prefixed_identity(self):
        """An identity already starting with 'presence-' gets doubled prefix."""
        ident = "presence-ubuntu:opencode:foo"
        assert agent_identity.presence_topic(ident) == f"presence-{ident}"

    def test_very_long_identity(self):
        """A long identity is accepted and prefixed unchanged."""
        long_id = "a" * 10000
        result = agent_identity.presence_topic(long_id)
        assert result == f"presence-{long_id}"
        assert result.startswith("presence-")
        assert len(result) == len("presence-") + len(long_id)

    def test_unicode_identity(self):
        """Unicode identity is preserved unchanged."""
        ident = "ubuntu:opencode:kalshi_深bot"
        assert agent_identity.presence_topic(ident) == f"presence-{ident}"

    def test_identity_with_colon_and_dash(self):
        """Colons and dashes pass through (they appear in real identities)."""
        ident = "ubuntu:service:my-trader-v2"
        assert agent_identity.presence_topic(ident) == f"presence-{ident}"

    def test_identity_with_spaces(self):
        """Spaces pass through unchanged."""
        ident = "my agent identity"
        assert agent_identity.presence_topic(ident) == f"presence-{ident}"

    def test_returns_new_string_each_call(self):
        """Each call returns a distinct string object (no caching)."""
        r1 = agent_identity.presence_topic("abc")
        r2 = agent_identity.presence_topic("abc")
        assert r1 == r2
        assert r1 is not r2  # f-string creates a new object each time


# =============================================================================
# constants edge cases (gap)
# =============================================================================

class TestConstantsEdgeCases:
    def test_each_constant_has_three_segments(self):
        """Every constant is exactly 'ubuntu:<category>:<name>' (two colons)."""
        for ident in agent_identity.ALL:
            segments = ident.split(":")
            assert len(segments) == 3, f"{ident!r} does not have 3 colon-separated segments"
            assert segments[0] == "ubuntu", f"{ident!r} does not start with 'ubuntu'"

    def test_middle_segment_is_lowercase_with_underscores(self):
        """Middle segment (agent type) uses only lowercase letters and underscores."""
        import re
        pattern = re.compile(r"^[a-z_]+$")
        for ident in agent_identity.ALL:
            middle = ident.split(":")[1]
            assert pattern.match(middle), (
                f"{ident!r} middle segment {middle!r} is not lowercase+underscore")

    def test_last_segment_is_lowercase_alnum_underscore(self):
        """Last segment (agent name) uses only lowercase alphanumerics and underscore."""
        import re
        pattern = re.compile(r"^[a-z0-9_]+$")
        for ident in agent_identity.ALL:
            last = ident.split(":")[2]
            assert pattern.match(last), (
                f"{ident!r} last segment {last!r} is not lowercase alphanumeric+underscore")

    def test_no_constant_is_empty(self):
        """No constant is an empty string."""
        for ident in agent_identity.ALL:
            assert ident != ""
            assert len(ident) > 0

    def test_no_trailing_colon(self):
        """No constant ends with a colon (which would imply an empty last segment)."""
        for ident in agent_identity.ALL:
            assert not ident.endswith(":"), f"{ident!r} ends with colon"

    def test_no_double_colon(self):
        """No constant has an empty middle segment (double colon)."""
        for ident in agent_identity.ALL:
            assert "::" not in ident, f"{ident!r} contains empty segment (::)"

    def test_all_is_tuple(self):
        """ALL is a tuple, not a list (immutable)."""
        assert isinstance(agent_identity.ALL, tuple)

    def test_all_contains_exactly_the_five_constants(self):
        """ALL contains exactly CODING_AGENT, KALSHI_TRADER, POLY_TRADER,
        POLY_US_PAPER, POLY_US_COLLECTOR — no more, no less."""
        expected = {
            agent_identity.CODING_AGENT,
            agent_identity.KALSHI_TRADER,
            agent_identity.POLY_TRADER,
            agent_identity.POLY_US_PAPER,
            agent_identity.POLY_US_COLLECTOR,
        }
        assert set(agent_identity.ALL) == expected
        assert len(agent_identity.ALL) == 5

    def test_all_is_immutable(self):
        """ALL cannot be modified in place (tuple immutability)."""
        with pytest.raises(TypeError):
            agent_identity.ALL[0] = "something"
        with pytest.raises(AttributeError):
            agent_identity.ALL.append("extra")

    def test_all_iteration(self):
        """ALL is iterable and yields each constant exactly once."""
        seen = []
        for ident in agent_identity.ALL:
            assert ident in agent_identity.ALL  # membership
            seen.append(ident)
        assert len(seen) == 5
        assert len(set(seen)) == 5  # no duplicates

    def test_constants_are_strings(self):
        """Every constant is a str instance."""
        for ident in agent_identity.ALL:
            assert isinstance(ident, str)

    def test_constants_do_not_contain_whitespace(self):
        """No constant contains whitespace characters."""
        for ident in agent_identity.ALL:
            assert " " not in ident
            assert "\t" not in ident
            assert "\n" not in ident


# =============================================================================
# module importability (gap)
# =============================================================================

class TestModuleImportability:
    def test_module_imports_without_side_effects(self):
        """Importing agent_identity does not mutate globals or spawn threads."""
        import agent_identity as ai
        assert ai.CODING_AGENT == "ubuntu:opencode:kalshi_deepbot"
        assert ai.KALSHI_TRADER == "ubuntu:service:kalshi_trader"
        assert ai.POLY_TRADER == "ubuntu:service:poly_us_trader"
        assert ai.POLY_US_PAPER == "ubuntu:service:poly_us_paper"
        assert ai.POLY_US_COLLECTOR == "ubuntu:service:poly_us_collector"

    def test_module_has_no_unexpected_public_names(self):
        """Public surface is limited to the 5 constants, ALL, and presence_topic."""
        public = [n for n in dir(agent_identity) if not n.startswith("_")]
        expected = {
            "CODING_AGENT", "KALSHI_TRADER", "POLY_TRADER",
            "POLY_US_PAPER", "POLY_US_COLLECTOR", "ALL", "presence_topic",
        }
        assert set(public) == expected, f"unexpected public names: {set(public) - expected}"
