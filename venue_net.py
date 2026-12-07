"""venue_net.py - low-latency socket options for the venue REST clients.

WHY THIS EXISTS (measured, not assumed): the repo's hot-path runtime check
(scripts/hotpath_runtime_check.py) found NO setsockopt anywhere in the venue
clients, and a bare probe read nodelay=False on the Kalshi and Polymarket US
REST endpoints. Two of the three venue clients use requests.Session().

Unlike aiohttp - which sets TCP_NODELAY itself, and whose maintainer recorded
that it was added precisely because keep-alive connections performed poorly
without it - requests does NOT set socket options at all. So the gap is real for
every requests-based venue client, and it is a per-request latency cost on the
order-path (the SUBSECOND LATENCY AIM's standing target: p95 tick-to-submit
under 500ms, p99 under 1s).

The evidence for the fix (research round 2026-12-05):
- python-websockets issue #97 was closed as "not needed" for the WS path because
  the library avoids fragmenting a frame across TCP packets - which is why this
  helper deliberately does NOT touch the asyncio/websockets path (asyncio
  already sets TCP_NODELAY there, and Epsilon measured it True on Binance.US).
- aiohttp's own precedent (asyncio issue 311, comment by asvetlov, an asyncio
  core maintainer): "I've added TCP_CORK / TCP_NODELAY to aiohttp" after
  reproducing poor keep-alive performance. requests has no equivalent, so the
  option must be set here.
- Modern Linux has more comfortable defaults, but the option is still not set
  on this host's kernel (7.0.0-1016-oracle) - measured, so the fix is applied
  rather than assumed away.

TCP_QUICKACK is set alongside TCP_NODELAY: it is the request/response pattern
that benefits (delayed-ACK interaction on a small request), and it is only
meaningful per-socket, which is exactly what a requests adapter can control.
"""

import logging
import socket

log = logging.getLogger(__name__)

# The options we want on every venue socket. Order matters only for readability.
# (level, optname, value)
SOCKET_OPTIONS = []

_tcp_nodelay = getattr(socket, "TCP_NODELAY", None)
if _tcp_nodelay is not None:
    SOCKET_OPTIONS.append((socket.IPPROTO_TCP, _tcp_nodelay, 1))

_tcp_quickack = getattr(socket, "TCP_QUICKACK", None)
if _tcp_quickack is not None:
    # Linux-only. Absent on other platforms -> simply not requested there.
    SOCKET_OPTIONS.append((socket.IPPROTO_TCP, _tcp_quickack, 1))


def low_latency_adapter(**kwargs):
    """A requests HTTPAdapter whose pooled sockets set TCP_NODELAY/QUICKACK.

    Returns a plain HTTPAdapter (passing kwargs through) on platforms without
    the options, so a caller never has to branch.
    """
    from requests.adapters import HTTPAdapter

    if not SOCKET_OPTIONS:
        return HTTPAdapter(**kwargs)

    class _LowLatencyAdapter(HTTPAdapter):
        def init_poolmanager(self, connections, maxsize, block=False, **kw):
            kw["socket_options"] = list(SOCKET_OPTIONS)
            return super().init_poolmanager(connections, maxsize,
                                            block=block, **kw)

    return _LowLatencyAdapter(**kwargs)


def apply_to_session(session, **kwargs):
    """Mount the low-latency adapter on a requests.Session for http and https.

    Idempotent and safe to call on any session; returns the session so callers
    can chain it at construction.
    """
    adapter = low_latency_adapter(**kwargs)
    for scheme in ("http://", "https://"):
        session.mount(scheme, adapter)
    return session