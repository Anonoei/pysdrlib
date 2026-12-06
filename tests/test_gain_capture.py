"""find_gain(capture=) and sweep(gain=)"""
import numpy as np
import pytest

import pysdrlib
from pysdrlib import clip_fraction, units

SIM = {"tones": [(100e3, -10)], "gain_ref": 30, "realtime": False}


def check(sdr):
    gain, x = sdr.find_gain(capture=5000)
    assert x.shape == (5000,) and gain == sdr.get_rx_gain() and clip_fraction(x) <= 1e-4
    assert np.abs(x).max() > 0.5   # not just any low gain


def test_the_capture_is_at_the_gain_returned():
    with pysdrlib.open("sim", **SIM) as sdr:
        sdr.initialize(freq=100e6, rate=1e6)
        check(sdr)
        assert not sdr.state["rx"]


def test_over_a_server():
    pytest.importorskip("zmq")
    from pysdrlib.remote import Server
    with Server("tcp://127.0.0.1:0", devices=["sim"], lease=30) as server:
        with pysdrlib.open(f"{server.endpoint}/sim", init_kwargs={**SIM, "realtime": True}) as sdr:
            sdr.initialize(freq=100e6, rate=1e6)
            check(sdr)


def test_sweep_says_each_steps_gain():
    with pysdrlib.open("sim", **SIM) as sdr:
        sdr.initialize(rate=1e6)
        auto = [m.gain_db for _, _, m in sdr.sweep([100e6, 101e6], count=1000, gain="auto", meta=True)]
        assert all(g is not None for g in auto)
        fixed = [m.gain_db for _, _, m in sdr.sweep([100e6], count=1000, gain=units.dB(20), meta=True)]
        assert fixed == [20]
