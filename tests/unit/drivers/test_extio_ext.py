"""RX888's own extension behaviour (pysdrlib.extio.lib._extio). What every extension does is in
test_native_contract.py. Needs the extension and libsddc_core (built on first use) but no device,
except for the `hardware` tests, which need PYSDRLIB_HW=1 and an RX888 with an antenna on the V port.
"""
import threading
import time

import numpy as np
import pytest

from support.devices import BY_NAME, HW

pytest.importorskip("pysdrlib.extio", exc_type=ImportError)   # loads (or builds) libsddc_core
from pysdrlib.extio import lib
from pysdrlib.extio import Device as RX888

config = RX888.CAPS
from pysdrlib.extio.lib import err as lib_err

extio = lib.extio
HF, VHF = 7_100_000, 100_000_000


@pytest.fixture
def spec():
    return BY_NAME["extio"]


def test_sample_rates_match_the_config():
    lo, hi = extio.device.sample_rate_range()
    assert (lo, hi) == (config.rates[0].lo, config.rates[0].hi)
    assert lo < config.default_rate < hi


def test_device_count():
    assert extio.device_count() >= 0


@pytest.mark.skipif(extio.device_count() > 0, reason="a device is attached")
def test_open_without_device_raises_not_found():
    with pytest.raises(lib_err.NOT_FOUND):
        extio.open()


def test_closed_device_raises_not_open():
    dev = extio.device()
    for call in (lambda: dev.name, lambda: dev.firmware, lambda: dev.set_rx_if_gain(0.0), lambda: dev.set_dither(True)):
        with pytest.raises(lib_err.NOT_OPEN):
            call()


