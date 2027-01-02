"""GAP108-21 third-pass edge audit: binance_us_client.py.

Existing coverage (tests/test_binance_us_client.py): pinned HMAC signing
vectors (offline vectors plus Binance.us's published doc vector), recorded
account/openOrders/myTrades payloads, the X-MBX-APIKEY header and
secret-not-in-URL checks, missing key/secret fail-closed naming the config
knobs, 401 -> BinanceUSAuthError, the read-only source/name guard, and
dry/live parity (identical signing and return shape).

Filled gaps (edges the existing suites leave open):
  G1 _read_mirror_value / _load_credential:
    - valid value plus missing key, empty string, and falsy 0/None values;
    - invalid JSON, empty file, missing file, and a directory path all return
      "" without raising;
    - the 0600 / 0640 / 0644 / 0604 permission boundary: group/other bits
      refuse the file with a warning and return "" (value not logged);
    - non-string JSON values (number/bool/list) are returned as-is (pinned
      current gap: no value type validation);
    - non-object JSON roots (null/list/string) raise AttributeError (pinned
      current gap: the JSON root shape is not validated);
    - config knob -> env -> mirror precedence, including an empty env value
      falling through to the mirror, and all-missing returning "";
    - the resolved credential value is never written to logs.
  G2 signed_params:
    - empty params produce the HMAC of the empty string;
    - percent-encoding happens before signing: space/plus/slash/equals/
      ampersand and UTF-8 unicode are percent-encoded (urlencode passes
      safe='', so even '/' becomes %2F), and the signature equals HMAC over
      the encoded total;
    - non-finite nan/inf and None parameter values are stringified and signed
      (pinned current gap: no finite/None validation on params).
  G3 _get URL assembly:
    - the signature on the wire verifies over the exact query (no double
      encoding) for a symbol containing a space, and the URL uses %20 not +;
    - timeout=10 and the X-MBX-APIKEY header are pinned on the signed request;
    - empty params produce a single signature-only query.
  G4 _handle:
    - 401/403 with a JSON dict or a non-object JSON body raise
      BinanceUSAuthError with a generic message (venue msg/body not leaked);
    - 5xx with a JSON dict uses msg; a JSON list or invalid JSON falls back to
      the response text truncated to 200 chars;
    - 200 with invalid JSON returns a synthetic {"code":200,"msg":...} dict and
      a 200 JSON array is returned as-is (pinned current gaps: no 200 content
      or shape validation).
  G5 endpoint wiring:
    - get_account sends an int ms timestamp (no ".0") and recvWindow 5000;
    - get_open_orders omits the symbol when empty/None and includes it when
      named;
    - get_my_trades forwards limit 500/0/-1/1e9/None verbatim (pinned current
      gap: no limit bounds and no None guard; None stringifies as "None");
    - get_exchange_info passes unsigned params via kwargs (no signature or
      timestamp) with an empty dict for the default call;
    - tradable_symbols filters/sorts, accepts lowercase quote assets, returns
      [] for empty quotes or a missing "symbols" key, and raises AttributeError
      on a None quoteAsset (pinned current gap: null quote asset not handled).

GAPS FOUND, NOT FIXED (this lane is test-only; no production edits):
  - _read_mirror_value validates neither the JSON root nor the value type:
    null/list/string roots raise AttributeError and non-string values are
    returned unchanged (they would fail later in signed_params .encode()).
  - signed_params accepts nan/inf/None parameter values and stringifies them.
  - _handle does not validate 200 content or shape: invalid JSON yields a
    synthetic dict and JSON arrays are returned as lists.
  - get_my_trades does not bound/validate limit and stringifies None.
  - tradable_symbols assumes quoteAsset is a non-null string.

Pure/mocked fixtures only: no live network, no keys, no services, no
production source edits. ASCII only.
"""

import hashlib
import hmac
import json
import logging
from types import SimpleNamespace
from urllib.parse import parse_qs, quote, urlencode

