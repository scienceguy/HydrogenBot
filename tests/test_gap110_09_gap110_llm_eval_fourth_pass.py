"""GAP110-09: fourth-pass edge audit of llm_eval.py.

Existing coverage (not duplicated here): test_llm_eval.py, test_gap103_16,
test_gap105_07, test_gap108_04, test_gap39_03, test_gap40_03, test_gap42_02,
test_gap43_02, test_gap43_17, test_gap43_18, test_gap44_13,
test_llm_consensus_modifier, test_llm_consensus_powers, test_llm_json_fix_gap6,
test_llm_json_gap7, test_llm_json_gap8, test_llm_privacy, test_llm_veto_repo_q
and the test_trader hot-path tests.

PINNED GAPS (fourth pass; no production edits)
G1  _parse_llm_response clamps NaN probability/confidence to 1.0: Python's
    json.loads accepts NaN, and max(0, min(1, nan)) evaluates to 1.0 because
    nan compares false to both bounds, so a NaN result silently becomes the
    max pass boundary instead of being refused. Infinity clamps to 1.0 too
    (intended clamp); NaN is the unsafe one.
G2  calibration_report and calibration_class_report crash on a single corrupt
    ledger row instead of skipping it: a row missing "outcome_won" raises
    KeyError, a non-numeric "llm_prob" string raises ValueError and a None
    "llm_prob" raises TypeError, so one bad line takes down the whole report
    (and calibration_beats_chance with it).
G3  consensus_modifier with NaN inside layer_probs yields spread 0.0 and
    low_information False: max/min drop NaN through comparison semantics, so
    the disagreement guard is bypassed and a modifier is applied for what
    should be "no information".
G4  consensus_modifier(gain=...)/spread_max and
    model_overrides_consensus(threshold=...) with non-numeric values raise
    ValueError: the float() conversion is outside the guard, so a bad config
    value crashes the caller instead of falling back.
G5  _call_layer raises AttributeError on an HTTP 200 body that is valid JSON
    but not an object (list/string/null: data.get on a non-dict) and raises
    ValueError on a 429 whose Retry-After is empty or non-numeric (the
    float() is outside the RequestException guard). Both escape as unexpected
    exceptions instead of a clean layer failure.
G6  should_block_trade assumes the full key set: a result missing
    "probability_of_net_profit" raises KeyError, while a missing confidence
    instead defaults to 0.0 and blocks - the asymmetry is unguarded. A
    caller passing min_probability=None raises TypeError.
G7  _fail_open_alert's hook is not guarded: a hook that raises propagates
    RuntimeError out of should_block_trade, turning a fail-open allow into an
    exception on the trade path.
G8  record_outcome only catches OSError on the ledger write, so a
    non-serializable ts (e.g. an object) raises TypeError out of the
    settlement writer.
G9  evaluate_trade caches and returns the same mutable dict that
    should_block_trade mutates with repo_win_prob/prob_tested, so a direct
    evaluate_trade caller sees non-contract keys on a cache hit.

BOUNDARY / TYPE PINS (correct behaviour, not gaps)
B1  Boolean probability/confidence in LLM JSON is coerced (True -> 1.0,
    False -> 0.0), matching the int-subclass semantics.
B2  Verdict cache bound: 4096 entries do not trim, the 4097th drops the
    oldest by expiry and leaves 4096 (off-by-one boundary).
B3  429 Retry-After: a missing header sleeps the 1s default and a huge value
    is capped at 5s, while an empty/non-numeric value raises (G5).
B4  model_overrides_consensus with bool confidence True acts as 1.0.
B5  consensus_modifier with avg bool True acts as 1.0.
B6  A non-callable alert hook is tolerated (falls back to logging); a
    callable hook that raises is not (G7).
"""
from __future__ import annotations

import json
import threading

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
    "free_models": [],
}


class FakeResponse:
    def __init__(self, status_code=200, payload=None, headers=None):
        self.status_code = status_code
        self._payload = payload
        self.headers = headers or {}

    def json(self):
        return self._payload


