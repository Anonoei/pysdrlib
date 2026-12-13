"""sweep(like=): a channel swept as another is received"""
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
