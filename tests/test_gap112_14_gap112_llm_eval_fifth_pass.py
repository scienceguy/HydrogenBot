#!/usr/bin/env python3
"""GAP112-14: fifth-pass edge audit of llm_eval.py (DRY, pure/mocked fixtures).

Existing coverage (not duplicated here): tests/test_llm_eval.py,
test_gap103_16 (including its strict xfails for the empty-ticker no-op,
non-finite llm_prob, corrupt calibration_report rows, non-numeric class prob
and unsettled-row-as-loss), test_gap105_07 (modifier spread==max/empty/
non-numeric/negative-gain/NaN-avg/inf-avg, parse NaN/list/scalar/non-str/
null/numeric-string, min_n=0 empty, non-numeric layer/modifier/spread writes,
should_block missing/nan confidence and strict thresholds, repo-q fallbacks,
threshold edges, verdict key coercion, 4096 trim), test_gap108_04 (extreme
finite probs, out-of-range booked, outcome_won truthiness, nan/inf
min_probability, repo_q None/string/bool/unclamped, non-numeric entry_price
ValueError, non-string reasoning, non-numeric probability string), and
test_gap110_09 (G1-G9 pinned: NaN clamp, corrupt-row crashes, NaN spread,
non-numeric config, non-object 200 body and malformed Retry-After, missing
probability KeyError/missing confidence default, raising alert hook,
non-serializable ts, mutable cached verdict, 4096/4097, bool bools). The
xfails there pin current failures; this file does not re-assert them.

NEW EDGES FILLED (fifth pass; every value measured first against the real
module, no production edits):
R1 record_outcome: ts=0/""/False are written as given (the guard is
   `is not None`, not truthiness); duplicate tickers append (no dedupe).
R2 record_outcome: numeric-string/bool llm_prob and hold_conf coerce; a NaN
   modifier is booked (no finiteness guard) while a NaN/inf tested_prob is
   refused and writes nothing; a layer prob of None raises TypeError before
   any write (contrast the pinned non-numeric-string ValueError).
R3 _sanitize_text: exactly 2000 chars kept, 2001 truncated; tab kept, other
   C0 controls (newline/NUL) stripped; non-str stringified, None -> "".
C1 calibration_report: numeric-string llm_prob and bool/string outcome_won
   are coerced (bool("false") counts as won); min_n=-1 is accepted (no
   validation) and divides by zero on an existing empty ledger, while
   min_n=2.5 needs 3 rows (2 rows -> None).
C2 calibration_class_report: a NaN llm_prob does not raise - the class is
   included with a NaN brier and the true accuracy; candidate_class None and
   numeric 5 are stringified to "None"/"5".
M1 consensus_modifier: spread_max == 0 (or negative) forces low_information
   even for a single layer (0 >= spread_max boundary); gain=0 yields modifier
   0.0 with low_information False.
M2 model_overrides_consensus: threshold=None raises TypeError, "" ValueError,
   and NaN threshold silently never overrides (False); model_confidence None
   returns False (float(None) caught).
P1 _parse_llm_response: prose containing a brace before the JSON, or a brace
   after it, breaks first{-last} extraction and returns None (contrast a
   prose-led fenced response with no braces, which parses); reasoning=None
   with a reason key present does NOT fall back to reason; numeric-string
   "NaN"/"Infinity"/"-Infinity" clamp like the JSON constants.
L1 _call_layer: a deadline in the past returns None with zero HTTP calls; a
   primary 500 / empty choices / unparseable 200 all fall through to the free
   model (calls [primary, free]) and only the unparseable case increments the
   per-layer unparseable counter; a non-dict choices[0] raises AttributeError;
   a negative Retry-After reaches time.sleep(-1) and raises ValueError.
V1 _verdict_key: a float entry_price truncates (12.9 and 12.1 share a key)
   and bool True is 1.
E1 evaluate_trade caches and returns a non-dict result from
   _evaluate_trade_uncached, so a later should_block_trade raises TypeError
   (list index); should_block_trade with an explicit None probability or
   confidence raises TypeError (missing keys raise KeyError/default 0.0 per
   G6), a NaN min_confidence silently allows, and bool thresholds act as 0/1.
E2 the fail-open alert streak resets on a successful eval (limit 2: fail,
   success, fail, fail fires exactly once with 2).
O1 _ordered_layers puts an unknown layer (no measurement) last at the deadline
   behind the measured layers, regardless of list order.

Out of scope: live network/keys/services, production edits, docs. DRY-only.
ASCII only.
"""

