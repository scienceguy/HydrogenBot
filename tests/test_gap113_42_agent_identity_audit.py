#!/usr/bin/env python3
"""GAP113-42: DRY-only deep edge audit of agent_identity.py.

Prior suites and what they already pin (not re-audited here):

* tests/test_m3_agent_identity.py - constant values, distinctness, the
  regex pattern, presence_topic for 3 identities + "x", local identity,
  bridge singletons, make_event for kalshi_trader/poly_us_trader, explicit
  agent_id, unknown-source host:pid fallback, n8n/trader wiring, no stale
  "termux:opencode" string outside docs/.
* tests/test_gap107_02_gap107_agent_identity_audit.py - presence_topic
  edges (empty, None, special chars, already-prefixed, very long, unicode,
  colons/dashes, spaces, fresh object per call), constant format edges
  (segments, no trailing/double colon, immutability, iteration, strings,
  no whitespace), exact public surface, import side effects.

This file pins ONLY the edges those leave open:

1. ALL tuple ORDER is the documented order (prior tests compare sets /
   length, so reordering would slip through).
2. All five presence topics are distinct and correctly prefixed (prior
   tests check a few identities, not the full set for collisions).
3. REPORTED GAP (not fixed - test-only): events._SOURCE_AGENTS maps only
   kalshi_trader and poly_us_trader, so events.make_event for the other
   two canonical identities (poly_us_paper, poly_us_collector) silently
   falls back to host:pid instead of their service identity. Pinned here
   as current behavior so a future mapping change is caught; the gap is
   recorded in MemPalace and coordination, not written into production.
4. presence_topic(bytes) stringifies silently into a malformed topic
   (no raise) - a caller passing bytes gets a non-routable topic.
5. presence_topic on a str subclass preserves the value (no coercion).

Pure/mocked fixtures - no live network, keys, services, or production
source edits.
"""

import sys
from pathlib import Path

import pytest

sys.path.insert(0, "/opt/HydrogenBot")

import agent_identity  # noqa: E402


# =============================================================================
# GAP: ALL tuple order is the documented order (gap left open by set/length
# comparisons in the prior suites)
# =============================================================================

class TestAllOrder:
    def test_all_order_matches_documented_order(self):
        """ALL is in the module docstring order: coding, kalshi trader,
        poly trader, poly paper, poly collector."""
        assert agent_identity.ALL == (
            agent_identity.CODING_AGENT,
            agent_identity.KALSHI_TRADER,
            agent_identity.POLY_TRADER,
            agent_identity.POLY_US_PAPER,
            agent_identity.POLY_US_COLLECTOR,
        )


# =============================================================================
# GAP: full-set presence topics are distinct and prefixed (prior tests check
# individual identities, not collisions across ALL)
# =============================================================================

class TestPresenceTopicsFullSet:
    def test_all_presence_topics_distinct_and_prefixed(self):
        """Five identities -> five distinct 'presence-<identity>' topics;
        a collision would route heartbeats to the wrong identity."""
        topics = [agent_identity.presence_topic(i) for i in agent_identity.ALL]
        assert len(set(topics)) == len(agent_identity.ALL) == 5
        for ident, topic in zip(agent_identity.ALL, topics):
            assert topic == f"presence-{ident}"
            assert topic.startswith("presence-")


# =============================================================================
# GAP: the two remaining canonical identities have no events source mapping
# (REPORTED - pinned as current behavior, not fixed; test-only task)
# =============================================================================

class TestEventsSourceMappingGap:
    def test_events_make_event_paper_source_falls_back_to_host_pid(self):
        """GAP REPORTED: 'poly_us_paper' is not in events._SOURCE_AGENTS,
        so the canonical POLY_US_PAPER identity is never emitted as an
        event origin - make_event falls back to host:pid. Pinned as
        current behavior; a future mapping must update this test."""
        import events
        ev = events.make_event("poly_us_paper", "dry", "settlement", {})
        host, sep, pid = (ev.agent_id or "").rpartition(":")
        assert sep == ":" and host and pid.isdigit(), ev.agent_id
        assert ev.agent_id != agent_identity.POLY_US_PAPER

    def test_events_make_event_collector_source_falls_back_to_host_pid(self):
        """GAP REPORTED: same as above for 'poly_us_collector' vs
        POLY_US_COLLECTOR."""
        import events
        ev = events.make_event("poly_us_collector", "dry", "settlement", {})
        host, sep, pid = (ev.agent_id or "").rpartition(":")
        assert sep == ":" and host and pid.isdigit(), ev.agent_id
        assert ev.agent_id != agent_identity.POLY_US_COLLECTOR


# =============================================================================
# GAP: presence_topic has no type validation (bytes stringify silently;
# str subclass values pass through unchanged)
# =============================================================================

class TestPresenceTopicTypeEdges:
    def test_presence_topic_bytes_stringifies_without_raising(self):
        """A bytes identity does not raise; it stringifies into a topic
        prefixed with "b'...'", which would not route to a real identity.
        Pinned as the current silent-degradation behavior."""
        ident = b"ubuntu:opencode:x"
        topic = agent_identity.presence_topic(ident)
        assert topic == f"presence-{ident}"
        assert topic != f"presence-{ident.decode()}"

    def test_presence_topic_str_subclass_preserves_value(self):
        """A str subclass keeps its value (no coercion to a different
        string) and equals the plain-string topic."""
        class _Sub(str):
            pass

        ident = _Sub("ubuntu:opencode:x")
        assert agent_identity.presence_topic(ident) == \
            "presence-ubuntu:opencode:x"
        assert agent_identity.presence_topic(ident) == \
            agent_identity.presence_topic("ubuntu:opencode:x")


# =============================================================================
# Importability of the module under test (pure, no side effects beyond
# the constants - the prior suite covers the broader import surface)
# =============================================================================

class TestModuleSurface:
    def test_module_has_no_public_callables_other_than_presence_topic(self):
        """Only presence_topic is callable in the public surface; the rest
        are data constants (guards against a future helper leaking in)."""
        public = [n for n in dir(agent_identity) if not n.startswith("_")]
        expected = {
            "CODING_AGENT", "KALSHI_TRADER", "POLY_TRADER",
            "POLY_US_PAPER", "POLY_US_COLLECTOR", "ALL", "presence_topic",
        }
        assert set(public) == expected
        assert callable(agent_identity.presence_topic)
        for name in expected - {"presence_topic"}:
            assert not callable(getattr(agent_identity, name)), name
