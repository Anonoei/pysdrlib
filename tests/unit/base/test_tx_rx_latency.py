"""`Device.measure_tx_rx_latency`: a burst sent at a time and found in what is received"""
import types

import numpy as np
import pytest

from pysdrlib import err
from pysdrlib.base import loopback as capture
from pysdrlib.base.caps import Capabilities, from_json, without_tx

RATE = 1e6


class Loop:
    """A radio whose transmitter is wired to its receiver, `delay` samples later, on a clock that starts at 100 s"""
    NAME = "loop"

    def __init__(self, delay=37.25, wired=True, drop=False):
        self.caps = Capabilities("loop", timed_tx=True, timed_start=True, full_duplex=True, hardware_time=True)
        self.state = {"rx": False, "tx": False}
        self.rx_channels, self.tx_channels = (0,), (0,)
        self.delay, self.wired, self.drop = delay, wired, drop
        self.rx_at = self.tx_at = self.burst = None

    def get_time(self): return 100.0
    def get_rx_sample_rate(self, ch=0): return RATE
    def get_tx_sample_rate(self, ch=0): return RATE
    def get_rx_freq(self, ch=0): return 915e6
    def start_rx(self, at=None): self.rx_at, self.state["rx"] = at, True
    def stop_rx(self): self.state["rx"] = False
    def start_tx(self, at=None): self.tx_at, self.state["tx"] = at, True
    def stop_tx(self, drain=False): self.state["tx"] = False
    def write(self, x, timeout=None): self.burst = x

    def read(self, count, timeout=None, meta=True):
        rng = np.random.default_rng(5)
        x = (0.01 * (rng.standard_normal(count) + 1j * rng.standard_normal(count))).astype(np.complex64)
        if self.wired:
            at = (self.tx_at - self.rx_at) * RATE + self.delay
            whole, frac = int(np.floor(at)), at - np.floor(at)
            # a fractional delay by linear interpolation of the burst
            b = self.burst
            x[whole:whole + len(b)] += (1 - frac) * b
            x[whole + 1:whole + 1 + len(b)] += frac * b
        gaps = [(10, 5)] if self.drop else []
        return x, types.SimpleNamespace(hw_time=self.rx_at, gaps=gaps)


def test_the_delay_is_found_to_a_fraction_of_a_sample():
    dev = Loop(delay=37.25)
    out = capture.measure_tx_rx_latency(dev, 0.002, 3, 5.0)
    assert out["samples"] == pytest.approx(37.25, abs=0.3)
    assert out["spread"] < 1e-9 and len(out["runs"]) == 3 and out["peak_db"] > 18
    assert dev.caps.tx_rx_latency == pytest.approx(out["seconds"]) and dev.caps.tx_rx_latency_measured
    assert dev.tx_at > dev.rx_at > dev.get_time()


def test_a_burst_that_is_not_heard_is_said():
    with pytest.raises(err.NotSupported, match="connect the transmitter"):
        capture.measure_tx_rx_latency(Loop(wired=False), 0.002, 1, 5.0)


def test_lost_samples_fail_the_run():
    with pytest.raises(err.Dropped):
        capture.measure_tx_rx_latency(Loop(drop=True), 0.002, 1, 5.0)


def test_a_radio_without_timed_streams_cannot(sdr, spec):
    if sdr.caps.timed_tx:
        return
    with pytest.raises(err.NotSupported):
        sdr.measure_tx_rx_latency()


def test_the_caps_field_travels():
    c = Capabilities("loop", tx_rx_latency=1e-4, tx_rx_latency_measured=True, timed_tx=True)
    back = from_json(c.json())
    assert back.tx_rx_latency_measured and back.tx_rx_latency == 1e-4
    assert not without_tx(c).tx_rx_latency_measured
