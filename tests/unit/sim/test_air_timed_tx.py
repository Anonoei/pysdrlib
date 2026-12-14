"""A simulated radio in an air transmits at a time of its clock (`start_tx(at=)`) and can measure its own loopback"""
import numpy as np
import pytest

import pysdrlib
from pysdrlib import err
from pysdrlib.air import Air


def open_sim(tmp_path, latency=0.02, **kw):
    air = Air("timed", str(tmp_path), latency=latency, poll=0.001, lead=0.005)
    sdr = pysdrlib.device("sim", air=air, transmit=True, realtime=True, noise=-90, tones=(), **kw)
    sdr.open()
    sdr.initialize(freq=915e6, rate=1e6)
    return sdr


def test_a_sim_in_an_air_has_timed_streams(tmp_path):
    sdr = open_sim(tmp_path)
    try:
        assert sdr.caps.timed_tx and sdr.caps.timed_start and sdr.caps.hardware_time
        with pytest.raises(err.InvalidValue):
            sdr.start_tx(at=sdr.get_time() - 1)
    finally:
        sdr.close()


def test_a_sim_without_transmit_or_the_samples_clock_has_no_timed_tx(tmp_path):
    air = Air("timed2", str(tmp_path))
    for kw in ({"transmit": False, "realtime": True}, {"transmit": True, "realtime": False}):
        sdr = pysdrlib.device("sim", air=air, **kw)
        sdr.open()
        try:
            assert not sdr.caps.timed_tx
        finally:
            sdr.close()


def test_the_burst_is_heard_where_the_time_put_it(tmp_path):
    sdr = open_sim(tmp_path, latency=0.02)
    try:
        out = sdr.measure_tx_rx_latency(burst_seconds=0.002, repeat=2)
        assert out["seconds"] == pytest.approx(0.02, abs=2e-4)   # the air's latency is the delay a loopback has
        assert out["spread"] < 1e-4
        assert sdr.caps.tx_rx_latency_measured
    finally:
        sdr.close()



def test_timed_shots_repeat_to_the_sample(tmp_path):
    sdr = open_sim(tmp_path, latency=0.02)
    try:
        out = sdr.measure_tx_rx_latency(repeat=3)
        assert max(out["runs"]) - min(out["runs"]) < 1e-6   # (untimed, the delay moves by blocks from shot to shot)
        again = sdr.measure_tx_rx_latency(repeat=1)
        assert again["seconds"] == pytest.approx(out["seconds"], abs=1e-6)
    finally:
        sdr.close()


def test_the_airs_delay_adds_to_the_latency(tmp_path):
    air = Air("timed3", str(tmp_path), latency=0.02, poll=0.001, lead=0.005, delay=20e-6)
    sdr = pysdrlib.device("sim", air=air, transmit=True, realtime=True, noise=-90, tones=())
    sdr.open()
    sdr.initialize(freq=915e6, rate=1e6)
    try:
        out = sdr.measure_tx_rx_latency(repeat=2)
        assert out["seconds"] == pytest.approx(0.02 + 20e-6, abs=2e-6)
    finally:
        sdr.close()


def test_a_transmitting_sim_in_an_air_has_the_airs_nominal_latency(tmp_path):
    from pysdrlib.air import Air
    air = Air("nominal", directory=str(tmp_path), latency=0.25)
    tx = pysdrlib.device("sim", transmit=True)
    tx.open(air=air)
    try:
        assert tx.caps.tx_rx_latency == 0.25 and not tx.caps.tx_rx_latency_measured
    finally:
        tx.close()


def test_a_burst_written_after_its_time_is_late(tmp_path):
    import time
    sdr = open_sim(tmp_path)
    try:
        sdr.start_tx(at=sdr.get_time() + 0.03)
        time.sleep(0.15)   # the time has passed (a host too busy to write the burst)
        with pytest.raises(err.Late):
            sdr.write(np.zeros(1000, np.complex64))
            sdr.stop_tx(drain=True)   # (with a transmit queue, the radio says so here)
    finally:
        sdr.close()
