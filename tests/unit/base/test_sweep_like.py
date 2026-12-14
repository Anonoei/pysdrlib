"""sweep(like=): a channel swept as another is received"""
import numpy as np
import pytest

import pysdrlib
from pysdrlib import units

SIM = dict(realtime=False, channels=2)


def test_the_swept_channel_takes_the_antenna_choice_and_gain_of_the_other():
    with pysdrlib.open("sim", **SIM) as sdr:
        sdr.initialize(freq=100e6, rate=1e6)
        sdr.set_rx_gain(units.dB(30), channel=0)
        sdr.set_rx_antenna("auto", 0)
        ((f, x, m),) = list(sdr.sweep([100e6], count=4096, channel=1, like=0, meta=True))
        assert sdr.is_rx_antenna_auto(1) and m.gain_db == sdr.get_rx_gain_db(channel=0)
        assert m.clip is not None and 0.0 <= m.clip <= 1.0 and m.overload is None


def test_a_named_port_is_the_same_port():
    with pysdrlib.open("sim", **SIM) as sdr:
        sdr.caps.antennas = {"rx": ["A", "B"], "tx": []}
        sdr._set_antenna = lambda *a, **k: None
        sdr.initialize(freq=100e6, rate=1e6)
        sdr.set_rx_antenna("B", 0)
        list(sdr.sweep([100e6], count=1024, channel=1, like=0))
        assert not sdr.is_rx_antenna_auto(1) and sdr.get_rx_antenna(1) == "B"


def test_every_step_with_meta_says_its_clip_share_before_the_offset_shift():
    with pysdrlib.open("sim", realtime=False, tones=[(100e3, 6)], noise=-100) as sdr:   # (a tone over full scale: it clips)
        sdr.initialize(freq=100e6, rate=1e6)
        ((_, _, m),) = list(sdr.sweep([100e6], count=4096, meta=True, offset=100e3))
        assert m.clip is not None and m.clip > 0.1
        assert list(sdr.sweep([100e6], count=1024))[0][1].shape == (1024,)


def test_sweep_find_gives_the_search_its_options():
    import pysdrlib
    with pysdrlib.open("sim") as sdr:
        sdr.initialize(freq=100e6, rate=1e6)
        seen = []
        real = sdr.find_gain
        sdr.find_gain = lambda **kw: (seen.append(kw), real(**kw))[1]
        list(sdr.sweep(100e6, 101e6, 1e6, count=4096, gain="auto-clip", find={"max_clip": 0.01, "headroom_db": 3}))
        assert seen and all(k["max_clip"] == 0.01 and k["headroom_db"] == 3 for k in seen)
        with pytest.raises(pysdrlib.err.InvalidValue):
            list(sdr.sweep(100e6, 101e6, 1e6, gain="auto", find={"nope": 1}))


class TestReduce:
    """sweep(reduce=, block=): a step's dwell is taken in blocks and made into something else as it goes"""

    def test_blocks_are_the_steps_samples_and_the_result_is_what_is_yielded(self):
        with pysdrlib.open("sim", realtime=False) as sdr:
            sdr.initialize(freq=100e6, rate=1e6)
            seen = []

            def power(blocks):
                total, n = 0.0, 0
                for b in blocks:
                    seen.append(len(b))
                    total += float(np.sum(np.abs(b) ** 2))
                    n += len(b)
                return total / n

            out = list(sdr.sweep([90e6, 91e6], count=10_000, block=4096, timeout=5, meta=True, reduce=power))
            assert [f for f, _, _ in out] == [90e6, 91e6]
            assert seen == [4096, 4096, 1808] * 2
            assert all(isinstance(p, float) and p > 0 and m.count == 10_000 for _, p, m in out)

    def test_it_agrees_with_one_array(self):
        with pysdrlib.open("sim", realtime=False) as sdr:
            sdr.initialize(freq=100e6, rate=1e6)
            sdr.set_tone(125e3)
            (_, whole), = sdr.sweep([50e6], count=8192, offset=100e3, timeout=5)
            (_, parts), = sdr.sweep([50e6], count=8192, block=1000, offset=100e3, timeout=5, reduce=lambda bs: np.concatenate(list(bs)))
            f = np.fft.fftfreq(8192, 1e-6)
            assert abs(f[np.argmax(np.abs(np.fft.fft(whole)))] - f[np.argmax(np.abs(np.fft.fft(parts)))]) < 500

    def test_block_without_reduce_is_refused(self):
        with pysdrlib.open("sim", realtime=False) as sdr:
            sdr.initialize(freq=100e6, rate=1e6)
            with pytest.raises(ValueError, match="reduce"):
                next(sdr.sweep([50e6], count=100, block=10))
            with pytest.raises(ValueError, match="block"):
                next(sdr.sweep([50e6], count=100, block=0, reduce=list))

    def test_a_step_is_judged_at_the_clip_level_asked_for(self):
        with pysdrlib.open("sim", realtime=False) as sdr:
            sdr.initialize(freq=100e6, rate=1e6)
            seen = []

            def look(blocks):
                x = np.concatenate(list(blocks))
                seen.append(float(np.max(np.abs(x.real))))
                return x

            # at a level of almost nothing every step clips: the gain is stepped down as far as it goes, reading again each time
            list(sdr.sweep([50e6], count=4096, block=1024, timeout=5, keep=True, find={"clip_level": 1e-3, "max_clip": 0.0}, reduce=look))
            assert len(seen) > 1
