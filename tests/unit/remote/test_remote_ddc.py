"""The software DDC's controls over a server: a radio's offset, notches, gain and filter, and taps hosted as devices of their
own"""
import dataclasses
import time

import numpy as np
import pytest

zmq = pytest.importorskip("zmq")

import pysdrlib
from pysdrlib import err
from pysdrlib.base.caps import Range
from pysdrlib.remote import Server
from pysdrlib.sim import Sim


@pytest.fixture
def server(monkeypatch):
    """A server of simulated radios that make 1-10 MS/s only: lower rates are the DDC's"""
    monkeypatch.setattr(Sim, "CAPS", dataclasses.replace(Sim.CAPS, rates=[Range(1e6, 10e6)], default_rate=2e6))
    with Server("tcp://127.0.0.1:0", devices=["sim"], lease=0) as s:
        yield s


@pytest.fixture
def sdr(server):
    host = server.endpoint.removeprefix("tcp://")
    sdr = pysdrlib.open(f"{host}/sim", init_kwargs={"tones": [(200e3, -20), (-300e3, -26), (20e3, -40)]})
    sdr.initialize(freq=100e6, rate=250e3)
    yield sdr
    if sdr.state["open"]:
        sdr.close()


def peak(y, rate):
    return np.fft.fftfreq(len(y), 1 / rate)[np.argmax(np.abs(np.fft.fft(y * np.hanning(len(y)))))]


class TestControls:
    def test_the_offset_moves_the_stream(self, sdr):
        sdr.start_rx()
        sdr.read(20000, timeout=5)
        assert sdr.get_rx_offset_range()[1] > 200e3
        assert sdr.set_rx_offset(200e3) == 200e3 and sdr.get_rx_freq() == 100.2e6
        sdr.read(40000, timeout=5)
        assert abs(peak(sdr.read(20000, timeout=5), 250e3)) < 500

    def test_the_lo_offset_leaves_the_stream_where_it_is(self, sdr):
        sdr.start_rx()
        sdr.read(20000, timeout=5)
        assert sdr.set_rx_lo_offset(400e3) == 400e3 == sdr.get_rx_lo_offset()
        assert sdr.get_rx_freq() == 100e6 and sdr.get_rx_sample_rate() == 250e3
        x, m = sdr.read(40000, timeout=5, meta=True)
        assert m.freq == 100e6 and m.rate == 250e3

    def test_notch_gain_and_filter(self, sdr):
        assert [tuple(n) for n in sdr.add_rx_notch(100.2e6, 2e3)] == [(100.2e6, 2e3)]   # (lists over the wire)
        assert sdr.set_rx_digital_gain(6.0) == 6.0 and sdr.get_rx_digital_gain() == 6.0
        sdr.set_setting("ddc_bandwidth", 0.9)
        assert sdr.get_setting("ddc_bandwidth") == 0.9
        assert sdr.remove_rx_notch(100.2e6) == []

    def test_assigning_the_filter_sets_the_radio(self, sdr):
        sdr.ddc_bandwidth = 0.6
        sdr.ddc_rejection = 70
        assert sdr.get_setting("ddc_bandwidth") == 0.6 and sdr.ddc_rejection == 70
        with pytest.raises(err.InvalidValue):
            sdr.ddc_bandwidth = 2


