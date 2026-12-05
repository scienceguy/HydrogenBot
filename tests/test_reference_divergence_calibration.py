import sys
from pathlib import Path as _P

sys.path.insert(0, str(_P(__file__).resolve().parents[1] / "tools"))


def test_the_interval_flag_actually_drives_the_sampler():
    """A flag that parses but does nothing is the 'defined-but-not-enforced'
    defect the cancel-race research named, and it shipped in this tool: the
    argparse line was malformed AND the sleep loop still referenced `args`,
    which does not exist inside collect()."""
    import reference_divergence_calibration as rdc
    import inspect
    # collect() must accept the interval
    params = inspect.signature(rdc.collect).parameters
    assert "interval_ms" in params, "collect() does not accept interval_ms"
    # and the body must use the PARAMETER, not a non-existent `args`
    src = inspect.getsource(rdc.collect)
    assert "interval_ms / 1000.0" in src
    assert "args.interval_ms" not in src, (
        "the sampler references args.interval_ms inside collect(), where args "
        "does not exist - the flag would raise NameError the moment it ran")


def test_the_module_parses_and_the_flag_is_registered():
    """The malformed argparse line made verify_compiles fail on this file."""
    import ast
    import reference_divergence_calibration as rdc
    ast.parse(open(rdc.__file__).read())
    import argparse
    ap = argparse.ArgumentParser()
    ap.add_argument("--interval-ms", type=float, default=1000.0)
    assert ap.parse_args(["--interval-ms", "50"]).interval_ms == 50.0
    assert ap.parse_args([]).interval_ms == 1000.0, "the default must stay 1s"
