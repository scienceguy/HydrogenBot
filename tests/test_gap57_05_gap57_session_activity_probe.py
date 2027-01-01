"""Unit tests for tools/session_activity_probe.py (DRY, pure fixtures).

Covers the classification contract named in GAP57-05 - classify_session()
boundaries (refused > api_active/busy > recent update > idle, with the strict
< ACTIVE_UPDATE_THRESHOLD_SEC comparison) - plus the pure helpers they compose
with (_is_greek_session, _extract_session_meta, probe_sessions' summary
shaping and error capture) and the HTTP/auth plumbing (_http_request,
_get_active_sessions, _get_all_sessions, _auth_header).

No network, no keys, no services: every transport call is monkeypatched, and
the clock is pinned so the 30s boundary is exact rather than flaky. The module
is loaded by path and never executed as __main__.

Pinned observed behavior (asserted as-is, not waived, not fixed - audit scope):
  * classify_session() treats an update of exactly 30.0s old as IDLE (the
    comparison is strict "<"), and 29.999s old as actively_working.
  * refused wins over both api_active and busy.
  * a session with updated_ts == 0 is idle even when it looks fresh, because
    0 means "unknown", not "epoch"; a negative timestamp is also idle.
  * probe_sessions counts total_sessions BEFORE the Greek filter but
    greek_sessions AFTER it, and results keep the input order.
  * active_map values may be bool, dict with active/busy keys, or any other
    truthy/falsy scalar; a non-dict active_map (list/None) degrades to
    "not active" rather than raising. PINNED DEFECT: mere key presence marks
    a session api_active even when its value is falsy (False/0/{}) - the value
    is only OR-ed in - so an entry with a falsy value still classifies
    actively_working. See the two PINNED tests below.
  * _get_all_sessions() returns a non-list dict payload as-is (its "data"
    default is the payload itself); a dict without "data" that reaches
    probe_sessions() would iterate its keys, so callers must return a list
    or a {"data": [...]} shape. Pinned here only through the documented
    unwrapping, not through the crash path.

All paths are absolute tmp_path-free constants; the module's own constants
are not mutated except where a test monkeypatches them explicitly.
"""

import base64
import io
import json
import sys
import urllib.error
from datetime import datetime
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

_TOOL = ROOT / "tools" / "session_activity_probe.py"

# Fixed epoch: 2023-11-14T22:13:20Z. Ages are computed against this clock so
# the 30.0s boundary is exact.
CLOCK = 1_700_000_000.0


def _load_tool():
    import importlib.util
    spec = importlib.util.spec_from_file_location(
        "session_activity_probe_gap57_05", _TOOL)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


m = _load_tool()


@pytest.fixture
def clock(monkeypatch):
    """Pin time.time() so classify_session()'s age math is deterministic."""
    monkeypatch.setattr(m.time, "time", lambda: CLOCK)
    return CLOCK


def make_session(sid="alpha-1", title="alpha [task]", **kw):
    """A raw /api/session dict with sane defaults."""
    d = {"id": sid, "title": title}
    d.update(kw)
    return d


def make_meta(**kw):
    """A fully-populated _extract_session_meta() output."""
    base = {
        "session_id": "alpha-1",
        "title": "alpha [t]",
        "busy": False,
        "status": "idle",
        "updated_ts": 0,
        "created_ts": 0,
        "error": "",
        "refused": False,
    }
    base.update(kw)
    return base


def patch_fetches(monkeypatch, active_map, sessions):
    monkeypatch.setattr(m, "_get_active_sessions", lambda: active_map)
    monkeypatch.setattr(m, "_get_all_sessions", lambda: sessions)


# ---------------------------------------------------------------- constants


def test_greeks_list_is_24_unique_lowercase_names():
    assert len(m.GREEKS) == 24
    assert len(set(m.GREEKS)) == 24
    assert all(g == g.lower() for g in m.GREEKS)
    assert set(m.GREEKS) == {
        "alpha", "beta", "gamma", "delta", "epsilon", "zeta", "eta",
        "theta", "iota", "kappa", "lambda", "mu", "nu", "xi", "omicron",
        "pi", "rho", "sigma", "tau", "upsilon", "phi", "chi", "psi",
        "omega",
    }