import pytest

import binance_us_client as b
from binance_us_client import BinanceUSClient, BinanceUSAuthError

FAKE_KEY = "TESTONLY-not-a-real-binance-key-0001"
FAKE_SECRET = "TESTONLY-not-a-real-binance-secret-0123456789abcdef"


def _write_mirror(path, content, mode=0o600):
    path.write_text(content, encoding="utf-8")
    path.chmod(mode)
    return path


def _client(key=FAKE_KEY, secret=FAKE_SECRET):
    return BinanceUSClient(api_key=key, api_secret=secret)


class _Resp:
    def __init__(self, payload=None, status=200, text=None, invalid_json=False):
        self.status_code = status
        self.text = text if text is not None else json.dumps(payload)
        self._payload = payload
        self._invalid_json = invalid_json

    def json(self):
        if self._invalid_json:
            raise ValueError("No JSON object could be decoded")
        return self._payload


class _FakeSession:
    def __init__(self, payload=None, status=200, text=None, invalid_json=False):
        self.payload = payload
        self.status = status
        self.text = text
        self.invalid_json = invalid_json
        self.calls = []

    def get(self, url, **kwargs):
        self.calls.append((url, kwargs))
        return _Resp(self.payload, self.status, self.text, self.invalid_json)

    def post(self, *args, **kwargs):
        raise AssertionError("read-only client issued POST")

    def delete(self, *args, **kwargs):
        raise AssertionError("read-only client issued DELETE")

    def put(self, *args, **kwargs):
        raise AssertionError("read-only client issued PUT")


def _query(url):
    return url.split("?", 1)[1] if "?" in url else ""


def _query_params(url):
    return parse_qs(_query(url), keep_blank_values=True)


def _signature(secret, signed_query):
    return hmac.new(
        secret.encode(), signed_query.encode(), hashlib.sha256
    ).hexdigest()


def _assert_wire_signature(url, secret):
    """Recompute the HMAC over the exact query minus the signature."""
    parts = _query(url).split("&")
    kept = "&".join(p for p in parts if not p.startswith("signature="))
    sig_parts = [p for p in parts if p.startswith("signature=")]
    assert len(sig_parts) == 1
    assert sig_parts[0].split("=", 1)[1] == _signature(secret, kept)
    return _query_params(url)


# ---------------------------------------------------------------------------
# G1 - _read_mirror_value / _load_credential
# ---------------------------------------------------------------------------

def test_read_mirror_value_valid_missing_and_falsy_values(tmp_path):
    valid = _write_mirror(tmp_path / "valid.json", '{"value": "K"}')
    assert b._read_mirror_value(valid) == "K"

    for name, content in (
        ("missing_value.json", '{"other": 1}'),
        ("empty_value.json", '{"value": ""}'),
        ("zero_value.json", '{"value": 0}'),
        ("none_value.json", '{"value": null}'),
    ):
        assert b._read_mirror_value(_write_mirror(tmp_path / name, content)) == ""


def test_read_mirror_value_invalid_json_missing_file_and_directory_return_empty(tmp_path):
    for content in ("{not json", ""):
        assert b._read_mirror_value(_write_mirror(tmp_path / "bad.json", content)) == ""
    assert b._read_mirror_value(tmp_path / "nope.json") == ""
    directory = tmp_path / "adir"
    directory.mkdir()
    assert b._read_mirror_value(directory) == ""


def test_read_mirror_value_permission_boundary_refuses_group_or_other_bits(tmp_path, caplog):
    ok = _write_mirror(tmp_path / "ok.json", '{"value": "OK"}')
    assert b._read_mirror_value(ok) == "OK"

    for mode in (0o640, 0o644, 0o604):
        path = _write_mirror(
            tmp_path / f"loose_{mode:o}.json", '{"value": "SECRET"}', mode
        )
        with caplog.at_level(logging.WARNING):
            assert b._read_mirror_value(path) == ""
        assert "insecure" in caplog.text.lower()
    assert "SECRET" not in caplog.text