@pytest.fixture(autouse=True)
def isolate_module_state():
    """Snapshot/restore the module's process-wide caches and streak."""
    saved_cache = dict(llm_eval._verdict_cache)
    saved_streak = llm_eval._FAIL_OPEN_STREAK
    saved_failures = dict(llm_eval._layer_failures)
    saved_skip = dict(llm_eval._layer_skip_until)
    saved_rot = dict(llm_eval._model_rotation_skip_until)
    llm_eval._verdict_cache.clear()
    llm_eval._FAIL_OPEN_STREAK = 0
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


@pytest.fixture
def ledger_file(tmp_path, monkeypatch):
    """Point the calibration ledger at a temp file and return a writer."""
    path = tmp_path / "cal.jsonl"
    monkeypatch.setattr(config, "LLM_CALIBRATION_FILE", str(path))

    def write(rows):
        path.write_text("".join(json.dumps(r) + "\n" for r in rows))
        return path

    return write


@pytest.fixture
def fake_post(monkeypatch):
    """Replace llm_eval.requests.post with a recorder returning a response."""
    def _install(response):
        calls = []

        def post(url, headers=None, json=None, timeout=None):
            calls.append({"url": url, "headers": headers, "json": json, "timeout": timeout})
            return response

        monkeypatch.setattr(llm_eval.requests, "post", post)
        monkeypatch.setattr(llm_eval, "_resolve_api_key", lambda env_key: "test-key")
        return calls

    return _install


class TestParseNonFiniteAndBoolean:
    def test_nan_probability_and_confidence_clamp_to_one(self):
        # G1
        nan_result = llm_eval._parse_llm_response(
            '{"probability_of_net_profit": NaN, "confidence_hold_to_expiry": 0.5}'
        )
        assert nan_result["probability_of_net_profit"] == 1.0
        nan_conf = llm_eval._parse_llm_response(
            '{"probability_of_net_profit": 0.5, "confidence_hold_to_expiry": NaN}'
        )
        assert nan_conf["confidence_hold_to_expiry"] == 1.0

    @pytest.mark.parametrize(
        "json_bool, expected",
        [("true", 1.0), ("false", 0.0)],
        ids=["true", "false"],
    )
    def test_boolean_probability_is_coerced_to_one_or_zero(self, json_bool, expected):
        # B1 (JSON literals, not Python bools)
        parsed = llm_eval._parse_llm_response(
            '{"probability_of_net_profit": %s, "confidence_hold_to_expiry": 0.5}' % json_bool
        )
        assert parsed["probability_of_net_profit"] == expected


class TestCalibrationCorruptRows:
    @pytest.mark.parametrize(
        "row, exc",
        [
            ({"llm_prob": 0.5}, KeyError),                    # missing outcome_won
            ({"llm_prob": "abc", "outcome_won": True}, ValueError),
            ({"llm_prob": None, "outcome_won": True}, TypeError),
        ],
        ids=["missing_outcome_won", "non_numeric_prob", "null_prob"],
    )
    def test_calibration_report_raises_on_a_single_corrupt_row(self, ledger_file, row, exc):
        # G2
        ledger_file([row])
        with pytest.raises(exc):
            llm_eval.calibration_report(min_n=1)

    def test_calibration_beats_chance_propagates_on_corrupt_row(self, ledger_file):
        # G2 through the gate consumer
        ledger_file([{"llm_prob": 0.5}])
        with pytest.raises(KeyError):
            llm_eval.calibration_beats_chance(min_n=1)

    def test_calibration_class_report_raises_on_non_numeric_prob(self, ledger_file):
        # G2
        ledger_file([{"candidate_class": "x", "llm_prob": "abc", "outcome_won": True}])
        with pytest.raises(ValueError):
            llm_eval.calibration_class_report(min_n=1)


class TestConsensusModifierNaNAndBadConfig:
    def test_nan_layer_probability_yields_zero_spread_and_not_low_information(self):
        # G3
        result = llm_eval.consensus_modifier(0.5, layer_probs=[0.5, float("nan")])
        assert result["spread"] == 0.0
        assert result["low_information"] is False

    @pytest.mark.parametrize(
        "call",
        [
            lambda: llm_eval.consensus_modifier(0.5, layer_probs=[0.5], gain="abc"),
            lambda: llm_eval.consensus_modifier(0.5, layer_probs=[0.5], spread_max="abc"),
            lambda: llm_eval.model_overrides_consensus(0.95, threshold="abc"),
        ],
        ids=["modifier_gain", "modifier_spread_max", "override_threshold"],
    )
    def test_non_numeric_config_values_raise_valueerror(self, call):
        # G4
        with pytest.raises(ValueError):
            call()