def test_active_update_threshold_is_30_seconds():
    assert m.ACTIVE_UPDATE_THRESHOLD_SEC == 30.0


# ---------------------------------------------------------- _is_greek_session


@pytest.mark.parametrize("title,expected", [
    ("alpha [task]", True),
    ("ALPHA [task]", True),          # case-insensitive
    ("Beta [task]", True),
    ("omega [task]", True),
    ("mu [task]", True),
    ("alpha", False),                # no bracket suffix
    ("alphax [task]", False),        # prefix but not "<greek> ["
    ("beta_2 [task]", False),
    ("mus [task]", False),           # "mu" + "s" is not the "mu [" prefix
    ("notes alpha [task]", False),   # must start with the greek token
    ("alpha[task]", False),          # bracket must follow the space
    ("", False),
])
def test_is_greek_session_title_matching(title, expected):
    assert m._is_greek_session({"title": title}) is expected


def test_is_greek_session_missing_title_is_false():
    assert m._is_greek_session({}) is False


# ------------------------------------------------------- _extract_session_meta


def test_extract_meta_minimal_session_defaults():
    meta = m._extract_session_meta({"id": "x1", "title": "alpha [t]"})
    assert meta["session_id"] == "x1"
    assert meta["title"] == "alpha [t]"
    assert meta["busy"] is False
    assert meta["status"] == "unknown"
    assert meta["updated_ts"] == 0
    assert meta["created_ts"] == 0
    assert meta["error"] == ""
    assert meta["refused"] is False


def test_extract_meta_missing_time_object_is_zero():
    meta = m._extract_session_meta({"id": "x1", "title": "alpha [t]",
                                   "busy": True, "status": "running"})
    assert meta["updated_ts"] == 0 and meta["created_ts"] == 0
    assert meta["busy"] is True and meta["status"] == "running"


def test_extract_meta_millisecond_timestamps_converted_to_seconds():
    ts_ms = int(CLOCK * 1000)
    meta = m._extract_session_meta({
        "id": "x1", "title": "alpha [t]",
        "time": {"updated": ts_ms, "created": ts_ms - 1000},
    })
    assert meta["updated_ts"] == CLOCK
    assert meta["created_ts"] == CLOCK - 1.0


def test_extract_meta_second_timestamps_unchanged():
    meta = m._extract_session_meta({
        "id": "x1", "title": "alpha [t]",
        "time": {"updated": CLOCK, "created": CLOCK - 5},
    })
    assert meta["updated_ts"] == CLOCK
    assert meta["created_ts"] == CLOCK - 5


def test_extract_meta_busy_and_status_passthrough():
    meta = m._extract_session_meta({
        "id": "x1", "title": "alpha [t]",
        "busy": True, "status": "busy",
        "time": {"updated": CLOCK},
    })
    assert meta["busy"] is True
    assert meta["status"] == "busy"
    assert meta["updated_ts"] == CLOCK


def test_extract_meta_error_prefers_error_over_lastError():
    meta = m._extract_session_meta({
        "id": "x1", "title": "alpha [t]",
        "error": "first", "lastError": "second",
    })
    assert meta["error"] == "first"


def test_extract_meta_error_falls_back_to_lastError():
    meta = m._extract_session_meta({
        "id": "x1", "title": "alpha [t]",
        "lastError": "only last",
    })
    assert meta["error"] == "only last"


@pytest.mark.parametrize("err", [
    "provider refused",
    "PROVIDER REFUSED",
    "rate limit exceeded",
    "Rate Limit Reached",
    "Request was refused by provider",
])
def test_extract_meta_refused_detection(err):
    meta = m._extract_session_meta({"id": "x1", "title": "alpha [t]",
                                   "error": err})
    assert meta["refused"] is True


@pytest.mark.parametrize("err", [
    "",
    "network timeout",
    "500 internal server error",
    "connection reset",
])
def test_extract_meta_non_refused_errors(err):
    meta = m._extract_session_meta({"id": "x1", "title": "alpha [t]",
                                   "error": err})
    assert meta["refused"] is False