from __future__ import annotations

import json
import math
import time

import pytest

import config
import llm_eval


LAYER = {
    "name": "nvidia_bolt",
    "env_key": "NVIDIA_API_KEY",
    "base_url": "https://example.invalid/v1",
    "chat_path": "/chat/completions",
    "auth_header": "Authorization",
    "auth_prefix": "Bearer ",
    "model": "m1",
    "free_models": ["m2"],
}


class FakeResponse:
    def __init__(self, status_code=200, payload=None, headers=None):
        self.status_code = status_code
        self._payload = payload
        self.headers = headers or {}

    def json(self):
        return self._payload


def _good(content=None):
    if content is None:
        content = json.dumps({"probability_of_net_profit": 0.7,
                              "confidence_hold_to_expiry": 0.8})
    return FakeResponse(200, {"choices": [{"message": {"content": content}}]})


def _layer(**over):
    base = dict(LAYER)
    base.update(over)
    return base


def _install_post(monkeypatch, mapping):
    calls = []

    def post(url, headers=None, json=None, timeout=None):
        calls.append(json["model"])
        return mapping.get(json["model"], FakeResponse(500))

    monkeypatch.setattr(llm_eval.requests, "post", post)
    monkeypatch.setattr(llm_eval, "_resolve_api_key", lambda env_key: "test-key")
    return calls


def _result(prob=0.9, conf=0.9):
    return {"probability_of_net_profit": prob,
            "confidence_hold_to_expiry": conf}


@pytest.fixture(autouse=True)
def isolate_module_state():
    saved_cache = dict(llm_eval._verdict_cache)
    saved_streak = llm_eval._FAIL_OPEN_STREAK
    saved_failures = dict(llm_eval._layer_failures)
    saved_skip = dict(llm_eval._layer_skip_until)
    saved_rot = dict(llm_eval._model_rotation_skip_until)
    saved_unparseable = dict(llm_eval._layer_unparseable)
    llm_eval._verdict_cache.clear()
    llm_eval._FAIL_OPEN_STREAK = 0
    llm_eval._layer_failures.clear()
    llm_eval._layer_skip_until.clear()
    llm_eval._model_rotation_skip_until.clear()
    llm_eval._layer_unparseable.clear()
    yield
    llm_eval._verdict_cache.clear()
    llm_eval._verdict_cache.update(saved_cache)
    llm_eval._FAIL_OPEN_STREAK = saved_streak
    llm_eval._layer_failures.clear()
    llm_eval._layer_failures.update(saved_failures)
    llm_eval._layer_skip_until.clear()
    llm_eval._layer_skip_until.update(saved_skip)
    llm_eval._model_rotation_skip_until.clear()
    llm_eval._model_rotation_skip_until.update(saved_rot)
    llm_eval._layer_unparseable.clear()
    llm_eval._layer_unparseable.update(saved_unparseable)


@pytest.fixture
def ledger(tmp_path, monkeypatch):
    path = tmp_path / "llm_calibration.jsonl"
    monkeypatch.setattr(config, "LLM_CALIBRATION_FILE", str(path))

    def write(rows):
        path.write_text("".join(json.dumps(r) + "\n" for r in rows))

    def read():
        return [json.loads(line) for line in path.read_text().splitlines()
                if line.strip()]

    return write, read


# --- R1/R2: record_outcome and its edge arguments -------------------------

