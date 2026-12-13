"""Device.stimulate: a burst transmitted and what comes back received, on one start"""
import numpy as np
import pytest

import pysdrlib
from pysdrlib import err


@pytest.fixture
def sdr():
    with pysdrlib.open("sim", transmit=True, realtime=False) as dev:
        dev.initialize(freq=100e6, rate=1e6)
        yield dev


def test_a_burst_goes_out_and_the_receive_covers_it(sdr):
    burst = np.full(20_000, 0.5 + 0j, np.complex64)
    x, meta = sdr.stimulate(burst, tail=0.005)
    assert len(x) >= len(burst) and meta.count == len(x) and not sdr.state["tx"] and not sdr.state["rx"]


def test_it_receives_again_after_when_it_was(sdr):
    sdr.start_rx()
    sdr.stimulate(np.zeros(1000, np.complex64))
    assert sdr.state["rx"]
    sdr.stop_rx()
    sdr.stimulate(np.zeros(1000, np.complex64), restore=True)
    assert not sdr.state["rx"]   # (it was not receiving before)
    sdr.start_rx()
    sdr.stimulate(np.zeros(1000, np.complex64), restore=False)
    assert not sdr.state["rx"]


def test_the_transmit_rate_is_the_receive_rate_and_the_quality_is_quiet_unless_clean(sdr):
    sdr.stimulate(np.zeros(1000, np.complex64))
    assert sdr.get_tx_sample_rate(0) == sdr.get_rx_sample_rate() and sdr.get_tx_quality() == "quiet"
    sdr.stimulate(np.zeros(1000, np.complex64), clean=True)
    assert sdr.get_tx_quality() == "clean"


def test_a_receiver_or_a_radio_already_transmitting_refuses():
    with pysdrlib.open("sim", realtime=False) as rx_only:
        rx_only.initialize(freq=100e6, rate=1e6)
        with pytest.raises(err.NotSupported):
            rx_only.stimulate(np.zeros(100, np.complex64))
    with pysdrlib.open("sim", transmit=True, realtime=False) as dev:
        dev.initialize(freq=100e6, rate=1e6)
        dev.start_tx()
        try:
            with pytest.raises(err.Busy):
                dev.stimulate(np.zeros(100, np.complex64))
        finally:
            dev.stop_tx()