class TestCallLayerMalformedResponses:
    @pytest.mark.parametrize(
        "payload",
        [[[1, 2, 3]], "hello", None],
        ids=["json_list", "json_string", "json_null"],
    )
    def test_200_non_object_json_body_raises_attribute_error(self, fake_post, payload):
        # G5
        fake_post(FakeResponse(200, payload=payload))
        with pytest.raises(AttributeError):
            llm_eval._call_layer(LAYER, [], None)

    @pytest.mark.parametrize("retry_after", ["", "abc"], ids=["empty", "non_numeric"])
    def test_429_malformed_retry_after_raises_valueerror(self, fake_post, retry_after):
        # G5
        fake_post(FakeResponse(429, headers={"Retry-After": retry_after}))
        with pytest.raises(ValueError):
            llm_eval._call_layer(LAYER, [], None)

    def test_429_missing_retry_after_sleeps_one_second_default(self, fake_post, monkeypatch):
        # B3
        slept = []
        monkeypatch.setattr("time.sleep", slept.append)
        fake_post(FakeResponse(429, headers={}))
        assert llm_eval._call_layer(LAYER, [], None) is None
        assert slept == [1.0]

    def test_429_huge_retry_after_is_capped_at_five_seconds(self, fake_post, monkeypatch):
        # B3
        slept = []
        monkeypatch.setattr("time.sleep", slept.append)
        fake_post(FakeResponse(429, headers={"Retry-After": "3600"}))
        assert llm_eval._call_layer(LAYER, [], None) is None
        assert slept == [5.0]


class TestShouldBlockTradeMalformedResult:
    def test_missing_probability_key_raises_keyerror(self, monkeypatch):
        # G6
        monkeypatch.setattr(
            llm_eval, "evaluate_trade", lambda signal_info: {"confidence_hold_to_expiry": 0.9}
        )
        with pytest.raises(KeyError):
            llm_eval.should_block_trade({"ticker": "X"})

    def test_missing_confidence_defaults_zero_and_blocks(self, monkeypatch):
        # G6 asymmetry: missing confidence is defaulted, not crashed on
        monkeypatch.setattr(
            llm_eval,
            "evaluate_trade",
            lambda signal_info: {"probability_of_net_profit": 0.9},
        )
        blocked, result = llm_eval.should_block_trade({"ticker": "X"})
        assert blocked is True
        # The 0.0 default is used for the test only; it is not written back,
        # so the returned result lacks the key (pinning the asymmetry).
        assert result["probability_of_net_profit"] == 0.9
        assert "confidence_hold_to_expiry" not in result

    def test_min_probability_none_raises_typeerror(self, monkeypatch):
        # G6
        monkeypatch.setattr(
            llm_eval,
            "evaluate_trade",
            lambda signal_info: {"probability_of_net_profit": 0.9,
                                "confidence_hold_to_expiry": 0.9},
        )
        with pytest.raises(TypeError):
            llm_eval.should_block_trade({"ticker": "X"}, min_probability=None)

    def test_alert_hook_raising_propagates_runtime_error(self, monkeypatch):
        # G7
        def boom(streak):
            raise RuntimeError("hook boom")

        monkeypatch.setattr(llm_eval, "FAIL_OPEN_ALERT_HOOK", boom)
        monkeypatch.setattr(config, "LLM_EVAL_FAIL_OPEN", True)
        monkeypatch.setattr(config, "LLM_FAIL_OPEN_ALERT_STREAK", 1)
        monkeypatch.setattr(llm_eval, "evaluate_trade", lambda signal_info: None)
        with pytest.raises(RuntimeError):
            llm_eval.should_block_trade({"ticker": "X"})

    def test_non_callable_alert_hook_is_tolerated(self, monkeypatch):
        # B6
        monkeypatch.setattr(llm_eval, "FAIL_OPEN_ALERT_HOOK", "not callable")
        monkeypatch.setattr(config, "LLM_EVAL_FAIL_OPEN", True)
        monkeypatch.setattr(config, "LLM_FAIL_OPEN_ALERT_STREAK", 1)
        monkeypatch.setattr(llm_eval, "evaluate_trade", lambda signal_info: None)
        blocked, result = llm_eval.should_block_trade({"ticker": "X"})
        assert blocked is False
        assert result is None


