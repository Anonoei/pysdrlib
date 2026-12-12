"""Tests for the simulated device.

The simulated device exercises pysdrlib's generic layers (Device base class, driver-style
callback, conversion, the ring) with no hardware.
"""
import time
import numpy as np
import pytest
from pysdrlib.base.gain import rounding_is_quiet
import pysdrlib
from pysdrlib import units
from pysdrlib import err
from pysdrlib.base import convert
from pysdrlib.sim import Sim
from support.sim_rigs import tone_hz   # noqa: F401 (fixtures are used by name)


ConfigSim = Sim.CAPS


@pytest.fixture
def sim():
    dev = Sim(realtime=False, block_samples=4096)
    dev.open()
    dev.initialize(freq=100e6, rate=1e6)
    yield dev
    if dev.state["rx"]:
        dev.stop_rx()
    if dev.state["open"]:
        dev.close()


class TestRegistration:
    def test_listed_and_creatable(self):
        assert "sim" in pysdrlib.devices.ls()
        dev = pysdrlib.device("sim")
        assert isinstance(dev, Sim)
        assert dev.NAME == "Simulated" and not dev.CAN_TRANSMIT


class TestLifecycle:
    def test_requires_open(self):
        dev = Sim()
        for call in (dev.start_rx, dev.get_samples, lambda: dev.set_rx_freq(1e6)):
            with pytest.raises(err.NotOpen):
                call()

    def test_open_close(self):
        dev = Sim()
        dev.open()
        assert dev.state["open"]
        dev.close()
        assert not dev.state["open"]

    def test_closing_a_closed_device_does_nothing(self):
        dev = Sim()
        dev.close()   # never opened
        dev.open()
        dev.close()
        dev.close()
        assert not dev.state["open"]

    def test_context_manager_stops_streaming(self):
        with Sim(realtime=False) as dev:
            dev.start_rx()
            assert dev._thread.is_alive()
            thread = dev._thread
        assert not thread.is_alive()
        assert not dev.state["rx"]

    def test_initialize_without_transmit(self):
        dev = Sim()
        dev.open()
        dev.initialize()  # must not try to set TX gain
        assert dev.CAN_TRANSMIT is False
        assert dev.get_rx_freq() == ConfigSim.default_freq
        assert dev.get_rx_sample_rate() == ConfigSim.default_rate

    def test_start_stop_restart(self, sim):
        for _ in range(3):
            sim.start_rx()
            time.sleep(0.02)
            sim.stop_rx()
            assert not sim._thread
        assert sim.blocks > 0

    def test_double_start_stop_are_harmless(self, sim):
        sim.start_rx()
        sim.start_rx()
        sim.stop_rx()
        sim.stop_rx()
        assert not sim.state["rx"]

    def test_stream_thread_exits_when_stopped(self, sim):
        sim.start_rx()
        thread = sim._thread
        sim.stop_rx()
        assert not thread.is_alive()


class TestSignal:
    def test_samples_are_complex64_in_range(self, sim):
        sim.pump(3)
        x = sim.get_samples()
        assert x.dtype == np.complex64
        assert len(x) == 3 * 4096
        assert np.abs(x.real).max() <= 1 and np.abs(x.imag).max() <= 1

    def test_default_tone_is_fs_over_8(self, sim):
        sim.pump(4)
        assert tone_hz(sim.get_samples(), 1e6) == pytest.approx(125_000, abs=1e6 / (4 * 4096))

    def test_set_tone(self, sim):
        sim.set_tone(-200_000)
        sim.pump(4)
        assert tone_hz(sim.get_samples(), 1e6) == pytest.approx(sim.get_tone(), abs=300)
        assert sim.get_tone() == pytest.approx(-200_000, abs=1e6 / 4096)

    def test_tone_follows_sample_rate(self, sim):
        sim.set_rx_sample_rate(2e6)
        sim.pump(4)
        assert tone_hz(sim.get_samples(), 2e6) == pytest.approx(250_000, abs=600)

    def test_phase_continuous_across_blocks(self, sim):
        """Back-to-back blocks join without a glitch (whole cycles per block)."""
        sim.pump(3)
        x = sim.get_samples()
        step = np.angle(x[1:] / x[:-1])
        assert np.ptp(step) < 0.05  # constant phase advance everywhere, including block seams

    def test_threaded_stream_matches_pump(self, sim):
        sim.pump(2)
        expected = sim.get_samples()[:4096]
        sim.start_rx()
        time.sleep(0.05)
        sim.stop_rx()
        np.testing.assert_array_equal(sim.get_samples()[:4096], expected)