def test_record_outcome_falsy_ts_written_as_given(ledger):
    # The guard is `ts is not None`, so 0, "" and False are stored verbatim.
    write, read = ledger
    write([])
    assert llm_eval.record_outcome("T", 0.5, 0.5, True, ts=0) is True
    assert llm_eval.record_outcome("T", 0.5, 0.5, True, ts="") is True
    assert llm_eval.record_outcome("T", 0.5, 0.5, True, ts=False) is True
    assert [r["ts"] for r in read()] == [0, "", False]


def test_record_outcome_duplicate_ticker_appends(ledger):
    # No dedupe: two rows for one ticker, and the calibration report counts both.
    write, read = ledger
    write([])
    assert llm_eval.record_outcome("T", 0.5, 0.5, True, ts=1) is True
    assert llm_eval.record_outcome("T", 0.9, 0.9, False, ts=2) is True
    assert len(read()) == 2
    assert llm_eval.calibration_report(min_n=2)["n"] == 2


def test_record_outcome_numeric_string_and_bool_probs_coerce(ledger):
    # float()/bool() coercion at the row boundary; string outcome "false" is
    # truthy and counts as won (the same coercion the class report shows).
    write, read = ledger
    write([])
    assert llm_eval.record_outcome("T", "0.25", False, "false", ts=1) is True
    row = read()[0]
    assert row["llm_prob"] == 0.25 and row["hold_conf"] == 0.0
    assert row["outcome_won"] is True


def test_record_outcome_nonfinite_modifier_booked_but_tested_prob_refused(
        ledger):
    # modifier/spread have no finiteness guard; tested_prob is refused before
    # any write, so the second call adds nothing.
    write, read = ledger
    write([])
    assert llm_eval.record_outcome("T", 0.5, 0.5, True, ts=1,
                                  modifier=float("nan")) is True
    rows = read()
    assert len(rows) == 1 and math.isnan(rows[0]["modifier"])
    for bad in (float("nan"), float("inf")):
        assert llm_eval.record_outcome(
            "T", 0.5, 0.5, True, ts=2, tested_prob=bad) is False
    assert len(read()) == 1


def test_record_outcome_layer_prob_none_raises_typeerror_and_writes_nothing(
        ledger):
    # float(None) is a TypeError, outside the non-numeric ValueError path that
    # the pinned string case exercises; the write never starts.
    write, read = ledger
    write([])
    with pytest.raises(TypeError):
        llm_eval.record_outcome(
            "T", 0.5, 0.5, True, ts=1,
            layers=[{"layer": "l", "model": "m", "prob": None, "conf": 0.5}])
    assert read() == []


def test_record_outcome_candidate_class_falsy_omitted_numeric_stringified(
        ledger):
    write, read = ledger
    write([])
    llm_eval.record_outcome("T", 0.5, 0.5, True, ts=1, candidate_class=0)
    assert "candidate_class" not in read()[0]
    llm_eval.record_outcome("T", 0.5, 0.5, True, ts=2, candidate_class=5)
    assert read()[1]["candidate_class"] == "5"
    llm_eval.record_outcome("T", 0.5, 0.5, True, ts=3, candidate_class="")
    assert "candidate_class" not in read()[2]


# --- R3: _sanitize_text boundary and control characters --------------------

def test_sanitize_text_limit_boundary_2000_2001():
    assert len(llm_eval._sanitize_text("a" * 2000)) == 2000
    assert len(llm_eval._sanitize_text("a" * 2001)) == 2000


def test_sanitize_text_control_chars_and_non_str():
    # tab (ord 9) survives; newline/NUL (ord < 32) are stripped; non-str is
    # stringified and None becomes "".
    assert llm_eval._sanitize_text("\x00a\tb\nc") == "a\tbc"
    assert llm_eval._sanitize_text(123) == "123"
    assert llm_eval._sanitize_text(None) == ""


# --- C1/C2: calibration reports -------------------------------------------

def test_calibration_report_numeric_string_and_bool_fields_coerced(ledger):
    # llm_prob "0.5" coerces to 0.5; outcome_won "false" is truthy (won);
    # llm_prob True coerces to 1.0 and lands in the capped bucket 9.
    write, _ = ledger
    write([{"llm_prob": "0.5", "outcome_won": "false"},
           {"llm_prob": True, "outcome_won": 1}])
    assert llm_eval.calibration_report(min_n=2) == {
        "n": 2,
        "brier": 0.125,
        "buckets": {"5": {"n": 1, "hit_rate": 1.0},
                    "9": {"n": 1, "hit_rate": 1.0}},
    }