def tone(iq, rate):
    """(frequency, RMS amplitude) of the strongest tone in `iq`, its first quarter left out (the filters filling)"""
    iq = iq[len(iq) // 4:]
    spectrum = np.abs(np.fft.fft(iq * np.hanning(len(iq))))
    return np.fft.fftfreq(len(iq), 1 / rate)[np.argmax(spectrum)], float(np.sqrt(np.mean(np.abs(iq) ** 2)))


class TestSimulated:
    """The handler, pysdrlib's DDC and the queue as with a radio, over a simulated RX888 mkII streaming a tone
    (`open_simulated`): what the hardware tests can't check without a signal generator"""

    @pytest.fixture
    def stream(self):
        opened = []

        def stream(tone_hz, amplitude, freq, rate, seconds=0.3):
            dev = extio.open_simulated(tone_hz, amplitude)
            opened.append(dev)
            dev.set_freq(freq)
            assert dev.set_sample_rate(rate) == rate
            dev.set_rx_buffer(1 << 22)
            dev.start_rx()
            time.sleep(seconds)
            # (a loaded machine makes them slower than real time: wait for a share of what `seconds` should bring)
            end = time.monotonic() + 30
            while dev.rx_counters()[0] < 0.8 * seconds * rate and time.monotonic() < end:
                time.sleep(0.01)
            dev.stop_rx()
            return dev, dev.read_rx()
        yield stream
        for dev in opened:
            dev.close()

    def test_hf_tone_comes_out_at_its_offset_full_scale_at_1(self, stream):
        dev, iq = stream(7.2e6, 0.5, HF, 2e6)
        # (at least most of 0.3 s: the tone's frequency is what says the rate is right)
        assert iq.dtype == np.complex64 and 0.8 * 0.3 * 2e6 <= len(iq) <= 1 << 22
        freq, level = tone(iq, 2e6)
        assert abs(freq - 100e3) < 10 and abs(level - 0.5) < 1e-3

    def test_the_adc_at_full_scale_shows_though_the_ddc_removes_what_overloads_it(self, stream):
        dev, iq = stream(7.9e6, 1.0, HF, 250e3)   # (800 kHz from the tuning: far outside the band kept)
        over, total = dev.rx_overload()
        assert total > 1e6 and over / total > 0.01 and np.sqrt(np.mean(np.abs(iq) ** 2)) < 1e-3   # (the 16 bits' noise)
        dev, _ = stream(7.9e6, 0.5, HF, 250e3)
        assert dev.rx_overload()[0] == 0

    def test_any_rate(self, stream):
        _, iq = stream(7.13e6, 0.25, HF, 250e3)
        freq, level = tone(iq, 250e3)
        assert abs(freq - 30e3) < 5 and abs(level - 0.25) < 1e-3

    def test_a_retune_moves_the_tone(self, stream):
        dev, _ = stream(7.2e6, 0.5, HF, 2e6, seconds=0.1)
        dev.set_freq(7_150_000)
        dev.set_rx_buffer(1 << 22)
        dev.start_rx()
        time.sleep(0.3)
        dev.stop_rx()
        assert abs(tone(dev.read_rx(), 2e6)[0] - 50e3) < 10

    def test_vhf_takes_the_tuners_mirrored_if_the_right_way_round(self, stream):
        dev, iq = stream(4.57e6 - 30e3, 0.25, VHF, 1e6)
        assert dev.is_vhf
        freq, level = tone(iq, 1e6)
        assert abs(freq - 30e3) < 10 and abs(level - 0.25) < 1e-3

    def test_rate_change_while_streaming_restarts_with_a_gap(self, stream):
        dev, _ = stream(7.2e6, 0.5, HF, 2e6, seconds=0.05)
        dev.set_rx_buffer(1 << 22)
        dev.start_rx()
        time.sleep(0.1)
        dev.pause_rx()
        dev.set_sample_rate(4e6)
        dev.set_rx_buffer(1 << 22)
        dev.resume_rx()
        time.sleep(0.2)
        dev.stop_rx()
        assert dev.rx_stats()["skipped"] > 0   # what went by while paused is counted as lost
        assert abs(tone(dev.read_rx(), 4e6)[0] - 100e3) < 20


@pytest.mark.parametrize("rate", [float("nan"), float("inf"), float("-inf")])
def test_a_rate_that_is_not_a_number_is_refused_and_the_stream_runs_on(rate):
    dev = extio.open_simulated(7.2e6, 0.5)
    try:
        dev.set_freq(HF)
        dev.set_sample_rate(2e6)
        dev.set_rx_buffer(1 << 20)
        dev.start_rx()
        with pytest.raises(lib_err.INVALID_PARAM):
            dev.set_sample_rate(rate)
        dev.flush_rx()
        assert dev.wait_rx(1000, 2.0) >= 1000
        dev.stop_rx()
    finally:
        dev.close()


def test_controls_while_another_thread_closes():
    """A control uses the handle `close` frees: each ends, with its answer or NOT_OPEN"""
    calls = (lambda d: d.set_freq(HF), lambda d: d.rx_gain_steps("RF"), lambda d: (d.name, d.firmware, d.is_vhf),
             lambda d: (d.set_rx_rf_gain(0.0), d.set_dither(True), d.set_bias_t(False)), lambda d: d.rx_overload())
    for _ in range(5):
        dev = extio.open_simulated(7.2e6, 0.5)
        dev.set_freq(HF)
        closed, failed = threading.Event(), []

        def use(call):
            try:
                while not closed.is_set():
                    call(dev)
            except lib_err.NOT_OPEN:
                pass
            except Exception as exc:
                failed.append(exc)
        threads = [threading.Thread(target=use, args=(call,)) for call in calls]
        for thread in threads:
            thread.start()
        time.sleep(0.01)
        dev.close()
        closed.set()
        for thread in threads:
            thread.join(5.0)
        assert not failed and not any(thread.is_alive() for thread in threads)


@pytest.mark.hardware
@pytest.mark.skipif(not HW, reason="set PYSDRLIB_HW=1 with an RX888 attached")
class TestHardware:
    @pytest.fixture
    def dev(self):
        if not extio.device_count():
            pytest.skip("no RX888 attached")
        d = extio.open()
        yield d
        d.close()

    def stream(self, dev, seconds=0.4):
        """complex64 samples received for `seconds`, through the extension's own queue"""
        dev.set_rx_buffer(1 << 23)
        dev.start_rx()
        time.sleep(seconds)
        dev.stop_rx()
        return dev.read_rx()

    def test_info(self, dev):
        assert "RX888" in dev.name and dev.firmware > 0

    def test_input_follows_frequency(self, dev):
        dev.set_freq(HF)
        assert not dev.is_vhf
        dev.set_freq(VHF)
        assert dev.is_vhf
        dev.set_freq(HF)
        assert not dev.is_vhf

    def test_out_of_range_frequency(self, dev):
        with pytest.raises(lib_err.INVALID_PARAM):
            dev.set_freq(1)
        with pytest.raises(lib_err.INVALID_PARAM):
            dev.set_freq(10_000_000_000)

    def test_any_sample_rate(self, dev):
        assert dev.set_sample_rate(5e6) == 5e6
        assert dev.set_sample_rate(2.4e6) == 2.4e6

    def test_gain_stages_report_the_applied_step(self, dev):
        dev.set_freq(VHF)
        rf = dev.set_rx_rf_gain(20.0)
        assert rf is not None and abs(rf - 20.0) < 5
        assert dev.set_rx_rf_gain(1000.0) >= rf   # clamped to the top step
        dev.set_freq(HF)
        assert dev.set_rx_rf_gain(-100.0) <= 0     # the HF attenuator never adds gain

    def test_gain_steps_are_the_active_inputs(self, dev):
        dev.set_freq(HF)
        hf = dev.rx_gain_steps("RF")
        assert hf and max(hf) <= 0                      # the HF attenuator
        dev.set_freq(VHF)
        assert max(dev.rx_gain_steps("RF")) > 20        # the tuner

    def test_gain_survives_switching_inputs(self, dev):
        dev.set_freq(HF)
        dev.set_rx_rf_gain(-10.0)
        dev.set_freq(VHF)
        dev.set_freq(HF)   # re-applies the requested gains without raising

    def test_adc_controls(self, dev):
        for setter in (dev.set_dither, dev.set_pga):
            setter(True)
            setter(False)

    def test_stream_is_complex_float(self, dev):
        dev.set_freq(VHF)
        dev.set_sample_rate(2e6)
        x = self.stream(dev)
        assert x.size, "no data within the capture window"
        assert x.dtype == np.complex64 and np.isfinite(x).all()

    def test_stream_runs_at_the_requested_rate(self, dev):
        dev.set_freq(HF)
        dev.set_sample_rate(8e6)
        start = time.perf_counter()
        got = self.stream(dev, 0.3)
        elapsed = time.perf_counter() - start
        samples = len(got)
        assert 0.5 * 8e6 * 0.3 < samples < 1.5 * 8e6 * elapsed

    def test_vhf_antenna_has_signal(self, dev):
        """Needs an antenna on the V port; FM broadcast is the strongest thing at 100 MHz"""
        dev.set_freq(VHF)
        dev.set_sample_rate(2e6)
        dev.set_rx_rf_gain(25.0)
        dev.set_rx_if_gain(25.0)
        iq = self.stream(dev, 0.5)
        n = 4096
        psd = np.mean(np.abs(np.fft.fft(iq[: len(iq) // n * n].reshape(-1, n) * np.blackman(n), axis=1)) ** 2, axis=0)
        assert 10 * np.log10(psd.max() / np.median(psd)) > 15

    def test_reopen_after_close(self, dev):
        dev.close()
        d = extio.open()
        d.set_freq(HF)
        d.close()