class TestOverload:
    """`RxMeta.overload` over a server: the converter's full-scale samples, which the server's DDC takes"""

    @pytest.fixture
    def loud(self, server):
        host = server.endpoint.removeprefix("tcp://")
        init = {"tones": [(30e3, -40), (400e3, 6)], "gain_ref": 32}
        sdr = pysdrlib.open(f"{host}/sim", init_kwargs=init)
        sdr.initialize(freq=100e6, rate=250e3)
        yield sdr
        if sdr.state["open"]:
            sdr.close()

    def read_until(self, sdr, want, seconds=10.0):
        end = time.monotonic() + seconds
        while True:
            meta = sdr.read(20000, timeout=5, meta=True)[1]
            if want(meta.overload):
                return meta.overload
            assert time.monotonic() < end, f"overload stayed {meta.overload}"

    def test_it_comes_with_the_stream_and_goes(self, loud):
        loud.start_rx()
        self.read_until(loud, lambda o: o is not None and o > 0.05)
        loud.set_rx_gain(pysdrlib.units.dB(0), flush=True)
        self.read_until(loud, lambda o: o == 0.0)

    def test_it_goes_for_a_client_that_reads_seldom(self, loud):
        """Its one read spans the last overload and the server's word that it stopped, with nothing sent after"""
        loud.start_rx()
        self.read_until(loud, lambda o: o is not None and o > 0.05)
        loud.set_rx_gain(pysdrlib.units.dB(0))
        time.sleep(1.0)
        self.read_until(loud, lambda o: o == 0.0, seconds=5.0)

    def test_none_without_a_ddc(self, loud):
        loud.set_rx_sample_rate(2e6)   # (the hardware's own)
        loud.start_rx()
        for _ in range(10):
            assert loud.read(100_000, timeout=5, meta=True)[1].overload is None

    def test_the_settling_is_the_servers(self, server, loud):
        loud.start_rx()
        loud.read(20000, timeout=5)
        worker = next(iter(server.workers.values()))
        assert loud._settle_samples() == worker.device._settle_samples()


class TestTaps:
    def test_a_tap_is_a_device_of_its_own(self, server, sdr):
        with sdr.open_rx_tap(offset=200e3, rate=100e3) as tap:
            assert any(w.endswith("-tap1") for w in server.workers) and tap.rate == 100e3
            sdr.start_rx()
            x = tap.read(40000, timeout=5)
            assert x.dtype == np.complex64 and abs(peak(x[4000:], 100e3)) < 100
            assert tap.freq == 100.2e6
            tap.offset = -300e3
            assert tap.offset == -300e3 and tap.freq == 99.7e6
            tap.flush()
            tap.read(20000, timeout=5)
            assert abs(peak(tap.read(40000, timeout=5)[4000:], 100e3)) < 100
        time.sleep(0.3)
        assert not any("-tap" in w for w in server.workers)

    def test_a_tap_offset_beyond_the_stream_raises(self, sdr):
        with sdr.open_rx_tap(offset=0.0, rate=100e3) as tap:
            with pytest.raises(err.InvalidValue):
                tap.offset = 5e6

    def test_two_taps_and_the_radios_own_stream(self, sdr):
        with sdr.open_rx_tap(offset=200e3, rate=100e3) as a, sdr.open_rx_tap(offset=-300e3, rate=50e3) as b:
            sdr.start_rx()
            assert abs(peak(a.read(40000, timeout=5)[4000:], 100e3)) < 100
            assert abs(peak(b.read(20000, timeout=5)[2000:], 50e3)) < 100
            assert abs(peak(sdr.read(20000, timeout=5), 250e3) - 20e3) < 500

    def test_a_tap_goes_with_the_radio(self, server, sdr):
        tap = sdr.open_rx_tap(offset=0.0, rate=50e3)
        assert any("-tap" in w for w in server.workers)
        sdr.close()
        time.sleep(0.5)
        assert not server.workers
        with pytest.raises(Exception):
            tap.read(10, timeout=0.5)

    def test_only_the_controller_makes_one(self, server, sdr):
        viewer = pysdrlib.open(f"{server.endpoint.removeprefix('tcp://')}/{sdr.id}")
        try:
            with pytest.raises(err.NotController):
                viewer.open_rx_tap(rate=50e3)
        finally:
            viewer.close()

    def test_one_that_does_not_fit_is_refused(self, sdr):
        with pytest.raises(Exception, match="fit"):
            sdr.open_rx_tap(offset=450e3, rate=100e3)
        with pytest.raises(Exception, match="at most the radio"):
            sdr.open_rx_tap(rate=5e6)