class TestBuffering:
    def test_keeping_up_loses_nothing(self):
        # Paced to the sample rate, so "keeping up" doesn't depend on the host's sleep granularity (15 ms on Windows)
        sim = Sim(realtime=True, block_samples=4096)
        sim.open()
        sim.initialize(freq=100e6, rate=1e6)
        got = 0
        sim.start_rx()
        deadline = time.time() + 0.3
        while time.time() < deadline:
            got += len(sim.get_samples())
            time.sleep(0.002)
        sim.stop_rx()
        got += len(sim.get_samples())
        assert sim.dropped == 0
        assert got == sim.blocks * 4096
        sim.close()

    def test_falling_behind_drops_oldest_and_counts_it(self):
        dev = Sim(realtime=False, block_samples=4096)
        dev.open()
        dev.initialize(rate=8192)  # buffer holds 0.5 s = 4096 samples, i.e. one block
        dev.pump(5)
        assert dev.dropped == 4 * 4096
        assert len(dev.get_samples()) == 4096
        dev.close()

    def test_pump_while_streaming_rejected(self, sim):
        sim.start_rx()
        with pytest.raises(RuntimeError):
            sim.pump()
        sim.stop_rx()

    def test_reset_stats(self, sim):
        sim.pump(2)
        sim.reset_stats()
        assert sim.blocks == 0 and sim.dropped == 0


class TestRealtime:
    def test_paced_to_sample_rate(self):
        dev = Sim(realtime=True, block_samples=10_000)
        dev.open()
        dev.initialize(rate=1e6)   # 100 blocks/s
        dev.start_rx()
        time.sleep(0.5)
        dev.stop_rx()
        assert 35 <= dev.blocks <= 65, dev.blocks  # ~50, generous for scheduler jitter
        dev.close()

    def test_unpaced_runs_faster_than_real_time(self):
        dev = Sim(realtime=False, block_samples=10_000)
        dev.open()
        dev.initialize(rate=1e6)
        dev.start_rx()
        time.sleep(0.2)
        dev.stop_rx()
        assert dev.blocks > 100  # >> the 20 a real-time 1 MS/s stream would deliver
        dev.close()

    def test_open_takes_realtime(self):
        dev = pysdrlib.open("sim", realtime=False)
        try:
            assert dev.realtime is False
        finally:
            dev.close()


