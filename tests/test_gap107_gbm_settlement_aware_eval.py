"""Schema pin for experiments/sigma_settlement_gbm_eval.json (GAP107-GBM).

The eval artifact is a pure data file; this test never touches the tape, the
network, or /tmp scratch. Invalid cases use in-memory fixtures.
"""
import json
import math
import pathlib

import pytest

ARTIFACT = pathlib.Path(__file__).resolve().parents[1] / "experiments" / "sigma_settlement_gbm_eval.json"

TOP_LEVEL_REQUIRED = (
    "venues",
    "variant",
    "n",
    "mean",
    "se",
    "seeds",
    "manifest_sha256",
    "expiry_match_mode",
)
VARIANT_REQUIRED = ("variant", "n", "mean", "se", "seeds")


def _assert_ascii(obj, path="$"):
    if isinstance(obj, str):
        assert obj.isascii(), f"non-ASCII string at {path}"
    elif isinstance(obj, dict):
        for key, value in obj.items():
            _assert_ascii(key, f"{path}.<key>")
            _assert_ascii(value, f"{path}.{key}")
    elif isinstance(obj, list):
        for index, value in enumerate(obj):
            _assert_ascii(value, f"{path}[{index}]")


def _assert_variant(variant, label):
    assert isinstance(variant, dict), f"{label}: variant must be an object"
    for key in VARIANT_REQUIRED:
        assert key in variant, f"{label}: missing {key!r}"
    assert isinstance(variant["n"], int) and not isinstance(variant["n"], bool)
    assert variant["n"] > 0, f"{label}: n must be positive"
    for key in ("mean", "se"):
        value = variant[key]
        assert isinstance(value, (int, float)) and not isinstance(value, bool)
        assert math.isfinite(value), f"{label}: {key} must be finite"
    assert variant["se"] >= 0.0, f"{label}: se must be non-negative"
    assert isinstance(variant["seeds"], list) and variant["seeds"], f"{label}: seeds must be a non-empty list"
    assert all(isinstance(seed, int) and not isinstance(seed, bool) for seed in variant["seeds"])


def _valid_fixture():
    return {
        "venues": ["kalshi"],
        "variant": "settlement_aware_asian_gbm",
        "n": 128,
        "mean": 0.0413,
        "se": 0.000166,
        "seeds": [101, 202, 303],
        "manifest_sha256": "a85adc6439594b80fdb014693ed241a5b5ee90204047fb8bb1c779a15a7bddf9",
        "expiry_match_mode": "strict",
        "variants": [
            {
                "variant": "settlement_aware_asian_gbm",
                "n": 128,
                "mean": 0.0413,
                "se": 0.000166,
                "seeds": [101, 202, 303],
            },
            {
                "variant": "terminal_spot_gbm",
                "n": 128,
                "mean": 0.0432,
                "se": 0.000135,
                "seeds": [101, 202, 303],
            },
        ],
    }


def _validate(artifact):
    _assert_ascii(artifact)
    for key in TOP_LEVEL_REQUIRED:
        assert key in artifact, f"missing top-level {key!r}"
    assert isinstance(artifact["venues"], list) and artifact["venues"]
    assert all(isinstance(v, str) and v for v in artifact["venues"])
    assert artifact["expiry_match_mode"] == "strict"
    assert isinstance(artifact["n"], int) and not isinstance(artifact["n"], bool)
    assert artifact["n"] > 0
    assert isinstance(artifact["mean"], (int, float)) and not isinstance(artifact["mean"], bool)
    assert math.isfinite(artifact["mean"])
    assert isinstance(artifact["se"], (int, float)) and not isinstance(artifact["se"], bool)
    assert math.isfinite(artifact["se"])
    assert artifact["se"] >= 0.0
    assert isinstance(artifact["seeds"], list) and artifact["seeds"]
    assert all(isinstance(seed, int) and not isinstance(seed, bool) for seed in artifact["seeds"])
    digest = artifact["manifest_sha256"]
    assert isinstance(digest, str) and len(digest) == 64
    int(digest, 16)
    variants = artifact.get("variants")
    assert isinstance(variants, list) and len(variants) >= 2
    for variant in variants:
        _assert_variant(variant, "variants[]")
    assert artifact["variant"] in {v["variant"] for v in variants}
    primary = next(v for v in variants if v["variant"] == artifact["variant"])
    assert primary["n"] == artifact["n"]
    assert primary["mean"] == artifact["mean"]
    assert primary["se"] == artifact["se"]
    assert primary["seeds"] == artifact["seeds"]
    assert len({tuple(v["seeds"]) for v in variants}) == 1, "variants must use identical seeds"


def test_schema_accepts_valid_fixture():
    _validate(_valid_fixture())


def test_artifact_schema_and_consistency():
    assert ARTIFACT.is_file(), "missing experiments/sigma_settlement_gbm_eval.json"
    with ARTIFACT.open(encoding="utf-8") as fh:
        artifact = json.load(fh)
    _validate(artifact)


@pytest.mark.parametrize(
    "mutate",
    [
        lambda d: d.pop("se"),
        lambda d: d.pop("seeds"),
        lambda d: d.__setitem__("expiry_match_mode", "asset_only"),
        lambda d: d.__setitem__("mean", float("nan")),
        lambda d: d.__setitem__("se", -0.1),
        lambda d: d.__setitem__("manifest_sha256", "xyz"),
        lambda d: d.__setitem__("venues", []),
    ],
)
def test_schema_rejects_invalid_fixtures(mutate):
    fixture = _valid_fixture()
    mutate(fixture)
    with pytest.raises(AssertionError):
        _validate(fixture)


def test_schema_rejects_non_ascii():
    fixture = _valid_fixture()
    fixture["note"] = "cafe\u0301"
    with pytest.raises(AssertionError):
        _validate(fixture)


def test_schema_rejects_mismatched_seeds():
    fixture = _valid_fixture()
    fixture["variants"][1]["seeds"] = [999]
    with pytest.raises(AssertionError):
        _validate(fixture)


def test_schema_rejects_primary_variant_mismatch():
    fixture = _valid_fixture()
    fixture["mean"] = 0.999
    with pytest.raises(AssertionError):
        _validate(fixture)