# ----------------------------------------------------------- classify_session


def test_classify_refused_wins_over_busy_and_api_active(clock):
    meta = make_meta(busy=True, refused=True, updated_ts=CLOCK - 1)
    assert m.classify_session(meta, api_active=True) == "refused"


def test_classify_api_active_true_is_active(clock):
    meta = make_meta(updated_ts=0, busy=False)
    assert m.classify_session(meta, api_active=True) == "actively_working"


def test_classify_busy_true_is_active(clock):
    meta = make_meta(busy=True, updated_ts=0)
    assert m.classify_session(meta, api_active=False) == "actively_working"


def test_classify_recent_update_is_active(clock):
    meta = make_meta(updated_ts=CLOCK - 29.999, busy=False)
    assert m.classify_session(meta, api_active=False) == "actively_working"


def test_classify_exactly_30s_old_is_idle(clock):
    # strict "<" comparison: exactly at the threshold is stale
    meta = make_meta(updated_ts=CLOCK - 30.0, busy=False)
    assert m.classify_session(meta, api_active=False) == "idle"


def test_classify_just_over_30s_old_is_idle(clock):
    meta = make_meta(updated_ts=CLOCK - 30.001, busy=False)
    assert m.classify_session(meta, api_active=False) == "idle"


def test_classify_zero_updated_is_idle(clock):
    # 0 means "unknown timestamp", not epoch-zero activity
    meta = make_meta(updated_ts=0, busy=False)
    assert m.classify_session(meta, api_active=False) == "idle"


def test_classify_negative_updated_is_idle(clock):
    meta = make_meta(updated_ts=-5, busy=False)
    assert m.classify_session(meta, api_active=False) == "idle"


def test_classify_inactive_stale_is_idle(clock):
    meta = make_meta(updated_ts=CLOCK - 1000, busy=False, status="idle")
    assert m.classify_session(meta, api_active=False) == "idle"


def test_classify_does_not_mutate_meta(clock):
    meta = make_meta(updated_ts=CLOCK - 5, busy=True)
    snapshot = dict(meta)
    m.classify_session(meta, api_active=True)
    assert meta == snapshot


# -------------------------------------------------------------- probe_sessions


def test_probe_empty_input_is_zeroed_summary(monkeypatch, clock):
    patch_fetches(monkeypatch, {}, [])
    summary = m.probe_sessions()
    assert summary["greek_sessions"] == 0
    assert summary["total_sessions"] == 0
    assert summary["actively_working"] == 0
    assert summary["idle"] == 0
    assert summary["refused"] == 0
    assert summary["sessions"] == []
    assert summary["active_map_size"] == 0
    assert "active_error" not in summary and "sessions_error" not in summary


def test_probe_greek_filter_and_total_count(monkeypatch, clock):
    sessions = [
        make_session("alpha-1", "alpha [a]"),
        make_session("beta-1", "beta [b]"),
        make_session("notes-1", "notes [c]"),
        make_session("omega-1", "omega [d]"),
    ]
    patch_fetches(monkeypatch, {}, sessions)
    summary = m.probe_sessions()
    assert summary["total_sessions"] == 4
    assert summary["greek_sessions"] == 3
    assert [r["session_id"] for r in summary["sessions"]] == [
        "alpha-1", "beta-1", "omega-1"]
    assert summary["idle"] == 3  # all zero-updated and not busy


def test_probe_classifications_integrated(monkeypatch, clock):
    sessions = [
        make_session("alpha-1", "alpha [a]",
                     busy=True, time={"updated": CLOCK - 5000}),
        make_session("beta-1", "beta [b]",
                     time={"updated": CLOCK - 10}),
        make_session("gamma-1", "gamma [g]",
                     time={"updated": CLOCK - 1000}),
        make_session("delta-1", "delta [d]",
                     error="provider refused", time={"updated": CLOCK - 1}),
    ]
    patch_fetches(monkeypatch, {}, sessions)
    summary = m.probe_sessions()
    assert summary["actively_working"] == 2  # alpha busy, beta recent
    assert summary["idle"] == 1              # gamma stale
    assert summary["refused"] == 1           # delta refused despite recency
    by_id = {r["session_id"]: r for r in summary["sessions"]}
    assert by_id["alpha-1"]["busy"] is True
    assert by_id["beta-1"]["api_active"] is False
    assert by_id["delta-1"]["refused"] is True