def test_calibration_report_negative_min_n_accepted_and_divides_on_empty(
        ledger):
    # No min_n validation: -1 on an existing empty ledger reaches 0/0.
    write, _ = ledger
    write([])
    with pytest.raises(ZeroDivisionError):
        llm_eval.calibration_report(min_n=-1)
    write([{"llm_prob": 0.5, "outcome_won": True}])
    assert llm_eval.calibration_report(min_n=-1)["n"] == 1


def test_calibration_report_float_min_n_boundary(ledger):
    # min_n=2.5 needs three rows: 2 rows is below the float bound (None),
    # 3 rows passes.
    write, _ = ledger
    row = {"llm_prob": 0.5, "outcome_won": True}
    write([row, row])
    assert llm_eval.calibration_report(min_n=2.5) is None
    write([row, row, row])
    assert llm_eval.calibration_report(min_n=2.5)["n"] == 3


def test_calibration_class_report_nan_prob_included_with_nan_brier(ledger):
    # A NaN prob is a float, so the class is not skipped: it reports a NaN
    # brier and the true accuracy instead of raising or dropping the class.
    write, _ = ledger
    write([{"candidate_class": "x", "llm_prob": float("nan"),
            "outcome_won": True}])
    rep = llm_eval.calibration_class_report(min_n=1)
    assert math.isnan(rep["x"]["brier"])
    assert rep["x"]["accuracy"] == 1.0


def test_calibration_class_report_none_and_numeric_class_names(ledger):
    write, _ = ledger
    write([
        {"candidate_class": None, "llm_prob": 0.9, "outcome_won": True},
        {"candidate_class": 5, "llm_prob": 0.9, "outcome_won": False},
        {"candidate_class": "s", "llm_prob": 0.9, "outcome_won": True},
    ])
    rep = llm_eval.calibration_class_report(min_n=1)
    assert set(rep) == {"None", "5", "s"}


# --- M1/M2: consensus modifier and model overrides --------------------------

def test_consensus_modifier_zero_and_negative_spread_max_force_low_info():
    # 0 >= spread_max is the comparison, so a single layer (spread 0) is
    # "low information" for spread_max 0 and for any negative value.
    for spread_max in (0.0, -0.1):
        out = llm_eval.consensus_modifier(0.9, layer_probs=[0.9],
                                         spread_max=spread_max)
        assert out["low_information"] is True
        assert out["modifier"] == 0.0
    out = llm_eval.consensus_modifier(0.9, layer_probs=[0.9, 0.9],
                                     spread_max=0.0)
    assert out["low_information"] is True


def test_consensus_modifier_zero_gain_yields_zero_not_low_information():
    # gain=0 still applies when the spread is under the cap: modifier 0.0
    # (negative zero compares equal) and low_information False.
    out = llm_eval.consensus_modifier(0.9, layer_probs=[0.8, 0.9], gain=0)
    assert out["modifier"] == 0.0
    assert out["low_information"] is False
    assert out["spread"] == 0.1


def test_model_overrides_threshold_none_typeerror_empty_valueerror_nan_false():
    with pytest.raises(TypeError):
        llm_eval.model_overrides_consensus(0.95, threshold=None)
    with pytest.raises(ValueError):
        llm_eval.model_overrides_consensus(0.95, threshold="")
    # A NaN threshold compares false, so the override silently never fires.
    assert llm_eval.model_overrides_consensus(0.95,
                                              threshold=float("nan")) is False
    # float(None) for the confidence is caught and returns False.
    assert llm_eval.model_overrides_consensus(None, threshold=0.9) is False


# --- P1: _parse_llm_response extraction and reasoning/string numerics ------

