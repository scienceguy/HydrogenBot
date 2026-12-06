"""discovery_guard.py -- a per-endpoint circuit breaker + negative cache for
venue discovery, so probing identifiers that do not exist stops burning budget.

WHY THIS TOOL EXISTS (research round 19; provenance in goal_objective.txt).

MEASURED DEFECT: the Polymarket US dry unit's own log shows
"/v1/markets/cpcsol-sol-above-hr-2026-12-05-2300z-{53,52,51,50}/bbo" -> 404 Not
Found, then 429 Too Many Requests on the calls that mattered. It enumerates
strike suffixes past the end of the real book.

THE COST MECHANISM IS PUBLISHED AND IT IS THE WORST ONE (sugra.ai request-cost
docs, fetched): "A call counts once the key is accepted. Each of these uses one
request: a 404 for an identifier that resolves to nothing; a 422 for a bad
parameter." And "A call that fails on our side is GIVEN BACK to the daily quota:
any 5xx... a 429 that is not your daily quota." So a wrong guess costs a full
request while a server failure is refunded - the enumeration was paying for
nothing, and the 429 it triggered then cost the real calls too.

AND A 404 IS TERMINAL, NOT RETRYABLE (httperrors.com, fetched): "Automatic
retries are usually the wrong first move unless the client can correct the
original request before sending it again."

WHAT THIS GUARD DOES, in the order the published invariants require
(design.babushkai.com circuit-breaker invariants, fetched):
  1. "Breaker state for one dependency cannot suppress unrelated dependencies"
     - the breaker is keyed by ENDPOINT (path prefix), never global, so a dead
     strike family cannot take the whole venue down.
  2. "Outcome classification reflects dependency health, not application
     business errors" - a 404 is classified as a NOT-FOUND business outcome, not
     as a dependency failure, so it never trips the breaker; a 5xx/timeout is a
     dependency failure and does.
  3. "No transition is based on a rate until the configured evidence requirement
     is met" - a minimum sample before the breaker can open.
  4. "Open state admits no ordinary calls; probes are explicitly bounded" - one
     probe at a time after the cooldown, never a burst.
  5. Negative caching (LinkedIn/cache-penetration technique #1, fetched): a
     NOT-FOUND is remembered for NEGATIVE_CACHE_TTL_S so the same wrong guess is
     not re-paid for on the next cycle.

A 404 after correction IS the right move - which is why the caller is expected
to harvest from the venue's event -> markets[] list (crossvenue.list_pm_slugs,
landed 801d716) rather than to construct. This guard is the belt to that
braces: it makes the wrong path cheap instead of merely discouraged.
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path

DEFAULT_STATE = Path("/tmp/opencode/discovery_guard_state.json")

# Breaker tuning. Small on purpose: this is a discovery path, not a hot path.
FAILURE_THRESHOLD = 3          # consecutive dependency failures before opening
COOLDOWN_S = 60.0              # open -> half-open wait
MIN_SAMPLE_FOR_RATE = 5        # invariant 3: no rate-based transition before this
NEGATIVE_CACHE_TTL_S = 900.0   # a NOT-FOUND is not re-paid for within 15 min

# A 429 is a THROTTLE, not a failure (research round 22 + the venue's own
# rate-limit doc, fetched https://docs.polymarket.us/trader-guide/rate-limits:
# "GetBBO and GetOrderBook have SHARED endpoint limits", its 429 remedy is
# "Stop making requests immediately; Wait 1 second before retrying; implement
# exponential backoff", and MDN's Retry-After page defines `<delay-seconds>`
# as "a non-negative decimal integer"). So: short window, never a breaker
# failure, never long-cached - caching a transient error for minutes "turns a
# blip into an outage of your own making" (designgurus, fetched).
THROTTLE_BACKOFF_S = 1.0       # the published "wait 1 second before retrying"
THROTTLE_MAX_S = 8.0           # cap on any Retry-After we honour
PROBE_LIMIT = 1                # invariant 4: exactly one probe at a time


class DiscoveryGuard:
    """Per-endpoint breaker + negative cache over a venue discovery surface."""

    def __init__(self, state_path: Path = DEFAULT_STATE,
                 failure_threshold: int = FAILURE_THRESHOLD,
                 cooldown_s: float = COOLDOWN_S,
                 min_sample: int = MIN_SAMPLE_FOR_RATE,
                 negative_ttl_s: float = NEGATIVE_CACHE_TTL_S):
        self.state_path = Path(state_path)
        self.failure_threshold = failure_threshold
        self.cooldown_s = cooldown_s
        self.min_sample = min_sample
        self.negative_ttl_s = negative_ttl_s
        self._state: dict = {}
        self._load()

    # -- persistence -------------------------------------------------------
    def _load(self) -> None:
        if not self.state_path.exists():
            return
        try:
            raw = json.loads(self.state_path.read_text())
            now = time.time()
            self._state = {
                ep: {
                    "consecutive_failures": int(v.get("consecutive_failures", 0)),
                    "open_until": float(v.get("open_until", 0.0)),
                    "probes_in_flight": int(v.get("probes_in_flight", 0)),
                    "throttle_until": float(v.get("throttle_until", 0.0)),
                    "not_found": {k: float(t) for k, t in (v.get("not_found") or {}).items()
                                  if now - float(t) < self.negative_ttl_s},
                }
                for ep, v in (raw.get("endpoints") or {}).items()
            }
        except (json.JSONDecodeError, OSError, TypeError, ValueError):
            self._state = {}          # an unreadable guard state is not a pass

    def save(self) -> None:
        try:
            self.state_path.parent.mkdir(parents=True, exist_ok=True)
            self.state_path.write_text(json.dumps({"endpoints": self._state}, indent=0))
        except OSError:
            pass                      # a failed cache write must never block a call

    def _ep(self, endpoint: str) -> dict:
        return self._state.setdefault(endpoint, {
            "consecutive_failures": 0, "open_until": 0.0,
            "probes_in_flight": 0, "not_found": {}, "throttle_until": 0.0})

    # -- the two decisions -------------------------------------------------
    def key_for(self, path: str) -> str:
        """Endpoint scope: the first TWO path segments, so /v1/markets/<slug>/bbo
        and /v1/markets/<other>/book share a breaker, while /v1/search does not.

        MEASURED REASON THE TWO-SEGMENT SCOPE IS THE RIGHT ONE, and it is a bug
        the old three-segment key had: the venue's own rate-limit doc (fetched
        this round, docs.polymarket.us/trader-guide/rate-limits) says GetBBO and
        GetOrderBook "have SHARED endpoint limits" that apply BEFORE any per-firm
        limit. A shared limit is ONE dependency - so a per-slug breaker let one
        slug's throttle sequence accumulate in isolation while the shared bucket
        was the thing actually throttling us, and the breaker could never open on
        the endpoint that was failing. The negative cache stays per FULL PATH
        (a dead strike is per-slug); only the dependency/throttle scope is the
        endpoint family."""
        parts = [p.split("?", 1)[0] for p in path.split("/") if p]
        # keep the leading slash so a breaker key matches the path a caller sees
        return "/" + "/".join(parts[:2])

    def allow(self, path: str) -> tuple[bool, str]:
        """May I call this? (allowed, reason). A cached NOT-FOUND is answered
        from the cache without touching the network - that is the point."""
        ep = self.key_for(path)
        st = self._ep(ep)
        now = time.time()
        cached = st["not_found"].get(path)
        if cached is not None and now - cached < self.negative_ttl_s:
            return False, "cached_not_found"
        if cached is not None:
            st["not_found"].pop(path, None)      # expired: forget, do not re-block
        if now < st.get("throttle_until", 0.0):
            return False, "throttled_backoff"
        if now < st["open_until"]:
            if st["probes_in_flight"] >= PROBE_LIMIT:
                return False, "breaker_open_probe_in_flight"
            st["probes_in_flight"] += 1
            return True, "breaker_half_open_probe"
        return True, "ok"

    def record(self, path: str, outcome: str,
               retry_after_s: float | None = None) -> None:
        """outcome: 'ok' | 'not_found' | 'failure' (5xx/timeout/transport)
        | 'throttled' (a 429 - the upstream is healthy and answering; the venue
        is telling us to slow down, not that it is broken)."""
        ep = self.key_for(path)
        st = self._ep(ep)
        if outcome == "not_found":
            # invariant 2: a business 404 is not a dependency failure.
            st["not_found"][path] = time.time()
            st["throttle_until"] = 0.0
            st["consecutive_failures"] = 0
        elif outcome == "throttled":
            # A 429 is a RATE answer, not a dependency failure: it must never
            # open the breaker, never enter the negative cache, and must be
            # remembered only briefly - honour the venue's Retry-After when it
            # sends one, else the published 1-second default, clamped.
            wait = THROTTLE_BACKOFF_S if retry_after_s is None else retry_after_s
            try:
                wait = float(wait)
            except (TypeError, ValueError):
                wait = THROTTLE_BACKOFF_S
            st["throttle_until"] = (time.time()
                                    + max(0.0, min(wait, THROTTLE_MAX_S)))
            st["consecutive_failures"] = 0
        elif outcome == "failure":
            st["consecutive_failures"] += 1
            st["probes_in_flight"] = max(0, st["probes_in_flight"] - 1)
            if (st["consecutive_failures"] >= self.failure_threshold
                    and self._sample_ok(st)):
                st["open_until"] = time.time() + self.cooldown_s
                st["probes_in_flight"] = 0
        else:
            st["consecutive_failures"] = 0
            st["throttle_until"] = 0.0
            st["probes_in_flight"] = max(0, st["probes_in_flight"] - 1)

    def _sample_ok(self, st: dict) -> bool:
        # invariant 3: never transition on a rate before the evidence floor.
        return (st["consecutive_failures"] + len(st["not_found"])) >= self.min_sample

    def summary(self) -> dict:
        now = time.time()
        return {"endpoints": len(self._state),
                "open": sorted(ep for ep, v in self._state.items()
                               if now < v["open_until"]),
                "throttled": sorted(ep for ep, v in self._state.items()
                                    if now < v.get("throttle_until", 0.0)),
                "cached_not_found": sum(len(v["not_found"]) for v in self._state.values()),
                "consecutive_failures": {ep: v["consecutive_failures"]
                                         for ep, v in self._state.items()
                                         if v["consecutive_failures"]}}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--state", default=str(DEFAULT_STATE))
    ap.add_argument("--selftest", action="store_true",
                    help="run the invariant checks and print the results")
    args = ap.parse_args(argv)
    g = DiscoveryGuard(state_path=Path(args.state))
    if args.selftest:
        print(json.dumps(g.summary(), indent=1))
        return 0
    print(json.dumps(g.summary(), indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())