def test_probe_active_map_key_presence_is_treated_as_active(monkeypatch, clock):
    """PINNED OBSERVED BEHAVIOR (GAP57-05 audit): a mere key in the active map
    marks the session api_active; the payload value is only OR-ed in, so a
    falsy value (False/0/empty dict) cannot deactivate an entry.

    GAP (not fixed - audit scope): probe_sessions()'s comment says 'if
    active_map has a truthy value', but the code sets api_active =
    'sid in active_map' first, so the value can never override it. A future
    production fix that honours the value will flip this test - that flip is
    the signal, not a reason to weaken it.
    """
    sessions = [make_session(f"s{i}", f"alpha [i]") for i in range(5)]
    active_map = {
        "s0": True,                    # bool True
        "s1": {"active": True},        # dict active flag
        "s2": {"busy": True},          # dict busy flag
        "s3": {"active": False, "busy": False},
        "s4": {},                      # empty dict -> falsy
    }
    patch_fetches(monkeypatch, active_map, sessions)
    summary = m.probe_sessions()
    active_ids = [r["session_id"] for r in summary["sessions"]
                  if r["api_active"]]
    assert active_ids == ["s0", "s1", "s2", "s3", "s4"]
    assert all(r["classification"] == "actively_working"
               for r in summary["sessions"])


def test_probe_active_map_falsy_scalar_still_active_pinned_defect(monkeypatch, clock):
    """PINNED DEFECT: {'s1': 0} still yields api_active True (key presence
    dominates); a value-aware implementation would report False."""
    sessions = [make_session("s0", "alpha [0]"), make_session("s1", "alpha [1]")]
    patch_fetches(monkeypatch, {"s0": 1, "s1": 0}, sessions)
    summary = m.probe_sessions()
    flags = {r["session_id"]: r["api_active"] for r in summary["sessions"]}
    assert flags == {"s0": True, "s1": True}


def test_probe_non_dict_active_map_degrades_to_inactive(monkeypatch, clock):
    sessions = [make_session("s0", "alpha [0]")]
    for active_map in ([], None):
        patch_fetches(monkeypatch, active_map, sessions)
        summary = m.probe_sessions()
        assert summary["active_map_size"] == 0
        assert summary["sessions"][0]["api_active"] is False
        assert summary["sessions"][0]["classification"] == "idle"


def test_probe_updated_age_sec_rounded_and_none(monkeypatch, clock):
    sessions = [
        make_session("s0", "alpha [0]", time={"updated": CLOCK - 12.3456}),
        make_session("s1", "beta [1]", time={"updated": 0}),
    ]
    patch_fetches(monkeypatch, {}, sessions)
    summary = m.probe_sessions()
    by_id = {r["session_id"]: r for r in summary["sessions"]}
    assert by_id["s0"]["updated_age_sec"] == 12.3
    assert by_id["s1"]["updated_age_sec"] is None


def test_probe_active_fetch_error_keeps_classifications(monkeypatch, clock):
    sessions = [
        make_session("s0", "alpha [0]", busy=True),
        make_session("s1", "beta [1]", time={"updated": CLOCK - 90}),
    ]

    def boom():
        raise RuntimeError("active fetch exploded")

    monkeypatch.setattr(m, "_get_active_sessions", boom)
    monkeypatch.setattr(m, "_get_all_sessions", lambda: sessions)
    summary = m.probe_sessions()
    assert "active_error" in summary
    assert "active fetch exploded" in summary["active_error"]
    assert summary["active_map_size"] == 0
    by_id = {r["session_id"]: r for r in summary["sessions"]}
    assert by_id["s0"]["classification"] == "actively_working"  # busy
    assert by_id["s1"]["classification"] == "idle"              # stale