def test_parse_llm_response_prose_with_braces_breaks_extraction():
    # first{-last} swallowing: a brace in the prose before the JSON (or after
    # it) makes the snippet invalid, so the response is refused. A prose-led
    # fenced response with no braces still parses.
    assert llm_eval._parse_llm_response(
        "Use {json} format\n"
        '{"probability_of_net_profit":0.9,'
        '"confidence_hold_to_expiry":0.8}') is None
    assert llm_eval._parse_llm_response(
        '{"probability_of_net_profit":0.9,'
        '"confidence_hold_to_expiry":0.8}\nsee } here') is None
    parsed = llm_eval._parse_llm_response(
        "Sure!\n```json\n"
        '{"probability_of_net_profit":0.9,'
        '"confidence_hold_to_expiry":0.8}\n```')
    assert parsed["probability_of_net_profit"] == 0.9


def test_parse_llm_response_reasoning_none_does_not_fall_back_to_reason():
    parsed = llm_eval._parse_llm_response(
        '{"probability_of_net_profit":0.5,'
        '"confidence_hold_to_expiry":0.5,'
        '"reasoning":null,"reason":"x"}')
    assert parsed["reasoning"] is None


@pytest.mark.parametrize(
    "prob, expected",
    [('"NaN"', 1.0), ('"Infinity"', 1.0), ('"-Infinity"', 0.0)],
    ids=["nan", "infinity", "neg-infinity"],
)
def test_parse_llm_response_numeric_string_infinities_clamp(prob, expected):
    parsed = llm_eval._parse_llm_response(
        '{"probability_of_net_profit":%s,'
        '"confidence_hold_to_expiry":0.5}' % prob)
    assert parsed["probability_of_net_profit"] == expected


# --- L1: _call_layer deadline, fallthrough, type crashes -------------------

def test_call_layer_past_deadline_returns_none_without_http(monkeypatch):
    calls = _install_post(monkeypatch, {"m1": _good()})
    assert llm_eval._call_layer(_layer(), [], time.time() - 1) is None
    assert calls == []


@pytest.mark.parametrize(
    "primary, unparseable_count",
    [
        (FakeResponse(500), 0),
        (FakeResponse(200, {"choices": []}), 0),
        (FakeResponse(200, {"choices": [{"message": {"content": "not json"}}]}),
         1),
    ],
    ids=["http-500", "empty-choices", "unparseable-200"],
)
def test_call_layer_primary_failure_falls_through_to_free_model(
        monkeypatch, primary, unparseable_count):
    calls = _install_post(
        monkeypatch, {"m1": primary, "m2": _good()})
    result = llm_eval._call_layer(_layer(), [])
    assert result is not None and result["model"] == "m2"
    assert calls == ["m1", "m2"]
    assert llm_eval._layer_unparseable.get("nvidia_bolt", 0) == \
        unparseable_count


def test_call_layer_choices_element_non_dict_raises_attribute_error(
        monkeypatch):
    _install_post(monkeypatch, {"m1": FakeResponse(
        200, {"choices": ["x"]})})
    with pytest.raises(AttributeError):
        llm_eval._call_layer(_layer(free_models=[]), [])


def test_call_layer_negative_retry_after_raises_value_error(monkeypatch):
    _install_post(monkeypatch, {"m1": FakeResponse(
        429, headers={"Retry-After": "-1"})})
    # min(-1, 5) is passed to time.sleep, which rejects negative lengths.
    with pytest.raises(ValueError, match="non-negative"):
        llm_eval._call_layer(_layer(free_models=[]), [])


# --- V1/E1: verdict key, non-dict cache, should_block type edges ------------

def test_verdict_key_float_entry_price_truncates_and_bool_is_one():
    # int() truncates the float price, so 12.9 and 12.1 collide; True -> 1.
    assert llm_eval._verdict_key(
        {"ticker": "T", "side": "yes", "entry_price": 12.9}) == \
        llm_eval._verdict_key(
            {"ticker": "T", "side": "yes", "entry_price": 12.1})
    assert llm_eval._verdict_key(
        {"ticker": "T", "side": "yes", "entry_price": True}) == \
        ("T", "YES", 1)