def test_read_mirror_value_non_string_value_returned_as_is(tmp_path):
    # PINNED CURRENT GAP: no value type validation; 123/True/[1] pass through.
    assert b._read_mirror_value(
        _write_mirror(tmp_path / "num.json", '{"value": 123}')
    ) == 123
    assert b._read_mirror_value(
        _write_mirror(tmp_path / "bool.json", '{"value": true}')
    ) is True
    assert b._read_mirror_value(
        _write_mirror(tmp_path / "list.json", '{"value": [1]}')
    ) == [1]


@pytest.mark.parametrize("content", ["null", "[]", '"str"'])
def test_read_mirror_value_non_object_json_root_raises_attribute_error(tmp_path, content):
    # PINNED CURRENT GAP: the JSON root shape is not validated.
    path = _write_mirror(tmp_path / "root.json", content)
    with pytest.raises(AttributeError):
        b._read_mirror_value(path)


def test_load_credential_precedence_config_env_mirror(tmp_path, monkeypatch):
    bw_key = _write_mirror(tmp_path / "bw_key.json", '{"value": "BW-K"}')
    bw_secret = _write_mirror(tmp_path / "bw_secret.json", '{"value": "BW-S"}')
    monkeypatch.setenv("BINANCE_US_API_KEY", "ENV-K")
    monkeypatch.setenv("BINANCE_US_API_SECRET", "ENV-S")

    assert b._load_credential("CFG-K", "BINANCE_US_API_KEY", bw_key) == "CFG-K"
    # An empty env value is not a credential: it falls through to the mirror.
    monkeypatch.setenv("BINANCE_US_API_KEY", "")
    assert b._load_credential("", "BINANCE_US_API_KEY", bw_key) == "BW-K"
    monkeypatch.delenv("BINANCE_US_API_KEY")
    assert b._load_credential("", "BINANCE_US_API_KEY", bw_key) == "BW-K"
    monkeypatch.delenv("BINANCE_US_API_SECRET")
    assert b._load_credential("", "BINANCE_US_API_SECRET", bw_secret) == "BW-S"
    assert b._load_credential("", "BINANCE_US_API_KEY", tmp_path / "missing.json") == ""


def test_load_credential_does_not_log_values(tmp_path, caplog):
    secret = "SUPER-SECRET-VALUE-0123456789"
    with caplog.at_level(logging.DEBUG):
        assert b._load_credential(
            secret, "NOPE_ENV_XYZ", tmp_path / "missing.json"
        ) == secret
    assert secret not in caplog.text


# ---------------------------------------------------------------------------
# G2 - signed_params
# ---------------------------------------------------------------------------

def test_signed_params_empty_params_signs_the_empty_string():
    signed = _client().signed_params({})
    assert signed == {"signature": _signature(FAKE_SECRET, "")}
    assert len(signed["signature"]) == 64


def test_signed_params_percent_encodes_before_signing():
    params = {"symbol": "a b+c/d=e&f", "quote": "x=y&z", "unicode": "caf\u00e9"}
    signed = _client().signed_params(params)
    total = urlencode(params, quote_via=quote)
    assert signed["signature"] == _signature(FAKE_SECRET, total)
    assert "a%20b" in total
    assert "%2B" in total
    assert "%3D" in total
    assert "%26" in total
    assert "caf%C3%A9" in total
    assert " " not in total
    assert "+" not in total
    assert "%2F" in total  # urlencode passes safe='', so "/" is encoded too
    assert {k: signed[k] for k in params} == params


def test_signed_params_non_finite_and_none_values_are_stringified():
    # PINNED CURRENT GAP: no finite/None validation on params.
    params = {"a": float("nan"), "b": float("inf"), "c": None}
    signed = _client().signed_params(params)
    total = urlencode(params, quote_via=quote)
    assert signed["signature"] == _signature(FAKE_SECRET, total)
    assert "nan" in total
    assert "inf" in total
    assert "None" in total