class TestGain:
    def test_generic_gain_splits_across_stages(self, sim):
        assert sim.set_rx_gain(units.dB(60)) is not None and sim.get_rx_gain_db() == 60 and sim.get_rx_gains_db() == {"IF": 40, "BB": 20}   # the total back; the stages by name
        assert sim._gain == {"if": 40, "bb": 20}

    def test_generic_default(self, sim):
        want = {"IF": ConfigSim.stage("rx", "IF").default, "BB": ConfigSim.stage("rx", "BB").default}
        assert sim.set_rx_gain() is not None and sim.get_rx_gain_db() == sum(want.values()) and sim.get_rx_gains_db() == want

    def test_device_specific_stages(self, sim):
        assert sim.set_rx_if_gain(12) == 12
        assert sim.set_rx_bb_gain(30) == 30
        assert sim._gain == {"if": 12, "bb": 30}

    def test_stage_not_on_device(self, sim):
        assert not hasattr(sim, "set_rx_rf_gain")          # no such control on this device
        with pytest.raises(NotImplementedError):
            sim._set_gain_stage("RX", "RF", 1, lambda g: None)

    def test_out_of_range_is_clamped(self, sim):
        with pytest.warns(Warning):
            assert sim.set_rx_if_gain(100) == ConfigSim.stage("rx", "IF").max

    def test_a_fraction_rounds_to_a_step_quietly(self, sim):
        import warnings
        with warnings.catch_warnings():
            warnings.simplefilter("error")
            sim.set_rx_gain(0.5)   # 51 dB: IF 40 and BB 11, which rounds to BB's 2 dB step
        assert sim.get_rx_gains_db() == {"IF": 40, "BB": 10}
        assert not rounding_is_quiet()
        sim.strict = True
        sim.set_rx_gain(0.5)       # (rounding a fraction is never an invalid value)
        sim.strict = False
        with pytest.warns(Warning, match="multiple of 2"):
            sim.set_rx_gain(units.dB(51))   # decibels asked for that can't be set: still said

    def test_strict_is_an_argument_of_open(self):
        dev = Sim()
        dev.open(strict=True)
        try:
            assert dev.strict
            with pytest.raises(err.InvalidValue):
                dev.set_rx_sample_rate(1e12)
        finally:
            dev.close()

    def test_strict_refuses_a_call_that_changes_nothing(self):
        dev = Sim(transmit=True)
        dev.open()
        try:
            dev.strict = True
            with pytest.raises(err.Busy):
                dev.open()
            with pytest.raises(err.NotStreaming):
                dev.stop_rx()
            with pytest.raises(err.NotStreaming):
                dev.stop_tx()
            dev.start_rx()
            with pytest.raises(err.Busy):
                dev.start_rx()
            dev.start_tx()
            with pytest.raises(err.Busy):
                dev.start_tx()
            dev.strict = False   # (as before: said, and nothing changes)
            dev.start_rx()
            dev.stop_tx()
            dev.stop_tx()
        finally:
            dev.close()

    def test_strict_follows_the_environment(self, monkeypatch):
        monkeypatch.setenv("PYSDRLIB_STRICT", "1")
        assert Sim().strict
        dev = Sim()
        dev.open(strict=False)
        try:
            assert not dev.strict
        finally:
            dev.close()
        monkeypatch.delenv("PYSDRLIB_STRICT")
        assert not Sim().strict

    def test_freq_and_rate_clamped(self, sim):
        with pytest.warns(Warning):
            sim.set_rx_sample_rate(1e12)
        assert sim.get_rx_sample_rate() == ConfigSim.rates[0].hi


class TestSampleFormats:
    """The same generic pipeline works for any raw layout a device might deliver"""
    FORMATS = [convert.INT8, convert.UINT8, convert.INT16, convert.INT12, convert.INT12_PACKED, convert.FLOAT32]

    @pytest.mark.parametrize("fmt", FORMATS, ids=str)
    def test_tone_survives_every_layout(self, fmt):
        dev = Sim(realtime=False, block_samples=4096, sample_format=fmt)
        dev.open()
        dev.initialize(rate=1e6)
        dev.pump(4)
        x = dev.get_samples()
        assert x.dtype == np.complex64 and len(x) == 4 * 4096
        assert tone_hz(x, 1e6) == pytest.approx(125_000, abs=300)
        assert np.abs(x).max() == pytest.approx(0.5, abs=0.01)   # amplitude 0.5 in every format
        dev.close()

    @pytest.mark.parametrize("fmt", FORMATS, ids=str)
    def test_raw_block_size_matches_format(self, fmt):
        dev = Sim(realtime=False, block_samples=1000, sample_format=fmt)
        assert dev._raw.nbytes == 1000 * fmt.bytes_per_sample
        assert dev.SAMPLE_FORMAT is fmt

    @pytest.mark.parametrize("fmt", FORMATS, ids=str)
    def test_threaded_stream(self, fmt):
        dev = Sim(realtime=True, block_samples=4096, sample_format=fmt)   # paced: no ring overflow
        dev.open()
        dev.initialize(rate=1e6)
        dev.start_rx()
        time.sleep(0.05)
        dev.stop_rx()
        assert dev.blocks > 0 and dev.dropped == 0
        assert len(dev.get_samples()) == dev.blocks * 4096
        dev.close()

    def test_default_is_int8(self):
        assert Sim().SAMPLE_FORMAT == convert.INT8


def _peak_db(x, fs, offset):
    """dBFS of the spectrum's bin at `offset` Hz (a tone of amplitude a reads 20*log10(a))"""
    spec = np.fft.fft(x) / len(x)
    k = int(round(offset / fs * len(x))) % len(x)
    return 20 * np.log10(np.abs(spec[k]) + 1e-12)