def test_evaluate_trade_caches_non_dict_result_and_should_block_raises(
        monkeypatch):
    monkeypatch.setattr(llm_eval, "_evaluate_trade_uncached",
                        lambda signal_info: ["x"])
    sig = {"ticker": "T", "side": "yes", "entry_price": 100}
    assert llm_eval.evaluate_trade(sig) == ["x"]
    assert len(llm_eval._verdict_cache) == 1
    # The cached list is returned by the cache hit and indexed by string key.
    with pytest.raises(TypeError):
        llm_eval.should_block_trade(sig)


def test_should_block_explicit_none_probability_raises_typeerror(monkeypatch):
    monkeypatch.setattr(
        llm_eval, "evaluate_trade",
        lambda signal_info: {"probability_of_net_profit": None,
                            "confidence_hold_to_expiry": 0.9})
    with pytest.raises(TypeError):
        llm_eval.should_block_trade({"ticker": "T"},
                                    min_probability=0.5)


def test_should_block_explicit_none_confidence_raises_typeerror(monkeypatch):
    monkeypatch.setattr(
        llm_eval, "evaluate_trade",
        lambda signal_info: {"probability_of_net_profit": 0.9,
                            "confidence_hold_to_expiry": None})
    with pytest.raises(TypeError):
        llm_eval.should_block_trade({"ticker": "T"},
                                    min_confidence=0.5)


def test_should_block_nan_min_confidence_allows_and_bool_thresholds(monkeypatch):
    # NaN in the confidence threshold compares false, so a low confidence
    # silently passes; bool thresholds act as 1.0/0.0.
    monkeypatch.setattr(
        llm_eval, "evaluate_trade",
        lambda signal_info: {"probability_of_net_profit": 0.9,
                            "confidence_hold_to_expiry": 0.2})
    assert llm_eval.should_block_trade(
        {"ticker": "T"}, min_confidence=float("nan"))[0] is False
    monkeypatch.setattr(
        llm_eval, "evaluate_trade",
        lambda signal_info: {"probability_of_net_profit": 0.9,
                            "confidence_hold_to_expiry": 0.9})
    # min_probability=True acts as 1.0 -> blocks 0.9; min_confidence=False
    # acts as 0.0 -> allows 0.9.
    assert llm_eval.should_block_trade(
        {"ticker": "T"}, min_probability=True,
        min_confidence=False)[0] is True


def test_should_block_fail_open_streak_resets_on_success(monkeypatch):
    calls = []
    monkeypatch.setattr(llm_eval, "FAIL_OPEN_ALERT_HOOK",
                        lambda streak: calls.append(streak))
    monkeypatch.setattr(config, "LLM_FAIL_OPEN_ALERT_STREAK", 2,
                        raising=False)
    monkeypatch.setattr(config, "LLM_EVAL_FAIL_OPEN", True, raising=False)
    seq = [None, _result(), None, None]
    for i, value in enumerate(seq):
        monkeypatch.setattr(llm_eval, "evaluate_trade",
                            lambda signal_info, v=value: v)
        llm_eval.should_block_trade({"ticker": "T"})
        if i == 0:
            assert calls == [] and llm_eval._FAIL_OPEN_STREAK == 1
        elif i == 1:
            assert calls == [] and llm_eval._FAIL_OPEN_STREAK == 0
        elif i == 2:
            assert calls == [] and llm_eval._FAIL_OPEN_STREAK == 1
        else:
            assert calls == [2] and llm_eval._FAIL_OPEN_STREAK == 2


# --- O1: _ordered_layers unknown layer last --------------------------------

def test_ordered_layers_unknown_layer_sorts_last(monkeypatch):
    monkeypatch.setattr(config, "LLM_TIER1_FAILOVER_ENABLED", False,
                        raising=False)
    monkeypatch.setattr(llm_eval, "LAYERS", [
        {"name": "ghost_layer"},
        {"name": "nvidia_bolt"},
        {"name": "nvidia_lightning"},
    ])
    assert [layer["name"] for layer in llm_eval._ordered_layers()] == [
        "nvidia_lightning", "nvidia_bolt", "ghost_layer"]