# ---------------------------------------------------------------------------
# G3 - _get URL assembly / wire signature
# ---------------------------------------------------------------------------

def test_get_wire_signature_matches_the_signed_query():
    client = _client()
    session = _FakeSession({"balances": []})
    client.session = session

    client.get_my_trades(symbol="a b", limit=1)
    url = session.calls[-1][0]
    params = _assert_wire_signature(url, FAKE_SECRET)
    assert params["symbol"] == ["a b"]
    assert params["limit"] == ["1"]
    assert params["recvWindow"] == ["5000"]
    assert "timestamp" in params
    assert "symbol=a%20b" in url
    assert "+" not in url


def test_get_passes_timeout_and_apikey_header():
    client = _client()
    session = _FakeSession({"balances": []})
    client.session = session

    client.get_account()
    url, kwargs = session.calls[-1]
    assert kwargs["timeout"] == 10
    assert kwargs["headers"] == {"X-MBX-APIKEY": FAKE_KEY}
    assert url.startswith("https://api.binance.us/api/v3/account?")
    _assert_wire_signature(url, FAKE_SECRET)


def test_get_empty_params_produces_a_signature_only_query():
    client = _client()
    session = _FakeSession({})
    client.session = session

    client._get("/api/v3/empty", {})
    url = session.calls[-1][0]
    params = _assert_wire_signature(url, FAKE_SECRET)
    assert params == {"signature": [_signature(FAKE_SECRET, "")]}


# ---------------------------------------------------------------------------
# G4 - _handle error mapping
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    "status,payload",
    [(401, {"code": -2015, "msg": "bad key"}), (403, {"msg": "forbidden"})],
)
def test_handle_401_403_json_raise_auth_error_without_leaking_msg(status, payload):
    with pytest.raises(BinanceUSAuthError) as exc:
        _client()._handle(_Resp(payload, status=status), "GET /api/v3/account")
    message = str(exc.value)
    assert str(status) in message
    assert "authentication failed" in message
    assert "bad key" not in message
    assert "forbidden" not in message


@pytest.mark.parametrize("payload", [[1, 2], "text"])
def test_handle_401_non_object_json_still_auth_error(payload):
    with pytest.raises(BinanceUSAuthError):
        _client()._handle(_Resp(payload, status=401), "GET /api/v3/account")


def test_handle_5xx_uses_json_msg():
    with pytest.raises(RuntimeError) as exc:
        _client()._handle(
            _Resp({"code": -1000, "msg": "boom"}, status=500), "GET /x"
        )
    message = str(exc.value)
    assert "500" in message
    assert "boom" in message


def test_handle_5xx_json_list_falls_back_to_response_text():
    with pytest.raises(RuntimeError) as exc:
        _client()._handle(_Resp([1, 2], status=502, text="list-body"), "GET /x")
    message = str(exc.value)
    assert "502" in message
    assert "list-body" in message


def test_handle_5xx_invalid_json_truncates_text_to_200_chars():
    text = "X" * 300 + "TAIL"
    with pytest.raises(RuntimeError) as exc:
        _client()._handle(
            _Resp(None, status=500, text=text, invalid_json=True), "GET /x"
        )
    message = str(exc.value)
    assert "500" in message
    assert message.count("X") == 200
    assert "TAIL" not in message


def test_handle_200_invalid_json_returns_synthetic_dict():
    # PINNED CURRENT GAP: 200 with invalid JSON is not treated as an error.
    out = _client()._handle(
        _Resp(None, status=200, text="<html>oops</html>", invalid_json=True),
        "GET /x",
    )
    assert out == {"code": 200, "msg": "<html>oops</html>"}


def test_handle_200_json_array_returned_as_is():
    # PINNED CURRENT GAP: no dict/shape validation on a 200 response.
    assert _client()._handle(_Resp([1, 2]), "GET /x") == [1, 2]