class TestBuiltSignal:
    """The signal built from parts (tones, noise, bursts), and the stream misbehaving on demand"""

    def make(self, **kwargs):
        dev = Sim(realtime=False, block_samples=4096, **kwargs)
        dev.open()
        dev.initialize(freq=100e6, rate=1e6)
        return dev

    def test_tones_and_noise(self):
        dev = self.make(tones=[(125_000, -20), (-250_000, -10)], noise=-30, seed=1)   # above int8's ~-50 dBFS quantization floor
        dev.pump(4)
        x = dev.get_samples()
        assert _peak_db(x, 1e6, 125_000) == pytest.approx(-20, abs=0.5)
        assert _peak_db(x, 1e6, -250_000) == pytest.approx(-10, abs=0.5)
        rest = np.delete(np.abs(np.fft.fft(x) / len(x)) ** 2, [round(0.125 * len(x)), round(0.75 * len(x))])
        assert 10 * np.log10(rest.sum()) == pytest.approx(-30, abs=1)   # the noise floor's total power
        dev.close()

    def test_rf_tone_moves_with_retune(self):
        dev = self.make(tones=[{"freq": 100.2e6, "level": -6}])
        dev.pump(2)
        assert tone_hz(dev.get_samples(), 1e6) == pytest.approx(200_000, abs=300)
        dev.set_rx_freq(100.1e6)
        dev.pump(2)
        assert tone_hz(dev.get_samples(), 1e6) == pytest.approx(100_000, abs=300)
        dev.close()

    def test_retune_delay_keeps_old_samples(self):
        dev = self.make(tones=[{"freq": 100.2e6, "level": -6}], retune_delay=0.01)   # 10,000 samples at 1 MS/s
        dev.pump(1)
        dev.get_samples()
        dev.set_rx_freq(100.1e6)
        dev.pump(4)
        x = dev.get_samples()
        assert tone_hz(x[:8192], 1e6) == pytest.approx(200_000, abs=300)        # still the old frequency
        assert tone_hz(x[-4096:], 1e6) == pytest.approx(100_000, abs=300)       # then the new one
        dev.close()

    def test_gain_ref_scales_and_clips(self):
        dev = self.make(tones=[(125_000, -20)], gain_ref=32)
        dev.set_rx_gain(units.dB(32))
        dev.pump(1)
        assert np.abs(dev.get_samples()).max() == pytest.approx(0.1, abs=0.01)
        dev.set_rx_gain(units.dB(42))
        dev.pump(1)
        assert np.abs(dev.get_samples()).max() == pytest.approx(0.316, abs=0.02)
        dev.set_rx_gain(units.dB(80))
        dev.pump(1)
        x = dev.get_samples()
        assert np.abs(x.real).max() <= 1.0 and np.mean(np.abs(x.real) > 0.98) > 0.5   # the ADC clips
        dev.close()

    def test_bursts(self):
        dev = self.make(bursts=[{"offset": 0, "level": -6, "period": 0.004, "duration": 0.001}], seed=2)
        dev.pump(2)
        on = np.abs(dev.get_samples()) > 0.25
        assert on.mean() == pytest.approx(0.25, abs=0.02)   # on a quarter of the time
        assert on[:1000].all() and not on[1000:4000].any()
        dev.close()

    def test_out_of_band_parts_are_filtered(self):
        dev = self.make(tones=[{"freq": 101.25e6, "level": -10}], noise=-40, seed=4)   # 1.25 MHz off at 1 MS/s
        dev.pump(2)
        assert np.abs(dev.get_samples()).max() < 0.1   # just the noise: no alias at +250 kHz
        dev.set_rx_freq(101.0e6)
        dev.pump(2)
        x = dev.get_samples()
        assert tone_hz(x, 1e6) == pytest.approx(250_000, abs=300) and _peak_db(x, 1e6, 250_000) == pytest.approx(-10, abs=0.5)
        dev.close()

    def test_open_takes_the_signal(self):
        with pysdrlib.open("sim", tones=[(125_000, -20)], noise=-40, seed=1) as dev:
            assert dev.tones == [{"offset": 125_000, "level": -20}] and dev.noise == -40
        with pytest.raises(TypeError, match="no signal setting tonez"):
            pysdrlib.open("sim", tonez=[(1, -1)])

    def test_configure_while_open(self):
        dev = self.make()
        dev.configure(tones=[(-250_000, -10)])
        dev.pump(2)
        assert tone_hz(dev.get_samples(), 1e6) == pytest.approx(-250_000, abs=300)
        dev.close()

    def test_default_tone_unchanged(self):
        dev = self.make()
        assert not dev._synthetic
        dev.pump(1)
        assert np.abs(dev.get_samples()).max() == pytest.approx(0.5, abs=0.01)
        dev.close()