def test_probe_sessions_fetch_error_yields_empty_results(monkeypatch, clock):
    def boom():
        raise RuntimeError("sessions exploded")

    monkeypatch.setattr(m, "_get_active_sessions", lambda: {})
    monkeypatch.setattr(m, "_get_all_sessions", boom)
    summary = m.probe_sessions()
    assert "sessions_error" in summary
    assert "sessions exploded" in summary["sessions_error"]
    assert summary["greek_sessions"] == 0
    assert summary["sessions"] == []


def test_probe_counts_sum_to_greek_sessions(monkeypatch, clock):
    sessions = [
        make_session("a", "alpha [a]", busy=True),
        make_session("b", "beta [b]", time={"updated": CLOCK - 5}),
        make_session("c", "gamma [c]", time={"updated": CLOCK - 999}),
        make_session("d", "delta [d]", error="rate limit"),
    ]
    patch_fetches(monkeypatch, {}, sessions)
    summary = m.probe_sessions()
    assert (summary["actively_working"] + summary["idle"]
            + summary["refused"]) == summary["greek_sessions"]
    assert summary["greek_sessions"] == len(summary["sessions"]) == 4


def test_probe_epoch_and_timestamp(monkeypatch, clock):
    patch_fetches(monkeypatch, {}, [])
    summary = m.probe_sessions()
    assert summary["probe_epoch"] == CLOCK
    ts = datetime.fromisoformat(summary["probe_ts"])
    assert ts.tzinfo is not None
    assert ts.utcoffset().total_seconds() == 0


def test_probe_preserves_input_order(monkeypatch, clock):
    sessions = [make_session(f"s{i}", f"omega [{i}]") for i in range(4)]
    patch_fetches(monkeypatch, {}, sessions)
    summary = m.probe_sessions()
    assert [r["session_id"] for r in summary["sessions"]] == [
        "s0", "s1", "s2", "s3"]


# ------------------------------------------------------------ HTTP plumbing


class _FakeResponse:
    def __init__(self, body: bytes):
        self._body = body

    def read(self):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def test_http_request_parses_json_and_passes_timeout(monkeypatch):
    captured = {}

    def fake_urlopen(req, timeout=None):
        captured["url"] = req.full_url
        captured["method"] = req.get_method()
        captured["timeout"] = timeout
        return _FakeResponse(b'{"hello": "world"}')

    monkeypatch.setattr(m.urllib.request, "urlopen", fake_urlopen)
    monkeypatch.setattr(m, "OPENCODE_URL", "http://opencode.test")
    assert m._http_request("GET", "/api/session/active", timeout=7.5) == {
        "hello": "world"}
    assert captured["url"] == "http://opencode.test/api/session/active"
    assert captured["method"] == "GET"
    assert captured["timeout"] == 7.5


def test_http_request_empty_body_is_empty_dict(monkeypatch):
    monkeypatch.setattr(m.urllib.request, "urlopen",
                        lambda req, timeout=None: _FakeResponse(b""))
    monkeypatch.setattr(m, "OPENCODE_URL", "http://opencode.test")
    assert m._http_request("POST", "/x") == {}


def test_http_request_http_error_raises_runtime_error(monkeypatch):
    err = urllib.error.HTTPError(
        "http://opencode.test/x", 500, "boom", {}, io.BytesIO(b"detail here"))

    def fake_urlopen(req, timeout=None):
        raise err

    monkeypatch.setattr(m.urllib.request, "urlopen", fake_urlopen)
    monkeypatch.setattr(m, "OPENCODE_URL", "http://opencode.test")
    with pytest.raises(RuntimeError, match="HTTP 500 /x: detail here"):
        m._http_request("GET", "/x")


def test_http_request_generic_exception_is_wrapped(monkeypatch):
    def fake_urlopen(req, timeout=None):
        raise OSError("connection refused")

    monkeypatch.setattr(m.urllib.request, "urlopen", fake_urlopen)
    monkeypatch.setattr(m, "OPENCODE_URL", "http://opencode.test")
    with pytest.raises(RuntimeError, match="GET /x failed: connection refused"):
        m._http_request("GET", "/x")