# ---------------------------------------------------------------------------
# G5 - endpoint wiring
# ---------------------------------------------------------------------------

def test_get_account_uses_int_ms_timestamp_and_default_recv_window(monkeypatch):
    monkeypatch.setattr(b, "time", SimpleNamespace(time=lambda: 1700000000.5))
    client = _client()
    session = _FakeSession({"balances": []})
    client.session = session

    client.get_account()
    params = _query_params(session.calls[-1][0])
    assert params["timestamp"] == ["1700000000500"]
    assert params["recvWindow"] == ["5000"]
    assert "1700000000500.0" not in session.calls[-1][0]


def test_get_open_orders_omits_empty_symbol_and_includes_named_symbol():
    client = _client()
    session = _FakeSession([])
    client.session = session

    client.get_open_orders()
    assert "symbol=" not in _query(session.calls[-1][0])

    client.get_open_orders(symbol=None)
    assert "symbol=" not in _query(session.calls[-1][0])

    client.get_open_orders(symbol="BTCUSD")
    params = _query_params(session.calls[-1][0])
    assert params["symbol"] == ["BTCUSD"]
    assert params["recvWindow"] == ["5000"]
    assert "timestamp" in params


@pytest.mark.parametrize(
    "limit,expected",
    [(500, "500"), (0, "0"), (-1, "-1"), (10**9, "1000000000"), (None, "None")],
)
def test_get_my_trades_limit_edges_forwarded_verbatim(limit, expected):
    # PINNED CURRENT GAP: no limit bounds/None guard; None stringifies as "None".
    client = _client()
    session = _FakeSession([])
    client.session = session

    client.get_my_trades(limit=limit)
    assert _query_params(session.calls[-1][0])["limit"] == [expected]


def test_get_exchange_info_passes_unsigned_params_via_kwargs():
    client = _client()
    session = _FakeSession({"symbols": []})
    client.session = session

    out = client.get_exchange_info(symbol="BTCUSD")
    url, kwargs = session.calls[-1]
    assert out == {"symbols": []}
    assert kwargs.get("params") == {"symbol": "BTCUSD"}
    assert "signature" not in kwargs["params"]
    assert "timestamp" not in kwargs["params"]
    assert kwargs["timeout"] == 10
    assert "signature=" not in url

    client.get_exchange_info()
    assert session.calls[-1][1].get("params") == {}


def test_tradable_symbols_filters_sorts_and_accepts_lowercase_quotes():
    client = _client()
    client.session = _FakeSession({"symbols": [
        {"symbol": "BTCUSD", "status": "TRADING", "quoteAsset": "USD"},
        {"symbol": "ETHUSDT", "status": "TRADING", "quoteAsset": "USDT"},
        {"symbol": "SOLUSDT", "status": "TRADING", "quoteAsset": "usdt"},
        {"symbol": "BTCUSDT", "status": "HALT", "quoteAsset": "USDT"},
        {"symbol": "DOGEUSD", "status": "TRADING"},
    ]})
    assert client.tradable_symbols(quotes=("usd", "usdt")) == [
        "BTCUSD", "ETHUSDT", "SOLUSDT",
    ]


def test_tradable_symbols_empty_quotes_or_missing_symbols_returns_empty():
    client = _client()
    client.session = _FakeSession({"symbols": []})
    assert client.tradable_symbols(quotes=()) == []
    client.session = _FakeSession({})
    assert client.tradable_symbols() == []


def test_tradable_symbols_none_quote_asset_raises_attribute_error():
    # PINNED CURRENT GAP: a null quoteAsset is not handled.
    client = _client()
    client.session = _FakeSession({"symbols": [
        {"symbol": "XRPUSD", "status": "TRADING", "quoteAsset": None},
    ]})
    with pytest.raises(AttributeError):
        client.tradable_symbols()