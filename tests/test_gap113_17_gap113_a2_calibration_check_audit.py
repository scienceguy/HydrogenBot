#!/usr/bin/env python3
"""
GAP113-17: tools/a2_calibration_check.py deep edge audit (third pass).

Existing suites covered by prior passes:
  * test_gap53_16_gap53_a2_calibration_check.py - math (logit/sigmoid/platt_apply
    boundaries with a>0, brier/logloss/bootstrap_paired formulas, platt_fit
    recovery/b_min/determinism, CLI end-to-end at n=20 holdout=5 and the n=12
    dedupe case, empty-input nan documented gaps, too-few/all-unsettled exit 0)
  * test_gap106_09_gap106_a2_calibration_check_audit.py - NaN/-inf-clamped logit
    and sigmoid, platt_apply with NaN a/b/p, platt_fit all-wins/all-losses/n=1,
    bootstrap n=1 and mismatched lengths, brier/logloss mismatched lengths,
    invalid JSON / empty rejects / relative --shadow, dedupe same-timestamp ties,
    output schema field completeness.

New coverage in THIS file (not restated from either suite):
  A. platt_apply with a=0 (constant sigmoid(b) in p) and a<0 (decreasing/inverted
     in p). The monotone test in gap53_16 uses a=2.0 and a=1.0 only, and
     gap106_09's platt_apply class uses NaN a/b/p only - no non-positive a.
  B. main() with a parseable but INCOMPLETE shadow record: when the latest
     SETTLED observation for a (slug, side) omits side_prob, entry_c or pnl_c the
     direct indexing raises KeyError uncaught and NO output file is written
     (the code defensively uses .get() only for fee_c). Also a JSON object with
     no "rejects" key raises KeyError('rejects') before any output. gap106_09
     always supplies every key via its _bet helper and never removes one.
  C. The holdout>=5 print boundary: for n=16 (holdout 4) the per-split HOLDOUT
     section prints but the trailing "HOLDOUT Brier(Platt)-Brier(raw) =" summary
     line is suppressed; for n=17 (holdout 5) it prints. gap53_16's n=12 case
     runs the suppressed path but never asserts either side of the boundary.
  D. logit with +inf/-inf clamps to the same finite CLIP bounds as NaN (gap106_09
     covers NaN but not the signed infinities).

Pure/mocked fixtures, no live network/keys/services, ASCII only.
"""

import json
import math
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
TOOLS_DIR = REPO / "tools"
sys.path.insert(0, str(TOOLS_DIR))

import a2_calibration_check as acc  # noqa: E402


def _bet(i, ts=None, won=True, prob=0.5, entry_c=50, fee_c=0, pnl_c=1):
    """One shadow observation matching the tool's expected keys."""
    return {
        "slug": f"m{i}",
        "side": "yes",
        "ts": 1000 + i if ts is None else ts,
        "side_prob": prob,
        "entry_c": entry_c,
        "won": won,
        "fee_c": fee_c,
        "pnl_c": pnl_c,
    }


def _shadow(tmp_path, name, obs):
    path = tmp_path / name
    path.write_text(json.dumps({"rejects": obs}), encoding="utf-8")
    return path


def _run_argv(argv):
    old_argv = sys.argv
    sys.argv = ["prog"] + argv
    try:
        return acc.main()
    finally:
        sys.argv = old_argv


def _run_main(tmp_path, name, obs):
    shadow = _shadow(tmp_path, name, obs)
    out = tmp_path / f"{name}.result.json"
    rc = _run_argv(["--shadow", str(shadow), "--out", str(out)])
    return rc, out


def _run_main_capture(tmp_path, name, obs):
    """Like _run_main but returns (rc, out, stdout)."""
    import io
    import contextlib

    shadow = _shadow(tmp_path, name, obs)
    out = tmp_path / f"{name}.result.json"
    old_argv = sys.argv
    sys.argv = ["prog", "--shadow", str(shadow), "--out", str(out)]
    buf = io.StringIO()
    try:
        with contextlib.redirect_stdout(buf):
            rc = acc.main()
    finally:
        sys.argv = old_argv
    return rc, out, buf.getvalue()


# ---------------------------------------------------------------------------
# A. platt_apply with non-positive a (constant / inverted), not covered by the
#    a>0-only monotone test in gap53_16 nor the NaN-only class in gap106_09.
# ---------------------------------------------------------------------------