class TestMisbehaving:
    @pytest.fixture
    def live(self):
        dev = Sim(realtime=True, block_samples=4096)
        dev.open()
        dev.initialize(freq=100e6, rate=1e6)
        dev.start_rx()
        yield dev
        dev.close()

    def test_drop_makes_a_gap(self, live):
        live.read(4096, timeout=1.0)
        live.drop(5000)
        lost = 0
        for _ in range(10):
            _, m = live.read(4096, timeout=1.0, meta=True)
            lost += sum(n for _, n in m.gaps)
            if lost:
                break
        assert lost == 5000

    def test_stall_loses_what_would_have_come(self, live):
        live.read(4096, timeout=1.0)
        live.stall(0.1)
        assert live.stalled
        _, m = live.read(8192, timeout=2.0, meta=True)
        lost = sum(n for _, n in m.gaps)
        assert 50_000 < lost < 300_000     # ~0.1 s at 1 MS/s, with scheduling slack
        assert not live.stalled

    def test_stall_until_resumed(self, live):
        live.read(4096, timeout=1.0)
        live.stall()
        live.flush()
        with pytest.raises(err.Timeout):
            live.read(4096, timeout=0.1)
        live.resume()
        live.read(4096, timeout=1.0)


class TestTransmitQueue:
    """`Sim(tx_queue=seconds)`: written samples go out in their time, and a stop drops the rest"""
    RATE = 1e6

    @pytest.fixture
    def tx(self):
        dev = pysdrlib.open("sim", transmit=True, tx_queue=5.0)
        dev.set_tx_sample_rate(self.RATE)
        dev.start_tx()
        yield dev
        if dev.state["open"]:
            dev.close()

    @staticmethod
    def sent(dev):
        return sum(map(len, dev.transmitted[0]))

    def test_stop_drops_what_has_not_gone(self, tx):
        assert tx.write(np.zeros(int(2 * self.RATE), np.complex64)) == int(2 * self.RATE)
        assert tx.get_tx_stats()["pending"] > self.RATE
        time.sleep(0.1)
        tx.stop_tx()
        stats = tx.get_tx_stats()
        assert 0 < self.sent(tx) < self.RATE
        assert stats["sent"] == self.sent(tx) and stats["pending"] == 0 and stats["written"] == int(2 * self.RATE)
        time.sleep(0.05)
        assert self.sent(tx) == stats["sent"]   # (nothing more, later)

    def test_close_drops_too(self, tx):
        tx.write(np.zeros(int(2 * self.RATE), np.complex64))
        tx.close()
        assert self.sent(tx) < self.RATE

    def test_drain_sends_all_in_order_and_in_time(self, tx):
        x = (np.arange(300_000) % 1000 / 2000).astype(np.complex64)
        began = time.monotonic()
        tx.write(x[:100_000])
        tx.write(x[100_000:])
        tx.stop_tx(drain=True)
        assert time.monotonic() - began >= 0.25
        np.testing.assert_array_equal(np.concatenate(tx.transmitted[0]), x)

    def test_write_waits_while_full(self):
        dev = pysdrlib.open("sim", transmit=True, tx_queue=0.1)
        try:
            dev.set_tx_sample_rate(self.RATE)
            dev.start_tx()
            x = np.zeros(int(0.5 * self.RATE), np.complex64)
            assert dev.write(x, timeout=0.05) < len(x)
            began = time.monotonic()
            assert dev.write(x) == len(x)
            assert time.monotonic() - began >= 0.3
        finally:
            dev.close()

    def test_a_dropped_burst_never_reaches_the_air(self, tmp_path):
        air = pysdrlib.air.Air("queued", directory=str(tmp_path))
        dev = pysdrlib.open("sim", transmit=True, tx_queue=5.0, air=air)
        try:
            dev.initialize(freq=100e6, rate=self.RATE)
            dev.start_tx()
            dev.write(np.zeros(int(2 * self.RATE), np.complex64))
            time.sleep(0.1)
            dev.stop_tx()
            assert 0 < dev._air_tx[0].index < self.RATE
        finally:
            dev.close()

    def test_not_a_time(self):
        for bad in (0, -1, float("inf"), float("nan")):
            with pytest.raises(ValueError):
                Sim(tx_queue=bad)
