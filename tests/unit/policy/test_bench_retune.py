"""tools/bench_retune.py: it runs on the simulated radio, and finds a settling time in a level that moves"""
import sys

import numpy as np

from support.paths import ROOT

sys.path.insert(0, str(ROOT / "tools"))
import bench_retune  # noqa: E402


def test_it_runs_on_the_simulated_radio(capsys):
    assert bench_retune.main(["--sim", "--steps", "2"]) == 0
    out = capsys.readouterr().out
    assert "1 MHz" in out and "rate" in out


def test_settle_is_the_last_millisecond_off_its_final_level():
    rate = 1e6
    quiet, loud = np.full(5000, 0.1, np.complex64), np.full(1000, 1.0, np.complex64)
    x = np.concatenate([loud, quiet])
    assert abs(bench_retune.settle_ms(x, rate) - 1.0) < 0.01
    assert bench_retune.settle_ms(quiet, rate) is None