def test_http_request_includes_auth_header_when_present(monkeypatch):
    captured = {}

    def fake_urlopen(req, timeout=None):
        captured["auth"] = req.get_header("Authorization")
        return _FakeResponse(b"{}")

    monkeypatch.setattr(m.urllib.request, "urlopen", fake_urlopen)
    monkeypatch.setattr(m, "_auth_header", lambda: "Basic abc")
    monkeypatch.setattr(m, "OPENCODE_URL", "http://opencode.test")
    m._http_request("GET", "/x")
    assert captured["auth"] == "Basic abc"


def test_http_request_omits_auth_header_when_absent(monkeypatch):
    captured = {}

    def fake_urlopen(req, timeout=None):
        captured["auth"] = req.get_header("Authorization")
        return _FakeResponse(b"{}")

    monkeypatch.setattr(m.urllib.request, "urlopen", fake_urlopen)
    monkeypatch.setattr(m, "_auth_header", lambda: None)
    monkeypatch.setattr(m, "OPENCODE_URL", "http://opencode.test")
    m._http_request("GET", "/x")
    assert captured["auth"] is None


def test_get_active_sessions_unwraps_data(monkeypatch):
    monkeypatch.setattr(m, "_http_request",
                        lambda method, path, timeout=15.0:
                        {"data": {"sid": True}})
    assert m._get_active_sessions() == {"sid": True}


def test_get_active_sessions_non_dict_payload_is_empty(monkeypatch):
    monkeypatch.setattr(m, "_http_request",
                        lambda method, path, timeout=15.0: ["not", "a", "dict"])
    assert m._get_active_sessions() == {}


def test_get_all_sessions_unwraps_data_list(monkeypatch):
    sessions = [{"id": "a"}]
    monkeypatch.setattr(m, "_http_request",
                        lambda method, path, timeout=15.0:
                        {"data": sessions})
    assert m._get_all_sessions() == sessions


def test_get_all_sessions_passes_list_payload_through(monkeypatch):
    sessions = [{"id": "a"}]
    monkeypatch.setattr(m, "_http_request",
                        lambda method, path, timeout=15.0: sessions)
    assert m._get_all_sessions() == sessions


# ---------------------------------------------------------------- _auth_header


class _FakePath:
    def __init__(self, value):
        self._value = value

    def read_text(self, encoding=None):
        if isinstance(self._value, Exception):
            raise self._value
        return self._value


def test_auth_header_none_without_password(monkeypatch):
    monkeypatch.delenv("OPENCODE_USER", raising=False)
    monkeypatch.delenv("OPENCODE_PASSWORD", raising=False)
    monkeypatch.setattr(m, "Path",
                        lambda p: _FakePath(OSError("missing")))
    assert m._auth_header() is None


def test_auth_header_uses_env_password(monkeypatch):
    monkeypatch.setenv("OPENCODE_USER", "u")
    monkeypatch.setenv("OPENCODE_PASSWORD", "p")
    monkeypatch.setattr(m, "Path",
                        lambda p: _FakePath(OSError("missing")))
    assert m._auth_header() == "Basic " + base64.b64encode(b"u:p").decode()


def test_auth_header_defaults_user_to_opencode(monkeypatch):
    monkeypatch.delenv("OPENCODE_USER", raising=False)
    monkeypatch.setenv("OPENCODE_PASSWORD", "p")
    monkeypatch.setattr(m, "Path",
                        lambda p: _FakePath(OSError("missing")))
    assert m._auth_header() == "Basic " + base64.b64encode(
        b"opencode:p").decode()


def test_auth_header_service_json_fallback(monkeypatch):
    monkeypatch.delenv("OPENCODE_USER", raising=False)
    monkeypatch.delenv("OPENCODE_PASSWORD", raising=False)
    monkeypatch.setattr(m, "Path",
                        lambda p: _FakePath(json.dumps({"password": "sp"})))
    assert m._auth_header() == "Basic " + base64.b64encode(
        b"opencode:sp").decode()


def test_auth_header_service_json_invalid_json_is_ignored(monkeypatch):
    monkeypatch.delenv("OPENCODE_USER", raising=False)
    monkeypatch.delenv("OPENCODE_PASSWORD", raising=False)

    def bad(p):
        return _FakePath("{not json")

    monkeypatch.setattr(m, "Path", bad)
    assert m._auth_header() is None