class TestPlattApplyNonPositiveA:
    def test_platt_apply_zero_a_is_constant_in_p(self):
        # a=0: sigmoid(0*logit(p)+b) = sigmoid(b) for every p, clipped to range.
        b = 0.5
        outs = [acc.platt_apply(p, 0.0, b) for p in (0.01, 0.1, 0.5, 0.9, 0.99)]
        expected = min(acc.OUT_HI, max(acc.OUT_LO, acc.sigmoid(b)))
        assert all(o == pytest.approx(expected, abs=1e-12) for o in outs)
        assert len(set(outs)) == 1

    def test_platt_apply_negative_a_is_decreasing_and_inverted(self):
        # a=-1, b=0: sigmoid(-logit(p)) = 1-p (away from the 1e-6/30 clamps),
        # so the map is strictly decreasing in p - the inverse of the a>0 case.
        vals = [acc.platt_apply(p, -1.0, 0.0) for p in (0.1, 0.5, 0.9)]
        assert vals[0] > vals[1] > vals[2]
        for p, v in zip((0.1, 0.5, 0.9), vals):
            assert v == pytest.approx(1.0 - p, abs=1e-9)

    def test_platt_apply_zero_a_equals_sigmoid_of_b_clipped(self):
        # Ties the constant case to the primitive so a future refactor that
        # stops applying sigmoid at all cannot pass by coincidence.
        assert acc.platt_apply(0.37, 0.0, -1.25) == pytest.approx(
            min(acc.OUT_HI, max(acc.OUT_LO, acc.sigmoid(-1.25))), abs=1e-12
        )


# ---------------------------------------------------------------------------
# B. main() on a parseable but incomplete shadow record: uncaught KeyError on
#    the latest settled observation, no output file. gap106_09's _bet always
#    supplies every key and never removes one.
# ---------------------------------------------------------------------------


class TestMainIncompleteRecordRaises:
    @pytest.mark.parametrize("missing", ["side_prob", "entry_c", "pnl_c"])
    def test_main_missing_required_key_on_latest_settled_raises_and_writes_nothing(
        self, tmp_path, capsys, missing
    ):
        # 12 bets; drop the key from the LATEST settled observation (bet 11).
        # The dedupe picks it as latest and indexes it directly, so the KeyError
        # fires before the n<10 guard and before any output write.
        obs = [_bet(i) for i in range(12)]
        obs[11].pop(missing)
        shadow = _shadow(tmp_path, "incomplete.json", obs)
        out = tmp_path / "incomplete.result.json"
        with pytest.raises(KeyError, match=missing):
            _run_argv(["--shadow", str(shadow), "--out", str(out)])
        assert not out.exists(), "no output file may be written on the KeyError path"
        # The KeyError fires during dedupe (before the report header at line ~159),
        # so nothing is printed: the tool does not degrade gracefully.
        assert capsys.readouterr().out == ""

    def test_main_missing_rejects_key_raises_before_output(self, tmp_path, capsys):
        shadow = tmp_path / "norejects.json"
        shadow.write_text(json.dumps({"not_rejects": [_bet(i) for i in range(12)]}),
                          encoding="utf-8")
        out = tmp_path / "norejects.result.json"
        with pytest.raises(KeyError, match="rejects"):
            _run_argv(["--shadow", str(shadow), "--out", str(out)])
        assert not out.exists()
        # KeyError('rejects') fires at the data["rejects"] access, before the
        # report header, so stdout is empty and no partial output exists.
        assert capsys.readouterr().out == ""


# ---------------------------------------------------------------------------
# C. The holdout>=5 print boundary (off-by-one / BVA on an unasserted branch).
#    gap53_16's n=12 runs the suppressed path but asserts neither side.
# ---------------------------------------------------------------------------


class TestMainHoldoutPrintBoundary:
    def test_holdout_four_suppresses_summary_line_but_prints_split(self, tmp_path, capsys):
        # n=16: n_train=int(0.7*16)=11, holdout=16-12=4 (<5).
        rc, out, stdout = _run_main_capture(tmp_path, "h16.json",
                                           [_bet(i) for i in range(16)])
        assert rc == 0
        assert out.exists()
        data = json.loads(out.read_text(encoding="utf-8"))
        assert data["split_sizes"] == {"train_n": 11, "holdout_n": 4, "gap_n": 1}
        assert isinstance(data["holdout"], dict) and data["holdout"]["n"] == 4
        # Per-split HOLDOUT metrics still print...
        assert "HOLDOUT (Platt train-fit)" in stdout
        # ...but the >=5-only summary Brier-gap line does not.
        assert "HOLDOUT Brier(Platt)-Brier(raw) =" not in stdout

    def test_holdout_five_prints_summary_line(self, tmp_path, capsys):
        # n=17: n_train=int(0.7*17)=11, holdout=17-12=5 (>=5).
        rc, out, stdout = _run_main_capture(tmp_path, "h17.json",
                                           [_bet(i) for i in range(17)])
        assert rc == 0
        data = json.loads(out.read_text(encoding="utf-8"))
        assert data["split_sizes"] == {"train_n": 11, "holdout_n": 5, "gap_n": 1}
        assert isinstance(data["holdout"], dict) and data["holdout"]["n"] == 5
        assert "HOLDOUT (Platt train-fit)" in stdout
        assert "HOLDOUT Brier(Platt)-Brier(raw) =" in stdout


# ---------------------------------------------------------------------------
# D. logit with signed infinities clamps to the same finite CLIP bounds as NaN.
# ---------------------------------------------------------------------------


class TestLogitSignedInfinities:
    def test_logit_positive_infinity_clamps_to_high_bound(self):
        assert acc.logit(float("inf")) == acc.logit(1.0 - acc.CLIP)

    def test_logit_negative_infinity_clamps_to_low_bound(self):
        assert acc.logit(float("-inf")) == acc.logit(acc.CLIP)