class TestRecordOutcomeNonSerializableTs:
    def test_non_serializable_ts_raises_typeerror(self, ledger_file):
        # G8
        with pytest.raises(TypeError):
            llm_eval.record_outcome("T", 0.5, 0.5, True, ts=object())


class TestVerdictCacheMutationAndConcurrency:
    def test_cached_verdict_mutated_by_should_block_leaks_extra_keys(self, monkeypatch):
        # G9
        monkeypatch.setattr(
            llm_eval,
            "_evaluate_trade_uncached",
            lambda signal_info: {"probability_of_net_profit": 0.9,
                                "confidence_hold_to_expiry": 0.8,
                                "reasoning": "r", "layer": "nvidia_bolt", "model": "m1"},
        )
        signal_info = {"ticker": "KXBTC15M-TEST", "side": "YES", "entry_price": 80}
        llm_eval.should_block_trade(signal_info, repo_win_prob=0.99)
        direct = llm_eval.evaluate_trade(signal_info)
        assert "repo_win_prob" in direct
        assert "prob_tested" in direct
        assert direct["repo_win_prob"] == 0.99

    def test_concurrent_same_key_single_cache_entry(self, monkeypatch):
        # G10 concurrency: all workers hit one cache entry, results equal
        barrier = threading.Barrier(8)
        def slow_uncached(signal_info):
            return {"probability_of_net_profit": 0.7,
                    "confidence_hold_to_expiry": 0.6,
                    "reasoning": "r", "layer": "nvidia_bolt", "model": "m1"}

        monkeypatch.setattr(llm_eval, "_evaluate_trade_uncached", slow_uncached)
        signal_info = {"ticker": "KXBTC15M-CONC", "side": "YES", "entry_price": 70}
        results = []
        lock = threading.Lock()

        def worker():
            barrier.wait()
            result = llm_eval.evaluate_trade(signal_info)
            with lock:
                results.append(result)

        threads = [threading.Thread(target=worker) for _ in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=10)
        assert len(results) == 8
        assert all(r == results[0] for r in results)
        assert len(llm_eval._verdict_cache) == 1

    def test_verdict_cache_trim_boundary_4096_4097(self, monkeypatch):
        # B2 off-by-one boundary: no trim at 4096, one drop at 4097
        clock = {"t": 1000.0}
        monkeypatch.setattr(llm_eval.time, "time", lambda: clock["t"])
        monkeypatch.setattr(
            llm_eval,
            "_evaluate_trade_uncached",
            lambda signal_info: {"probability_of_net_profit": 0.5,
                                "confidence_hold_to_expiry": 0.5},
        )
        for i in range(4096):
            llm_eval.evaluate_trade({"ticker": f"T{i}", "side": "YES", "entry_price": 50})
        assert len(llm_eval._verdict_cache) == 4096
        clock["t"] = 2000.0
        llm_eval.evaluate_trade({"ticker": "T4096", "side": "YES", "entry_price": 50})
        assert len(llm_eval._verdict_cache) == 4096
        assert ("T0", "YES", 50) not in llm_eval._verdict_cache
        assert ("T4096", "YES", 50) in llm_eval._verdict_cache


class TestBoolCoercion:
    def test_model_overrides_bool_true_acts_as_one(self):
        # B4
        assert llm_eval.model_overrides_consensus(True) is True

    def test_consensus_modifier_bool_avg_true_acts_as_one(self):
        # B5
        result = llm_eval.consensus_modifier(True, layer_probs=[0.5])
        assert result["avg_prob"] == 1.0
        assert result["modifier"] == 0.5