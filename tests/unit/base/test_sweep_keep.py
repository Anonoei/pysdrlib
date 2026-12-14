import numpy as np
import pytest

from pysdrlib import err, units
from pysdrlib.base import sweep as capture


class Fake:
    """A radio whose tile clips above `limit` dB of gain"""
    def __init__(self, gain, limit):
        self.gain, self.limit, self.sets = gain, limit, []

    def get_rx_gain_db(self, channel=0):
        return self.gain

    def set_rx_gain(self, g, channel=0, flush=False):
        self.gain = float(g.value if hasattr(g, "value") else g)
        self.sets.append(self.gain)

    def read(self, n, **kw):
        level = 1.0 if self.gain > self.limit else 0.1
        return np.full(n, level + 0j, np.complex64), None

    def tile(self):
        return self.read(1000)[0]


def run(dev, tiles, keep, monkeypatch):
    monkeypatch.setattr(capture, "_read_step", lambda d, *a: d.read(1000))
    out, x, m = [], dev.tile(), None
    for k in range(tiles):
        x, m = capture._unclipped(dev, dev.tile(), m, keep, k, {}, (1000, 1, 0, None, 0, 0.0, 0))
        out.append(dev.gain)
    return out


def test_a_clipping_tile_steps_the_gain_down_and_is_read_again(monkeypatch):
    dev = Fake(30.0, limit=25.0)
    monkeypatch.setattr(capture, "_read_step", lambda d, *a: d.read(1000))
    x, m = capture._unclipped(dev, dev.tile(), None, None, 0, {}, (1000, 1, 0, None, 0, 0.0, 0))
    assert dev.gain <= 25.0 and np.abs(x).max() < 1.0


def test_kept_gain_tries_a_step_up_every_so_many_tiles_and_keeps_it_when_it_does_not_clip(monkeypatch):
    keep = capture._keep_options({"step_db": 3.0, "up_every": 2}, {})
    dev = Fake(20.0, limit=24.0)
    gains = run(dev, 6, keep, monkeypatch)
    assert gains[:2] == [20.0, 20.0] or gains[1] == 23.0
    assert max(gains) <= 24.0 and gains[-1] >= 23.0       # up to where it clips, never left there
    dev = Fake(20.0, limit=20.5)
    assert set(run(dev, 6, keep, monkeypatch)) == {20.0}   # a try that clips is taken back


def test_keep_takes_true_or_known_options():
    assert capture._keep_options(None, {}) is None and capture._keep_options(True, {})["up_every"] >= 1
    with pytest.raises(err.InvalidValue):
        capture._keep_options({"nope": 1}, {})
    with pytest.raises(err.InvalidValue):
        capture._keep_options({"step_db": 0}, {})


def test_a_sweep_that_keeps_its_gain_runs_on_a_radio():
    import pysdrlib
    with pysdrlib.open("sim") as sdr:
        sdr.initialize(freq=100e6, rate=2e6)
        n = 0
        for f, x, m in sdr.sweep(99e6, 101e6, step=1e6, count=4096, meta=True, gain="auto", keep={"up_every": 2}, repeat=True):
            n += 1
            if n == 7:
                break
        assert n == 7 and m.gain_db is not None
